import filecmp
import hashlib
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PIL import Image
from pydantic import BaseModel, ConfigDict

from ..db.models import Library, MediaAsset, Work
from ..db.repository import Repository
from ..domain import MatchEvidence, MediaTechnicalInfo, ScoredCandidate
from ..enums import AssetState, ContentFamily, MatchDecision, MediaCategory, QueryMode, RecognitionScope
from ..identity import IdentityAliasRules, build_identity_hints, possible_edition_code
from ..media import directory_index
from ..media.artwork import ensure_list_thumbnail
from ..media.nfo_import import (
    NfoImporter,
    NfoImportPolicy,
    apply_nfo_locked_fields,
    parse_movie_nfo,
    resolve_sidecar_nfo,
    sibling_artwork_paths,
)
from ..media.oshash import compute_oshash
from ..media.parts import MEDIA_EXTENSIONS as MEDIA_EXTENSIONS
from ..media.parts import (
    SIDECAR_EXTENSIONS,
    SidecarDirectory,
    volume_merge_identity_blocks,
)
from ..media.parts import VIDEO_EXTENSIONS as VIDEO_EXTENSIONS
from ..media.probe import probe_media_info
from ..media.strm import read_strm_locator, redact_media_locator
from ..normalize_code import is_format_equivalent
from .directory_actor_rules import DirectoryActorRules
from .local_catalog import (
    build_local_catalog_record,
    is_generic_file_name,
    is_video_part_name,
    local_context_names,
)
from .non_jav_actor_catalog import NonJavActorCatalog, match_non_jav_actor_directory
from .path_filter import IGNORED_DIRECTORY_NAMES, MediaPathFilter, has_exclusion_marker

_SCAN_BATCH_SIZE = 25


class ScanResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    discovered: int
    updated: int
    sidecars_updated: int = 0
    queued: int
    identified: int
    filtered: int
    skipped: int
    errors: tuple[str, ...]


@dataclass(frozen=True)
class ScanProbe:
    stat: os.stat_result
    locator: str | None
    media_info: MediaTechnicalInfo
    oshash: str | None

    def local_file_id(self) -> str | None:
        """Recognize same-filesystem renames only, never a copy with a similar name or size."""
        fingerprint = self.locator or self.oshash
        if not fingerprint or not self.stat.st_ino:
            return None
        stamp = (self.stat.st_dev, self.stat.st_ino, self.stat.st_size, self.stat.st_mtime_ns, fingerprint)
        return hashlib.sha256(repr(stamp).encode()).hexdigest()


def _sidecar_revision(path: Path) -> str:
    stat = path.stat()
    return f"{path.name}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"


def _scan_revision(stat: os.stat_result, directory: SidecarDirectory) -> str:
    # Volume and shared sidecar ownership can change when a sibling is added.
    stamp = (
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
        directory.complete,
        directory.shared,
        directory.volume_code,
        directory.letter_stack,
    )
    return hashlib.sha256(repr(stamp).encode()).hexdigest()


@dataclass(frozen=True)
class _AssetSidecars:
    nfo: Path | None
    images: dict[str, Path]
    revisions: dict[str, str]

    @classmethod
    def read(cls, path: Path, directory: SidecarDirectory, *, include_images: bool) -> "_AssetSidecars":
        if not directory.filenames:
            return cls(None, {}, {})
        nfo = resolve_sidecar_nfo(path, directory)
        images = sibling_artwork_paths(path, directory) if include_images else {}
        files = dict(images)
        if nfo is not None:
            files["nfo"] = nfo
        revisions = {kind: _sidecar_revision(file) for kind, file in files.items()}
        return cls(nfo, images, revisions)

    def state(self, asset: MediaAsset) -> dict[str, str]:
        if self.revisions and asset.work_id:
            return {**self.revisions, "work_id": asset.work_id}
        return self.revisions


