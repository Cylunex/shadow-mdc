from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .domain import (
    IdentityHints,
    MediaTechnicalInfo,
    OperationPlan,
    ProviderDescriptor,
    ProviderRecord,
)
from .enums import CollectionKind, LibraryPresence, MediaCategory, NfoPolicy, OutputMode, RecognitionScope
from .media.local_playback import WorkSubtitle
from .media.organize_journal import JournalEntry
from .providers.base import ProviderFailure, ProviderSelection
from .tag_models import TagReference


class LibraryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    root_path: str = Field(min_length=1)
    category: MediaCategory | None = None
    recursive: bool = True
    recognition_scope: RecognitionScope = RecognitionScope.ALL
    organize_template: str = "{group}/{subgroup}/{actor}/{folder_name}/{media_name}.{ext}"


class LibraryUpdate(BaseModel):
    recognition_scope: RecognitionScope


class LibraryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    root_path: str
    category: MediaCategory
    recursive: bool
    recognition_scope: RecognitionScope
    organize_template: str
    created_at: datetime


class AssetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    library_id: str
    work_id: str | None
    path: str
    size: int
    modified_ns: int
    duration_seconds: float | None
    media_info: MediaTechnicalInfo
    oshash: str | None
    state: str
    hints: IdentityHints
    error: str | None
    created_at: datetime
    updated_at: datetime


class AssetInboxHintsOut(BaseModel):
    family: str
    category: MediaCategory
    code: str | None
    title: str | None
    media_locator: str | None
    studio: str | None
    series: str | None
    actors: tuple[str, ...]


class AssetInboxMediaOut(BaseModel):
    video_codec: str | None
    audio_codec: str | None
    hdr_format: str | None
    quality_label: str | None


class InboxMatchEvidenceOut(BaseModel):
    kind: str
    contribution: float
    detail: str


class InboxMatchSummaryOut(BaseModel):
    candidate_id: str
    provider: str
    title: str
    score: float
    decision: str
    evidence: list[InboxMatchEvidenceOut] = Field(default_factory=list)


class AssetInboxOut(BaseModel):
    id: str
    library_id: str
    path: str
    state: str
    hints: AssetInboxHintsOut
    media_info: AssetInboxMediaOut
    top_match: InboxMatchSummaryOut | None = None


class CandidateOut(BaseModel):
    id: str
    asset_id: str
    provider: str
    external_id: str
    score: float
    decision: str
    state: str
    record: ProviderRecord
    evidence: list[dict[str, object]]
    created_at: datetime


class IdentityOut(BaseModel):
    provider: str
    kind: str
    value: str
    source_url: str | None


class ActorSummaryOut(BaseModel):
    id: str
    name: str
    image_url: str | None = None
    x_handle: str | None = None
    x_url: str | None = None


