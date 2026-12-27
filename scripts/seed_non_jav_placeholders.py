"""Attach curated non-JAV actors and real public portraits only (no placeholders)."""

from __future__ import annotations

import json
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.actor_avatars import (
    _looks_searchable_person_name,
    detect_image_ext,
    fetch_real_portrait,
    image_filename,
    notes_indicate_placeholder,
    notes_indicate_real_photo,
    theporndb_performer_photo,
    theporndb_token_from_env,
)
from shadow_mdc.media.atomicfile import write_bytes, write_text
from shadow_mdc.portraits import is_placeholder, usable_portrait
from shadow_mdc.reference_models import catalog_rules
from shadow_mdc.runtime_data import data_directories

ROOT = Path(__file__).resolve().parents[1]

CATALOG_PATH = data_directories()[0] / "non-jav-actors.json"
IMAGE_DIR = data_directories()[0] / "actor-images"


def _strings(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip()


def _safe_match_names(name: str, aliases: list[str]) -> list[str]:
    names: list[str] = []
    for value in [name, *aliases]:
        cleaned = " ".join(unicodedata.normalize("NFKC", value).split())
        key = _normalize(cleaned).lstrip("@")
        if not key:
            continue
        if key.isascii() and len("".join(ch for ch in key if ch.isalnum())) < 4:
            continue
        if not key.isascii() and len(key) < 2:
            continue
        if cleaned not in names:
            names.append(cleaned)
    return names


def _should_keep_existing(path: Path, notes: str | None) -> bool:
    if not path.is_file():
        return False
    if notes_indicate_placeholder(notes):
        return False
    if is_placeholder(path):
        return False
    if notes_indicate_real_photo(notes):
        return True
    if path.suffix.lower() in {".jpg", ".jpeg", ".webp", ".gif"}:
        return path.stat().st_size >= 2000
    return path.stat().st_size >= 20_000


def _latin_primary(value: str) -> bool:
    letters = sum(ch.isalpha() and ch.isascii() for ch in value)
    visible = sum(not ch.isspace() for ch in value)
    return letters >= 4 and letters >= max(1, visible // 2)


def main() -> None:
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8-sig"))
    actors: list[dict[str, object]] = list(catalog["actors"])
    existing = {_normalize(str(actor["name"])) for actor in actors}

    rules = catalog_rules()

    added = 0
    for entry in (*rules.extra_actors, *rules.china_extra):
        name = entry.name
        if _normalize(name) in existing:
            continue
        aliases = list(entry.aliases)
        category = entry.categories[0] if entry.categories else "non-JAV"
        actor: dict[str, object] = {
            "name": name,
            "aliases": aliases,
            "groups": list(entry.groups),
            "categories": list(entry.categories),
            "match_names": _safe_match_names(name, aliases),
            "image_file": None,
            "biography": entry.biography or f"Curated {category} adult performer seed.",
            "notes": "Awaiting real portrait; upload via actor library or re-run portrait seed.",
        }
        actors.append(actor)
        existing.add(_normalize(name))
        added += 1

    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    token = theporndb_token_from_env(ROOT / ".env")
    real_photos = 0
    kept_existing = 0
    without_image = 0
    deleted_placeholders = 0
    source_counts: dict[str, int] = {
        "theporndb": 0,
        "wikipedia": 0,
        "wikidata": 0,
        "commons": 0,
        "existing": 0,
        "other": 0,
    }

    def _count_source(note: str | None) -> None:
        text_n = (note or "").casefold()
        if "theporndb" in text_n:
            source_counts["theporndb"] += 1
        elif "wikipedia" in text_n or "wikimedia public summary" in text_n:
            source_counts["wikipedia"] += 1
        elif "wikidata" in text_n:
            source_counts["wikidata"] += 1
        elif "commons file search" in text_n:
            source_counts["commons"] += 1
        elif "existing local" in text_n:
            source_counts["existing"] += 1
        else:
            source_counts["other"] += 1

    for index, actor in enumerate(actors, start=1):
        name = str(actor["name"])
        if index == 1 or index % 25 == 0 or index == len(actors):
            print(f"progress {index}/{len(actors)} real_photos={real_photos}", flush=True)
        extra_aliases = rules.extra_aliases.get(_normalize(name), ())
        aliases = list(dict.fromkeys([*_strings(actor.get("aliases")), *extra_aliases]))
        actor["aliases"] = aliases
        actor["match_names"] = _safe_match_names(name, aliases)
        notes = str(actor.get("notes") or "") if actor.get("notes") is not None else None

        current_name = actor.get("image_file")
        current_path = IMAGE_DIR / str(current_name) if current_name else None
        if current_path is not None and _should_keep_existing(current_path, notes):
            actor["image_file"] = current_path.name
            if not notes_indicate_real_photo(notes):
                actor["notes"] = "Existing local portrait kept (non-placeholder)."
            kept_existing += 1
            real_photos += 1
            _count_source(str(actor.get("notes") or ""))
        else:
            groups = {str(item).casefold() for item in _strings(actor.get("groups"))}
            skip_groups = {
                "studio",
                "tanhua",
                "91-tanhua",
                "yuepao",
                "x-tanhua",
                "tandian",
                "xingba",
                "x-xingba",
            }

            name_values = [name, *aliases]
            has_latin = any(_latin_primary(value) for value in name_values)
            searchable = (
                not (groups & skip_groups)
                and ("western" in groups or "onlyfans" in groups or has_latin)
                and any(_looks_searchable_person_name(value) for value in name_values)
            )
            fetched = None
            if searchable:
                # Full public-source pipeline for Western / OnlyFans stage names.
                # For CJK-primary catalog rows with romanized aliases, TPDB alone is
                # the realistic hit rate; skip slow wiki/commons misses.
                if "western" in groups or "onlyfans" in groups or _latin_primary(name):
                    fetched = fetch_real_portrait(name, aliases, theporndb_token=token)
                elif token:
                    photo = theporndb_performer_photo(name, aliases, token)
                    if photo is not None:
                        fetched = (photo, "Portrait from ThePornDB performer image.")
            if fetched is not None and usable_portrait(fetched[0]):
                content, source_note = fetched
                ext = detect_image_ext(content) or ".jpg"
                filename = image_filename(name, ext)
                write_bytes(IMAGE_DIR / filename, content)
                actor["image_file"] = filename
                actor["notes"] = source_note
                real_photos += 1
                _count_source(source_note)
            else:
                actor["image_file"] = None
                if notes_indicate_placeholder(notes) or not notes:
                    actor["notes"] = "No public portrait found; UI shows initials until upload."
                without_image += 1

        if not actor.get("biography"):
            cats = ", ".join(_strings(actor.get("categories")))
            actor["biography"] = f"Seeded non-JAV performer ({cats})."

    actors.sort(key=lambda item: str(item["name"]).casefold())
    catalog["actors"] = actors
    catalog["source"] = "avtor.txt+real-portraits"
    write_text(CATALOG_PATH, json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    obsolete: list[Path] = []
    referenced = {str(actor.get("image_file")) for actor in actors if actor.get("image_file")}
    for path_item in IMAGE_DIR.iterdir():
        if not path_item.is_file() or path_item.suffix.casefold() not in {
            ".jpg",
            ".png",
            ".jpeg",
            ".webp",
            ".gif",
        }:
            continue
        if path_item.name in referenced:
            continue
        try:
            if is_placeholder(path_item):
                obsolete.append(path_item)
        except (ValueError, OSError):
            continue

    if obsolete:
        plan = IMAGE_DIR.parent / "actor-placeholder-cleanup.json"
        write_text(plan, json.dumps([item.name for item in obsolete], ensure_ascii=False, indent=2))
        for item in obsolete:
            item.unlink(missing_ok=True)
            deleted_placeholders += 1

    print(
        f"actors={len(actors)} added={added} real_photos={real_photos} "
        f"kept_existing={kept_existing} without_image={without_image} "
        f"deleted_placeholders={deleted_placeholders} theporndb={'yes' if token else 'no'} "
        f"sources={source_counts}"
    )


if __name__ == "__main__":
    main()