class Scanner:
    def __init__(
        self,
        repository: Repository,
        alias_rules: IdentityAliasRules | None = None,
        path_filter: MediaPathFilter | None = None,
        directory_actor_rules: DirectoryActorRules | None = None,
        non_jav_actor_catalog: NonJavActorCatalog | None = None,
        artwork_dir: Path | None = None,
    ) -> None:
        self._repository = repository
        self._alias_rules = alias_rules or IdentityAliasRules()
        self._path_filter = path_filter or MediaPathFilter()
        self._directory_actor_rules = directory_actor_rules or DirectoryActorRules()
        self._non_jav_actor_catalog = non_jav_actor_catalog or NonJavActorCatalog()
        self._artwork_dir = artwork_dir
        self.last_obsolete_codes: tuple[str, ...] = ()
        self._probes: dict[Path, ScanProbe | Exception] = {}
        self._check_moves = False

    def scan(
        self,
        library: Library,
        *,
        only_new: bool = False,
        progress: Callable[[dict[str, object]], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        completed: Callable[[Path], bool] | None = None,
        revalidate_completed: bool = False,
        checkpoint: Callable[[Path, tuple[str, ...]], None] | None = None,
        release_writes: Callable[[], None] | None = None,
    ) -> ScanResult:
        root = _resolve_library_root(library.root_path)
        discovered = 0
        updated = 0
        sidecars_updated = 0
        queued = 0
        identified = 0
        filtered = 0
        errors: list[str] = []
        obsolete_codes: list[str] = []
        if progress is not None:
            progress({"progress_current": 0, "progress_total": 0, "phase": "discover"})
        if release_writes is not None:
            release_writes()
        paths, directories = _discover_files(
            root, recursive=library.recursive, errors=errors, cancelled=cancelled
        )
        total = len(paths)
        # Count sidecars and other non-media in progress without consuming asset batch slots.
        paths = [path for path in paths if path.suffix.casefold() in MEDIA_EXTENSIONS]
        self._check_moves = self._repository.library_has_assets(library.id)
        if self._check_moves and not paths and not errors and not (cancelled and cancelled()):
            errors.append(f"{root}: unexpectedly empty library, previous assets retained")
        non_media = total - len(paths)
        skipped = non_media
        unchanged: dict[Path, MediaAsset] = {}
        for index, path in enumerate(paths):
            if cancelled is not None and cancelled():
                break
            if index % _SCAN_BATCH_SIZE == 0:
                if progress is not None:
                    progress(
                        {
                            "progress_current": non_media + index,
                            "progress_total": total,
                            "phase": "scan",
                        }
                    )
                if release_writes is not None:
                    release_writes()
                self._probes.clear()
                unchanged.clear()
                batch = paths[index : index + _SCAN_BATCH_SIZE]
                saved = {item for item in batch if completed is not None and completed(item)}
                done: set[Path] = set() if revalidate_completed else saved
                # An unreadable sibling could change volume grouping or sidecar ownership.
                # Leave this directory pending for the next attempt.
                done.update(
                    item
                    for item in batch
                    if item.parent in directories and not directories[item.parent].complete
                )
                matches = {
                    item: self._path_filter.match(item, root)
                    for item in batch
                    if item not in done and not item.name.startswith("._")
                }
                candidates = [item for item, match in matches.items() if match is None]
                check = candidates if only_new else [item for item in candidates if item in saved]
                known = self._repository.scan_assets_by_path(check) if check else {}
                for candidate in candidates:
                    if cancelled is not None and cancelled():
                        break
                    try:
                        existing = known.get(candidate)
                        if existing is not None:
                            stat = candidate.stat()
                            directory = directories[candidate.parent]
                            if (
                                existing.size == stat.st_size
                                and existing.modified_ns == stat.st_mtime_ns
                                and existing.scan_revision == _scan_revision(stat, directory)
                            ):
                                # A removed filter makes the file eligible even without a media change.
                                if not existing.visible and (existing.error or "").startswith(
                                    "filtered by path rule:"
                                ):
                                    self._probes[candidate] = self._probe_asset(candidate)
                                else:
                                    unchanged[candidate] = existing
                                continue
                        if only_new or release_writes is not None:
                            self._probes[candidate] = self._probe_asset(
                                candidate,
                                reuse=not only_new and candidate not in saved,
                                directory=directories[candidate.parent],
                            )
                    except (OSError, ValueError) as exc:
                        self._probes[candidate] = exc
                if cancelled is not None and cancelled():
                    break
            if path in done:
                skipped += 1
                continue
            if path.name.startswith("._"):
                self._repository.ignore_asset_by_path(str(path), "AppleDouble metadata")
                filtered += 1
                continue
            filter_match = matches[path]
            if filter_match is not None:
                self._repository.ignore_asset_by_path(
                    str(path),
                    f"filtered by path rule: {filter_match.word}",
                )
                filtered += 1
                if checkpoint is not None:
                    checkpoint(path, ())
                continue
            try:
                directory = directories[path.parent]
                previous_errors = len(errors)
                existing = unchanged.get(path)
                obsolete: tuple[str, ...]
                if existing is not None:
                    if existing.state == AssetState.IGNORED.value:
                        skipped += 1
                        continue
                    files = _AssetSidecars.read(path, directory, include_images=self._artwork_dir is not None)
                    if files.state(existing) == existing.sidecar_state:
                        skipped += 1
                        continue
                    # Earlier items in the batch may have taken time to probe. Check
                    # that the sidecar still belongs to the same unchanged media.
                    stat = path.stat()
                    if existing.size != stat.st_size or existing.modified_ns != stat.st_mtime_ns:
                        raise ValueError("file changed during scan")
                    if not self._apply_sidecars(existing, directory, files, errors):
                        continue
                    sidecars_updated += 1
                    created, newly_queued, obsolete = False, False, ()
                    identified += int(existing.work_id is not None)
                else:
                    created, newly_queued, obsolete = self._scan_asset(
                        library,
                        root,
                        path,
                        sidecars=directory,
                        diagnostics=errors,
                    )
                    identified += int(not newly_queued)
                discovered += int(created)
                updated += int(not created)
                queued += int(newly_queued)
                obsolete_codes.extend(obsolete)
            except (OSError, ValueError) as exc:
                errors.append(f"{path}: {exc}")
            else:
                if checkpoint is not None and len(errors) == previous_errors:
                    checkpoint(path, tuple(obsolete))
        else:
            if progress is not None and (cancelled is None or not cancelled()):
                progress({"progress_current": total, "progress_total": total, "phase": "scan"})
        self._probes.clear()
        self.last_obsolete_codes = (
            () if errors or (cancelled and cancelled()) else tuple(dict.fromkeys(obsolete_codes))
        )
        return ScanResult(
            discovered=discovered,
            updated=updated,
            sidecars_updated=sidecars_updated,
            queued=queued,
            identified=identified,
            filtered=filtered,
            skipped=skipped,
            errors=tuple(errors),
        )

    def _probe_asset(
        self,
        path: Path,
        *,
        reuse: bool = True,
        directory: SidecarDirectory | None = None,
    ) -> ScanProbe:
        stat = path.stat()
        is_strm = path.suffix.casefold() == ".strm"
        # The incremental batch already ruled out unchanged assets.
        existing = self._repository.get_asset_by_path(str(path)) if reuse else None
        if existing and (
            existing.size != stat.st_size
            or existing.modified_ns != stat.st_mtime_ns
            or (directory is not None and existing.scan_revision != _scan_revision(stat, directory))
        ):
            existing = None
        locator = read_strm_locator(path) if is_strm else None
        media_info = (
            MediaTechnicalInfo.model_validate(existing.media_info)
            if existing is not None and existing.media_info
            else MediaTechnicalInfo()
            if is_strm
            else probe_media_info(path)
        )
        oshash = existing.oshash if existing is not None else None if is_strm else compute_oshash(path)
        return ScanProbe(stat, locator, media_info, oshash)

    def _scan_asset(
        self,
        library: Library,
        root: Path,
        path: Path,
        *,
        sidecars: SidecarDirectory,
        diagnostics: list[str] | None = None,
    ) -> tuple[bool, bool, tuple[str, ...]]:
        probe = self._probes.pop(path, None)
        if isinstance(probe, Exception):
            raise probe
        if probe is None:
            probe = self._probe_asset(path, directory=sidecars)
        stat = path.stat()
        before = probe.stat
        if (stat.st_dev, stat.st_ino, stat.st_size, stat.st_ctime_ns, stat.st_mtime_ns) != (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_ctime_ns,
            before.st_mtime_ns,
        ):
            raise ValueError("file changed during scan")
        raw_media_locator = probe.locator
        media_info = probe.media_info
        duration = media_info.duration_seconds
        oshash = probe.oshash
        fingerprints = {"oshash": oshash} if oshash else {}
        context_names = local_context_names(path, root)
        hints = build_identity_hints(
            path,
            fingerprints=fingerprints,
            duration_seconds=duration,
            media_locator=raw_media_locator,
            context_names=context_names,
            alias_rules=self._alias_rules,
            category=MediaCategory.OTHER,
        )
        if raw_media_locator is not None:
            hints = hints.model_copy(update={"media_locator": redact_media_locator(raw_media_locator)})
        obsolete: list[str] = []
        merged_code = _apply_volume_merge_code(
            self._repository,
            path=path,
            hints_code=hints.code,
            volume_code=sidecars.volume_code,
            obsolete=obsolete,
        )
        if merged_code:
            hints = hints.model_copy(
                update={
                    "code": merged_code,
                    "mode": QueryMode.CODE,
                    "term": merged_code,
                    "alias_evidence": (*hints.alias_evidence, "directory-volume-merge"),
                }
            )
        elif not sidecars.letter_stack and (edition := possible_edition_code(path, hints.code)):
            existing_asset = self._repository.get_asset_by_path(str(path))
            linked = (
                self._repository.get_work(existing_asset.work_id)
                if existing_asset is not None and existing_asset.work_id
                else None
            )
            # Preserve an existing user choice. A directory with just one file
            # cannot tell us whether the fused letter is a volume or an edition.
            chosen = linked.primary_code if linked else None
            hints = hints.model_copy(
                update={
                    "code": chosen or edition,
                    "term": chosen or edition,
                    "possible_volume_code": None if chosen else hints.code,
                }
            )
        directory_rule = self._directory_actor_rules.match(path, root)
        directory_profile = match_non_jav_actor_directory(
            context_names,
            self._non_jav_actor_catalog,
        )
        confirmed_directory_actor = directory_rule is not None or (
            directory_profile is not None and is_generic_file_name(path.stem)
        )
        if directory_rule is not None:
            hints = hints.model_copy(
                update={
                    "actors": (directory_rule.actor,),
                    "category": directory_rule.category,
                    "family": _family_for_category(directory_rule.category),
                    "alias_evidence": (*hints.alias_evidence, "directory-actor:confirmed"),
                }
            )
        elif directory_profile is not None and is_generic_file_name(path.stem):
            category = directory_profile.categories[0] if directory_profile.categories else hints.category
            hints = hints.model_copy(
                update={
                    "actors": (directory_profile.name,),
                    "category": category,
                    "family": _family_for_category(category),
                    "alias_evidence": (*hints.alias_evidence, "directory-actor:catalog"),
                }
            )
        local_record = build_local_catalog_record(
            library_id=library.id,
            root=root,
            path=path,
            hints=hints,
            actor_directory=Path(directory_rule.directory) if directory_rule is not None else None,
        )
        if hints.code is None and is_video_part_name(path.stem):
            hints = hints.model_copy(
                update={
                    "term": local_record.title,
                    "mode": QueryMode.TEXT,
                    "title": local_record.title,
                    "family": local_record.family,
                    "category": local_record.category,
                    "studio": local_record.studio or hints.studio,
                    "series": local_record.series or hints.series,
                    "actors": local_record.actors or hints.actors,
                }
            )
        local_id = probe.local_file_id()
        moved: MediaAsset | None = None
        if local_id and self._check_moves and stat.st_nlink == 1:
            candidates = self._repository.scan_move_candidates(library.id, local_id)
            current = next((item for item in candidates if item.path == str(path)), None)
            if current is not None:
                if current.work_id is None and current.hints.get("ambiguous_move"):
                    hints = hints.model_copy(update={"ambiguous_move": True})
            elif candidates:
                if diagnostics:
                    raise ValueError("cannot verify a move during an incomplete scan")
                previous = candidates[0]
                old_path = Path(previous.path)
                if len(candidates) == 1 and previous.visible and old_path.is_relative_to(root):
                    try:
                        old_path.lstat()
                    except FileNotFoundError:
                        moved = previous
                if moved is not None:
                    previous_work = self._repository.get_work(moved.work_id) if moved.work_id else None
                    conflicting = (
                        previous_work
                        and previous_work.primary_code
                        and hints.code
                        and not is_format_equivalent(previous_work.primary_code, hints.code)
                    )
                    if conflicting or self._repository.get_asset_by_path(str(path)) is not None:
                        moved = None
                if moved is not None:
                    self._repository.update_asset_path(moved, str(path))
                else:
                    hints = hints.model_copy(update={"ambiguous_move": True})
        asset, created = self._repository.upsert_asset(
            library_id=library.id,
            path=str(path),
            size=stat.st_size,
            modified_ns=stat.st_mtime_ns,
            duration_seconds=duration,
            oshash=oshash,
            hints=hints,
            media_info=media_info,
        )
        asset.local_file_id = local_id
        asset.scan_revision = _scan_revision(stat, sidecars)
        if (
            asset.work_id is None
            and hints.code
            and not hints.possible_volume_code
            and not hints.ambiguous_move
        ):
            existing_work = self._repository.find_work_by_code(hints.code)
            if existing_work is not None:
                self._repository.attach_asset_to_work(asset, existing_work)
        files = _AssetSidecars.read(path, sidecars, include_images=self._artwork_dir is not None)
        self._apply_sidecars(asset, sidecars, files, diagnostics)
        if asset.work_id and asset.hints.get("alias_evidence") in (["manual-independent"], ["manual-choice"]):
            return created, False, ()
        if asset.work_id and moved is not None:
            return created, False, tuple(obsolete)
        if hints.ambiguous_move and not asset.work_id:
            self._repository.save_candidates(
                asset,
                [
                    ScoredCandidate(
                        record=local_record,
                        score=0.6,
                        decision=MatchDecision.REVIEW,
                        evidence=(
                            MatchEvidence(
                                kind="ambiguous_move",
                                contribution=0.6,
                                detail="cannot establish a unique previous asset",
                            ),
                        ),
                    )
                ],
            )
            return created, True, ()
        if hints.possible_volume_code:
            if asset.work_id is not None:
                # The NFO importer has already recorded the confirmed identity.
                return created, False, tuple(obsolete)
            evidence = MatchEvidence(
                kind="ambiguous_edition",
                contribution=0.6,
                detail=f"edition={hints.code}; possible volume of {hints.possible_volume_code}",
            )
            volume = local_record.model_copy(
                update={
                    "code": hints.possible_volume_code,
                    "external_id": f"{local_record.external_id}:volume",
                }
            )
            self._repository.save_candidates(
                asset,
                [
                    ScoredCandidate(
                        record=record, score=0.6, decision=MatchDecision.REVIEW, evidence=(evidence,)
                    )
                    for record in (local_record, volume)
                ],
            )
            return created, True, tuple(obsolete)
        if (
            hints.code is None
            and confirmed_directory_actor
            and library.recognition_scope != RecognitionScope.JAV_ONLY.value
        ):
            self._repository.catalog_asset(asset, local_record)
            return created, False, tuple(obsolete)
        newly_queued = self._repository.queue_local_candidate(
            asset,
            local_record,
        )
        return created, newly_queued, tuple(obsolete)

    def _apply_sidecars(
        self,
        asset: MediaAsset,
        directory: SidecarDirectory,
        files: _AssetSidecars,
        diagnostics: list[str] | None,
    ) -> bool:
        if files.nfo is not None:
            if asset.work_id is None:
                importer = NfoImporter(self._repository, policy=NfoImportPolicy(mode="trust"))
                result = importer.import_library_assets([asset], directories={files.nfo.parent: directory})
                warnings = result.errors
                if not warnings and not result.trusted:
                    raise ValueError(f"{files.nfo}: NFO unavailable during scan")
            else:
                warning = _adopt_nfo_manual_fields(self._repository, asset.work_id, files.nfo)
                warnings = (warning,) if warning else ()
            if warnings:
                if diagnostics is not None:
                    diagnostics.extend(warnings)
                return False
        if files.images and asset.work_id and self._artwork_dir is not None:
            work = self._repository.get_work(asset.work_id)
            if work is not None:
                _adopt_sibling_artwork(work, asset, self._artwork_dir, files)
        asset.sidecar_state = files.state(asset)
        return True


def _apply_volume_merge_code(
    repository: Repository,
    *,
    path: Path,
    hints_code: str | None,
    volume_code: str | None,
    obsolete: list[str],
) -> str | None:
    """Apply directory volume merge unless a confirmed identity conflicts."""

    if not volume_code:
        return None
    previous_codes: list[str] = []
    if hints_code and not is_format_equivalent(hints_code, volume_code):
        previous_codes.append(hints_code)
    existing = repository.get_asset_by_path(str(path))
    if existing is not None and existing.work_id is not None:
        if existing.hints.get("alias_evidence") in (["manual-independent"], ["manual-choice"]):
            return None
        work = repository.get_work(existing.work_id)
        if work is not None and work.primary_code:
            confirmed = repository.work_has_verified_evidence(work.id)
            if volume_merge_identity_blocks(volume_code, work.primary_code, confirmed=confirmed):
                return None
            if not is_format_equivalent(work.primary_code, volume_code):
                previous_codes.append(work.primary_code)
    for code in previous_codes:
        if repository.find_work_by_code(code) is None:
            obsolete.append(code)
    return volume_code


def _family_for_category(category: MediaCategory) -> ContentFamily:
    return {
        MediaCategory.JAPAN: ContentFamily.UNKNOWN,
        MediaCategory.CHINA: ContentFamily.CHINESE,
        MediaCategory.KOREA: ContentFamily.KOREAN,
        MediaCategory.EUROPE: ContentFamily.WESTERN,
        MediaCategory.OTHER: ContentFamily.UNKNOWN,
    }[category]


def _resolve_library_root(value: str) -> Path:
    try:
        root = Path(value).resolve()
        if not root.is_dir():
            raise ValueError(f"library root is not a directory or is currently unavailable: {root}")
        return root
    except OSError as exc:
        raise ValueError(f"library root is unavailable: {value}: {exc}") from exc


def _discover_files(
    root: Path,
    *,
    recursive: bool,
    errors: list[str],
    cancelled: Callable[[], bool] | None = None,
) -> tuple[list[Path], dict[Path, SidecarDirectory]]:
    paths: list[Path] = []
    directories: dict[Path, SidecarDirectory] = {}
    pending = [root]
    while pending:
        if cancelled is not None and cancelled():
            return paths, directories
        directory = pending.pop()
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda item: item.name.casefold())
            if has_exclusion_marker(directory, entries):
                continue
        except OSError as exc:
            errors.append(f"{directory}: cannot list directory: {exc}")
            continue
        complete = True
        linked_media = False
        media: list[str] = []
        sidecars: list[str] = []
        for index, entry in enumerate(entries):
            if index % 128 == 0 and cancelled is not None and cancelled():
                return paths, directories
            try:
                path = Path(entry.path)
                suffix = path.suffix.casefold()
                if entry.name.startswith("._"):
                    if suffix in MEDIA_EXTENSIONS and entry.is_file(follow_symlinks=False):
                        paths.append(path)
                    continue
                if suffix in SIDECAR_EXTENSIONS and entry.is_file():
                    sidecars.append(entry.name)
                is_file = entry.is_file(follow_symlinks=False)
                if suffix in MEDIA_EXTENSIONS and (is_file or entry.is_symlink()):
                    media.append(entry.name)
                    linked_media |= not is_file
                if is_file:
                    paths.append(path)
                elif (
                    recursive
                    and entry.is_dir(follow_symlinks=False)
                    and entry.name.casefold() not in IGNORED_DIRECTORY_NAMES
                ):
                    pending.append(path)
            except OSError as exc:
                complete = False
                errors.append(f"{entry.path}: cannot inspect entry: {exc}")
        if media:
            directories[directory] = (
                SidecarDirectory.from_names(directory, media, sidecars, linked_media=linked_media)
                if complete
                else SidecarDirectory()
            )
    return paths, directories