class NonJavActorEdit(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    aliases: tuple[str, ...] = Field(default_factory=tuple, max_length=100)
    groups: tuple[str, ...] = Field(default_factory=tuple, max_length=50)
    categories: tuple[MediaCategory, ...] = (MediaCategory.OTHER,)
    x_handle: str | None = Field(default=None, max_length=100)
    biography: str | None = Field(default=None, max_length=5000)
    notes: str | None = Field(default=None, max_length=5000)


class NonJavActorWorkOut(BaseModel):
    id: str
    title: str
    code: str | None
    category: str
    studio: str | None = None
    series: str | None = None
    release_date: date | None = None
    image_url: str | None = None


class NonJavActorOut(BaseModel):
    name: str
    aliases: tuple[str, ...]
    groups: tuple[str, ...]
    categories: tuple[MediaCategory, ...]
    match_names: tuple[str, ...]
    image_url: str | None = None
    x_handle: str | None = None
    x_url: str | None = None
    biography: str | None = None
    notes: str | None = None
    work_count: int = 0
    works: tuple[NonJavActorWorkOut, ...] = ()


class DirectoryActorAssignRequest(BaseModel):
    actor: str = Field(min_length=1, max_length=200)
    category: MediaCategory
    directory: str | None = Field(default=None, min_length=1, max_length=2000)


class DirectoryActorAssignOut(BaseModel):
    directory: str
    actor: str
    matched_assets: int
    cataloged: int
    skipped: int



class CollectionSummaryOut(BaseModel):
    id: str
    name: str
    kind: CollectionKind
    aliases: list[str] = Field(default_factory=list)


class WorkOut(BaseModel):
    id: str
    title: str
    original_title: str | None = None
    primary_code: str | None = None
    family: str
    category: MediaCategory
    release_date: date | None = None
    runtime_seconds: int | None = None
    studio: str | None = None
    label: str | None = None
    series: str | None = None
    plot: str | None = None
    original_plot: str | None = None
    actors: list[str] = Field(default_factory=list)
    actor_entities: list[ActorSummaryOut] = Field(default_factory=list)
    directors: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    artwork: list[dict[str, object]] = Field(default_factory=list)
    image_url: str | None = None
    fanart_url: str | None = None
    sample_urls: list[str] = Field(default_factory=list)
    rating_value: float | None = None
    rating_max: float | None = None
    rating_count: int | None = None
    rating_source: str | None = None
    # JavRanking static index (rank / score) — shown as a cover badge on list cards.
    javranking_rank: int | None = None
    javranking_score: float | None = None
    reviews: list[dict[str, object]] = Field(default_factory=list)
    display_tags: list[str] = Field(default_factory=list)
    tag_refs: list[TagReference] = Field(default_factory=list)
    field_sources: dict[str, str] = Field(default_factory=dict)
    field_locks: list[str] = Field(default_factory=list)
    identities: list[IdentityOut] = Field(default_factory=list)
    collections: list[CollectionSummaryOut] = Field(default_factory=list)
    want_list: bool = False
    has_local_media: bool = False
    created_at: datetime
    updated_at: datetime


class IdentifyRequest(BaseModel):
    source_url: str | None = None
    title: str | None = None
    external_ids: dict[str, str] = Field(default_factory=dict)


class ManualCandidateRequest(BaseModel):
    independent: bool = False
    title: str | None = Field(default=None, min_length=1)
    studio: str | None = Field(default=None, min_length=1)
    series: str | None = Field(default=None, min_length=1)
    actors: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    plot: str | None = None


class IdentifyOut(BaseModel):
    asset_id: str
    candidate_ids: tuple[str, ...]
    accepted_work_id: str | None
    selected_provider: str | None = None
    failures: tuple[ProviderFailure, ...]


class ScanRequest(BaseModel):
    only_new: bool = False


class BulkIdentifyRequest(BaseModel):
    limit: int = Field(default=20, ge=1, le=500)
    continue_failed: bool = False
    skip_identified: bool = True
    skip_remote_when_identified: bool = True


class BulkIdentifyOut(BaseModel):
    queried_identities: int
    code_queries: int
    title_queries: int
    attempted_assets: int
    identified: int
    online_identified: int
    catalog_reused: int
    local_optimized: int
    unresolved: int
    provider_failures: int
    remaining_identities: int
    scope_skipped: int


class WorkLookupRequest(BaseModel):
    code: str | None = Field(default=None, min_length=2, max_length=100)
    source_url: str | None = Field(default=None, max_length=2000)
    external_ids: dict[str, str] = Field(default_factory=dict)
    providers: ProviderSelection | None = None


class WorkRefreshRequest(BaseModel):
    providers: ProviderSelection | None = None


class WorkLookupOut(BaseModel):
    work: WorkOut | None
    matched_records: int
    failures: tuple[ProviderFailure, ...]


class BulkTranslateRequest(BaseModel):
    limit: int = Field(default=200, ge=1, le=1000)


class BulkTranslateOut(BaseModel):
    attempted: int
    translated: int
    skipped: int
    failed: int
    remaining: int
    errors: tuple[str, ...]



class ArtworkBackfillOut(BaseModel):
    scanned: int = 0
    downloaded: int = 0
    cached: int = 0
    failed: int = 0
    actors_localized: int = 0



class ScreenshotGenerateOut(BaseModel):
    attempted: int
    generated: int
    skipped_strm: int
    skipped_cached: int
    skipped_untrusted: int
    failed: int
    errors: tuple[str, ...]


class ScreenshotGenerateRequest(BaseModel):
    limit: int = Field(default=50, ge=1, le=500)


class SampleGenerateRequest(BaseModel):
    limit: int = Field(default=50, ge=1, le=500)
    target_count: int = Field(default=5, ge=1, le=12)


class SampleGenerateOut(BaseModel):
    attempted: int
    enriched: int
    web_downloaded: int
    local_generated: int
    skipped_cached: int
    skipped_strm: int
    skipped_no_media: int
    failed: int
    errors: tuple[str, ...]


class WorkSampleGenerateOut(BaseModel):
    work_id: str
    web_downloaded: int
    web_cached: int
    local_generated: int
    sample_count: int
    sample_urls: list[str] = Field(default_factory=list)
    skipped_strm: bool = False
    skipped_no_media: bool = False
    errors: tuple[str, ...] = ()


class OrganizeRequest(BaseModel):
    mode: OutputMode = OutputMode.SIDECAR
    target_root: str | None = None
    template: str | None = None


class OrganizeApplyRequest(OrganizeRequest):
    token: str = Field(min_length=64, max_length=64)
    nfo_policy: NfoPolicy = NfoPolicy.ERROR


class BatchPlanOut(BaseModel):
    token: str
    asset_count: int
    operation_count: int
    conflict_count: int
    samples: tuple[OperationPlan, ...]
    truncated: bool


class BatchApplyOut(BaseModel):
    token: str
    attempted: int
    succeeded: int
    failed: int
    errors: tuple[str, ...]


class HealthOut(BaseModel):
    status: str = "ok"
    version: str


class ProviderListOut(BaseModel):
    providers: tuple[ProviderDescriptor, ...]


class ProviderDiagnoseRequest(BaseModel):
    code: str = Field(default="SONE-118", min_length=2, max_length=100)


class ProviderDiagnostic(BaseModel):
    provider: str
    status: str
    records: int = 0
    accepted: int = 0
    reason: str | None = None
    detail: str | None = None


class ProviderDiagnoseOut(BaseModel):
    code: str
    proxy_configured: bool
    retries: int
    diagnostics: tuple[ProviderDiagnostic, ...]


class ScanOut(BaseModel):
    discovered: int
    updated: int
    sidecars_updated: int = 0
    queued: int
    identified: int
    filtered: int
    skipped: int
    errors: tuple[str, ...]


class TaskRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: str
    scope: str
    status: str
    summary: dict[str, object]
    error: str | None
    created_at: datetime
    finished_at: datetime | None


class FilterWordsPayload(BaseModel):
    words: tuple[str, ...] = Field(default_factory=tuple, max_length=5000)


class PlanOut(OperationPlan):
    pass


class CatalogImportPathRequest(BaseModel):
    path: str = Field(min_length=1)
    dry_run: bool = False
    actors_only: bool = False
    works_only: bool = False
    include_formal: bool = True


class CatalogImportResultOut(BaseModel):
    dry_run: bool
    bundle_kind: str
    actors_added: int = 0
    actors_updated: int = 0
    actors_unchanged: int = 0
    actor_images_copied: int = 0
    works_created: int = 0
    works_updated: int = 0
    works_posters: int = 0
    works_actors_added: int = 0
    artwork_copied: int = 0
    formal_works_imported: int = 0
    jav_actors_merged: int = 0
    aliases_keys_added: int = 0
    filter_words_added: int = 0
    notes: tuple[str, ...] = ()


class WorkUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=2000)
    actors: tuple[str, ...] | None = None
    studio: str | None = Field(default=None, max_length=300)
    series: str | None = Field(default=None, max_length=300)
    tags: tuple[str, ...] | None = None
    plot: str | None = Field(default=None, max_length=20000)
    runtime_seconds: int | None = Field(default=None, strict=True, gt=0, le=2147483647)
    only_missing: bool = False
    lock_edited: bool = True
    field_locks: tuple[str, ...] | None = Field(default=None, max_length=50)


