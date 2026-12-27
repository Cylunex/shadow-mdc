import re
import unicodedata
from collections.abc import Iterable
from difflib import SequenceMatcher
from itertools import combinations

from .domain import IdentityHints, MatchEvidence, ProviderRecord, ScoredCandidate
from .enums import MatchDecision
from .identity import normalize_identity_value
from .normalize_code import is_format_equivalent, normalize_code

AUTO_ACCEPT_SCORE = 0.86
REVIEW_SCORE = 0.48

_PROVIDER_PRIORITY = {
    "onepondo": 0,
    "r18dump": 0,
    "r18dev": 1,
    "javdb": 2,
    "fanza": 3,
    "mgstage": 3,
    "javlibrary": 3,
    "freejavbt": 100,
}

_TITLE_NOISE = re.compile(r"(?i)\b(?:4k|8k|1080p|2160p|uncensored|subtitle|中字|字幕)\b")
_TITLE_PUNCT = re.compile(r"[^\w\u3040-\u30ff\u3400-\u9fff]+")


def normalize_title(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    value = _TITLE_NOISE.sub(" ", value)
    return " ".join(_TITLE_PUNCT.sub(" ", value).split())


def _title_similarity(left: str, right: str) -> float:
    a = normalize_title(left)
    b = normalize_title(right)
    if not a or not b:
        return 0
    if a == b:
        return 1
    return SequenceMatcher(a=a, b=b).ratio()


def _duration_similarity(expected: float, actual: int) -> float:
    if expected <= 0 or actual <= 0:
        return 0
    delta = abs(expected - actual)
    tolerance = max(120.0, expected * 0.08)
    return max(0.0, 1.0 - delta / tolerance)


def score_candidate(hints: IdentityHints, record: ProviderRecord) -> ScoredCandidate:
    evidence: list[MatchEvidence] = []

    if (
        hints.code
        and record.code
        and not is_format_equivalent(hints.code, record.code)
        and not is_format_equivalent(hints.possible_volume_code, record.code)
    ):
        return ScoredCandidate(
            record=record,
            score=0,
            decision=MatchDecision.REJECT,
            evidence=(
                MatchEvidence(
                    kind="code_conflict",
                    contribution=0,
                    detail=f"expected={hints.code}; received={record.code}",
                ),
            ),
        )

    for algorithm, value in hints.fingerprints.items():
        if normalize_identity_value(record.fingerprints.get(algorithm, "")) == normalize_identity_value(
            value
        ):
            evidence.append(MatchEvidence(kind="fingerprint", contribution=1, detail=f"{algorithm} exact"))
            return ScoredCandidate(
                record=record,
                score=1,
                decision=MatchDecision.ACCEPT,
                evidence=tuple(evidence),
            )

    known_external = hints.external_ids.get(record.provider)
    if known_external and normalize_identity_value(known_external) == normalize_identity_value(
        record.external_id
    ):
        evidence.append(MatchEvidence(kind="external_id", contribution=1, detail="provider id exact"))
        return ScoredCandidate(
            record=record, score=1, decision=MatchDecision.ACCEPT, evidence=tuple(evidence)
        )
    if known_external:
        return ScoredCandidate(
            record=record,
            score=0,
            decision=MatchDecision.REJECT,
            evidence=(
                MatchEvidence(
                    kind="external_id_conflict", contribution=0, detail="different ID for requested provider"
                ),
            ),
        )

    if (
        hints.source_url
        and record.source_url
        and hints.source_url.rstrip("/") == record.source_url.rstrip("/")
    ):
        evidence.append(MatchEvidence(kind="source_url", contribution=1, detail="source URL exact"))
        return ScoredCandidate(
            record=record, score=1, decision=MatchDecision.ACCEPT, evidence=tuple(evidence)
        )

    if hints.ambiguous_move:
        return ScoredCandidate(
            record=record,
            score=0.6,
            decision=MatchDecision.REVIEW,
            evidence=(
                MatchEvidence(
                    kind="ambiguous_move", contribution=0.6, detail="cannot establish a unique previous asset"
                ),
            ),
        )
    if hints.possible_volume_code:
        return ScoredCandidate(
            record=record,
            score=0.6,
            decision=MatchDecision.REVIEW,
            evidence=(
                MatchEvidence(
                    kind="ambiguous_edition",
                    contribution=0.6,
                    detail=f"edition={hints.code}; possible volume of {hints.possible_volume_code}",
                ),
            ),
        )

    score = 0.0
    if (
        hints.code
        and record.code
        and normalize_identity_value(hints.code) == normalize_identity_value(record.code)
    ):
        contribution = 0.92
        score += contribution
        evidence.append(MatchEvidence(kind="code", contribution=contribution, detail="normalized code exact"))
    elif hints.code and record.code:
        # The format check above admitted a padded serial or known alias.
        # Seek independent evidence before treating it as the same title.
        score = 0.6
        evidence.append(MatchEvidence(kind="code_format", contribution=score, detail="equivalent format"))

    title_hint = hints.title or (hints.term if not hints.code else None)
    if title_hint:
        similarity = _title_similarity(title_hint, record.title)
        if similarity >= 0.35:
            contribution = similarity * 0.52
            score += contribution
            evidence.append(
                MatchEvidence(
                    kind="title",
                    contribution=round(contribution, 4),
                    detail=f"similarity={similarity:.3f}",
                )
            )

    if hints.studio and record.studio and _title_similarity(hints.studio, record.studio) >= 0.9:
        contribution = 0.1
        score += contribution
        evidence.append(
            MatchEvidence(kind="studio", contribution=contribution, detail="alias-normalized studio exact")
        )

    if hints.series and record.series and _title_similarity(hints.series, record.series) >= 0.9:
        contribution = 0.1
        score += contribution
        evidence.append(
            MatchEvidence(kind="series", contribution=contribution, detail="alias-normalized series exact")
        )

    hinted_actors = {normalize_title(actor) for actor in hints.actors if normalize_title(actor)}
    record_actors = {normalize_title(actor) for actor in record.actors if normalize_title(actor)}
    actor_overlap = hinted_actors & record_actors
    if actor_overlap:
        contribution = min(0.12, len(actor_overlap) * 0.06)
        score += contribution
        evidence.append(
            MatchEvidence(
                kind="actors",
                contribution=contribution,
                detail=f"overlap={','.join(sorted(actor_overlap))}",
            )
        )

    if hints.duration_seconds is not None and record.runtime_seconds is not None:
        similarity = _duration_similarity(hints.duration_seconds, record.runtime_seconds)
        if similarity > 0:
            contribution = similarity * 0.16
            score += contribution
            evidence.append(
                MatchEvidence(
                    kind="duration",
                    contribution=round(contribution, 4),
                    detail=f"similarity={similarity:.3f}",
                )
            )

    score = min(1.0, round(score, 4))
    if score >= AUTO_ACCEPT_SCORE:
        decision = MatchDecision.ACCEPT
    elif score >= REVIEW_SCORE:
        decision = MatchDecision.REVIEW
    else:
        decision = MatchDecision.REJECT
    return ScoredCandidate(record=record, score=score, decision=decision, evidence=tuple(evidence))


def candidate_sort_key(score: float, provider: str, external_id: str) -> tuple[float, int, str, str]:
    """Break score ties by source priority, then by stable provider and record IDs."""

    return -score, _PROVIDER_PRIORITY.get(provider, 50), provider, external_id


def _conflicting_codes(a: ProviderRecord, b: ProviderRecord) -> bool:
    if not a.code or not b.code or not is_format_equivalent(a.code, b.code):
        return False
    if a.provider == b.provider:
        return a.external_id != b.external_id
    different_studios = bool(a.studio and b.studio and normalize_title(a.studio) != normalize_title(b.studio))
    if different_studios and re.fullmatch(r"\d{6}-\d{2,4}", normalize_code(a.code)):
        return True
    return bool(
        different_studios
        and a.runtime_seconds
        and b.runtime_seconds
        and abs(a.runtime_seconds - b.runtime_seconds)
        > max(300, 0.25 * max(a.runtime_seconds, b.runtime_seconds))
        and _title_similarity(a.title, b.title) < 0.5
    )


def rank_candidates(hints: IdentityHints, records: Iterable[ProviderRecord]) -> list[ScoredCandidate]:
    scored = [score_candidate(hints, record) for record in records]
    accepted = [item for item in scored if item.decision is MatchDecision.ACCEPT]
    if any(_conflicting_codes(a.record, b.record) for a, b in combinations(accepted, 2)):
        # Hold the entire group, including an otherwise plausible third source.
        # A single explicit identity can select one, without merging its rivals.
        explicit = [
            item
            for item in accepted
            if any(e.kind in {"external_id", "fingerprint", "source_url"} for e in item.evidence)
        ]
        conflict = MatchEvidence(
            kind="identity_conflict",
            contribution=0,
            detail="incompatible sources for the same catalogue number",
        )
        scored = [
            item.model_copy(
                update={
                    "decision": MatchDecision.REVIEW,
                    "score": min(item.score, 0.8),
                    "evidence": (*item.evidence, conflict),
                }
            )
            if item.decision is MatchDecision.ACCEPT and not (len(explicit) == 1 and item is explicit[0])
            else item
            for item in scored
        ]
    return sorted(
        scored,
        key=lambda item: candidate_sort_key(item.score, item.record.provider, item.record.external_id),
    )