def _adopt_nfo_manual_fields(repository: Repository, work_id: str, nfo_path: Path) -> str | None:
    """Re-scan: NFO fields the user marked manual become locked Work values (best-effort)."""

    work = repository.get_work(work_id)
    if work is None:
        return None
    try:
        parsed = parse_movie_nfo(nfo_path)
    except (OSError, ValueError) as exc:
        return f"{nfo_path}: invalid NFO: {exc}"
    if work.primary_code and parsed.code and not is_format_equivalent(work.primary_code, parsed.code):
        return f"{nfo_path}: NFO code conflict: expected={work.primary_code}; received={parsed.code}"
    repository.apply_nfo_details(work, parsed.details)
    if not parsed.locked_fields:
        return None
    try:
        apply_nfo_locked_fields(repository, work, parsed)
    except ValueError:
        return None
    return None


def _adopt_sibling_artwork(work: Work, asset: MediaAsset, artwork_dir: Path, files: _AssetSidecars) -> None:
    """Refresh cache files claimed by this asset, preserving user and provider artwork."""
    if work.artwork_locked:
        return
    work_root = artwork_dir / work.id
    artwork = [dict(item) for item in work.artwork or () if isinstance(item, dict)]
    preferred = any(item.get("preferred") is True for item in artwork)
    for kind, source in files.images.items():
        if kind == "poster" and preferred:
            continue
        cached = directory_index.file_with_stem(work_root, kind)
        destination = work_root / f"{kind}{source.suffix.casefold()}"
        if destination.is_symlink() or (cached and cached.is_symlink()):
            continue
        previous = next(
            (
                item
                for item in artwork
                if item.get("kind") == kind and _owns_sidecar_copy(item, asset, cached)
            ),
            None,
        )
        foreign_paths = {
            value
            for item in artwork
            if item is not previous and isinstance(value := item.get("local_path"), str)
        }
        if str(destination) in foreign_paths or (cached is not None and str(cached) in foreign_paths):
            continue
        # Recover an uncommitted copy only if its bytes still match the source.
        previous_path = previous.get("local_path") if previous else None
        if (
            cached is not None
            and previous_path != str(cached)
            and (cached != destination or not filecmp.cmp(source, cached, shallow=False))
        ):
            continue
        if (
            cached != destination
            and destination.exists()
            and not filecmp.cmp(source, destination, shallow=False)
        ):
            continue
        use_thumbnail = not preferred and (
            kind == "poster" or directory_index.file_with_stem(work_root, "poster") is None
        )
        if (
            previous
            and cached == destination
            and destination.is_file()
            and previous.get("sidecar_revision") == files.revisions[kind]
        ):
            if use_thumbnail:
                ensure_list_thumbnail(work_root, destination)
            continue
        work_root.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=work_root, prefix=".sidecar-", delete=False) as stream:
            temporary = Path(stream.name)
        try:
            shutil.copy2(source, temporary)
            if _sidecar_revision(source) != files.revisions[kind]:
                raise ValueError(f"{source}: image changed during scan")
            if cached is not None:
                # A sync client may still be writing the image. Decode the
                # staged bytes before replacing an existing cache entry.
                try:
                    with Image.open(temporary) as image:
                        image.load()
                except (OSError, ValueError, Image.DecompressionBombError) as exc:
                    raise ValueError(f"{source}: invalid replacement image") from exc
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        if cached and cached != destination:
            cached.unlink(missing_ok=True)
        directory_index.invalidate(work_root)
        if use_thumbnail:
            ensure_list_thumbnail(work_root, destination, refresh=True)
        if previous is None:
            previous = {}
            artwork.append(previous)
        previous.update(
            url=f"file://{destination}",
            kind=kind,
            local_path=str(destination),
            source="local-sidecar",
            asset_id=asset.id,
            sidecar_revision=files.revisions[kind],
        )
        work.artwork = list(artwork)


def _owns_sidecar_copy(item: dict[str, object], asset: MediaAsset, cached: Path | None) -> bool:
    if item.get("source") == "local-sidecar":
        return item.get("asset_id") == asset.id
    # Before source tracking, scanner entries pointed both fields at the canonical copy.
    return (
        cached is not None
        and item.get("source") is None
        and item.get("asset_id") is None
        and item.get("url") == f"file://{cached}"
        and item.get("local_path") == str(cached)
    )