class WorkLocksRequest(BaseModel):
    locks: tuple[str, ...] = Field(default_factory=tuple, max_length=50)


class WorkPosterPreferRequest(BaseModel):
    artwork_index: int = Field(ge=0)


class WorkMagnetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    work_id: str
    provider: str
    info_hash: str
    uri: str
    name: str | None
    size_bytes: int | None
    has_subtitle: bool
    hd: bool
    files_count: int | None
    created_at: datetime


class JavRankingHonorOut(BaseModel):
    slug: str
    name: str
    source: str | None = None
    scope: str | None = None
    year: int | None = None
    position: int
    label: str
    url: str | None = None


class JavRankingInfoOut(BaseModel):
    video_id: int
    code: str | None = None
    rank: int | None = None
    score: float | None = None
    detail_url: str
    honors: list[JavRankingHonorOut] = Field(default_factory=list)
    compact_badge: str | None = None

class ActorJavRankingHonorOut(BaseModel):
    list_slug: str
    list_title: str
    position: int
    score: float | None = None
    appearances: int = 0
    label: str
    url: str | None = None


class ActorJavRankingInfoOut(BaseModel):
    name: str
    slug: str | None = None
    honors: list[ActorJavRankingHonorOut] = Field(default_factory=list)
    compact_badge: str | None = None


