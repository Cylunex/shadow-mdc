"""Stable person keys shared by catalog and subscription queries."""

import json
from collections.abc import Iterable

from sqlalchemy import text
from sqlalchemy.orm import Session


def resolve_person_ids(session: Session, keys: Iterable[str]) -> dict[str, str]:
    """Resolve stable ids and legacy references in one pass, including merged identities."""
    raw_keys = list(dict.fromkeys(keys))
    if not raw_keys:
        return {}
    # Prefer an actual id to a legacy shorthand. UNION also stops corrupt redirect cycles.
    rows = session.execute(
        text("""
        WITH RECURSIVE roots(raw_key, id) AS (
            SELECT k.value, coalesce(p.id, exact.person_id, jav.person_id, nj.person_id, manual.person_id)
            FROM json_each(:keys) k
            LEFT JOIN catalog_people p ON p.id = k.value
            LEFT JOIN catalog_person_references exact ON exact.ref = k.value
            LEFT JOIN catalog_person_references jav ON jav.ref = 'jav:' || k.value
            LEFT JOIN catalog_person_references nj ON nj.ref = 'nj:' || k.value
            LEFT JOIN catalog_person_references manual ON manual.ref = 'person:' || k.value
            UNION
            SELECT r.raw_key, p.merged_into FROM roots r JOIN catalog_people p ON p.id = r.id
            WHERE p.merged_into IS NOT NULL
        )
        SELECT r.raw_key, r.id FROM roots r JOIN catalog_people p ON p.id = r.id
        WHERE p.merged_into IS NULL
    """),
        {"keys": json.dumps(raw_keys)},
    )
    return {key: identity for key, identity in rows}