class JavRankingSectionOut(BaseModel):
    id: str
    title: str
    kind: str  # curated-videos | curated-actors | top250-year
    slug: str
    year: int | None = None
    item_count: int = 0
    revision: str | None = None
    fetched_at: float | None = None


class JavRankingSectionsOut(BaseModel):
    sections: list[JavRankingSectionOut] = Field(default_factory=list)
    index_revision: str | None = None


class JavRankingListItemOut(BaseModel):
    position: int
    code: str | None = None
    title: str
    video_id: int | None = None
    score: float | None = None
    name: str | None = None
    actor_slug: str | None = None
    url: str | None = None
    thumb_url: str | None = None
    release_date: str | None = None
    state: str | None = None  # for videos: in_library / catalog_only / not_in_library
    work_id: str | None = None
    appearances: int | None = None


class JavRankingListOut(BaseModel):
    section: JavRankingSectionOut
    items: list[JavRankingListItemOut] = Field(default_factory=list)
    revision: str | None = None
    source_format: str | None = None
    canonical_url: str | None = None


class JavRankingSeedRequest(BaseModel):
    list_slug: str | None = None
    ranking_slug: str | None = None
    min_rank: int | None = Field(default=None, ge=1)
    limit: int = Field(default=20, ge=1, le=200)
    dry_run: bool = False
    force_refresh: bool = False


class JavRankingSeedOut(BaseModel):
    run_date: str
    dry_run: bool
    limit: int
    revision: str | None = None
    seeded_count: int = 0
    skipped_count: int = 0
    failure_count: int = 0
    seeded: list[dict[str, object]] = Field(default_factory=list)
    failures: list[dict[str, object]] = Field(default_factory=list)
    run_log_path: str | None = None



class WorkSamplePreviewOut(BaseModel):
    url: str
    sample_id: str | None = None
    asset_id: str | None = None
    content_revision: str | None = None
    version_id: str | None = None
    timestamp_seconds: float | None = None


class WorkDetailOut(WorkOut):
    assets: list[AssetOut] = Field(default_factory=list)
    sample_previews: list[WorkSamplePreviewOut] = Field(default_factory=list)
    magnets: list[WorkMagnetOut] = Field(default_factory=list)
    javranking: JavRankingInfoOut | None = None


class WorkRelatedOut(BaseModel):
    """Same-actor and same-genre strips for the work detail page."""

    by_actor: list[WorkOut] = Field(default_factory=list)
    by_tag: list[WorkOut] = Field(default_factory=list)


class InboxBatchRequest(BaseModel):
    asset_ids: tuple[str, ...] = Field(min_length=1, max_length=500)


class InboxBatchActorRequest(InboxBatchRequest):
    actor: str = Field(min_length=1, max_length=200)
    category: MediaCategory


class InboxBatchResultOut(BaseModel):
    attempted: int
    succeeded: int
    skipped: int
    errors: tuple[str, ...] = ()


class TaskProgressOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: str
    scope: str
    status: str
    summary: dict[str, object]
    error: str | None
    created_at: datetime
    finished_at: datetime | None


class CollectionOut(CollectionSummaryOut):
    description: str | None = None
    work_count: int = 0
    created_at: datetime
    updated_at: datetime


class CollectionSeedResultOut(BaseModel):
    collections_total: int
    collections_created: int
    links_added: int
    kind_series: int = 0
    kind_organization: int = 0
    kind_studio: int = 0
    kind_platform: int = 0
    kind_label: int = 0

class CatalogExportRequest(BaseModel):
    output: str = Field(min_length=1)
    target_data_dir: str = Field(min_length=1)
    incremental: bool = False
    since: datetime | None = None
    update_state: bool = True


class CatalogExportResultOut(BaseModel):
    mode: str
    output: str
    catalog_counts: dict[str, int]
    omitted_runtime_counts: dict[str, int]
    incremental: dict[str, object] = Field(default_factory=dict)


class ProviderHealthItemOut(BaseModel):
    provider: str
    configured: bool
    failures: int = 0
    cooldown: bool = False
    retry_in_seconds: int | None = None


class ProviderHealthOut(BaseModel):
    providers: tuple[ProviderHealthItemOut, ...]


class ActorMergeRequest(BaseModel):
    keep_actor_id: str = Field(min_length=1)
    drop_actor_id: str = Field(min_length=1)


class NfoImportRequest(BaseModel):
    path: str = Field(min_length=1)
    dry_run: bool = False


class NfoImportResultOut(BaseModel):
    path: str
    dry_run: bool
    work_id: str | None = None
    title: str | None = None
    created: bool = False
    updated: bool = False
    detail: str | None = None


class LexiconExportOut(BaseModel):
    filter_words: tuple[str, ...] = ()
    identity_aliases: dict[str, object] = Field(default_factory=dict)
    field_priority: dict[str, list[str]] = Field(default_factory=dict)
    exported_at: str


class FieldPriorityPayload(BaseModel):
    priorities: dict[str, list[str]] = Field(default_factory=dict)


class MediaServerSettingsPayload(BaseModel):
    enabled: bool = False
    kind: str = "jellyfin"
    base_url: str | None = None
    api_key: str | None = None
    verify_nfo_fields: bool = False
    deep_link_template: str | None = None
    notify_debounce_seconds: float = Field(default=5.0, ge=0.0, le=600.0)



class PlaySourceOut(BaseModel):
    subtitle_url: str | None = None
    subtitles: list[WorkSubtitle] = Field(default_factory=list)
    mime_type: str | None = None
    version_id: str | None = None
    source_id: str | None = None
    kind: str
    label: str
    url: str
    playable_in_app: bool = False
    app_scheme: str | None = None
    item_id: str | None = None
    provider: str | None = None
    note: str | None = None
    probe_ok: bool | None = None
    probe_reason: str | None = None


class PlayProbeFailureOut(BaseModel):
    stage: str
    provider: str | None = None
    reason: str
    detail: str | None = None
    elapsed_ms: int | None = None


class PlayResolveOut(BaseModel):
    work_id: str
    code: str | None = None
    preferred: PlaySourceOut | None = None
    chosen: PlaySourceOut | None = None
    sources: list[PlaySourceOut] = Field(default_factory=list)
    failures: list[PlayProbeFailureOut] = Field(default_factory=list)
    emby_in_library: bool = False
    sites_loaded: bool = False
    external_site_count: int = 0
    vod_provider_count: int = 0
    resolve_ms: int = 0


class GfriendsFillRequest(BaseModel):
    dry_run: bool = False
    download: bool = True
    limit: int | None = Field(default=None, ge=1, le=50000)
    force_refresh: bool = False
    localize: bool = False  # CDN image_url → local /api/actor-images/


class GfriendsFillOut(BaseModel):
    scanned: int = 0
    matched: int = 0
    filled: int = 0
    planned: int = 0
    visible_profiles: int = 0
    skipped_no_match: int = 0
    downloaded: int = 0
    failed: int = 0
    dry_run: bool = False
    filetree_source: str = ""
    filetree_entries: int = 0


class ActorXHandleEdit(BaseModel):
    x_handle: str | None = Field(default=None, max_length=100)



class DiscoverItemOut(BaseModel):
    provider: str
    external_id: str
    source_url: str
    code: str | None = None
    title: str
    thumb_url: str | None = None
    release_date: date | None = None
    state: str
    presence: LibraryPresence = LibraryPresence.ABSENT
    work_id: str | None = None
    has_local_media: bool = False


class DiscoverPageOut(BaseModel):
    provider: str
    list_name: str | None = None
    query: str | None = None
    page: int
    items: list[DiscoverItemOut]


class DiscoverDetailOut(BaseModel):
    item: DiscoverItemOut
    studio: str | None = None
    actors: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    plot: str | None = None
    runtime_seconds: int | None = None


class DiscoverSeedRequest(BaseModel):
    provider: str = Field(min_length=1)
    external_id: str | None = None
    source_url: str | None = None
    code: str | None = None
    # Every manual/forum intake goes to 115 offline by default (→ STRM/NFO/Emby via poller).
    auto_offline: bool = True


class DiscoverSeedOut(BaseModel):
    work_id: str
    created: bool
    title: str
    primary_code: str | None
    note: str


class MagnetLinkOut(BaseModel):
    provider: str
    info_hash: str
    uri: str
    name: str | None = None
    size_bytes: int | None = None
    has_subtitle: bool = False
    hd: bool = False
    files_count: int | None = None


class ProviderSearchHitOut(BaseModel):
    provider: str
    item: DiscoverItemOut
    magnets: list[MagnetLinkOut] = Field(default_factory=list)
    magnets_error: str | None = None


class MultiSiteSearchOut(BaseModel):
    query: str
    code: str | None
    hits: list[ProviderSearchHitOut]
    failures: list[str] = Field(default_factory=list)


class SaveMagnetsRequest(BaseModel):
    magnets: list[MagnetLinkOut] = Field(min_length=1)
    provider: str | None = None



class PanLoginOut(BaseModel):
    id: str
    qr_code: str


class PanLoginStatusOut(BaseModel):
    state: str
    error: str | None = None


class PanDirectoryRequest(BaseModel):
    id: str = Field(min_length=1)


class PanCredentialsImportRequest(BaseModel):
    access_token: str = Field(min_length=1)
    refresh_token: str = Field(min_length=1)
    expires_in: int | None = Field(default=None, ge=1)
    user_id: str | None = None
    user_name: str | None = None


class PanSettingsPayload(BaseModel):
    offline_directory_id: str | None = None
    strm_enabled: bool = False
    strm_output_root: str | None = None
    strm_url_prefix: str = "http://openlist:5244/d/115"
    strm_mode: str = "openlist"
    strm_public_base_url: str | None = None
    strm_token_set: bool = False
    strm_user_agent: str | None = None
    strm_emby_root: str | None = None
    strm_layout_template: str = "{studio}/{code}"
    strm_reconcile_interval_hours: int = 24
    use_proxy: bool = False
    subscription_auto_offline: bool = True
    auto_switch: bool = True
    client_id: str
    client_secret_set: bool
    pan_backend: Literal["115_open", "openlist"] = "115_open"
    openlist_base_url: str | None = None
    openlist_strm_base_url: str | None = None
    openlist_offline_path: str | None = None
    openlist_offline_tool: str = "115 Cloud"
    openlist_delete_policy: str = "delete_on_upload_succeed"
    openlist_strm_sign: bool = False
    openlist_username: str | None = None
    openlist_token_set: bool = False
    openlist_password_set: bool = False
    # Missing / invalid settings that block STRM export and rewrite (empty = OK).
    strm_config_errors: list[str] = Field(default_factory=list)


class StrmMigrateRequest(BaseModel):
    old_root: str = Field(min_length=1, max_length=2000)

    @field_validator("old_root")
    @classmethod
    def _absolute(cls, value: str) -> str:
        cleaned = value.strip()
        if not (cleaned.startswith("/") or (len(cleaned) > 2 and cleaned[1] == ":")):
            raise ValueError("old_root must be an absolute path")
        return cleaned


class PanSettingsUpdatePayload(BaseModel):
    offline_directory_id: str | None = None
    strm_enabled: bool = False
    strm_output_root: str | None = None
    strm_url_prefix: str = "http://openlist:5244/d/115"
    strm_mode: Literal["openlist", "relay"] | None = None
    strm_public_base_url: str | None = None
    # Empty string clears the token; omit to keep the current one.
    strm_token: str | None = None
    strm_user_agent: str | None = None
    strm_emby_root: str | None = None
    strm_layout_template: str | None = None
    strm_reconcile_interval_hours: int | None = Field(default=None, ge=0, le=24 * 30)
    use_proxy: bool = False
    subscription_auto_offline: bool | None = None
    auto_switch: bool | None = None
    client_id: str | None = None
    client_secret: str | None = None
    pan_backend: Literal["115_open", "openlist"] | None = None
    openlist_base_url: str | None = None
    openlist_strm_base_url: str | None = None
    openlist_offline_path: str | None = None
    openlist_offline_tool: str | None = None
    openlist_delete_policy: str | None = None
    openlist_strm_sign: bool | None = None


class OpenListCredentialsRequest(BaseModel):
    """Write-only OpenList secrets. Omit a field to keep it; "" clears it."""

    token: str | None = Field(default=None, max_length=4096)
    username: str | None = Field(default=None, max_length=256)
    password: str | None = Field(default=None, max_length=1024)


class OpenListCredentialsOut(BaseModel):
    openlist_username: str | None = None
    openlist_token_set: bool = False
    openlist_password_set: bool = False


class OpenListTestOut(BaseModel):
    ok: bool
    base_url: str | None = None
    user: str | None = None
    base_path: str | None = None
    permission: int | None = None
    target_path: str | None = None
    target_ok: bool | None = None
    target_entries: int | None = None
    target_writable: bool | None = None
    tool: str | None = None
    tools: list[str] | None = None
    tool_available: bool | None = None
    detail: str | None = None


class SubscriptionWatchStatusOut(BaseModel):
    enabled: bool = True
    last_check_at: str | None = None
    last_targets: int = 0
    last_refreshed: int = 0
    last_submitted: int = 0
    last_skipped_pan: int = 0
    last_errors: list[str] = Field(default_factory=list)
    last_hunting: int = 0
    last_queued: int = 0
    last_due: int = 0
    batch_cursor: int = 0
    batch_total: int = 0
    last_pass_completed_at: str | None = None
    draining: bool = False
    drain_cutoff: str | None = None


OfflineDirectory = Annotated[
    str, Field(min_length=1, max_length=2048, description="OpenList absolute path or 115 folder ID")
]


class WorkOfflineRequest(BaseModel):
    magnet_id: str | None = None
    url: str | None = None
    directory_id: OfflineDirectory | None = None


class OfflineIntakeRequest(BaseModel):
    """Share-link / magnet intake (TgtoDrive TG-share idea → OpenList offline)."""

    url: str = Field(min_length=3, max_length=4000)
    work_id: str | None = Field(default=None, max_length=64)
    code: str | None = Field(default=None, max_length=64)
    directory_id: OfflineDirectory | None = None

    @field_validator("url")
    @classmethod
    def _url_ok(cls, value: str) -> str:
        cleaned = value.strip()
        lower = cleaned.casefold()
        if not (
            lower.startswith("magnet:")
            or lower.startswith("http://")
            or lower.startswith("https://")
            or lower.startswith("ed2k://")
        ):
            raise ValueError("url must be magnet:, http(s):, or ed2k://")
        return cleaned


class PanOfflineTaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    work_id: str
    magnet_id: str | None = None
    info_hash: str
    url: str | None = None
    directory_id: str
    status: str
    progress: float
    file_id: str | None = None
    remote_name: str | None = None
    remote_path: str | None = None
    strm_path: str | None = None
    error: str | None = None
    backend: str | None = None
    remote_task_id: str | None = None
    created_at: datetime
    updated_at: datetime
    download_state: str | None = None
    attempt_count: int | None = None
    switch_reason: str | None = None
    can_cancel: bool | None = None
    can_switch: bool | None = None



class ActorTagStateOut(BaseModel):
    favorite: bool = False
    subscribe: bool = False
    blacklist: bool = False


class ActorSubscriptionOut(BaseModel):
    actor_key: str
    actor_name: str
    start_date: date
    max_cast: int = 3
    enabled: bool = True
    notes: str | None = None
    created_at: str
    updated_at: str
    cursor_date: date | None = None
    cursor_initialized: bool = False


class ActorSubscriptionEdit(BaseModel):
    actor_key: str
    actor_name: str
    start_date: date
    max_cast: int = Field(default=3, ge=1, le=50)
    enabled: bool = True
    notes: str | None = None


class SubscriptionQueueItemOut(BaseModel):
    id: str
    actor_key: str
    actor_name: str
    work_id: str | None = None
    code: str | None = None
    title: str
    release_date: date | None = None
    cast_count: int = 0
    status: str = "pending"
    created_at: str


class LibraryPrefsOut(BaseModel):
    want_list: list[str] = Field(default_factory=list)
    actor_tags: dict[str, ActorTagStateOut] = Field(default_factory=dict)
    subscriptions: list[ActorSubscriptionOut] = Field(default_factory=list)
    queue: list[SubscriptionQueueItemOut] = Field(default_factory=list)


class WorkTagFacetOut(BaseModel):
    id: str
    name: str
    count: int
    aliases: list[str] = Field(default_factory=list)


class WorkTagFacetsOut(BaseModel):
    tags: list[WorkTagFacetOut] = Field(default_factory=list)


class CategoryOut(BaseModel):
    id: str
    slug: str
    label: str
    image_url: str | None = None
    work_count: int = 0
    aliases: list[str] = Field(default_factory=list)
    parent_id: str | None = None
    path: list[TagReference] = Field(default_factory=list)


class CategoriesOut(BaseModel):
    categories: list[CategoryOut] = Field(default_factory=list)


class WantListEdit(BaseModel):

    work_id: str
    wanted: bool


class ActorTagsEdit(BaseModel):
    actor_key: str
    favorite: bool = False
    subscribe: bool = False
    blacklist: bool = False


class QueueItemStatusEdit(BaseModel):
    status: str = Field(pattern="^(pending|accepted|dismissed)$")


class SubscriptionScanOut(BaseModel):
    scanned_subscriptions: int
    queued: int
    skipped: int
    notes: list[str] = Field(default_factory=list)


class WorkSearchOut(BaseModel):
    """Paginated, ranked local library search results."""

    items: list[WorkOut] = Field(default_factory=list)
    match_reasons: dict[str, str] = Field(default_factory=dict)
    total: int = 0
    offset: int = 0
    limit: int = 48
    query: str = ""


class ActorWorkRefOut(BaseModel):
    id: str
    title: str
    code: str | None = None
    category: str
    image_url: str | None = None
    release_date: date | None = None
    studio: str | None = None


class ActorWorksOut(BaseModel):
    actor_id: str | None = None
    name: str
    work_count: int = 0
    works: list[ActorWorkRefOut] = Field(default_factory=list)


class SubtitleLookupOut(BaseModel):
    code: str
    found: bool
    lang: str | None = None
    url: str | None = None
    detail_url: str | None = None
    name: str | None = None
    error: str | None = None


class TaskResumeRequest(BaseModel):
    limit: int = Field(default=20, ge=1, le=500)


class TaskResumeOut(BaseModel):
    resumed_from: str
    kind: str
    result: dict[str, object]


class SubtitleBackfillRequest(BaseModel):
    root: str | None = None
    limit: int | None = Field(default=None, ge=1, le=100000)
    dry_run: bool = False
    restart: bool = False


class OrganizeUndoRequest(BaseModel):
    dry_run: bool = True


class OrganizeJournalOut(BaseModel):
    id: str
    task_id: str
    library_id: str | None
    mode: str
    created_at: datetime
    undone_at: datetime | None
    entry_count: int
    entries: list[JournalEntry]
    undo_summary: dict[str, object]
