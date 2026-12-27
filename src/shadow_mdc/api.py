import asyncio
import hashlib
import json
import logging
import mimetypes
import re
import tempfile
import unicodedata
from _thread import LockType
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, StreamingResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import load_only
from starlette.middleware.gzip import GZipMiddleware

from . import __version__
from .api_models import (
    ActorMergeRequest,
    ActorSubscriptionEdit,
    ActorSummaryOut,
    ActorTagsEdit,
    ActorWorkRefOut,
    ActorWorksOut,
    ActorXHandleEdit,
    ArtworkBackfillOut,
    AssetInboxHintsOut,
    AssetInboxMediaOut,
    AssetInboxOut,
    AssetOut,
    BatchApplyOut,
    BatchPlanOut,
    BulkIdentifyOut,
    BulkIdentifyRequest,
    BulkTranslateOut,
    BulkTranslateRequest,
    CandidateOut,
    CatalogExportRequest,
    CatalogExportResultOut,
    CatalogImportPathRequest,
    CatalogImportResultOut,
    CategoriesOut,
    CategoryOut,
    CollectionOut,
    CollectionSeedResultOut,
    CollectionSummaryOut,
    DirectoryActorAssignOut,
    DirectoryActorAssignRequest,
    DiscoverDetailOut,
    DiscoverItemOut,
    DiscoverPageOut,
    DiscoverSeedOut,
    DiscoverSeedRequest,
    FieldPriorityPayload,
    FilterWordsPayload,
    GfriendsFillOut,
    GfriendsFillRequest,
    HealthOut,
    IdentifyOut,
    IdentifyRequest,
    IdentityOut,
    InboxBatchActorRequest,
    InboxBatchRequest,
    InboxBatchResultOut,
    InboxMatchEvidenceOut,
    InboxMatchSummaryOut,
    JavRankingHonorOut,
    JavRankingInfoOut,
    JavRankingListItemOut,
    JavRankingListOut,
    JavRankingSectionOut,
    JavRankingSectionsOut,
    JavRankingSeedOut,
    JavRankingSeedRequest,
    LexiconExportOut,
    LibraryCreate,
    LibraryOut,
    LibraryPrefsOut,
    LibraryUpdate,
    MagnetLinkOut,
    ManualCandidateRequest,
    MediaServerSettingsPayload,
    MultiSiteSearchOut,
    NfoImportRequest,
    NfoImportResultOut,
    NonJavActorEdit,
    NonJavActorOut,
    NonJavActorWorkOut,
    OfflineIntakeRequest,
    OpenListCredentialsOut,
    OpenListCredentialsRequest,
    OpenListTestOut,
    OrganizeApplyRequest,
    OrganizeJournalOut,
    OrganizeRequest,
    OrganizeUndoRequest,
    PanCredentialsImportRequest,
    PanDirectoryRequest,
    PanLoginOut,
    PanLoginStatusOut,
    PanOfflineTaskOut,
    PanSettingsPayload,
    PanSettingsUpdatePayload,
    PlanOut,
    PlayProbeFailureOut,
    PlayResolveOut,
    PlaySourceOut,
    ProviderDiagnoseOut,
    ProviderDiagnoseRequest,
    ProviderDiagnostic,
    ProviderHealthItemOut,
    ProviderHealthOut,
    ProviderListOut,
    ProviderSearchHitOut,
    QueueItemStatusEdit,
    SampleGenerateOut,
    SampleGenerateRequest,
    SaveMagnetsRequest,
    ScanOut,
    ScanRequest,
    ScreenshotGenerateOut,
    ScreenshotGenerateRequest,
    StrmMigrateRequest,
    SubscriptionScanOut,
    SubscriptionWatchStatusOut,
    SubtitleBackfillRequest,
    SubtitleLookupOut,
    TaskResumeOut,
    TaskResumeRequest,
    TaskRunOut,
    WantListEdit,
    WorkDetailOut,
    WorkLocksRequest,
    WorkLookupOut,
    WorkLookupRequest,
    WorkMagnetOut,
    WorkOfflineRequest,
    WorkOut,
    WorkPosterPreferRequest,
    WorkRefreshRequest,
    WorkRelatedOut,
    WorkSampleGenerateOut,
    WorkSamplePreviewOut,
    WorkSearchOut,
    WorkTagFacetOut,
    WorkTagFacetsOut,
    WorkUpdateRequest,
)
from .catalog_api import build_catalog_router, read_catalog_people
from .classification import category_for_family
from .config import Settings
from .db.catalog_index import library_version
from .db.models import (
    Actor,
    Collection,
    Library,
    LibraryScanSchedule,
    MatchCandidateRow,
    MediaAsset,
    OrganizeJournalRecord,
    TaskRun,
    Work,
    new_id,
    utc_now,
)
from .db.repository import (
    LOCKABLE_WORK_FIELDS,
    TRUSTED_JAV_ACTOR_SOURCES,
    Database,
    ProviderIdentityConflict,
    Repository,
)
from .domain import (
    FileOperation,
    IdentityHints,
    LocalMediaFile,
    MatchEvidence,
    MediaTechnicalInfo,
    OperationPlan,
    ProviderRecord,
    ScoredCandidate,
)
from .enums import (
    AssetState,
    CollectionKind,
    ContentFamily,
    MatchDecision,
    MediaCategory,
    NfoPolicy,
    OutputMode,
    QueryMode,
    RecognitionScope,
)
from .http_clients import ExternalAsyncClient, ExternalClient
from .identity import IdentityAliasRules, build_identity_hints, normalize_identity_value, parse_catalog_code
from .intake_core import select_metadata_providers
from .matching import normalize_title, rank_candidates, score_candidate
from .media import directory_index
from .media.artwork import (
    ArtworkDownloadResult,
    ArtworkStore,
    ensure_list_thumbnail,
    package_portrait,
    resolve_work_display_image,
    resolve_work_display_images,
)
from .media.local_playback import local_media_path, local_playback, local_subtitles
from .media.magnets import MagnetLink
from .media.nfo import build_nfo
from .media.nfo_import import apply_nfo_locked_fields, nfo_provider_record, parse_movie_nfo
from .media.organize_journal import JournalEntry, OrganizeJournal, UndoReport, undo_entries
from .media.organizer import Organizer, plan_move_cleanup
from .media.parts import find_subtitles, part_group_key
from .media.screenshots import capture_screenshot
from .media.subtitle_validation import read_webvtt
from .media_api import build_media_router
from .normalize_code import is_format_equivalent, ranking_code_key
from .providers import (
    AirAvProvider,
    AvSoxProvider,
    FanzaProvider,
    Fc2ClubProvider,
    Fc2ContentsProvider,
    Fc2HubProvider,
    FreeJavBtProvider,
    Jav321Provider,
    JavBusProvider,
    JavDBProvider,
    JavLibraryProvider,
    JsonLdProvider,
    MgstageProvider,
    OnePondoProvider,
    PaipanconProvider,
    ProviderRegistry,
    R18DevProvider,
    ThePornDBProvider,
)
from .providers.base import LOCAL_METADATA_PROVIDER_IDS, SearchBatch
from .providers.impersonate import set_default_proxy
from .providers.javdb_api import build_javdb_app_api
from .providers.r18_dump import build_r18_provider
from .providers.sukebei import SukebeiClient
from .queue_api import build_queue_router
from .scene_api import build_scene_router
from .services.actor_catalog import (
    ActorCatalogStore,
    ActorProfile,
    build_actor_list_profiles,
    enrich_actor_aliases,
    sync_actor_catalog_from_relations,
)
from .services.actor_images import (
    LOCAL_ROUTE,
    ActorImageCache,
    actor_image_display_url,
    actor_images,
    configure_actor_images,
    is_remote_url,
    remote_key,
    valid_key,
)
from .services.alias_store import IdentityAliasStore
from .services.catalog_export import export_catalog_bundle, state_path
from .services.catalog_import import CatalogImportRequest, import_catalog_bundle
from .services.catalog_people import enrich_catalog_aliases, register_renamed_reference
from .services.category_catalog import (
    build_category_list,
    facet_count_map,
    resolve_cover_file,
)
from .services.classification_tags import migrate_genres_to_tags
from .services.directory_actor_rules import (
    DirectoryActorRule,
    DirectoryActorRuleStore,
)
from .services.discover import DiscoverItem, DiscoverList, DiscoverService
from .services.emby_notify import NotificationConfirmation, NotificationReview
from .services.field_priority import FieldPriorityConfig, FieldPriorityStore
from .services.gfriends import GfriendsActorImageResolver
from .services.gfriends_fill import fill_actor_images_from_gfriends, localize_cdn_actor_images
from .services.identify import IdentifyService
from .services.javdb_yearly_top250 import (
    current_calendar_year,
    export_year_from_search_index,
    extract_year_from_search_videos,
    last_completed_year,
    listing_from_items,
    parse_year_slug,
    read_yearly_list,
    write_yearly_list,
)
from .services.javdb_yearly_top250_seed import (
    discover_yearly_top250_on_disk,
    merge_top250_year_sections,
    slug_year,
    yearly_title,
)
from .services.javranking_client import (
    CURATED_LIST_SLUGS,
    CURATED_LIST_TITLES,
    CuratedVideoEntry,
    JavRankingIndexCache,
    WorkJavRankingInfo,
    normalize_actor_key,
    top250_year_slugs,
)
from .services.javranking_seed import seed_javranking
from .services.library_jobs import (
    CHECKPOINT_PREFIX,
    LIBRARY_TASK_KINDS,
    LibraryJobState,
    LibraryWorkerStopped,
    ScanSchedule,
    active_library_task,
    due_scans,
    library_checkpoint,
)
from .services.library_prefs import ActorTagState, LibraryPrefsStore
from .services.library_search import LibrarySearchIndex
from .services.local_catalog import (
    build_local_catalog_record,
    family_for_category,
    is_generic_file_name,
    local_context_names,
)
from .services.matching_replay import MatchingReplay, capture_feedback, replay_feedback
from .services.media_server import (
    MediaServerSettings,
    MediaServerStore,
    build_media_server_deep_link,
    refresh_media_server,
)
from .services.non_jav_actor_catalog import (
    NonJavActorCatalogStore,
    NonJavActorProfile,
    build_non_jav_actor_profile,
    enrich_non_jav_actor_aliases,
)
from .services.non_jav_work_seed import seed_non_jav_works as seed_non_jav_works
from .services.non_jav_work_seed import seed_non_jav_works_if_changed
from .services.offline_control import OfflineControlError
from .services.offline_recovery import project_offline
from .services.openlist import (
    OpenListApiError,
    build_openlist_d_url,
    looks_like_not_found,
    normalize_openlist_path,
    path_within,
)
from .services.pan import (
    PanApiError,
    PanNotConfiguredError,
    PanService,
    PanSettings,
    SourceChangedError,
    pan_status,
)
from .services.pan_common import shared_gate
from .services.pan_offline_enqueue import OfflineEnqueueError, enqueue_work_offline
from .services.pan_poller import PanOfflinePoller
from .services.path_filter import FilterWords, FilterWordsStore, MediaPathFilter
from .services.pipeline_status import build_pipeline_status
from .services.playback import (
    PlaybackSettings,
    PlaybackSitesFile,
    load_sites_from_settings,
    render_player_page,
    resolve_play,
)
from .services.rescrape_quota import RescrapeQuota
from .services.response_cache import (
    TTL_ACTORS,
    TTL_CATEGORIES,
    TTL_COLLECTIONS,
    TTL_STATIC,
    TTL_TAGS,
    TTL_WORKS,
    ResponseCache,
    actors_list_key,
    categories_key,
    collection_detail_key,
    collections_list_key,
    javranking_list_key,
    javranking_sections_key,
    works_list_key,
    works_tags_key,
)
from .services.resumable_jobs import is_resumable_kind, mark_interrupted_task_runs
from .services.scanner import Scanner
from .services.strm_export import StrmConfigError, read_sidecar
from .services.strm_relay import RelayError, StrmRelay, token_ok
from .services.studio_guard import reject_non_jav_studio_label
from .services.subscription_watch import (
    SubscriptionWatchPoller,
    SubscriptionWatchService,
    SubscriptionWatchStateStore,
    scan_subscription_queue,
)
from .services.subscriptions import ActorSubscription, initialize_subscription_cursor
from .services.subtitle_backfill import BackfillStatus, SubtitleBackfillJob
from .services.subtitle_search import DialoguePage, search_dialogue
from .services.subtitle_search import track_revision as current_track_revision
from .services.swipe.feed import SwipeHub
from .services.swipe.queue import Group, PlaybackQueue, locations
from .services.tag_dictionary import TagDictionaryStore
from .services.task_events import TaskEventHub
from .services.translation import (
    GoogleTitleTranslator,
    TranslationCache,
    WorkTranslator,
    build_translation_backends,
)
from .services.tvbox import TvBoxService, tvbox_proxy_routes
from .services.tvbox_http import TvBoxError
from .services.tvbox_publish import TvBoxFeedLogFilter, TvBoxPublishing
from .services.tvbox_stream import HLS
from .services.work_samples import (
    Sample,
    content_revision,
    enrich_work_samples,
    sample_gallery,
    sample_urls_for_work,
)
from .services.x_handle import (
    XHandleError,
    require_verified_x_handle,
    sanitize_stored_x_handle,
    x_profile_url,
)
from .skill_api import build_skill_router
from .skill_operations import build_operator_router
from .swipe_api import build_swipe_router
from .tag_dictionary_api import build_tag_dictionary_router
from .tags import (
    display_chips,
    facet_tags,
    resolve_tag,
    tag_refs,
    use_registry,
    work_matches_tags,
)
from .tvbox_api import build_tvbox_feed_router, build_tvbox_router


@dataclass(frozen=True)
class Runtime:
    settings: Settings
    database: Database
    tag_dictionary: TagDictionaryStore
    http: httpx.AsyncClient
    providers: ProviderRegistry
    translator: WorkTranslator
    alias_store: IdentityAliasStore
    actor_store: ActorCatalogStore
    non_jav_actor_store: NonJavActorCatalogStore
    directory_actor_store: DirectoryActorRuleStore
    filter_words_store: FilterWordsStore
    field_priority_store: FieldPriorityStore
    media_server_store: MediaServerStore
    pan_service: PanService
    pan_poller: PanOfflinePoller
    subscription_watch_poller: SubscriptionWatchPoller
    library_prefs_store: LibraryPrefsStore
    task_events: TaskEventHub
    discover: DiscoverService
    response_cache: ResponseCache
    strm_relay: StrmRelay
    subtitle_backfill: SubtitleBackfillJob
    tvbox: TvBoxService
    swipe: SwipeHub
    tvbox_publishing: TvBoxPublishing
    queue: PlaybackQueue = field(default_factory=PlaybackQueue)
    rescrape_quota: RescrapeQuota | None = None
    library_workers: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    library_workers_stopping: Event = field(default_factory=Event)
    library_scan_setup: LockType = field(default_factory=Lock)
    library_search: LibrarySearchIndex = field(default_factory=LibrarySearchIndex)


# Local/offline providers cost nothing upstream; never charge them.
_RESCRAPE_QUOTA_EXEMPT = frozenset(LOCAL_METADATA_PROVIDER_IDS)


@dataclass
class PendingIdentityGroup:
    hints: IdentityHints
    asset_ids: list[str]
    local_fallback: bool


@dataclass(frozen=True)
class LibraryPlanItem:
    asset: MediaAsset
    work: Work
    media_suffix: str | None
    plan: OperationPlan
    extra_operations: tuple[FileOperation, ...] = ()


def _http_client(settings: Settings, *, max_connections: int) -> httpx.AsyncClient:
    return ExternalAsyncClient(
        timeout=settings.request_timeout_seconds,
        follow_redirects=True,
        headers={"User-Agent": settings.user_agent},
        proxy=settings.proxy_url,
        limits=httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=min(max_connections, 8),
            keepalive_expiry=30.0,
        ),
    )


def _prepare_related(runtime: Runtime) -> None:
    try:
        with use_registry(runtime.tag_dictionary.registry()), runtime.database.session() as session:
            runtime.library_search.prepare_related(session)
    except Exception:
        # A background read must never prevent startup. The next read retries.
        logger.exception("Related index warm-up failed")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings()
    settings.ensure_directories()
    set_default_proxy(settings.proxy_url)
    tag_dictionary = TagDictionaryStore(settings.data_dir / "tag-dictionary.json")
    tag_dictionary.initialize()
    database = Database(settings.database_url)
    database.initialize()
    migrate_genres_to_tags(database.engine, tag_dictionary)
    mark_interrupted_task_runs(database)
    alias_store = IdentityAliasStore(settings.data_dir / "identity-aliases.json")
    actor_store = ActorCatalogStore(settings.data_dir / "actor-catalog.json")
    non_jav_actor_store = NonJavActorCatalogStore(settings.data_dir / "non-jav-actors.json")
    directory_actor_store = DirectoryActorRuleStore(settings.data_dir / "directory-actors.json")
    _repair_legacy_local_catalog(
        database,
        enrich_non_jav_actor_aliases(alias_store.load(), non_jav_actor_store.load()),
    )
    _migrate_cached_artwork(database, settings)
    with database.session() as session:
        repo = Repository(session)
        # Rebuild links from the currently selected cast.
        repo.sync_all_work_actors()
        if settings.auto_seed_non_jav_works:
            # Catalog data belongs to the selected library, never to the source checkout.
            _works_seed = settings.data_dir / "non-jav-works.json"
            seed_non_jav_works_if_changed(
                repo,
                seed_path=_works_seed,
                actor_store=non_jav_actor_store,
                actor_images_dir=settings.data_dir / "actor-images",
                artwork_dir=settings.data_dir / "artwork",
                seed_fn=seed_non_jav_works,
            )
    client = _http_client(settings, max_connections=settings.translation_concurrency + 4)
    provider_clients = tuple(
        _http_client(settings, max_connections=settings.identify_concurrency + 2) for _ in range(17)
    )
    source_clients = iter(provider_clients)
    r18_provider = build_r18_provider(settings)
    providers = ProviderRegistry(
        [
            R18DevProvider(next(source_clients), settings.r18dev_base_url, settings.request_retries),
            r18_provider,
            FanzaProvider(next(source_clients), settings.fanza_base_url, settings.request_retries),
            JavLibraryProvider(next(source_clients), settings.javlibrary_base_url, settings.request_retries),
            MgstageProvider(next(source_clients), settings.mgstage_base_url, settings.request_retries),
            Fc2ClubProvider(next(source_clients), settings.fc2club_base_url, settings.request_retries),
            Fc2HubProvider(next(source_clients), settings.fc2hub_base_url, settings.request_retries),
            Fc2ContentsProvider(
                next(source_clients),
                settings.fc2contents_base_url,
                settings.request_retries,
            ),
            OnePondoProvider(next(source_clients), settings.onepondo_base_url, settings.request_retries),
            PaipanconProvider(
                next(source_clients),
                settings.paipancon_base_url,
                settings.request_retries,
            ),
            AirAvProvider(next(source_clients), settings.airav_base_url, settings.request_retries),
            AvSoxProvider(next(source_clients), settings.avsox_base_url, settings.request_retries),
            FreeJavBtProvider(next(source_clients), settings.freejavbt_base_url, settings.request_retries),
            JavDBProvider(next(source_clients), settings.javdb_base_url, settings.request_retries),
            JavBusProvider(next(source_clients), settings.javbus_base_url, settings.request_retries),
            Jav321Provider(next(source_clients), settings.jav321_base_url, settings.request_retries),
            ThePornDBProvider(next(source_clients), settings.theporndb_graphql_url, settings.theporndb_token),
            JsonLdProvider(next(source_clients), settings.request_retries),
        ],
        max_concurrent_calls=settings.provider_concurrency,
        call_timeout_seconds=settings.request_timeout_seconds * (settings.request_retries + 1) * 3,
    )
    backends = build_translation_backends(
        client,
        google_endpoint=settings.translation_endpoint,
        deepl_api_url=settings.translation_deepl_api_url,
        deepl_api_key=settings.translation_deepl_api_key or settings.translation_api_key,
        deeplx_endpoint=settings.translation_deeplx_endpoint,
        custom_endpoint=settings.translation_custom_endpoint,
        prefer=settings.translation_backend,
    )
    translator = GoogleTitleTranslator(
        client,
        TranslationCache(settings.data_dir / "translations.db"),
        enabled=settings.translation_enabled,
        endpoint=settings.translation_endpoint,
        target_language=settings.translation_target_language,
        extra_backends=[b for b in backends if b.name != "google"],
        translate_plot=settings.translation_plot,
    )
    filter_words_store = FilterWordsStore(settings.data_dir / "filter-words.txt")
    field_priority_store = FieldPriorityStore(settings.data_dir / "field-priority.json")
    media_server_store = MediaServerStore(settings.data_dir / "media-server.json")
    pan_service = PanService(
        data_dir=settings.data_dir,
        client_id=settings.pan_client_id,
        client_secret=settings.pan_client_secret,
        proxy_url=settings.proxy_url,
        user_agent=settings.user_agent,
    )
    library_prefs_store = LibraryPrefsStore(settings.data_dir / "library-prefs.json")
    javdb_provider = next(
        (provider for provider in providers._providers.values() if provider.descriptor.id == "javdb"),
        None,
    )
    fanza_provider = next(
        (provider for provider in providers._providers.values() if provider.descriptor.id == "fanza"),
        None,
    )
    javdb_api = build_javdb_app_api(settings, client)
    if isinstance(javdb_provider, JavDBProvider):
        javdb_provider.bind_app_api(javdb_api)
    discover_service = DiscoverService(
        providers,
        javdb_provider if isinstance(javdb_provider, JavDBProvider) else None,
        fanza_provider if isinstance(fanza_provider, FanzaProvider) else None,
        javdb_api=javdb_api,
        sukebei=SukebeiClient(client, retries=settings.request_retries),
    )
    task_events = TaskEventHub()
    pan_poller = PanOfflinePoller(
        database=database,
        filter_words_store=filter_words_store,
        pan=pan_service,
        media_server_store=media_server_store,
        http=client,
        # Artwork and translation can exhaust the shared proxy pool. Each
        # notification flush sends sequential chunks on a fresh connection pool.
        notify_client_factory=lambda: _http_client(settings, max_connections=1),
        task_events=task_events,
        data_dir=settings.data_dir,
        artwork_max_bytes=settings.artwork_max_bytes,
        subtitles=settings.subtitlecat_fetcher() if settings.subtitlecat_enabled else None,
    )
    subscription_watch_service = SubscriptionWatchService(
        database=database,
        pan=pan_service,
        discover=discover_service,
        library_prefs_store=library_prefs_store,
        state_store=SubscriptionWatchStateStore(settings.data_dir / "subscription-watch-state.json"),
        task_events=task_events,
    )
    subscription_watch_poller = SubscriptionWatchPoller(subscription_watch_service)
    response_cache = ResponseCache(settings.redis_url)
    _invalidate_library_caches(response_cache)

    def _remote_actor_image_urls() -> list[str]:
        with database.session() as session:
            return list(
                session.scalars(
                    select(Actor.image_url).where(
                        or_(Actor.image_url.like("http://%"), Actor.image_url.like("https://%"))
                    )
                )
            )

    configure_actor_images(
        ActorImageCache(
            settings.data_dir / "actor-images",
            http=client,
            url_source=_remote_actor_image_urls,
        )
    )
    app.state.runtime = Runtime(
        library_search=LibrarySearchIndex(related_path=settings.data_dir / "cache" / "related-v1.idx"),
        tag_dictionary=tag_dictionary,
        settings=settings,
        database=database,
        http=client,
        providers=providers,
        translator=translator,
        alias_store=alias_store,
        actor_store=actor_store,
        non_jav_actor_store=non_jav_actor_store,
        directory_actor_store=directory_actor_store,
        filter_words_store=filter_words_store,
        field_priority_store=field_priority_store,
        media_server_store=media_server_store,
        pan_service=pan_service,
        pan_poller=pan_poller,
        subscription_watch_poller=subscription_watch_poller,
        library_prefs_store=library_prefs_store,
        task_events=task_events,
        discover=discover_service,
        response_cache=response_cache,
        strm_relay=StrmRelay(pan_service, index_dir=settings.data_dir / "strm-pick-index"),
        subtitle_backfill=SubtitleBackfillJob(
            database=database,
            fetcher_factory=settings.subtitlecat_fetcher,
        ),
        swipe=SwipeHub(settings),
        tvbox=TvBoxService(
            database,
            proxy_routes=tvbox_proxy_routes(settings.data_dir / "tvbox-proxy.local.json", settings.proxy_url),
        ),
        tvbox_publishing=TvBoxPublishing(database),
        rescrape_quota=RescrapeQuota(
            settings.rescrape_daily_quota,
            path=settings.data_dir / "rescrape-quota.json",
        ),
    )
    pan_poller.start()
    if settings.subtitlecat_enabled:
        # Only continues a backfill the user started that was still running at shutdown.
        app.state.runtime.subtitle_backfill.resume_if_running()
    subscription_watch_poller.start()
    app_runtime: Runtime = app.state.runtime
    with database.session() as session:
        recover = [
            task.id
            for task in Repository(session).list_unfinished_task_runs()
            if library_checkpoint(session, task.id) is not None
        ]
    for task_id in recover:
        _start_library_worker(app_runtime, task_id)
    schedule_poller = asyncio.create_task(_poll_library_scans(app_runtime), name="mdc-library-schedules")
    tvbox_schedule = asyncio.create_task(app_runtime.tvbox.schedule(), name="mdc-tvbox-schedule")
    relay_index_stop = asyncio.Event()
    relay_index_worker = asyncio.create_task(
        app_runtime.strm_relay.maintain_index(relay_index_stop),
        name="mdc-strm-pick-index",
    )
    access_log = logging.getLogger("uvicorn.access")
    tvbox_log_filter = TvBoxFeedLogFilter()
    access_log.addFilter(tvbox_log_filter)
    # Avoid a second connection to a private in-memory database. Empty libraries
    # need no prefetch. Startup never waits for the projection to finish.
    with database.session() as session:
        populated = session.scalar(select(Work.id).limit(1)) is not None
    related_warmup = (
        asyncio.create_task(asyncio.to_thread(_prepare_related, app_runtime), name="mdc-related")
        if populated and database.engine.url.database not in (None, "", ":memory:")
        else None
    )
    try:
        yield
    finally:
        access_log.removeFilter(tvbox_log_filter)
        if related_warmup is not None:
            await related_warmup
        schedule_poller.cancel()
        tvbox_schedule.cancel()
        await asyncio.gather(schedule_poller, tvbox_schedule, return_exceptions=True)
        await app_runtime.tvbox.close()
        relay_index_stop.set()
        await asyncio.gather(relay_index_worker, return_exceptions=True)
        app_runtime.strm_relay.close()
        app_runtime.library_workers_stopping.set()
        await asyncio.gather(*app_runtime.library_workers.values())
        await app.state.runtime.subtitle_backfill.shutdown()
        await subscription_watch_poller.stop()
        await pan_poller.stop()
        await pan_service.aclose()
        await r18_provider.aclose()
        await asyncio.gather(client.aclose(), *(source.aclose() for source in provider_clients))


def _repair_legacy_local_catalog(
    database: Database,
    alias_rules: IdentityAliasRules,
) -> None:
    with database.session() as session:
        repo = Repository(session)
        # Read the repair set before changing any links. A linked work only
        # matters for assets without a code, and only two of its fields are needed.
        repair_assets = session.execute(
            select(MediaAsset, Library)
            .join(Library, Library.id == MediaAsset.library_id)
            .outerjoin(Work, Work.id == MediaAsset.work_id)
            .where(
                MediaAsset.state != AssetState.IGNORED.value,
                func.json_extract(MediaAsset.hints, "$.code").is_(None),
                or_(
                    func.json_extract(MediaAsset.hints, "$.family") == ContentFamily.JAV.value,
                    and_(Work.family == ContentFamily.JAV.value, Work.primary_code.is_(None)),
                ),
            )
            .order_by(MediaAsset.created_at.desc())
        ).all()
        for asset, library in repair_assets:
            stored_hints = IdentityHints.model_validate(asset.hints)
            source_path = Path(stored_hints.file_path or asset.path)
            root = Path(library.root_path)
            hints = build_identity_hints(
                source_path,
                source_url=stored_hints.source_url,
                external_ids=stored_hints.external_ids,
                fingerprints=stored_hints.fingerprints,
                duration_seconds=stored_hints.duration_seconds,
                media_locator=stored_hints.media_locator,
                context_names=local_context_names(source_path, root),
                alias_rules=alias_rules,
                category=MediaCategory.OTHER,
            )
            was_identified = asset.work_id is not None
            repo.update_asset_hints(asset, hints)
            queued = repo.queue_local_candidate(
                asset,
                build_local_catalog_record(
                    library_id=library.id,
                    root=root,
                    path=source_path,
                    hints=hints,
                ),
            )
            if was_identified and queued:
                repo.accept_local_candidate(asset.id)


def _migrate_cached_artwork(database: Database, settings: Settings) -> None:
    with database.session() as session:
        repo = Repository(session)
        store = ArtworkStore(
            settings.data_dir / "artwork",
            None,
            max_bytes=settings.artwork_max_bytes,
        )
        candidates = (
            select(Work)
            .options(load_only(Work.id, Work.artwork, raiseload=True))
            .where(
                func.instr(Work.artwork, '"local_path"') > 0,
            )
        )
        for work in session.scalars(candidates.execution_options(yield_per=256)):
            local_paths = store.adopt_cached(work)
            if local_paths and any(
                isinstance(url := item.get("url"), str)
                and url in local_paths
                and item.get("local_path") != local_paths[url]
                for item in work.artwork
            ):
                repo.update_artwork_local_paths(work, local_paths)


app = FastAPI(title="Shadow MDC", version=__version__, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=4)


def runtime(request: Request) -> Runtime:
    value = request.app.state.runtime
    if not isinstance(value, Runtime):
        raise RuntimeError("application runtime is not initialized")
    return value


def repository(request: Request) -> Iterator[Repository]:
    with runtime(request).database.session() as session:
        yield Repository(session)


@app.middleware("http")
async def bind_tag_dictionary(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    started = monotonic()
    with use_registry(runtime(request).tag_dictionary.registry()):
        response = await call_next(request)
    elapsed = monotonic() - started
    route = request.scope.get("route")
    if elapsed >= 1 and isinstance(route, APIRoute):
        # Log the template only. Search text, work IDs and credentials stay out of the log.
        logger.warning(
            "Slow API response method=%s route=%s status=%s headers_ms=%.0f",
            request.method,
            route.path,
            response.status_code,
            elapsed * 1000,
        )
    return response


Repo = Annotated[Repository, Depends(repository)]


@app.get("/api/settings/identity-aliases", response_model=IdentityAliasRules)
def get_identity_aliases(request: Request) -> IdentityAliasRules:
    try:
        return runtime(request).alias_store.load()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.put("/api/settings/identity-aliases", response_model=IdentityAliasRules)
def update_identity_aliases(payload: IdentityAliasRules, request: Request) -> IdentityAliasRules:
    try:
        runtime(request).alias_store.save(payload)
    except OSError as exc:
        raise HTTPException(status_code=409, detail=f"cannot save identity alias rules: {exc}") from exc
    return payload


@app.get("/api/settings/filter-words", response_model=FilterWordsPayload)
def get_filter_words(request: Request) -> FilterWordsPayload:
    try:
        rules = runtime(request).filter_words_store.load()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return FilterWordsPayload(words=rules.words)


@app.put("/api/settings/filter-words", response_model=FilterWordsPayload)
def update_filter_words(payload: FilterWordsPayload, request: Request) -> FilterWordsPayload:
    try:
        saved = runtime(request).filter_words_store.save(FilterWords(words=payload.words))
    except OSError as exc:
        raise HTTPException(status_code=409, detail=f"cannot save filter words: {exc}") from exc
    return FilterWordsPayload(words=saved.words)


@app.post("/api/catalog/export", response_model=CatalogExportResultOut)
def export_catalog(payload: CatalogExportRequest, request: Request) -> CatalogExportResultOut:
    """Export a portable catalog bundle; optional incremental/since-last delta."""

    from pathlib import PurePosixPath

    app_runtime = runtime(request)
    target = PurePosixPath(payload.target_data_dir)
    if not target.is_absolute():
        raise HTTPException(status_code=422, detail="target_data_dir must be an absolute POSIX path")
    output = Path(payload.output)
    try:
        manifest = export_catalog_bundle(
            source_data_dir=app_runtime.settings.data_dir,
            source_database=(
                Path(app_runtime.settings.database_url.removeprefix("sqlite:///"))
                if app_runtime.settings.database_url.startswith("sqlite:///")
                else app_runtime.settings.data_dir / "shadow-mdc.db"
            ),
            output=output,
            target_data_dir=target,
            incremental=payload.incremental,
            since=payload.since,
            state_file=state_path(app_runtime.settings.data_dir),
            update_state=payload.update_state,
        )
    except (OSError, ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return CatalogExportResultOut(
        mode=manifest.mode,
        output=str(output),
        catalog_counts=dict(manifest.catalog_counts),
        omitted_runtime_counts=dict(manifest.omitted_runtime_counts),
        incremental=dict(manifest.incremental or {}),
    )


@app.post("/api/catalog/import", response_model=CatalogImportResultOut)
def import_catalog_from_path(
    payload: CatalogImportPathRequest,
    request: Request,
    repo: Repo,
) -> CatalogImportResultOut:
    """Merge-import a catalog bundle from a server-local path (never wipes libraries/runtime)."""

    runtime_state = runtime(request)
    bundle = Path(payload.path).expanduser()
    if not bundle.exists():
        raise HTTPException(status_code=404, detail=f"bundle path not found: {bundle}")
    try:
        result = import_catalog_bundle(
            bundle=bundle,
            data_dir=runtime_state.settings.data_dir,
            repo=repo,
            actor_store=runtime_state.non_jav_actor_store,
            actor_images_dir=runtime_state.settings.data_dir / "actor-images",
            artwork_dir=runtime_state.settings.data_dir / "artwork",
            request=CatalogImportRequest(
                dry_run=payload.dry_run,
                actors_only=payload.actors_only,
                works_only=payload.works_only,
                include_formal=payload.include_formal,
            ),
            actor_catalog_store=runtime_state.actor_store,
            alias_store=runtime_state.alias_store,
            filter_words_store=runtime_state.filter_words_store,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=409, detail=f"cannot import catalog: {exc}") from exc
    return CatalogImportResultOut.model_validate(result.model_dump())


@app.post("/api/catalog/import/upload", response_model=CatalogImportResultOut)
async def import_catalog_upload(
    request: Request,
    repo: Repo,
    file: Annotated[UploadFile, File()],
    dry_run: bool = False,
    actors_only: bool = False,
    works_only: bool = False,
    include_formal: bool = True,
) -> CatalogImportResultOut:
    """Upload a .zip/.tar.gz catalog bundle and merge-import it."""

    runtime_state = runtime(request)
    filename = Path(file.filename or "bundle.zip").name
    path_name = Path(filename)
    if len(path_name.suffixes) >= 2:
        suffix = "".join(path_name.suffixes[-2:]).lower()
    else:
        suffix = path_name.suffix.lower()
    if suffix not in {".tar.gz", ".tgz"} and path_name.suffix.lower() != ".zip":
        raise HTTPException(status_code=400, detail="upload must be a .zip or .tar.gz catalog bundle")
    with tempfile.TemporaryDirectory(prefix="shadow-mdc-upload-") as temporary:
        target = Path(temporary) / filename
        target.write_bytes(await file.read())
        try:
            result = import_catalog_bundle(
                bundle=target,
                data_dir=runtime_state.settings.data_dir,
                repo=repo,
                actor_store=runtime_state.non_jav_actor_store,
                actor_images_dir=runtime_state.settings.data_dir / "actor-images",
                artwork_dir=runtime_state.settings.data_dir / "artwork",
                request=CatalogImportRequest(
                    dry_run=dry_run,
                    actors_only=actors_only,
                    works_only=works_only,
                    include_formal=include_formal,
                ),
                actor_catalog_store=runtime_state.actor_store,
                alias_store=runtime_state.alias_store,
                filter_words_store=runtime_state.filter_words_store,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=409, detail=f"cannot import catalog: {exc}") from exc
    return CatalogImportResultOut.model_validate(result.model_dump())


@app.get("/healthz", response_model=HealthOut)
@app.get("/api/health", response_model=HealthOut)
def health() -> HealthOut:
    return HealthOut(version=__version__)


@app.get("/readyz", response_model=HealthOut, responses={503: {"description": "Catalog unavailable"}})
def readiness(request: Request) -> HealthOut:
    """Verify that the library can be queried, including when it has no works."""
    try:
        with runtime(request).database.engine.connect() as connection:
            connection.execute(select(Work.id).limit(1)).first()
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Catalog unavailable") from exc
    return health()


@app.get("/api/pan/status")
def get_pan_status(request: Request) -> dict[str, object]:
    """115 connection status: configured/available and offline/strm hints."""

    try:
        return runtime(request).pan_service.status()
    except Exception:
        return pan_status()


@app.post("/api/pan/credentials")
def pan_import_credentials(payload: PanCredentialsImportRequest, request: Request) -> dict[str, object]:
    try:
        return runtime(request).pan_service.import_tokens(
            payload.access_token,
            payload.refresh_token,
            expires_in=payload.expires_in,
            user_id=payload.user_id,
            user_name=payload.user_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/pan/login", response_model=PanLoginOut)
async def pan_login(request: Request) -> PanLoginOut:
    result = await runtime(request).pan_service.start_login()
    return PanLoginOut(id=result["id"], qr_code=result["qr_code"])


@app.get("/api/pan/login/{login_id}", response_model=PanLoginStatusOut)
async def pan_login_status(login_id: str, request: Request) -> PanLoginStatusOut:
    result = await runtime(request).pan_service.login_status(login_id)
    return PanLoginStatusOut(state=str(result.get("state") or "waiting"), error=result.get("error"))  # type: ignore[arg-type]


@app.get("/api/pan/account")
def pan_account(request: Request) -> dict[str, object]:
    return runtime(request).pan_service.account()


@app.delete("/api/pan/account", status_code=204)
def pan_disconnect(request: Request) -> Response:
    runtime(request).pan_service.disconnect()
    return Response(status_code=204)


@app.get("/api/pan/files")
async def pan_files(
    request: Request,
    directory_id: str = "0",
    page: int = Query(1, ge=1),
) -> dict[str, object]:
    pan = runtime(request).pan_service
    if not pan.open115_connected() and pan.backend() == "openlist":
        raise HTTPException(status_code=400, detail="OpenList mode: use /api/pan/openlist/files?path=")
    if not pan.status().get("connected"):
        raise HTTPException(status_code=400, detail="115 not connected")
    try:
        return await pan.read_after_check(lambda: pan.get_client().list_directory(directory_id, page=page))
    except SourceChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PanNotConfiguredError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PanApiError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.put("/api/pan/directory")
def pan_set_directory(payload: PanDirectoryRequest, request: Request) -> dict[str, object]:
    settings = runtime(request).pan_service.set_directory(payload.id)
    return {"id": settings.offline_directory_id}


def _pan_settings_payload(app_runtime: Runtime) -> PanSettingsPayload:
    service = app_runtime.pan_service
    cfg = service.config_store.load()
    errors = app_runtime.pan_poller.config_problems(cfg) if cfg.strm_enabled else []
    return PanSettingsPayload.model_validate({**service.settings_status(), "strm_config_errors": errors})


@app.get("/api/pan/settings", response_model=PanSettingsPayload)
def pan_get_settings(request: Request) -> PanSettingsPayload:
    return _pan_settings_payload(runtime(request))


_STRM_LOCATOR_KEYS = (
    "strm_mode",
    "strm_public_base_url",
    "strm_token",
    "strm_url_prefix",
    "openlist_base_url",
    "openlist_strm_base_url",
    "openlist_strm_sign",
)
logger = logging.getLogger(__name__)
_BACKGROUND_TASKS: set[asyncio.Task[object]] = set()


def _spawn(coro: Coroutine[object, None, object], name: str) -> None:
    task = asyncio.create_task(coro, name=name)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


@app.put("/api/pan/settings", response_model=PanSettingsPayload)
async def pan_put_settings(payload: PanSettingsUpdatePayload, request: Request) -> PanSettingsPayload:
    app_runtime = runtime(request)
    service = app_runtime.pan_service
    before = service.config_store.load()
    try:
        saved = service.save_settings(payload.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    changed = any(getattr(before, key) != getattr(saved, key) for key in _STRM_LOCATOR_KEYS)
    root_changed = _strm_root_key(before.strm_output_root) != _strm_root_key(saved.strm_output_root)
    layout_changed = (before.strm_layout_template or "").strip() != (saved.strm_layout_template or "").strip()
    if (changed or root_changed or layout_changed) and app_runtime.pan_poller.config_problems(saved):
        # Half-configured: never migrate / rewrite the library. The problems are
        # returned in strm_config_errors for the UI; nothing on disk is touched.
        pass
    elif root_changed and saved.strm_output_root:
        # Export directory moved: relocate managed folders, then rewrite bodies
        # (covers a simultaneous token / URL change too).
        _spawn(
            app_runtime.pan_poller.migrate_root(before.strm_output_root, before),
            "shadow-mdc-strm-migrate",
        )
    elif layout_changed and saved.strm_output_root:
        # Template change (e.g. flat → {studio}/{code}): move managed folders.
        _spawn(_apply_strm_layout(app_runtime, before, rewrite=changed), "shadow-mdc-strm-rematerialize")
    elif changed and saved.strm_output_root:
        # Token / public URL / mode rotation: rewrite existing .strm in place (no re-export).
        _spawn(app_runtime.pan_poller.rewrite(before), "shadow-mdc-strm-rewrite")
    return _pan_settings_payload(app_runtime)


async def _apply_strm_layout(app_runtime: Runtime, previous: PanSettings, *, rewrite: bool) -> None:
    await app_runtime.pan_poller.rematerialize(previous)
    if rewrite:
        await app_runtime.pan_poller.rewrite(previous)


def _strm_root_key(value: str | None) -> str | None:
    if not value or not value.strip():
        return None
    return value.strip().rstrip("/\\") or value.strip()


@app.get("/api/pan/strm/status")
def pan_strm_status(request: Request) -> dict[str, object]:
    poller = runtime(request).pan_poller
    notifier = poller.notifier
    last = notifier.last_result
    return {
        "running": poller.maintenance.running,
        "last_rewrite_at": poller.maintenance.last_rewrite_at,
        "last_rewrite": poller.maintenance.last_rewrite,
        "last_reconcile_at": poller.maintenance.last_reconcile_at,
        "last_reconcile": poller.maintenance.last_reconcile,
        "last_migrate_at": poller.maintenance.last_migrate_at,
        "last_migrate": poller.maintenance.last_migrate,
        "last_rematerialize_at": poller.maintenance.last_rematerialize_at,
        "last_rematerialize": poller.maintenance.last_rematerialize,
        "config_errors": poller.config_problems(),
        "last_config_error": poller.maintenance.last_config_error,
        "emby_pending": len(notifier.pending),
        "emby_unassigned": notifier.unassigned_count,
        "emby_unassigned_notice": notifier.unassigned_notice,
        "rate_limit": {name: shared_gate(name).snapshot() for name in ("115", "openlist")},
        "emby_last": None
        if last is None
        else {"attempted": last.attempted, "ok": last.ok, "sent": last.sent, "detail": last.detail},
    }


@app.post("/api/pan/strm/rewrite")
async def pan_strm_rewrite(request: Request) -> dict[str, object]:
    try:
        result = await runtime(request).pan_poller.rewrite()
    except StrmConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "scanned": result.scanned,
        "rewritten": len(result.rewritten),
        "skipped": result.skipped,
        "skipped_paths": [str(path) for path in result.skipped_paths[:50]],
    }


@app.post("/api/pan/strm/migrate", status_code=202)
async def pan_strm_migrate(payload: StrmMigrateRequest, request: Request) -> dict[str, object]:
    """Move managed exports from ``old_root`` into the configured export root, then rewrite."""

    poller = runtime(request).pan_poller
    if poller.maintenance.running:
        return {"started": False, "running": poller.maintenance.running}
    problems = poller.config_problems()
    if problems:
        raise HTTPException(status_code=400, detail=str(StrmConfigError(problems)))
    _spawn(poller.migrate_root(payload.old_root), "shadow-mdc-strm-migrate")
    return {"started": True}


@app.get("/api/pan/strm/notify/targets")
async def notification_targets(request: Request) -> NotificationReview:
    return runtime(request).pan_poller.notifier.review_targets()


@app.post("/api/pan/strm/notify/targets")
async def confirm_notification_target(
    payload: NotificationConfirmation,
    request: Request,
) -> NotificationReview:
    try:
        return await runtime(request).pan_poller.notifier.confirm_target(payload)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "通知队列写入失败。已保留原待办") from exc


@app.post("/api/pan/strm/notify/retry")
async def pan_strm_notify_retry(request: Request) -> dict[str, object]:
    """Retry pending Emby path notifications now (clears their backoff)."""

    return {"pending": runtime(request).pan_poller.notifier.retry_now()}


@app.post("/api/pan/strm/rematerialize", status_code=202)
async def pan_strm_rematerialize(request: Request) -> dict[str, object]:
    """Apply current strm_layout_template to managed export folders (Miyabi-style)."""

    poller = runtime(request).pan_poller
    if poller.maintenance.running:
        return {"started": False, "running": poller.maintenance.running}
    problems = poller.config_problems()
    if problems:
        raise HTTPException(status_code=400, detail=str(StrmConfigError(problems)))
    _spawn(poller.rematerialize(), "shadow-mdc-strm-rematerialize")
    return {"started": True}


@app.post("/api/pan/strm/reconcile", status_code=202)
async def pan_strm_reconcile(request: Request) -> dict[str, object]:
    poller = runtime(request).pan_poller
    if poller.maintenance.running:
        return {"started": False, "running": poller.maintenance.running}
    _spawn(poller.reconcile(), "shadow-mdc-strm-reconcile")
    return {"started": True}


_STRM_PLAY_PREFIX = "/api/strm/play"


@app.get(_STRM_PLAY_PREFIX + "/{file_id}")
@app.head(_STRM_PLAY_PREFIX + "/{file_id}")
async def strm_play(
    file_id: str,
    request: Request,
    token: str | None = Query(None, max_length=256),
) -> Response:
    """Redirect with the player's UA, or stream with the UA used to issue the link."""

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", file_id):
        raise HTTPException(status_code=400, detail="invalid file id")
    app_runtime = runtime(request)
    cfg = app_runtime.pan_service.config_store.load()
    if not token_ok(cfg.strm_token, token):
        raise HTTPException(status_code=403, detail="invalid strm token")
    relay = app_runtime.strm_relay
    user_agent = request.headers.get("user-agent", "").strip()
    try:
        # Pin the same effective UA for both issuing and consuming a signed link.
        effective_ua = relay.effective_user_agent(user_agent)
        target = await relay.resolve(file_id, effective_ua)
    except RelayError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    if user_agent:
        return Response(
            status_code=302,
            headers={
                "Location": target.url,
                "Cache-Control": "no-store",
                "X-Shadow-Strm-Source": target.source,
            },
        )
    issued = relay.streams.issue(
        file_id,
        target.url,
        "",
        {"User-Agent": effective_ua},
        allow_http=True,
        prefix=_STRM_PLAY_PREFIX,
    )
    key, resource = issued.rsplit("/", 2)[-2:]
    try:
        response = await _strm_stream_response(request, key, resource, manifest_prefix=f"{key}/")
        if response.media_type != HLS:
            relay.streams.sessions.pop(key, None)
        response.headers["X-Shadow-Strm-Source"] = target.source
        return response
    except BaseException:
        relay.streams.sessions.pop(key, None)
        raise


@app.get(_STRM_PLAY_PREFIX + "/{key}/{resource}")
@app.head(_STRM_PLAY_PREFIX + "/{key}/{resource}")
async def strm_play_resource(key: str, resource: str, request: Request) -> Response:
    return await _strm_stream_response(request, key, resource)


async def _strm_stream_response(
    request: Request,
    key: str,
    resource: str,
    *,
    manifest_prefix: str = "",
) -> Response:
    streams = runtime(request).strm_relay.streams
    try:
        session = streams.lookup(key, _STRM_PLAY_PREFIX)
        return await streams.response(
            session,
            resource,
            request.headers.get("range"),
            method=request.method,
            manifest_prefix=manifest_prefix,
            timeout=20,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="playback resource unavailable") from exc
    except (httpx.TimeoutException, TimeoutError) as exc:
        raise HTTPException(status_code=504, detail="115 playback timed out") from exc
    except (httpx.HTTPStatusError, httpx.RequestError, TvBoxError, OSError) as exc:
        raise HTTPException(status_code=502, detail="115 playback unavailable") from exc


@app.post("/api/pan/openlist/credentials", response_model=OpenListCredentialsOut)
def pan_openlist_set_credentials(
    payload: OpenListCredentialsRequest, request: Request
) -> OpenListCredentialsOut:
    """Write-only OpenList secrets (API token, or username/password for /api/auth/login)."""

    status = runtime(request).pan_service.set_openlist_credentials(
        token=payload.token, username=payload.username, password=payload.password
    )
    return OpenListCredentialsOut.model_validate(status)


@app.delete("/api/pan/openlist/credentials", status_code=204)
def pan_openlist_clear_credentials(request: Request) -> Response:
    runtime(request).pan_service.clear_openlist_credentials()
    return Response(status_code=204)


@app.post("/api/pan/openlist/test", response_model=OpenListTestOut)
async def pan_openlist_test(request: Request) -> OpenListTestOut:
    """Test connection: GET /api/me, offline tools, and list the configured target path."""

    result = await runtime(request).pan_service.openlist.test_connection()
    return OpenListTestOut.model_validate(result)


@app.get("/api/pan/openlist/files")
async def pan_openlist_files(
    request: Request,
    path: str = Query("/", max_length=2048),
    page: int = Query(1, ge=1),
) -> dict[str, object]:
    """Browse OpenList directories (to pick the offline target path)."""

    pan = runtime(request).pan_service
    if not pan.openlist_configured():
        raise HTTPException(status_code=400, detail="OpenList not configured")
    try:
        entries, total = await pan.read_after_check(
            lambda: pan.openlist.client().list_dir(path or "/", page=page, per_page=100)
        )
    except SourceChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PanNotConfiguredError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OpenListApiError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "path": path or "/",
        "page": page,
        "total": total,
        "items": [
            {"name": entry.name, "path": entry.path, "is_directory": entry.is_dir, "size": entry.size}
            for entry in entries
        ],
    }


@app.get("/api/strm/openlist/{remote_path:path}")
@app.head("/api/strm/openlist/{remote_path:path}")
async def strm_openlist_play(
    remote_path: str,
    request: Request,
    repo: Repo,
    token: str | None = Query(None, max_length=256),
) -> Response:
    """Relay for OpenList-backed .strm files → 302 to the OpenList /d link (sign when enabled).

    Hardening (TgtoDrive 302 idea, OpenList /d implementation):
    * normalize path (collapse ``//``, reject ``..``)
    * allow paths under the default target and exact files exported by other offline tasks
    * signed links: missing file → 404; other OpenList errors → 502
    * ``Cache-Control: no-store`` so players always re-resolve fresh CDN URLs
    """

    app_runtime = runtime(request)
    pan = app_runtime.pan_service
    cfg = pan.config_store.load()
    if not token_ok(cfg.strm_token, token):
        raise HTTPException(status_code=403, detail="invalid strm token")
    try:
        path = normalize_openlist_path("/" + remote_path.lstrip("/"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not path:
        raise HTTPException(status_code=400, detail="invalid path")
    root = cfg.openlist_offline_path
    if not root or not path_within(path, root):
        export_root = Path(cfg.strm_output_root).resolve() if cfg.strm_output_root else None
        allowed = False
        if export_root is not None:
            candidates = repo.openlist_export_candidates(path)
            repo._session.commit()
            for candidate in candidates:
                directory = Path(candidate).parent.resolve()
                if directory.is_relative_to(export_root) and any(
                    entry.file_id == path for entry in read_sidecar(directory)
                ):
                    allowed = True
                    break
        if not allowed:
            raise HTTPException(status_code=404, detail="path outside the OpenList offline target")
    base = cfg.openlist_strm_base_url or cfg.openlist_base_url
    if not base:
        raise HTTPException(status_code=503, detail="OpenList not configured")
    sign: str | None = None
    if cfg.openlist_strm_sign:
        try:
            sign = await pan.read_after_check(lambda: pan.openlist.sign_for(path))
        except SourceChangedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PanNotConfiguredError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except OpenListApiError as exc:
            detail = str(exc)
            status = 404 if looks_like_not_found(detail) else 502
            raise HTTPException(status_code=status, detail=f"OpenList lookup failed: {detail}") from exc
    return Response(
        status_code=302,
        headers={
            "Location": build_openlist_d_url(base, path, sign),
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "X-Shadow-Strm-Source": "openlist",
            "X-Shadow-Strm-Mode": "openlist-d",
        },
    )


@app.get("/api/pan/pipeline")
def pan_pipeline_status(request: Request, repo: Repo) -> dict[str, object]:
    """End-to-end status: offline → STRM → NFO → Emby (TgtoDrive看板 idea, OpenList stack)."""

    app_runtime = runtime(request)
    media = app_runtime.media_server_store.load()
    watch = app_runtime.subscription_watch_poller.service.status()
    return build_pipeline_status(
        pan=app_runtime.pan_service,
        poller=app_runtime.pan_poller,
        repo=repo,
        media_settings=media,
        subscription_status=watch,
    )


def _pan_offline_out(task: object) -> PanOfflineTaskOut:
    projection = project_offline(task)  # type: ignore[arg-type]
    payload = PanOfflineTaskOut.model_validate(task).model_dump()
    payload.update(
        {
            "download_state": projection.download_state or None,
            "attempt_count": projection.attempt_count,
            "switch_reason": projection.switch_reason,
            "can_cancel": projection.can_cancel,
            "can_switch": projection.can_switch,
        }
    )
    return PanOfflineTaskOut.model_validate(payload)


@app.post("/api/pan/offline/intake", response_model=PanOfflineTaskOut, status_code=202)
async def pan_offline_intake(
    payload: OfflineIntakeRequest, request: Request, repo: Repo
) -> PanOfflineTaskOut:
    """Enqueue a magnet / http(s) share URL for OpenList|115 offline (optional work bind).

    Mirrors TgtoDrive's "paste share link → transfer" intake without a Telegram bot:
    resolve ``work_id`` or ``code`` to a catalog Work, then reuse the shared offline
    enqueue path (poller still auto-exports STRM + NFO on completion).
    """

    app_runtime = runtime(request)
    work_id = (payload.work_id or "").strip() or None
    code = (payload.code or "").strip() or None
    if work_id:
        work = repo.get_work(work_id)
        if work is None:
            raise HTTPException(status_code=404, detail="work not found")
    elif code:
        work = repo.find_work_by_code(code)
        if work is None:
            raise HTTPException(status_code=404, detail=f"no work with code {code}")
        work_id = work.id
    else:
        raise HTTPException(status_code=400, detail="work_id or code required")
    try:
        result = await enqueue_work_offline(
            repo, app_runtime.pan_service, work_id, url=payload.url, directory_id=payload.directory_id
        )
    except OfflineEnqueueError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    if app_runtime.task_events is not None:
        app_runtime.task_events.notify()
    return _pan_offline_out(result.task)


@app.get("/api/pan/subscription-watch/status", response_model=SubscriptionWatchStatusOut)
def pan_subscription_watch_status(request: Request) -> SubscriptionWatchStatusOut:
    status = runtime(request).subscription_watch_poller.service.status()
    return SubscriptionWatchStatusOut.model_validate(status.model_dump())


@app.post("/api/pan/subscription-watch/run", response_model=SubscriptionWatchStatusOut)
async def pan_subscription_watch_run(request: Request) -> SubscriptionWatchStatusOut:
    """Manual tick for smoke tests / Settings run-once."""

    status = await runtime(request).subscription_watch_poller.service.run_once()
    return SubscriptionWatchStatusOut.model_validate(status.model_dump())


@app.get("/api/pan/offline/tasks", response_model=list[PanOfflineTaskOut])
def pan_offline_tasks(repo: Repo, limit: int = Query(50, ge=1, le=200)) -> list[PanOfflineTaskOut]:
    return [_pan_offline_out(item) for item in repo.list_pan_offline_tasks(limit=limit)]


@app.post("/api/pan/offline/tasks/{task_id}/cancel", response_model=PanOfflineTaskOut)
async def pan_offline_cancel(task_id: str, request: Request) -> PanOfflineTaskOut:
    app_runtime = runtime(request)
    try:
        result = await app_runtime.pan_poller.recovery.request_cancel(task_id)
    except OfflineControlError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    if app_runtime.task_events is not None:
        app_runtime.task_events.notify()
    return _pan_offline_out(result.task)


@app.post("/api/pan/offline/tasks/{task_id}/next", response_model=PanOfflineTaskOut)
async def pan_offline_next(task_id: str, request: Request) -> PanOfflineTaskOut:
    app_runtime = runtime(request)
    try:
        result = await app_runtime.pan_poller.recovery.request_next(task_id)
    except OfflineControlError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    if app_runtime.task_events is not None:
        app_runtime.task_events.notify()
    return _pan_offline_out(result.task)


@app.post("/api/works/{work_id}/offline", response_model=PanOfflineTaskOut, status_code=202)
async def submit_work_offline(
    work_id: str,
    payload: WorkOfflineRequest,
    request: Request,
    repo: Repo,
) -> PanOfflineTaskOut:
    app_runtime = runtime(request)
    try:
        result = await enqueue_work_offline(
            repo,
            app_runtime.pan_service,
            work_id,
            magnet_id=payload.magnet_id,
            url=payload.url,
            directory_id=payload.directory_id,
            auto_select=True,
        )
    except OfflineEnqueueError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    app_runtime.task_events.notify()
    return _pan_offline_out(result.task)


@app.get("/api/works/{work_id}/offline", response_model=list[PanOfflineTaskOut])
def list_work_offline(work_id: str, repo: Repo) -> list[PanOfflineTaskOut]:
    if repo.get_work(work_id) is None:
        raise HTTPException(status_code=404, detail="work not found")
    return [_pan_offline_out(item) for item in repo.list_pan_offline_tasks(work_id=work_id, limit=100)]


@app.get("/api/library-prefs", response_model=LibraryPrefsOut)
def get_library_prefs(request: Request) -> LibraryPrefsOut:
    prefs = runtime(request).library_prefs_store.load()
    return LibraryPrefsOut.model_validate(prefs, from_attributes=True)


@app.put("/api/library-prefs/want-list", response_model=LibraryPrefsOut)
def put_want_list(payload: WantListEdit, request: Request, repo: Repo) -> LibraryPrefsOut:
    if payload.wanted and repo._session.scalar(select(Work.id).where(Work.id == payload.work_id)) is None:
        raise HTTPException(404, "work not found")
    prefs = runtime(request).library_prefs_store.set_want(payload.work_id, payload.wanted)
    return LibraryPrefsOut.model_validate(prefs, from_attributes=True)


@app.put("/api/library-prefs/actor-tags", response_model=LibraryPrefsOut)
def put_actor_tags(payload: ActorTagsEdit, request: Request) -> LibraryPrefsOut:
    prefs = runtime(request).library_prefs_store.set_actor_tags(
        payload.actor_key,
        ActorTagState(
            favorite=payload.favorite,
            subscribe=payload.subscribe,
            blacklist=payload.blacklist,
        ),
    )
    return LibraryPrefsOut.model_validate(prefs, from_attributes=True)


@app.put("/api/library-prefs/subscriptions", response_model=LibraryPrefsOut)
def put_actor_subscription(payload: ActorSubscriptionEdit, request: Request, repo: Repo) -> LibraryPrefsOut:
    store = runtime(request).library_prefs_store
    subscription = ActorSubscription.model_validate(payload.model_dump())
    existing = next(
        (item for item in store.load().subscriptions if item.actor_key == subscription.actor_key),
        None,
    )
    if existing is None or not existing.cursor_initialized:
        # New subscription: initialise the cursor now so a debut work (or one
        # released just before subscribing) is not skipped by start_date.
        release_dates = repo.release_dates_for_actor(
            name=subscription.actor_name, actor_id=subscription.actor_key
        )
        subscription = initialize_subscription_cursor(subscription, release_dates)
    prefs = store.upsert_subscription(subscription)
    return LibraryPrefsOut.model_validate(prefs, from_attributes=True)


@app.delete("/api/library-prefs/subscriptions/{actor_key:path}", response_model=LibraryPrefsOut)
def delete_actor_subscription(actor_key: str, request: Request) -> LibraryPrefsOut:
    prefs = runtime(request).library_prefs_store.remove_subscription(actor_key)
    return LibraryPrefsOut.model_validate(prefs, from_attributes=True)


@app.patch("/api/library-prefs/queue/{item_id}", response_model=LibraryPrefsOut)
def patch_queue_item(item_id: str, payload: QueueItemStatusEdit, request: Request) -> LibraryPrefsOut:
    prefs = runtime(request).library_prefs_store.update_queue_item(item_id, payload.status)
    if prefs is None:
        raise HTTPException(404, "队列项已不存在。请刷新后重试")
    return LibraryPrefsOut.model_validate(prefs, from_attributes=True)


@app.post("/api/library-prefs/subscriptions/scan", response_model=SubscriptionScanOut)
def scan_actor_subscriptions(request: Request, repo: Repo) -> SubscriptionScanOut:
    """Scan subscribed actors for catalog works after start_date within max_cast.

    Date/cast cursor still decides eligibility; a durable per-subscription
    set of work IDs prevents re-queue after pruning or metadata changes.
    """

    before, after = scan_subscription_queue(runtime(request).library_prefs_store, repo)
    enabled = sum(item.enabled for item in before.subscriptions)
    return SubscriptionScanOut(
        scanned_subscriptions=enabled,
        queued=len({item.id for item in after.queue} - {item.id for item in before.queue}),
        skipped=len(before.subscriptions) - enabled,
        notes=[f"queue size {len(before.queue)} -> {len(after.queue)}"],
    )


def _playback_sites(app_runtime: Runtime) -> PlaybackSitesFile:
    """Load local (gitignored) play sites; never hardcode remote hosts in code."""
    path = app_runtime.settings.playback_sites_path
    return load_sites_from_settings(
        PlaybackSettings(sites_path=str(path) if path else None),
        data_dir=app_runtime.settings.data_dir,
    )


@app.get("/api/works/{work_id}/emby-link")
def work_emby_link(work_id: str, request: Request, repo: Repo) -> dict[str, str | None]:
    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(status_code=404, detail="work not found")
    settings = runtime(request).media_server_store.load()
    query = work.primary_code or work.title
    return {"url": build_media_server_deep_link(settings, query)}


_LOCAL_WEB_VIDEO = {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm"}


def _local_play_path(repo: Repository, asset: MediaAsset) -> Path | None:
    if not asset.visible:
        return None
    library = repo.get_library(asset.library_id)
    if library is None:
        return None
    return local_media_path(library.root_path, asset.path, _LOCAL_WEB_VIDEO)


def _local_play_sources(files: list[LocalMediaFile], work_id: str, code: str | None) -> list[PlaySourceOut]:
    assets = local_playback(files, code, _LOCAL_WEB_VIDEO)
    sources = []
    for asset in assets:
        url = f"/api/works/{work_id}/local/{asset.asset_id}"
        subtitle_url = f"{url}/subtitle.vtt"
        sources.append(
            PlaySourceOut(
                kind="local",
                label=asset.path.name,
                url=url,
                playable_in_app=True,
                version_id=asset.asset_id,
                source_id=asset.asset_id,
                mime_type=_LOCAL_WEB_VIDEO[asset.path.suffix.casefold()],
                subtitle_url=subtitle_url if asset.subtitles else None,
                subtitles=[track.public(f"{subtitle_url}?track={track.key}") for track in asset.subtitles],
            )
        )
    return sources


@app.get("/api/works/{work_id}/subtitle-search")
def work_subtitle_search(
    work_id: str,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    response: Response,
    repo: Repo,
) -> DialoguePage:
    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(404, "work not found")
    response.headers["Cache-Control"] = "private, no-store"
    return search_dialogue(repo, work, q, _LOCAL_WEB_VIDEO)


@app.get("/api/works/{work_id}/local/{asset_id}")
@app.head("/api/works/{work_id}/local/{asset_id}")
def work_local_video(
    work_id: str,
    asset_id: str,
    repo: Repo,
    revision: str | None = None,
    track: str | None = None,
    track_revision: str | None = None,
) -> FileResponse:
    asset = repo.get_asset(asset_id)
    path = _local_play_path(repo, asset) if asset is not None and asset.work_id == work_id else None
    if path is None:
        raise HTTPException(404, "local media is not available")
    if revision is not None and (asset is None or content_revision(asset) != revision):
        raise HTTPException(409, "本地文件已变化。请重新定位")
    if track_revision is not None:
        work = repo.get_work(work_id)
        if not work or not any(
            item.key == track and current_track_revision(item.path) == track_revision
            for item in local_subtitles(asset_id, path, find_subtitles(path, work.primary_code))
        ):
            raise HTTPException(409, "字幕已变化。请重新检索")
    return FileResponse(
        path,
        media_type=_LOCAL_WEB_VIDEO[path.suffix.casefold()],
        headers={"Cache-Control": "private, no-store"},
    )


@app.get("/api/works/{work_id}/local/{asset_id}/subtitle.vtt")
def work_local_subtitle(
    work_id: str,
    asset_id: str,
    repo: Repo,
    track: str | None = None,
    revision: str | None = None,
    track_revision: str | None = None,
) -> Response:
    asset = repo.get_asset(asset_id)
    work = repo.get_work(work_id)
    path = _local_play_path(repo, asset) if asset is not None and asset.work_id == work_id else None
    if path is None or work is None:
        raise HTTPException(404, "local media is not available")
    if revision is not None and (asset is None or content_revision(asset) != revision):
        raise HTTPException(409, "本地文件已变化。请重新定位")
    for item in local_subtitles(asset_id, path, find_subtitles(path, work.primary_code)):
        if track is not None and item.key != track:
            continue
        if track_revision is not None and current_track_revision(item.path) != track_revision:
            raise HTTPException(409, "字幕已变化。请重新检索")
        try:
            content = read_webvtt(item.path)
        except (OSError, ValueError):
            continue
        if track_revision is not None and current_track_revision(item.path) != track_revision:
            raise HTTPException(409, "字幕已变化。请重新检索")
        return Response(content, media_type="text/vtt", headers={"Cache-Control": "private, no-store"})
    raise HTTPException(404, "paired subtitle is not available")


@app.get("/api/works/{work_id}/play", response_model=PlayResolveOut)
async def work_play_resolve(
    work_id: str,
    request: Request,
    repo: Repo,
    local_only: bool = False,
) -> PlayResolveOut:
    """Resolve a work, optionally restricting playback to its own files for swipe preload."""

    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(status_code=404, detail="work not found")
    files = repo.playback_files(work.id)
    if local_only:
        sources = await asyncio.to_thread(_local_play_sources, files, work.id, work.primary_code)
        return PlayResolveOut(
            work_id=work.id,
            code=work.primary_code,
            sources=sources,
            chosen=sources[0] if sources else None,
        )
    app_runtime = runtime(request)
    media = app_runtime.media_server_store.load()
    sites = _playback_sites(app_runtime)
    result, local, available = await asyncio.gather(
        resolve_play(
            work_id=work.id,
            code=work.primary_code,
            title=work.title,
            media=media,
            sites=sites,
            client=app_runtime.http,
        ),
        asyncio.to_thread(_local_play_sources, files, work.id, work.primary_code),
        asyncio.to_thread(locations, app_runtime, work.id),
    )
    local = [source for source in local if any(loc.key == source.source_id for loc in available)]
    cloud = [loc for loc in available if loc.kind != "local"]
    if cloud:
        card = app_runtime.queue.issue("/api/swipe/v1", Group(work.id, work.title, cloud))
        local.extend(
            PlaySourceOut(
                kind="cloud",
                label="网盘 · " + loc.name,
                url=f"/api/swipe/v1/queue/file/{card.ticket}/{loc.key}",
                playable_in_app=True,
                version_id=loc.key,
                source_id=loc.key,
                mime_type=loc.mime,
            )
            for loc in cloud
        )
    chosen = result.chosen or result.preferred
    return PlayResolveOut(
        work_id=result.work_id,
        code=result.code,
        preferred=PlaySourceOut.model_validate(result.preferred.model_dump()) if result.preferred else None,
        chosen=PlaySourceOut.model_validate(chosen.model_dump()) if chosen else (local[0] if local else None),
        sources=[*local, *(PlaySourceOut.model_validate(s.model_dump()) for s in result.sources)],
        failures=[PlayProbeFailureOut.model_validate(f.model_dump()) for f in result.failures],
        emby_in_library=result.emby_in_library,
        sites_loaded=bool(sites.external_sites or sites.vod_providers),
        external_site_count=sum(1 for s in sites.external_sites if s.enabled),
        vod_provider_count=sum(1 for p in sites.vod_providers if p.enabled),
        resolve_ms=result.resolve_ms,
    )


@app.get("/api/works/{work_id}/player", response_class=HTMLResponse)
async def work_player_page(work_id: str, request: Request, repo: Repo) -> HTMLResponse:
    """In-app HLS player page for VOD m3u8 sources (external sites open in new tab)."""

    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(status_code=404, detail="work not found")
    app_runtime = runtime(request)
    media = app_runtime.media_server_store.load()
    sites = _playback_sites(app_runtime)
    result = await resolve_play(
        work_id=work.id,
        code=work.primary_code,
        title=work.title,
        media=media,
        sites=sites,
        client=app_runtime.http,
    )
    title = work.primary_code or work.title or work.id
    back = f"/#/works/{work.id}"
    html = render_player_page(title=title, back_href=back, sources=list(result.sources))
    return HTMLResponse(content=html)


@app.get("/api/providers", response_model=ProviderListOut)
def providers(request: Request) -> ProviderListOut:
    return ProviderListOut(providers=runtime(request).providers.descriptors())


@app.get("/api/tasks", response_model=list[TaskRunOut])
def list_task_runs(repo: Repo, limit: int = 100) -> list[TaskRunOut]:
    safe_limit = min(max(limit, 1), 500)
    return [TaskRunOut.model_validate(item) for item in repo.list_task_runs(limit=safe_limit)]


@app.get("/api/tasks/events")
async def task_events_stream(request: Request) -> StreamingResponse:
    """SSE task snapshots for TaskCenter (discover-inspired live progress)."""

    app_runtime = runtime(request)
    hub = app_runtime.task_events
    event = await hub.subscribe()

    def snapshot() -> str:
        with app_runtime.database.session() as session:
            rows = Repository(session).list_task_runs(limit=100)
            payload = [TaskRunOut.model_validate(item).model_dump(mode="json") for item in rows]
        return json.dumps(payload, ensure_ascii=False)

    async def event_generator() -> AsyncIterator[str]:
        try:
            async for kind in hub.changes(event, heartbeat_seconds=15.0):
                if await request.is_disconnected():
                    break
                if kind == "ping":
                    yield "event: ping\ndata: {}\n\n"
                    continue
                # Scans publish frequent progress; never serialize 100 rows on the event loop.
                yield f"event: tasks\ndata: {await asyncio.to_thread(snapshot)}\n\n"
        finally:
            await hub.unsubscribe(event)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/tasks/{task_id}", response_model=TaskRunOut)
def get_task_run(task_id: str, repo: Repo) -> TaskRunOut:
    task = repo.get_task_run(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return TaskRunOut.model_validate(task)


@app.post("/api/tasks/{task_id}/retry", response_model=TaskRunOut)
async def retry_task_run(task_id: str, request: Request, repo: Repo) -> TaskRunOut:
    task = repo.get_task_run(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    if task.finished_at is None:
        raise HTTPException(status_code=409, detail="task is still running")
    if task.kind in LIBRARY_TASK_KINDS:
        return await _retry_library_task(runtime(request), task)
    retry = repo.create_task_run(kind=f"retry:{task.kind}", scope=task.scope)
    repo.update_task_progress(
        retry,
        {
            "phase": "queued",
            "retried_from": task.id,
            "note": "Retry recorded; re-invoke the original scan/identify/organize endpoint to run work.",
        },
    )
    repo.finish_task_run(
        retry,
        status="succeeded",
        summary={
            "phase": "recorded",
            "retried_from": task.id,
            "original_kind": task.kind,
            "hint": (
                "Call the matching library action again to execute; this endpoint creates an audit trail."
            ),
        },
    )
    runtime(request).task_events.notify()
    return TaskRunOut.model_validate(retry)


@app.post("/api/tasks/{task_id}/resume", response_model=TaskResumeOut)
async def resume_task_run(
    task_id: str,
    request: Request,
    repo: Repo,
    payload: TaskResumeRequest | None = None,
) -> TaskResumeOut:
    """Continue an interrupted scan / identify / subtitle backfill from where it stopped."""

    task = repo.get_task_run(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    if task.finished_at is None:
        raise HTTPException(status_code=409, detail="task is still running")
    if not is_resumable_kind(task.kind):
        raise HTTPException(status_code=422, detail=f"task kind {task.kind} cannot be resumed")
    options = payload or TaskResumeRequest()
    if task.kind == "subtitles:backfill":
        backfill = runtime(request).subtitle_backfill
        status = backfill.status()
        try:
            backfill.start(
                Path(status.root or task.scope), limit=status.limit, dry_run=status.dry_run, restart=False
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return TaskResumeOut(
            resumed_from=task.id, kind=task.kind, result=backfill.status().model_dump(mode="json")
        )
    if task.summary.get("background"):
        queued = await _retry_library_task(runtime(request), task, resume=True)
        return TaskResumeOut(resumed_from=task.id, kind=task.kind, result=queued.model_dump(mode="json"))
    library = next(
        (item for item in repo.list_libraries() if item.root_path == task.scope),
        None,
    )
    if library is None:
        raise HTTPException(status_code=404, detail="library for this task no longer exists")
    if task.kind == "scan":
        scan_result = scan_library(library.id, request, repo, ScanRequest(only_new=True))
        return TaskResumeOut(resumed_from=task.id, kind=task.kind, result=scan_result.model_dump(mode="json"))
    identify_result = await identify_library(
        library.id,
        BulkIdentifyRequest(limit=options.limit, continue_failed=True, skip_identified=True),
        request,
        repo,
    )
    return TaskResumeOut(resumed_from=task.id, kind=task.kind, result=identify_result.model_dump(mode="json"))


def _backfill_job(request: Request) -> SubtitleBackfillJob:
    app_runtime = runtime(request)
    if not app_runtime.settings.subtitlecat_enabled:
        raise HTTPException(
            status_code=409, detail="SubtitleCat is disabled (SHADOW_MDC_SUBTITLECAT_ENABLED)"
        )
    return app_runtime.subtitle_backfill


@app.get("/api/subtitles/backfill", response_model=BackfillStatus)
def subtitle_backfill_status(request: Request) -> BackfillStatus:
    return runtime(request).subtitle_backfill.status()


@app.post("/api/subtitles/backfill", response_model=BackfillStatus)
async def subtitle_backfill_start(payload: SubtitleBackfillRequest, request: Request) -> BackfillStatus:
    """Start or resume the rate-limited subtitle backfill over the STRM library."""

    job = _backfill_job(request)
    root_text = payload.root or runtime(request).pan_service.config_store.load().strm_output_root
    if not root_text:
        raise HTTPException(status_code=422, detail="no STRM root configured; pass root")
    try:
        return job.start(
            Path(root_text), limit=payload.limit, dry_run=payload.dry_run, restart=payload.restart
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/subtitles/backfill/stop", response_model=BackfillStatus)
async def subtitle_backfill_stop(request: Request) -> BackfillStatus:
    return await runtime(request).subtitle_backfill.stop()


_organize_undo_lock = Lock()


def _journal_out(record: OrganizeJournalRecord) -> OrganizeJournalOut:
    entries = [JournalEntry.model_validate(item) for item in record.entries or []]
    return OrganizeJournalOut(
        id=record.id,
        task_id=record.task_id,
        library_id=record.library_id,
        mode=record.mode,
        created_at=record.created_at,
        undone_at=record.undone_at,
        entry_count=len(entries),
        entries=entries,
        undo_summary={key: value for key, value in (record.undo_summary or {}).items() if key != "report"},
    )


@app.get("/api/organize/journals", response_model=list[OrganizeJournalOut])
def list_organize_journals(
    repo: Repo, limit: int = Query(default=20, ge=1, le=200)
) -> list[OrganizeJournalOut]:
    return [_journal_out(record) for record in repo.list_organize_journals(limit)]


@app.get("/api/organize/runs/{task_id}/journal", response_model=OrganizeJournalOut)
def get_organize_journal(task_id: str, repo: Repo) -> OrganizeJournalOut:
    record = repo.get_organize_journal_for_task(task_id) or repo.get_organize_journal(task_id)
    if record is None:
        raise HTTPException(status_code=404, detail="no undo journal for this organize run")
    return _journal_out(record)


@app.post("/api/organize/runs/{task_id}/undo", response_model=UndoReport)
def undo_organize_run(
    task_id: str,
    request: Request,
    payload: OrganizeUndoRequest | None = None,
) -> UndoReport:
    """Preview or reverse an organize run, replaying the saved result on retry."""

    options = payload or OrganizeUndoRequest()
    state = runtime(request)
    # Keep the lock through commit so concurrent retries can read the first result.
    with _organize_undo_lock, state.database.session() as session:
        repo = Repository(session)
        record = repo.get_organize_journal_for_task(task_id) or repo.get_organize_journal(task_id)
        if record is None:
            raise HTTPException(status_code=404, detail="no undo journal for this organize run")
        if record.undone_at is not None and not options.dry_run:
            summary = record.undo_summary or {}
            saved = summary.get("report")
            if saved is not None:
                return UndoReport.model_validate(saved)
            # Older runs saved only the three counters.
            return UndoReport.model_validate({"dry_run": False, **summary})
        entries = [JournalEntry.model_validate(item) for item in record.entries or []]
        report = undo_entries(entries, dry_run=options.dry_run)
        if options.dry_run:
            return report
        for asset_id, original in report.restored_assets.items():
            asset = repo.get_asset(asset_id)
            if asset is not None and original:
                repo.update_asset_path(asset, original)
        record.undone_at = utc_now()
        counts = {"done": report.done, "skipped": report.skipped, "errors": report.errors}
        record.undo_summary = {**counts, "report": report.model_dump(mode="json")}
        undo_task = repo.create_task_run(kind="organize:undo", scope=record.task_id)
        repo.finish_task_run(
            undo_task,
            status="succeeded" if report.errors == 0 and report.skipped == 0 else "partial",
            summary={"journal_id": record.id, **counts},
        )
    _invalidate_library_caches(state.response_cache)
    return report


@app.post("/api/tasks/{task_id}/cancel", response_model=TaskRunOut)
def cancel_task_run(task_id: str, request: Request, repo: Repo) -> TaskRunOut:
    task = repo.get_task_run(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    try:
        repo.request_task_cancel(task)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    runtime(request).task_events.notify()
    return TaskRunOut.model_validate(task)


def _discover_item_out(item: DiscoverItem) -> DiscoverItemOut:
    return DiscoverItemOut.model_validate(item.model_dump(mode="json"))


def _magnet_out(item: MagnetLink | object) -> MagnetLinkOut:
    if isinstance(item, MagnetLink):
        return MagnetLinkOut.model_validate(item.model_dump(mode="json"))
    return MagnetLinkOut.model_validate(item)


@app.get("/api/discover/browse", response_model=DiscoverPageOut)
async def discover_browse(
    request: Request,
    repo: Repo,
    provider: str = "javdb",
    list: DiscoverList = "latest",
    page: int = 1,
) -> DiscoverPageOut:
    """Browse remote rankings/lists. Discover ≠ library — does not write Works."""

    try:
        page_data = await runtime(request).discover.browse(
            repo,
            provider=provider,
            list_name=list,
            page=page,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"discover browse failed: {exc}") from exc
    return DiscoverPageOut(
        provider=page_data.provider,
        list_name=page_data.list,
        query=page_data.query,
        page=page_data.page,
        items=[_discover_item_out(item) for item in page_data.items],
    )


@app.get("/api/discover/search", response_model=DiscoverPageOut)
async def discover_search(
    request: Request,
    repo: Repo,
    q: str,
    provider: str = "javdb",
    page: int = 1,
) -> DiscoverPageOut:
    try:
        page_data = await runtime(request).discover.search(repo, query=q, provider=provider, page=page)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"discover search failed: {exc}") from exc
    return DiscoverPageOut(
        provider=page_data.provider,
        list_name=page_data.list,
        query=page_data.query,
        page=page_data.page,
        items=[_discover_item_out(item) for item in page_data.items],
    )


@app.get("/api/discover/multi-search", response_model=MultiSiteSearchOut)
async def discover_multi_search(
    request: Request,
    repo: Repo,
    q: str,
    include_magnets: bool = True,
) -> MultiSiteSearchOut:
    """Multi-provider 番号/text search with optional per-source magnet lists."""

    try:
        result = await runtime(request).discover.multi_site_search(
            repo, query=q, include_magnets=include_magnets
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"multi-site search failed: {exc}") from exc
    return MultiSiteSearchOut(
        query=result.query,
        code=result.code,
        failures=list(result.failures),
        hits=[
            ProviderSearchHitOut(
                provider=hit.provider,
                item=_discover_item_out(hit.item),
                magnets=[_magnet_out(m) for m in hit.magnets],
                magnets_error=hit.magnets_error,
            )
            for hit in result.hits
        ],
    )


@app.post("/api/discover/seed", response_model=DiscoverSeedOut)
async def discover_seed(
    payload: DiscoverSeedRequest,
    request: Request,
    repo: Repo,
) -> DiscoverSeedOut:
    """Optional curated Work seed from remote metadata — still not library media."""

    app_runtime = runtime(request)
    try:
        result = await app_runtime.discover.seed(
            repo,
            provider=payload.provider,
            external_id=payload.external_id,
            source_url=payload.source_url,
            code=payload.code,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"discover seed failed: {exc}") from exc
    # Ensure bilingual title/plot when translation is enabled (same field set as lookup/refresh).
    work = repo.get_work(result.work_id)
    if work is not None:
        await app_runtime.translator.translate_work(repo, work)
        await _ensure_artwork_cached(work, app_runtime, repo)
    _invalidate_library_caches(app_runtime.response_cache)
    if payload.auto_offline and work is not None:
        _spawn(
            _discover_seed_auto_offline(app_runtime, work.id),
            f"shadow-mdc-seed-offline-{work.id}",
        )
    return DiscoverSeedOut.model_validate(result.model_dump())


async def _discover_seed_auto_offline(app_runtime: Runtime, work_id: str) -> None:
    from .services.seed_auto_offline import enqueue_seeded_offline

    try:
        stats = await enqueue_seeded_offline(
            database=app_runtime.database,
            pan=app_runtime.pan_service,
            discover=app_runtime.discover,
            work_ids=[work_id],
            pace_seconds=0,
            library_prefs_store=app_runtime.library_prefs_store,
        )
        logger.info("discover seed auto-offline work=%s %s", work_id, stats.as_dict())
        if app_runtime.task_events is not None:
            app_runtime.task_events.notify()
    except Exception:
        logger.exception("discover seed auto-offline failed work=%s", work_id)


@app.get("/api/discover/{provider}/{external_id}", response_model=DiscoverDetailOut)
async def discover_detail(
    provider: str,
    external_id: str,
    request: Request,
    repo: Repo,
) -> DiscoverDetailOut:
    try:
        detail = await runtime(request).discover.detail(repo, provider=provider, external_id=external_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"discover detail failed: {exc}") from exc
    return DiscoverDetailOut(
        item=_discover_item_out(detail.item),
        studio=detail.studio,
        actors=list(detail.actors),
        tags=list(detail.tags),
        plot=detail.plot,
        runtime_seconds=detail.runtime_seconds,
    )


@app.get("/api/discover/{provider}/{external_id}/magnets", response_model=list[MagnetLinkOut])
async def discover_magnets(
    provider: str,
    external_id: str,
    request: Request,
    source_url: str | None = None,
) -> list[MagnetLinkOut]:
    try:
        magnets = await runtime(request).discover.list_magnets(
            provider=provider, external_id=external_id, source_url=source_url
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"magnet list failed: {exc}") from exc
    return [_magnet_out(item) for item in magnets]


@app.get("/api/works/{work_id}/magnets", response_model=list[WorkMagnetOut])
def list_work_magnets(work_id: str, repo: Repo) -> list[WorkMagnetOut]:
    if repo.get_work(work_id) is None:
        raise HTTPException(status_code=404, detail="work not found")
    return [WorkMagnetOut.model_validate(item) for item in repo.list_work_magnets(work_id)]


@app.post("/api/works/{work_id}/magnets", response_model=list[WorkMagnetOut])
def save_work_magnets(work_id: str, payload: SaveMagnetsRequest, repo: Repo) -> list[WorkMagnetOut]:
    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(status_code=404, detail="work not found")
    magnets = [item.model_dump(mode="json") for item in payload.magnets]
    provider = payload.provider or (payload.magnets[0].provider if payload.magnets else "manual")
    repo.save_work_magnets(work, magnets, provider=provider)
    return [WorkMagnetOut.model_validate(item) for item in repo.list_work_magnets(work_id)]


@app.delete("/api/works/{work_id}/magnets/{magnet_id}", status_code=204)
def delete_work_magnet(work_id: str, magnet_id: str, repo: Repo) -> Response:
    if not repo.delete_work_magnet(work_id, magnet_id):
        raise HTTPException(status_code=404, detail="magnet not found")
    return Response(status_code=204)


@app.get("/api/providers/health", response_model=ProviderHealthOut)
def provider_health(request: Request) -> ProviderHealthOut:
    rows = runtime(request).providers.health_snapshot()
    return ProviderHealthOut(providers=tuple(ProviderHealthItemOut.model_validate(row) for row in rows))


@app.post("/api/providers/health/reset", response_model=ProviderHealthOut)
def reset_provider_health(request: Request, provider: str | None = None) -> ProviderHealthOut:
    runtime(request).providers.clear_cooldown(provider)
    rows = runtime(request).providers.health_snapshot()
    return ProviderHealthOut(providers=tuple(ProviderHealthItemOut.model_validate(row) for row in rows))


@app.patch("/api/actors/{actor_id}", response_model=ActorSummaryOut)
def patch_actor(actor_id: str, payload: ActorXHandleEdit, request: Request, repo: Repo) -> ActorSummaryOut:
    actor = repo.get_actor(actor_id)
    if actor is None:
        raise HTTPException(status_code=404, detail="actor not found")
    try:
        handle = require_verified_x_handle(payload.x_handle)
    except XHandleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    repo.update_actor_x_handle(actor, handle)
    _invalidate_library_caches(runtime(request).response_cache)
    handle = sanitize_stored_x_handle(actor.x_handle)
    return ActorSummaryOut(
        id=actor.id,
        name=actor.name,
        image_url=actor_image_display_url(actor.image_url),
        x_handle=handle,
        x_url=x_profile_url(handle),
    )


@app.post("/api/actors/merge", response_model=ActorSummaryOut)
def merge_actors_endpoint(payload: ActorMergeRequest, request: Request, repo: Repo) -> ActorSummaryOut:
    try:
        actor = repo.merge_actors(
            keep_actor_id=payload.keep_actor_id,
            drop_actor_id=payload.drop_actor_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _invalidate_library_caches(runtime(request).response_cache)
    handle = sanitize_stored_x_handle(getattr(actor, "x_handle", None))
    return ActorSummaryOut(
        id=actor.id,
        name=actor.name,
        image_url=actor_image_display_url(actor.image_url),
        x_handle=handle,
        x_url=x_profile_url(handle),
    )


@app.post("/api/nfo/import", response_model=NfoImportResultOut)
def import_nfo(payload: NfoImportRequest, repo: Repo) -> NfoImportResultOut:
    path = Path(payload.path)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="nfo file not found")
    try:
        parsed = parse_movie_nfo(path, allow_wrapper=True)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"invalid nfo: {exc}") from exc
    title = parsed.title
    if not title:
        raise HTTPException(status_code=422, detail="nfo missing title")
    if payload.dry_run:
        return NfoImportResultOut(path=str(path), dry_run=True, title=title, detail="ok")
    existing = repo.find_work_by_code(parsed.code) if parsed.code else None
    created = existing is None
    record = nfo_provider_record(parsed).model_copy(update={"external_id": f"nfo:{path.resolve()}"})
    work = repo.upsert_provider_record(record, overwrite=True)
    apply_nfo_locked_fields(repo, work, parsed)
    return NfoImportResultOut(
        path=str(path),
        dry_run=False,
        work_id=work.id,
        title=work.title,
        created=created,
        updated=not created,
    )


@app.get("/api/lexicon/export", response_model=LexiconExportOut)
def export_lexicon(request: Request) -> LexiconExportOut:
    app_runtime = runtime(request)
    aliases = app_runtime.alias_store.load()
    return LexiconExportOut(
        filter_words=app_runtime.filter_words_store.load().words,
        identity_aliases=aliases.model_dump(mode="json"),
        field_priority=dict(app_runtime.field_priority_store.load().priorities),
        exported_at=utc_now().isoformat(),
    )


@app.get("/api/settings/field-priority", response_model=FieldPriorityPayload)
def get_field_priority(request: Request) -> FieldPriorityPayload:
    return FieldPriorityPayload(priorities=runtime(request).field_priority_store.load().priorities)


@app.put("/api/settings/field-priority", response_model=FieldPriorityPayload)
def put_field_priority(payload: FieldPriorityPayload, request: Request) -> FieldPriorityPayload:
    saved = runtime(request).field_priority_store.save(FieldPriorityConfig(priorities=payload.priorities))
    return FieldPriorityPayload(priorities=saved.priorities)


@app.get("/api/settings/media-server", response_model=MediaServerSettingsPayload)
def get_media_server(request: Request) -> MediaServerSettingsPayload:
    settings = runtime(request).media_server_store.load()
    return MediaServerSettingsPayload.model_validate(settings.model_dump())


@app.put("/api/settings/media-server", response_model=MediaServerSettingsPayload)
async def put_media_server(
    payload: MediaServerSettingsPayload, request: Request
) -> MediaServerSettingsPayload:
    app_runtime = runtime(request)
    saved = app_runtime.media_server_store.save(
        MediaServerSettings.model_validate(
            {
                **payload.model_dump(),
                "media_client_token": app_runtime.media_server_store.load().media_client_token,
            }
        )
    )
    # New URL / key: retry queued path notifications right away.
    app_runtime.pan_poller.notifier.retry_now()
    return MediaServerSettingsPayload.model_validate(saved.model_dump())


@app.post("/api/settings/media-server/refresh")
async def trigger_media_server_refresh(request: Request) -> dict[str, str]:
    app_runtime = runtime(request)
    try:
        async with _http_client(app_runtime.settings, max_connections=1) as client:
            detail = await refresh_media_server(app_runtime.media_server_store.load(), client)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"status": "ok", "detail": detail}


@app.post("/api/providers/diagnose", response_model=ProviderDiagnoseOut)
async def diagnose_providers(payload: ProviderDiagnoseRequest, request: Request) -> ProviderDiagnoseOut:
    app_runtime = runtime(request)
    code = payload.code.strip().upper()
    hints = IdentityHints(
        term=code,
        mode=QueryMode.CODE,
        family=ContentFamily.JAV,
        category=MediaCategory.JAPAN,
        code=code,
    )
    batch = await app_runtime.providers.search(hints)
    record_counts: dict[str, int] = {}
    accepted_counts: dict[str, int] = {}
    for record in batch.records:
        record_counts[record.provider] = record_counts.get(record.provider, 0) + 1
        if score_candidate(hints, record).decision is MatchDecision.ACCEPT:
            accepted_counts[record.provider] = accepted_counts.get(record.provider, 0) + 1
    failures = {failure.provider: failure for failure in batch.failures}
    diagnostics: list[ProviderDiagnostic] = []
    for descriptor in app_runtime.providers.descriptors():
        failure = failures.get(descriptor.id)
        count = record_counts.get(descriptor.id, 0)
        accepted = accepted_counts.get(descriptor.id, 0)
        if not descriptor.configured:
            diagnostic = ProviderDiagnostic(provider=descriptor.id, status="not_configured")
        elif QueryMode.CODE not in descriptor.query_modes:
            diagnostic = ProviderDiagnostic(provider=descriptor.id, status="not_applicable")
        elif failure is not None:
            diagnostic = ProviderDiagnostic(
                provider=descriptor.id,
                status="failed",
                reason=failure.reason,
                detail=failure.detail,
            )
        elif accepted:
            diagnostic = ProviderDiagnostic(
                provider=descriptor.id,
                status="success",
                records=count,
                accepted=accepted,
            )
        elif count:
            diagnostic = ProviderDiagnostic(
                provider=descriptor.id,
                status="candidates",
                records=count,
            )
        else:
            diagnostic = ProviderDiagnostic(provider=descriptor.id, status="no_result")
        diagnostics.append(diagnostic)
    return ProviderDiagnoseOut(
        code=code,
        proxy_configured=bool(app_runtime.settings.proxy_url),
        retries=app_runtime.settings.request_retries,
        diagnostics=tuple(diagnostics),
    )


@app.post("/api/libraries", response_model=LibraryOut, status_code=status.HTTP_201_CREATED)
def create_library(payload: LibraryCreate, repo: Repo) -> LibraryOut:
    try:
        root = Path(payload.root_path).resolve()
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"root_path is unavailable: {exc}") from exc
    if not root.is_dir():
        raise HTTPException(status_code=422, detail="root_path must be an existing directory")
    try:
        library = repo.create_library(
            name=payload.name,
            root_path=str(root),
            category=payload.category or MediaCategory.OTHER,
            recursive=payload.recursive,
            organize_template=payload.organize_template,
            recognition_scope=payload.recognition_scope,
        )
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="library name or root already exists") from exc
    return LibraryOut.model_validate(library)


@app.get("/api/libraries", response_model=list[LibraryOut])
def list_libraries(repo: Repo) -> list[LibraryOut]:
    return [LibraryOut.model_validate(item) for item in repo.list_libraries()]


@app.patch("/api/libraries/{library_id}", response_model=LibraryOut)
def update_library(library_id: str, payload: LibraryUpdate, repo: Repo) -> LibraryOut:
    library = repo.get_library(library_id)
    if library is None:
        raise HTTPException(status_code=404, detail="library not found")
    updated = repo.update_library_recognition_scope(library, payload.recognition_scope)
    return LibraryOut.model_validate(updated)


@app.get("/api/actors")
def list_actor_catalog(request: Request, repo: Repo) -> Response:
    """Actor cards with capped work previews; full works via ``/api/actors/{id}/works``."""

    app_runtime = runtime(request)
    cache = app_runtime.response_cache
    version = library_version(repo._session, "actors")
    cache_key = actors_list_key()
    cached_raw = cache.get_raw(cache_key, version=version)
    if cached_raw is not None:
        return Response(content=cached_raw, media_type="application/json")
    profiles = build_actor_list_profiles(
        app_runtime.actor_store,
        repo.list_actor_work_relations(lean=True),
        app_runtime.alias_store.load(),
        data_dir=app_runtime.settings.data_dir,
    )
    enriched = _local_actor_images(_attach_actor_javranking(profiles, app_runtime.settings.data_dir))
    payload = [item.model_dump(mode="json") for item in enriched]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    cache.set_raw(cache_key, raw, ttl_seconds=TTL_ACTORS, version=version)
    return Response(content=raw, media_type="application/json")


@app.get("/api/actors/{actor_ref}/works", response_model=ActorWorksOut)
def list_actor_works(actor_ref: str, request: Request, repo: Repo) -> ActorWorksOut:
    """Full work list for an actor detail page (list cards only embed a short preview)."""

    app_runtime = runtime(request)
    key = actor_ref.strip()
    if key.startswith("jav:"):
        key = key[4:]
    actor = repo.get_actor(key)
    name = actor.name if actor is not None else key
    actor_id = actor.id if actor is not None else None
    if actor is None:
        # Fall back to catalog name match when the client only has a display name.
        for profile in app_runtime.actor_store.load():
            if profile.id == key or profile.name == key:
                actor_id = profile.id
                name = profile.name
                break
    works = repo.works_for_actor(actor_id=actor_id, name=name)
    # Deduplicate while preserving order.
    seen: set[str] = set()
    refs: list[ActorWorkRefOut] = []
    for work in works:
        if work.id in seen:
            continue
        seen.add(work.id)
        refs.append(
            ActorWorkRefOut(
                id=work.id,
                title=work.title,
                code=work.primary_code,
                category=str(work.category),
                image_url=_work_display_artwork(work, "poster", data_dir=app_runtime.settings.data_dir),
                release_date=work.release_date,
                studio=work.studio,
            )
        )
    return ActorWorksOut(
        actor_id=actor_id,
        name=name,
        work_count=len(refs),
        works=refs,
    )


def _local_actor_images(profiles: tuple[ActorProfile, ...]) -> tuple[ActorProfile, ...]:
    """Swap remote portrait URLs for local / lazy-localize routes (no CDN hotlinks)."""

    output: list[ActorProfile] = []
    for profile in profiles:
        mapped = actor_image_display_url(profile.image_url)
        if mapped != profile.image_url:
            profile = profile.model_copy(update={"image_url": mapped})
        output.append(profile)
    return tuple(output)


@app.post("/api/actors/fill-gfriends-images", response_model=GfriendsFillOut)
def fill_gfriends_actor_images(payload: GfriendsFillRequest, request: Request, repo: Repo) -> GfriendsFillOut:
    """Fill empty actor ``image_url`` values from the GFriends portrait index.

    Downloads portraits into ``data/actor-images/`` by default and stores a local
    ``/api/actor-images/...`` URL. Never writes placeholder/identicon images.
    """

    app_runtime = runtime(request)
    settings = app_runtime.settings
    before_images: dict[str, str | None] = {}
    if not payload.dry_run:
        profiles_before = read_catalog_people(app_runtime, repo._session, private=True)
        before_images = {person.id: person.image_url for person in profiles_before}
    cache_path = settings.data_dir / "cache" / "gfriends" / "Filetree.json"
    resolver = GfriendsActorImageResolver(
        filetree_url=settings.gfriends_filetree_url,
        cdn_base_url=settings.gfriends_cdn_base_url,
        cache_path=cache_path,
        cache_ttl_hours=settings.gfriends_cache_ttl_hours,
    )
    http_client = None
    if settings.proxy_url:
        http_client = ExternalClient(
            timeout=45.0,
            proxy=settings.proxy_url,
            headers={"User-Agent": settings.user_agent},
            follow_redirects=True,
        )
    try:
        if payload.localize:
            stats = localize_cdn_actor_images(
                repo,
                actor_images_dir=settings.data_dir / "actor-images",
                limit=payload.limit,
                dry_run=payload.dry_run,
                http_client=http_client,
            )
        else:
            stats = fill_actor_images_from_gfriends(
                repo,
                resolver,
                actor_images_dir=settings.data_dir / "actor-images",
                download=payload.download,
                dry_run=payload.dry_run,
                limit=payload.limit,
                force_refresh_index=payload.force_refresh,
                http_client=http_client,
            )
    finally:
        resolver.close()
        if http_client is not None:
            http_client.close()
    if not payload.dry_run and stats.filled:
        _invalidate_library_caches(app_runtime.response_cache)
    visible_profiles = 0
    if not payload.dry_run and stats.downloaded:
        for person in read_catalog_people(app_runtime, repo._session, private=True):
            url = person.image_url or ""
            if (
                url.startswith("/api/actor-images/")
                and "/" not in url.removeprefix("/api/actor-images/")
                and before_images.get(person.id) != url
                and (settings.data_dir / "actor-images" / Path(url).name).is_file()
            ):
                visible_profiles += 1
    return GfriendsFillOut(
        scanned=stats.scanned,
        matched=stats.matched,
        filled=stats.filled,
        planned=stats.planned,
        visible_profiles=visible_profiles,
        skipped_no_match=stats.skipped_no_match,
        downloaded=stats.downloaded,
        failed=stats.failed,
        dry_run=stats.dry_run,
        filetree_source=stats.filetree_source,
        filetree_entries=stats.filetree_entries,
    )


@app.get("/api/actor-images/remote/{key}")
async def lazy_actor_image(key: str) -> Response:
    """Serve a remote actor portrait from the local cache, downloading it on first view."""

    if not valid_key(key):
        raise HTTPException(status_code=400, detail="invalid image key")
    path = await actor_images().localize(key)
    if path is None:
        raise HTTPException(status_code=404, detail="image not available")
    media_type, _ = mimetypes.guess_type(str(path))
    return FileResponse(
        path,
        media_type=media_type or "application/octet-stream",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/actor-images/{filename}")
def jav_actor_image(filename: str, request: Request) -> Response:
    """Serve a locally cached actor portrait (GFriends or uploads)."""

    safe = Path(filename).name
    if safe != filename or ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="invalid filename")
    image_path = runtime(request).settings.data_dir / "actor-images" / safe
    if not image_path.is_file():
        raise HTTPException(status_code=404, detail="image not found")
    media_type, _ = mimetypes.guess_type(str(image_path))
    return FileResponse(image_path, media_type=media_type or "application/octet-stream")


@app.get("/api/javranking/sections", response_model=JavRankingSectionsOut)
async def javranking_sections(
    request: Request,
    force_refresh: bool = False,
) -> JavRankingSectionsOut:
    """Read-only JavRanking section index (TOP250 years + curated lists).

    Historical yearly TOP250 is served from local ``data/javranking/yearly/``
    only. ``force_refresh`` may revalidate curated lists and optionally refresh
    the **current calendar year** TOP250 through the configured proxy; past
    years are never re-fetched remotely.
    """

    app_runtime = runtime(request)
    response_cache = app_runtime.response_cache
    sections_key = javranking_sections_key()
    if not force_refresh:
        cached = response_cache.get_json(sections_key)
        if cached is not None:
            return JavRankingSectionsOut.model_validate(cached)
    data_dir = app_runtime.settings.data_dir
    cache_dir = data_dir / "javranking"
    cache = JavRankingIndexCache(
        cache_dir,
        client=app_runtime.http,
    )
    meta = cache.read_meta()
    sections: list[JavRankingSectionOut] = []

    # Optional current-year refresh from remote index (proxy); never touch past years.
    current_year = current_calendar_year()
    index_year_rows: list[tuple[str, int | None, str]] = []
    if force_refresh:
        try:
            index = await cache.load_index(force_refresh=True)
            meta = cache.read_meta()
            items = extract_year_from_search_videos(index.videos, current_year)
            if items:
                listing = listing_from_items(
                    current_year,
                    items,
                    source="remote",
                    frozen=False,
                )
                write_yearly_list(data_dir, listing, force=True)
            index_year_rows = top250_year_slugs(index.videos)
        except Exception:
            # Soft-fail: still serve local yearly files + curated lists.
            cached_index = cache.read_cached_index()
            if cached_index is not None:
                index_year_rows = top250_year_slugs(cached_index.videos)
    else:
        cached_index = cache.read_cached_index()
        if cached_index is not None:
            index_year_rows = top250_year_slugs(cached_index.videos)
        # Ensure current year local file exists when search-index already has it.
        if read_yearly_list(data_dir, current_year) is None:
            export_year_from_search_index(data_dir, current_year, force=False)

    disk_yearly = discover_yearly_top250_on_disk(cache_dir)
    merged_years = merge_top250_year_sections(index_year_rows, disk_yearly)
    for slug, year, name, disk_count in merged_years:
        revision = None
        count = disk_count if disk_count is not None else 0
        if year is not None:
            local = read_yearly_list(data_dir, int(year))
            if local is not None:
                count = len(local.items)
                revision = local.revision
        sections.append(
            JavRankingSectionOut(
                id=f"top250:{slug}",
                title=name,
                kind="top250-year",
                slug=slug,
                year=year,
                item_count=count,
                revision=revision,
            )
        )
    for slug in CURATED_LIST_SLUGS:
        try:
            curated = (
                await cache.load_curated_list(slug, force_refresh=True)
                if force_refresh
                else cache.read_curated_list(slug)
            )
        except Exception:
            curated = cache.read_curated_list(slug)
        title = CURATED_LIST_TITLES.get(slug, slug)
        if curated is None:
            sections.append(
                JavRankingSectionOut(
                    id=f"curated:{slug}",
                    title=title,
                    kind="curated-videos" if slug == "most-awarded-videos" else "curated-actors",
                    slug=slug,
                    item_count=0,
                )
            )
            continue
        sections.append(
            JavRankingSectionOut(
                id=f"curated:{slug}",
                title=title,
                kind="curated-videos" if curated.kind == "videos" else "curated-actors",
                slug=slug,
                item_count=len(curated.videos) if curated.kind == "videos" else len(curated.actors),
                revision=curated.revision,
                fetched_at=curated.fetched_at,
            )
        )
    output = JavRankingSectionsOut(
        sections=sections,
        index_revision=meta.revision if meta is not None else None,
    )
    response_cache.set_json(sections_key, output.model_dump(mode="json"), ttl_seconds=TTL_STATIC)
    return output


def _curated_video_items(entries: Sequence[CuratedVideoEntry]) -> list[JavRankingListItemOut]:
    return [
        JavRankingListItemOut(
            position=entry.position,
            code=entry.code,
            title=entry.title,
            video_id=entry.video_id,
            url=entry.url,
            thumb_url=entry.cover_url,
        )
        for entry in entries
    ]


def _attach_ranking_library(items: list[JavRankingListItemOut], repo: Repository, data_dir: Path) -> None:
    """Resolve library status and cover fallbacks in batches for all video list sources."""
    works = repo.find_works_by_codes((item.code for item in items if item.code), lean=True)
    local_ids = repo.work_ids_with_local_media(work.id for work in works.values())
    for item in items:
        work = works.get(item.code) if item.code else None
        if work is not None:
            item.work_id = work.id
            item.state = "in_library" if work.id in local_ids else "catalog_only"
        elif item.code:
            item.state = "not_in_library"
        item.thumb_url = _javranking_thumb_url(seed_cover=item.thumb_url, work=work, data_dir=data_dir)


@app.get("/api/javranking/lists/{slug}", response_model=JavRankingListOut)
async def javranking_list(
    slug: str,
    request: Request,
    repo: Repo,
    force_refresh: bool = False,
) -> JavRankingListOut:
    app_runtime = runtime(request)
    response_cache = app_runtime.response_cache
    list_key = javranking_list_key(slug)

    def with_library(payload: JavRankingListOut) -> JavRankingListOut:
        if payload.section.kind != "curated-actors":
            _attach_ranking_library(payload.items, repo, app_runtime.settings.data_dir)
        return payload

    if not force_refresh:
        cached = response_cache.get_json(list_key)
        if cached is not None:
            return with_library(JavRankingListOut.model_validate(cached))

    def _store_javranking_list(payload: JavRankingListOut) -> JavRankingListOut:
        response_cache.invalidate(javranking_sections_key())
        response_cache.set_json(list_key, payload.model_dump(mode="json"), ttl_seconds=TTL_STATIC)
        return with_library(payload)

    cache = JavRankingIndexCache(
        app_runtime.settings.data_dir / "javranking",
        client=app_runtime.http,
    )
    if slug in CURATED_LIST_SLUGS:
        curated = cache.read_curated_list(slug) if not force_refresh else None
        curated = (
            cache.enrich_curated_list_covers(curated)
            if curated is not None
            else await cache.load_curated_list(slug, force_refresh=force_refresh)
        )
        section = JavRankingSectionOut(
            id=f"curated:{slug}",
            title=CURATED_LIST_TITLES.get(slug, curated.title),
            kind="curated-videos" if curated.kind == "videos" else "curated-actors",
            slug=slug,
            item_count=len(curated.videos) if curated.kind == "videos" else len(curated.actors),
            revision=curated.revision,
            fetched_at=curated.fetched_at,
        )
        if curated.kind == "videos":
            items = _curated_video_items(curated.videos)
        else:
            items = []
            for entry in curated.actors:
                items.append(
                    JavRankingListItemOut(
                        position=entry.position,
                        code=None,
                        title=entry.name,
                        name=entry.name,
                        actor_slug=entry.slug,
                        score=entry.score,
                        url=entry.url,
                        appearances=len(entry.appearances),
                    )
                )
        return _store_javranking_list(
            JavRankingListOut(
                section=section,
                items=items,
                revision=curated.revision,
                source_format=curated.source_format,
                canonical_url=curated.canonical_url,
            )
        )

    # Local-first yearly TOP250 (canonical yearly/*.json, then curated list mirror).
    year_from_slug = parse_year_slug(slug) or slug_year(slug)
    if year_from_slug is not None:
        data_dir = app_runtime.settings.data_dir
        # Current year may optionally refresh from remote index; past years never.
        if force_refresh and year_from_slug == current_calendar_year():
            try:
                index = await cache.load_index(force_refresh=True)
                items_y = extract_year_from_search_videos(index.videos, year_from_slug)
                if items_y:
                    listing = listing_from_items(
                        year_from_slug,
                        items_y,
                        source="remote",
                        frozen=False,
                    )
                    write_yearly_list(data_dir, listing, force=True)
            except Exception:
                pass

        local = read_yearly_list(data_dir, year_from_slug)
        if local is not None and local.items:
            section = JavRankingSectionOut(
                id=f"top250:{slug}",
                title=local.title or yearly_title(year_from_slug),
                kind="top250-year",
                slug=local.slug,
                year=local.year,
                item_count=len(local.items),
                revision=local.revision,
            )
            items = [
                JavRankingListItemOut(
                    position=entry.rank,
                    code=entry.code,
                    title=entry.title,
                    thumb_url=entry.icon_url,
                    release_date=entry.date,
                )
                for entry in local.items
            ]
            return _store_javranking_list(
                JavRankingListOut(
                    section=section,
                    items=items,
                    revision=local.revision,
                    source_format=local.source,
                )
            )

        # Legacy curated list mirror (list-javdb-top250-*.json)
        disk_list = cache.read_curated_list(slug)
        if disk_list is not None and disk_list.kind == "videos" and disk_list.videos:
            section = JavRankingSectionOut(
                id=f"top250:{slug}",
                title=disk_list.title or yearly_title(year_from_slug),
                kind="top250-year",
                slug=slug,
                year=year_from_slug,
                item_count=len(disk_list.videos),
                revision=disk_list.revision,
                fetched_at=disk_list.fetched_at,
            )
            items = _curated_video_items(disk_list.videos)
            return _store_javranking_list(
                JavRankingListOut(
                    section=section,
                    items=items,
                    revision=disk_list.revision,
                    source_format=disk_list.source_format,
                    canonical_url=disk_list.canonical_url,
                )
            )

        # Past years: never fall through to remote index.
        if year_from_slug <= last_completed_year():
            raise HTTPException(
                status_code=404,
                detail=f"yearly TOP250 not found locally for {year_from_slug}",
            )

    # TOP250 year slug from search index (current year fallback only)
    index = await cache.load_index(force_refresh=force_refresh)
    meta = cache.read_meta()
    matched = [item for item in top250_year_slugs(index.videos) if item[0] == slug]
    if not matched:
        raise HTTPException(status_code=404, detail="javranking list not found")
    _slug, year, name = matched[0]
    items = []
    for video in index.videos:
        position = next(
            (appearance.position for appearance in video.ranking_appearances if appearance.slug == slug),
            None,
        )
        if position is None:
            continue
        items.append(
            JavRankingListItemOut(
                position=position,
                code=video.code,
                title=video.title,
                video_id=video.video_id,
                score=float(video.score) if video.score is not None else None,
                url=f"{cache.base_url}/{cache.locale}/videos/{video.video_id}/",
                thumb_url=video.cover_url,
                release_date=video.release_date,
            )
        )
    items.sort(key=lambda item: item.position)
    section = JavRankingSectionOut(
        id=f"top250:{slug}",
        title=name,
        kind="top250-year",
        slug=slug,
        year=year,
        item_count=len(items),
        revision=meta.revision if meta is not None else None,
    )
    return _store_javranking_list(JavRankingListOut(section=section, items=items, revision=section.revision))


@app.post("/api/javranking/seed", response_model=JavRankingSeedOut)
async def javranking_seed_endpoint(
    payload: JavRankingSeedRequest,
    request: Request,
    repo: Repo,
) -> JavRankingSeedOut:
    """Optional「补入库」for missing works from JavRanking lists (no 115 download)."""

    app_runtime = runtime(request)
    result = await seed_javranking(
        discover=app_runtime.discover,
        repo=repo,
        data_dir=app_runtime.settings.data_dir,
        http_client=app_runtime.http,
        limit=payload.limit,
        dry_run=payload.dry_run,
        force_refresh=payload.force_refresh,
        min_rank=payload.min_rank,
        ranking_slug=payload.ranking_slug,
        list_slug=payload.list_slug,
        artwork_max_bytes=app_runtime.settings.artwork_max_bytes,
    )
    if not payload.dry_run:
        app_runtime.response_cache.invalidate_prefix("javranking:")
        app_runtime.response_cache.invalidate_prefix("collections:")
        _invalidate_library_caches(app_runtime.response_cache)
    return JavRankingSeedOut(
        run_date=result.run_date,
        dry_run=result.dry_run,
        limit=result.limit,
        revision=result.revision,
        seeded_count=len(result.seeded),
        skipped_count=len(result.skipped),
        failure_count=len(result.failures),
        seeded=[
            {
                "code": item.code,
                "title": item.title,
                "rank": item.rank,
                "created": item.created,
                "work_id": item.work_id,
            }
            for item in result.seeded
        ],
        failures=[{"code": item.code, "title": item.title, "error": item.error} for item in result.failures],
        run_log_path=result.run_log_path,
    )


@app.get("/api/non-jav-actors", response_model=tuple[NonJavActorOut, ...])
def list_non_jav_actors(request: Request, repo: Repo) -> tuple[NonJavActorOut, ...]:
    app_runtime = runtime(request)
    catalog = app_runtime.non_jav_actor_store.load().actors
    if not catalog:
        return ()
    works_index = _non_jav_works_index(repo, data_dir=app_runtime.settings.data_dir)
    actors = tuple(
        _non_jav_actor_out(actor, works=_works_for_non_jav_actor(actor, works_index)) for actor in catalog
    )
    return tuple(sorted(actors, key=lambda item: (-item.work_count, item.name.casefold())))


@app.post("/api/non-jav-actors", response_model=NonJavActorOut, status_code=201)
def create_non_jav_actor(payload: NonJavActorEdit, request: Request) -> NonJavActorOut:
    app_runtime = runtime(request)
    rejection = reject_non_jav_studio_label(payload.name)
    if rejection is not None:
        raise HTTPException(status_code=422, detail=rejection)
    if app_runtime.non_jav_actor_store.get(payload.name) is not None:
        raise HTTPException(status_code=409, detail="non-JAV actor already exists")
    try:
        handle = require_verified_x_handle(payload.x_handle)
    except XHandleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    data = payload.model_dump()
    data["x_handle"] = handle
    actor = build_non_jav_actor_profile(**data)
    app_runtime.non_jav_actor_store.upsert(actor)
    return _non_jav_actor_out(actor)


@app.patch("/api/non-jav-actors/{actor_name}", response_model=NonJavActorOut)
def update_non_jav_actor(
    actor_name: str,
    payload: NonJavActorEdit,
    request: Request,
) -> NonJavActorOut:
    app_runtime = runtime(request)
    rejection = reject_non_jav_studio_label(payload.name)
    if rejection is not None:
        raise HTTPException(status_code=422, detail=rejection)
    existing = app_runtime.non_jav_actor_store.get(actor_name)
    duplicate = app_runtime.non_jav_actor_store.get(payload.name)
    if duplicate is not None and payload.name.casefold() != actor_name.casefold():
        raise HTTPException(status_code=409, detail="a legacy profile already uses this name")
    if existing is None:
        raise HTTPException(status_code=404, detail="non-JAV actor not found")
    try:
        handle = require_verified_x_handle(payload.x_handle)
    except XHandleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    data = payload.model_dump()
    data["x_handle"] = handle
    actor = build_non_jav_actor_profile(
        **data,
        image_file=existing.image_file,
    )
    app_runtime.non_jav_actor_store.upsert(actor, previous_name=actor_name)
    with app_runtime.database.session() as session:
        register_renamed_reference(session, actor_name, actor.name)

    if (
        unicodedata.normalize("NFKC", actor_name).casefold()
        != unicodedata.normalize("NFKC", actor.name).casefold()
    ):
        app_runtime.directory_actor_store.rename_actor(actor_name, actor.name)
    return _non_jav_actor_out(actor)


@app.delete("/api/non-jav-actors/{actor_name}", status_code=204)
def delete_non_jav_actor(actor_name: str, request: Request) -> Response:
    try:
        runtime(request).non_jav_actor_store.delete(actor_name)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="non-JAV actor not found") from exc
    return Response(status_code=204)


@app.post("/api/non-jav-actors/{actor_name}/image", response_model=NonJavActorOut)
async def upload_non_jav_actor_image(actor_name: str, request: Request) -> NonJavActorOut:
    app_runtime = runtime(request)
    actor = app_runtime.non_jav_actor_store.get(actor_name)
    if actor is None:
        raise HTTPException(status_code=404, detail="non-JAV actor not found")
    content = await request.body()
    if not content:
        raise HTTPException(status_code=422, detail="image is empty")
    if len(content) > app_runtime.settings.artwork_max_bytes:
        raise HTTPException(status_code=413, detail="image exceeds configured size limit")
    detected = _detect_image(content)
    if detected is None:
        raise HTTPException(status_code=415, detail="only JPEG, PNG, WebP and GIF images are supported")
    extension, _media_type = detected
    file_key = hashlib.sha256(
        unicodedata.normalize("NFKC", actor.name).casefold().encode("utf-8")
    ).hexdigest()
    filename = f"{file_key}{extension}"
    image_path = app_runtime.settings.data_dir / "actor-images" / filename
    temporary = image_path.with_suffix(f"{image_path.suffix}.tmp")
    temporary.write_bytes(content)
    temporary.replace(image_path)
    updated = actor.model_copy(update={"image_file": filename})
    app_runtime.non_jav_actor_store.upsert(updated)
    return _non_jav_actor_out(updated)


@app.get("/api/non-jav-actor-images/{filename}")
def non_jav_actor_image(filename: str, request: Request) -> Response:
    app_runtime = runtime(request)
    if Path(filename).name != filename:
        raise HTTPException(status_code=404, detail="image not found")
    referenced = {
        actor.image_file
        for actor in app_runtime.non_jav_actor_store.load().actors
        if actor.image_file is not None
    }
    if filename not in referenced:
        raise HTTPException(status_code=404, detail="image not found")
    image_path = app_runtime.settings.data_dir / "actor-images" / filename
    if not image_path.is_file():
        raise HTTPException(status_code=404, detail="image not found")
    return FileResponse(
        image_path,
        media_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
    )


@app.post(
    "/api/assets/{asset_id}/directory-actor",
    response_model=DirectoryActorAssignOut,
)
def assign_directory_actor(
    asset_id: str,
    payload: DirectoryActorAssignRequest,
    request: Request,
    repo: Repo,
) -> DirectoryActorAssignOut:
    asset = repo.get_asset(asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="asset not found")
    library = repo.get_library(asset.library_id)
    if library is None:
        raise HTTPException(status_code=404, detail="library not found")
    root = Path(library.root_path).resolve()
    asset_directory = Path(asset.path).resolve().parent
    directory = Path(payload.directory).resolve() if payload.directory else asset_directory
    try:
        directory.relative_to(root)
        asset_directory.relative_to(directory)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="selected directory must contain the asset and stay inside its library",
        ) from exc

    app_runtime = runtime(request)
    actor_name = payload.actor.strip()
    app_runtime.directory_actor_store.upsert(
        DirectoryActorRule(
            directory=str(directory),
            actor=actor_name,
            category=payload.category,
        ),
        replace_descendants=True,
    )
    existing_profile = app_runtime.non_jav_actor_store.get(actor_name)
    if existing_profile is None:
        existing_profile = build_non_jav_actor_profile(
            name=actor_name,
            aliases=(),
            groups=("user-directory",),
            categories=(payload.category,),
        )
        app_runtime.non_jav_actor_store.upsert(existing_profile)

    matched_assets = 0
    cataloged = 0
    skipped = 0
    for current in repo.list_assets():
        current_path = Path(current.path).resolve()
        if current.library_id != library.id or not current_path.is_relative_to(directory):
            continue
        matched_assets += 1
        hints = IdentityHints.model_validate(current.hints)
        if hints.code is not None:
            skipped += 1
            continue
        existing_work = repo.get_work(current.work_id) if current.work_id is not None else None
        if existing_work is not None and repo.work_has_verified_evidence(existing_work.id):
            skipped += 1
            continue
        updated_hints = hints.model_copy(
            update={
                "actors": (actor_name,),
                "category": payload.category,
                "family": family_for_category(payload.category),
                "alias_evidence": (*hints.alias_evidence, "directory-actor:confirmed"),
            }
        )
        repo.update_asset_hints(current, updated_hints)
        record = build_local_catalog_record(
            library_id=library.id,
            root=root,
            path=current_path,
            hints=updated_hints,
            actor_directory=directory,
        )
        repo.refresh_local_catalog_asset(current, record)
        cataloged += 1
    return DirectoryActorAssignOut(
        directory=str(directory),
        actor=actor_name,
        matched_assets=matched_assets,
        cataloged=cataloged,
        skipped=skipped,
    )


def _admit_library_task(
    app_runtime: Runtime,
    state: LibraryJobState,
    *,
    background: bool,
    retried_from: str | None = None,
) -> tuple[TaskRunOut, bool]:
    with app_runtime.database.session() as session:
        repo = Repository(session)
        library = repo.get_library(state.library_id)
        if library is None:
            raise HTTPException(404, "library not found")
        active = active_library_task(session, library.root_path)
        kind = "scan" if state.operation == "scan" else "identify:library"
        if active is not None:
            if (
                background
                and active.kind == kind
                and active.summary.get("background")
                and active.status in {"queued", "running"}
                and not active.summary.get("cancel_requested")
                and active.summary.get("retried_from") == retried_from
            ):
                checkpoint = library_checkpoint(session, active.id)
                if checkpoint is not None:
                    current = LibraryJobState.model_validate(checkpoint.cursor)
                    if current.same_request(state):
                        return TaskRunOut.model_validate(active), False
            raise HTTPException(409, "this library already has an active scan or identify task")
        task = repo.create_task_run(kind=kind, scope=library.root_path)
        if background:
            task.status = "queued"
            task.summary = {"phase": "queued", "background": True, "retried_from": retried_from}
            if state.operation == "scan":
                task.summary["only_new"] = state.scan.only_new
            repo.save_checkpoint(
                CHECKPOINT_PREFIX + task.id,
                kind=kind,
                status="queued",
                cursor=state.model_dump(mode="json"),
                task_id=task.id,
            )
            if retried_from is not None and state.operation == "scan":
                repo.inherit_library_scan_items(task.id, retried_from)
        return TaskRunOut.model_validate(task), True


def _task_cancelled(app_runtime: Runtime, repo: Repository, task_id: str, *, background: bool) -> bool:
    if background and app_runtime.library_workers_stopping.is_set():
        raise LibraryWorkerStopped
    return repo.is_task_cancel_requested(task_id)


def _execute_scan(
    app_runtime: Runtime,
    repo: Repository,
    library: Library,
    options: ScanRequest,
    task: TaskRun,
    *,
    background: bool,
) -> ScanOut:
    completed = repo.library_scan_items(task.id) if background else []
    completed_paths = {item.path_key: item for item in completed}
    obsolete_codes = {code for item in completed for code in item.obsolete_codes}

    def path_key(path: Path) -> str:
        return hashlib.sha256(str(path).encode(errors="surrogatepass")).hexdigest()

    def save_file(path: Path, obsolete: tuple[str, ...]) -> None:
        key = path_key(path)
        if previous := completed_paths.get(key):
            previous.obsolete_codes = sorted(set(previous.obsolete_codes).union(obsolete))
        else:
            repo.save_library_scan_item(task.id, key, obsolete)
        obsolete_codes.update(obsolete)

    try:
        with app_runtime.library_scan_setup:
            alias_rules = app_runtime.alias_store.load()
            actor_catalog = sync_actor_catalog_from_relations(
                app_runtime.actor_store,
                repo.list_actor_work_relations(lean=True),
                alias_rules,
            )
            effective_alias_rules = enrich_non_jav_actor_aliases(
                enrich_actor_aliases(alias_rules, actor_catalog),
                app_runtime.non_jav_actor_store.load(),
            )
            with app_runtime.database.session() as catalog_session:
                effective_alias_rules = enrich_catalog_aliases(catalog_session, effective_alias_rules)
            non_jav_actor_catalog = app_runtime.non_jav_actor_store.load()

        # Discovery and probe loops call this several times per path. Keep the
        # stop signal immediate and bound database polling on large libraries.
        next_poll = 0.0
        cancel_requested = False

        def scan_cancelled() -> bool:
            nonlocal next_poll, cancel_requested
            if background and app_runtime.library_workers_stopping.is_set():
                raise LibraryWorkerStopped
            now = monotonic()
            if not cancel_requested and now >= next_poll:
                cancel_requested = repo.is_task_cancel_requested(task.id)
                next_poll = now + 0.1
            return cancel_requested

        def _scan_progress(summary: dict[str, object]) -> None:
            repo.update_task_progress(task, summary)
            if summary.get("phase") == "discover":
                repo.commit()
            app_runtime.task_events.notify()

        scanner = Scanner(
            repo,
            effective_alias_rules,
            MediaPathFilter(app_runtime.filter_words_store.load().words),
            app_runtime.directory_actor_store.load(),
            non_jav_actor_catalog,
            artwork_dir=app_runtime.settings.data_dir / "artwork",
        )
        result = scanner.scan(
            library,
            only_new=options.only_new,
            progress=_scan_progress,
            cancelled=scan_cancelled,
            completed=(lambda path: path_key(path) in completed_paths) if completed_paths else None,
            revalidate_completed=bool(completed_paths),
            checkpoint=save_file if background else None,
            release_writes=repo.commit,
        )
        obsolete_codes.update(scanner.last_obsolete_codes)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    cancelled = _task_cancelled(app_runtime, repo, task.id, background=background)
    if obsolete_codes and not cancelled and not result.errors:
        app_runtime.pan_poller.queue_obsolete_codes(tuple(sorted(obsolete_codes)))
    repo.finish_task_run(
        task,
        status="cancelled" if cancelled else "partial" if result.errors else "succeeded",
        summary={
            **task.summary,
            "discovered": result.discovered,
            "only_new": options.only_new,
            "updated": result.updated,
            "sidecars_updated": result.sidecars_updated,
            "queued": result.queued,
            "identified": result.identified,
            "filtered": result.filtered,
            "skipped": result.skipped,
            "errors": len(result.errors),
            "obsolete_codes": sorted(obsolete_codes),
            "error_examples": list(result.errors[:10]),
            "background": background,
        },
    )
    return ScanOut.model_validate(result.model_dump())


async def _execute_identify(
    app_runtime: Runtime,
    repo: Repository,
    library: Library,
    payload: BulkIdentifyRequest,
    task: TaskRun,
    state: LibraryJobState | None,
) -> BulkIdentifyOut:
    groups: dict[str, PendingIdentityGroup] = {}
    revisions: dict[str, str] = {}
    assets = sorted(
        repo.list_library_assets(library.id),
        key=lambda asset: (asset.updated_at, asset.path.casefold()),
    )
    scope_skipped = 0
    catalog_reused = 0
    repo.update_task_progress(task, {"phase": "grouping", "assets": len(assets)})

    def save_identify_progress() -> None:
        if state is not None:
            repo.save_checkpoint(
                CHECKPOINT_PREFIX + task.id,
                kind=task.kind,
                status="running",
                cursor=state.model_dump(mode="json"),
            )
            repo.commit()

    if state is not None:
        repo.commit()
    cancelled = False
    for index, asset in enumerate(assets):
        if state is not None:
            if index % 128 == 0:
                save_identify_progress()
            if _task_cancelled(app_runtime, repo, task.id, background=True):
                cancelled = True
                break
            if asset.id in state.completed_asset_ids or (
                state.only_asset_ids is not None and asset.id not in state.only_asset_ids
            ):
                continue
        if payload.skip_identified and asset.state == "identified":
            continue
        if (
            payload.skip_remote_when_identified
            and asset.work_id is not None
            and repo.work_has_external_identity(asset.work_id)
        ):
            if state is None:
                catalog_reused += 1
            else:
                state.catalog_reused += 1
                state.completed_asset_ids.add(asset.id)
            continue
        if payload.continue_failed and asset.state not in {"error", "review", "new"}:
            continue
        hints = IdentityHints.model_validate(asset.hints)
        if (
            library.recognition_scope == RecognitionScope.JAV_ONLY.value
            and hints.family is not ContentFamily.JAV
        ):
            scope_skipped += 1
            continue
        local_fallback = not hints.code
        if hints.ambiguous_move:
            local_fallback = False
        if hints.code:
            held = hints.possible_volume_code or hints.ambiguous_move
            existing = None if held else repo.find_work_by_code(hints.code)
            if existing is not None:
                repo.attach_asset_to_work(asset, existing)
                if state is None:
                    catalog_reused += 1
                else:
                    state.catalog_reused += 1
                    state.completed_asset_ids.add(asset.id)
                continue
            key = part_group_key(Path(asset.path), hints.code)
            search_hints = hints
        else:
            local_record = repo.local_candidate_record(asset.id)
            if local_record is None:
                continue
            search_hints = hints.model_copy(
                update={
                    "term": local_record.title,
                    "mode": QueryMode.TEXT,
                    "title": local_record.title,
                    "studio": local_record.studio or hints.studio,
                    "series": local_record.series or hints.series,
                    "actors": local_record.actors or hints.actors,
                }
            )
            repo.update_asset_hints(asset, search_hints)
            normalized_title = normalize_title(local_record.title) or asset.id
            evidence = search_hints.model_dump(
                mode="json",
                exclude={
                    "term",
                    "title",
                    "file_path",
                    "media_locator",
                    "alias_evidence",
                },
            )
            evidence["actors"] = sorted({normalize_title(name) for name in search_hints.actors})
            key = "text:" + normalized_title + ":" + json.dumps(evidence, sort_keys=True)
        revisions[asset.id] = asset.updated_at.replace(tzinfo=None).isoformat()
        if key in groups:
            groups[key].asset_ids.append(asset.id)
        else:
            groups[key] = PendingIdentityGroup(
                hints=search_hints,
                asset_ids=[asset.id],
                local_fallback=local_fallback,
            )
    queried = state.queried_groups if state is not None else 0
    selected = list(groups.values())[: max(0, payload.limit - queried)]
    total = queried + len(selected)
    save_identify_progress()
    service = IdentifyService(repo, app_runtime.providers)
    online_identified = state.online_identified if state is not None else 0
    local_optimized = state.local_optimized if state is not None else 0
    failures = state.provider_failures if state is not None else 0
    attempted = state.attempted if state is not None else 0
    catalog_reused = state.catalog_reused if state is not None else catalog_reused
    accepted_work_ids = state.pending_work_ids if state is not None else set()
    chunk_size = app_runtime.settings.identify_concurrency
    code_queries = state.code_queries if state is not None else 0
    queried_at_start = queried
    for start in range(0, len(selected), chunk_size):
        if cancelled or _task_cancelled(app_runtime, repo, task.id, background=state is not None):
            cancelled = True
            break
        chunk = selected[start : start + chunk_size]
        repo.update_task_progress(
            task,
            {
                "phase": "identify",
                "progress_current": queried,
                "progress_total": total,
            },
        )
        if state is not None:
            repo.commit()
            app_runtime.task_events.notify()
        batches = await asyncio.gather(*(app_runtime.providers.search(group.hints) for group in chunk))
        if _task_cancelled(app_runtime, repo, task.id, background=state is not None):
            cancelled = True
            break
        queried += len(chunk)
        code_queries += sum(not group.local_fallback for group in chunk)
        for group, batch in zip(chunk, batches, strict=True):
            failures += sum(failure.reason != "cooldown" for failure in batch.failures)
            for asset_id in group.asset_ids:
                attempted += 1
                try:
                    result = service.apply_batch(asset_id, batch, expected_revision=revisions[asset_id])
                except (ProviderIdentityConflict, LookupError):
                    if state is not None:
                        state.failed_asset_ids.add(asset_id)
                    continue
                if state is not None:
                    state.completed_asset_ids.add(asset_id)
                if result.accepted_work_id is not None:
                    online_identified += 1
                    accepted_work_ids.add(result.accepted_work_id)
                elif group.local_fallback:
                    work = repo.accept_local_candidate(asset_id)
                    if work is not None:
                        local_optimized += 1
                        accepted_work_ids.add(work.id)
                        continue
                if state is not None and result.accepted_work_id is None:
                    state.failed_asset_ids.add(asset_id)
        if state is not None:
            state.queried_groups = queried
            state.attempted = attempted
            state.online_identified = online_identified
            state.local_optimized = local_optimized
            state.code_queries = code_queries
            state.provider_failures = failures
            save_identify_progress()
    translation_slots = asyncio.Semaphore(app_runtime.settings.translation_concurrency)
    if accepted_work_ids:
        repo.commit()

    async def translate(work_id: str) -> None:
        async with translation_slots:
            with app_runtime.database.session() as session:
                work_repo = Repository(session)
                work = work_repo.get_work(work_id)
                if work is not None:
                    await app_runtime.translator.translate_work(work_repo, work)
                    await _ensure_artwork_cached(work, app_runtime, work_repo)

    await asyncio.gather(*(translate(work_id) for work_id in accepted_work_ids))
    remaining = max(0, len(groups) - (queried - queried_at_start))
    attempted += catalog_reused
    identified = online_identified + catalog_reused + local_optimized
    title_queries = queried - code_queries
    unresolved = len(state.failed_asset_ids) if state is not None else attempted - identified
    cancelled = cancelled or _task_cancelled(app_runtime, repo, task.id, background=state is not None)
    repo.finish_task_run(
        task,
        status=("cancelled" if cancelled else ("succeeded" if not unresolved else "partial")),
        summary={
            **task.summary,
            "queried_identities": queried,
            "code_queries": code_queries,
            "title_queries": title_queries,
            "attempted_assets": attempted,
            "identified": identified,
            "online_identified": online_identified,
            "catalog_reused": catalog_reused,
            "local_optimized": local_optimized,
            "unresolved": unresolved,
            "provider_failures": failures,
            "remaining_identities": remaining,
            "scope_skipped": scope_skipped,
            "cancelled": cancelled,
            "background": state is not None,
            "progress_current": queried,
            "progress_total": total,
        },
    )
    return BulkIdentifyOut(
        queried_identities=queried,
        code_queries=code_queries,
        title_queries=title_queries,
        attempted_assets=attempted,
        identified=identified,
        online_identified=online_identified,
        catalog_reused=catalog_reused,
        local_optimized=local_optimized,
        unresolved=unresolved,
        provider_failures=failures,
        remaining_identities=remaining,
        scope_skipped=scope_skipped,
    )


def _start_library_worker(app_runtime: Runtime, task_id: str) -> None:
    if task_id in app_runtime.library_workers:
        return
    worker = asyncio.create_task(_run_library_worker(app_runtime, task_id), name=f"mdc-library-{task_id}")
    app_runtime.library_workers[task_id] = worker
    worker.add_done_callback(lambda _: app_runtime.library_workers.pop(task_id, None))


async def _run_library_worker(app_runtime: Runtime, task_id: str) -> None:
    try:
        with app_runtime.database.session() as session:
            checkpoint = library_checkpoint(session, task_id)
            if checkpoint is None:
                return
            state = LibraryJobState.model_validate(checkpoint.cursor)
        if state.operation == "scan":
            await asyncio.to_thread(_run_background_scan, app_runtime, task_id, state)
        else:
            with app_runtime.database.session() as session:
                repo = Repository(session)
                task = repo.get_task_run(task_id)
                library = repo.get_library(state.library_id)
                if task is None or library is None:
                    raise ValueError("library or task no longer exists")
                await _execute_identify(app_runtime, repo, library, state.identify, task, state)
                repo.save_checkpoint(CHECKPOINT_PREFIX + task_id, kind=task.kind, status=task.status)
    except LibraryWorkerStopped:
        pass
    except Exception as exc:
        logger.exception("library job %s failed", task_id)
        with app_runtime.database.session() as session:
            repo = Repository(session)
            task = repo.get_task_run(task_id)
            if task is not None:
                repo.finish_task_run(
                    task,
                    status="failed",
                    summary={
                        **task.summary,
                        "background": True,
                        "phase": "failed",
                    },
                    error=str(exc.detail) if isinstance(exc, HTTPException) else str(exc),
                )
                repo.save_checkpoint(CHECKPOINT_PREFIX + task_id, kind=task.kind, status="failed")
    finally:
        app_runtime.task_events.notify()


def _run_background_scan(app_runtime: Runtime, task_id: str, state: LibraryJobState) -> None:
    with app_runtime.database.session() as session:
        repo = Repository(session)
        task = repo.get_task_run(task_id)
        library = repo.get_library(state.library_id)
        if task is None or library is None:
            raise ValueError("library or task no longer exists")
        _execute_scan(app_runtime, repo, library, state.scan, task, background=True)
        repo.save_checkpoint(CHECKPOINT_PREFIX + task_id, kind=task.kind, status=task.status)
        if task.status == "succeeded":
            repo.clear_library_scan_items(task_id)


async def _queue_library_task(
    app_runtime: Runtime,
    state: LibraryJobState,
    *,
    retried_from: str | None = None,
) -> TaskRunOut:
    task, created = await asyncio.to_thread(
        _admit_library_task,
        app_runtime,
        state,
        background=True,
        retried_from=retried_from,
    )
    if created:
        _start_library_worker(app_runtime, task.id)
        app_runtime.task_events.notify()
    return task


async def _retry_library_task(app_runtime: Runtime, task: TaskRun, *, resume: bool = False) -> TaskRunOut:
    if task.status not in {"failed", "partial", "cancelled", "interrupted"}:
        raise HTTPException(409, "task has no failed or unfinished work to retry")
    with app_runtime.database.session() as session:
        checkpoint = library_checkpoint(session, task.id)
        if checkpoint is not None:
            old = LibraryJobState.model_validate(checkpoint.cursor)
            unfinished = task.status in {"cancelled", "interrupted", "failed"}
            retry_ids = None
            if old.operation == "identify":
                if not (resume or unfinished):
                    retry_ids = old.failed_asset_ids
                elif old.only_asset_ids is not None:
                    retry_ids = old.only_asset_ids - old.completed_asset_ids | old.failed_asset_ids
            state = LibraryJobState(
                library_id=old.library_id,
                operation=old.operation,
                scan=old.scan,
                identify=old.identify.model_copy(update={"skip_identified": True}),
                only_asset_ids=retry_ids,
                completed_asset_ids=(
                    old.completed_asset_ids - old.failed_asset_ids
                    if old.operation == "identify" and (resume or unfinished)
                    else set()
                ),
            )
        else:
            library = next(
                (row for row in Repository(session).list_libraries() if row.root_path == task.scope), None
            )
            if library is None:
                raise HTTPException(404, "library for this task no longer exists")
            state = LibraryJobState(
                library_id=library.id,
                operation="scan" if task.kind == "scan" else "identify",
                scan=ScanRequest(only_new=True),
                identify=BulkIdentifyRequest(continue_failed=True),
            )
    return await _queue_library_task(app_runtime, state, retried_from=task.id)


async def _poll_library_scans(app_runtime: Runtime) -> None:
    while True:
        try:
            with app_runtime.database.session() as session:
                due = due_scans(session, utc_now())
        except SQLAlchemyError:
            logger.exception("could not read library scan schedules")
            due = []
        for library_id in due:
            try:
                await _queue_library_task(
                    app_runtime,
                    LibraryJobState(
                        library_id=library_id,
                        operation="scan",
                        scan=ScanRequest(only_new=True),
                    ),
                )
            except HTTPException as exc:
                if exc.status_code not in {404, 409}:
                    logger.warning("could not schedule library scan: %s", exc.status_code)
            except SQLAlchemyError:
                logger.exception("could not queue scheduled library scan")
        await asyncio.sleep(60)


@app.get("/api/libraries/{library_id}/scan/schedule", response_model=ScanSchedule)
def get_scan_schedule(library_id: str, request: Request) -> ScanSchedule:
    with runtime(request).database.session() as session:
        if session.get(Library, library_id) is None:
            raise HTTPException(404, "library not found")
        row = session.get(LibraryScanSchedule, library_id)
        return ScanSchedule(interval_hours=row.interval_hours if row else 0)


@app.put("/api/libraries/{library_id}/scan/schedule", response_model=ScanSchedule)
def set_scan_schedule(library_id: str, request: Request, payload: ScanSchedule) -> ScanSchedule:
    with runtime(request).database.session() as session:
        if session.get(Library, library_id) is None:
            raise HTTPException(404, "library not found")
        row = session.get(LibraryScanSchedule, library_id)
        if payload.interval_hours:
            session.merge(
                LibraryScanSchedule(
                    library_id=library_id,
                    interval_hours=payload.interval_hours,
                    enabled_at=utc_now(),
                )
            )
        elif row is not None:
            session.delete(row)
    return payload


@app.post("/api/libraries/{library_id}/scan/jobs", response_model=TaskRunOut, status_code=202)
async def queue_scan_library(library_id: str, request: Request, payload: ScanRequest) -> TaskRunOut:
    return await _queue_library_task(
        runtime(request), LibraryJobState(library_id=library_id, operation="scan", scan=payload)
    )


@app.post("/api/libraries/{library_id}/identify/jobs", response_model=TaskRunOut, status_code=202)
async def queue_identify_library(
    library_id: str, request: Request, payload: BulkIdentifyRequest
) -> TaskRunOut:
    return await _queue_library_task(
        runtime(request),
        LibraryJobState(
            library_id=library_id,
            operation="identify",
            identify=payload,
        ),
    )


@app.post("/api/libraries/{library_id}/scan", response_model=ScanOut)
def scan_library(
    library_id: str,
    request: Request,
    repo: Repo,
    payload: ScanRequest | None = None,
) -> ScanOut:
    app_runtime = runtime(request)
    options = payload or ScanRequest()
    task, _ = _admit_library_task(
        app_runtime,
        LibraryJobState(library_id=library_id, operation="scan", scan=options),
        background=False,
    )
    return _execute_legacy_scan(app_runtime, repo, task.id, library_id, options)


def _execute_legacy_scan(
    app_runtime: Runtime,
    repo: Repository,
    task_id: str,
    library_id: str,
    options: ScanRequest,
) -> ScanOut:
    task = repo.get_task_run(task_id)
    library = repo.get_library(library_id)
    assert task is not None and library is not None
    try:
        return _execute_scan(app_runtime, repo, library, options, task, background=False)
    except Exception as exc:
        _fail_legacy_library_task(repo, task, exc)
        raise


@app.post("/api/libraries/{library_id}/identify", response_model=BulkIdentifyOut)
async def identify_library(
    library_id: str,
    payload: BulkIdentifyRequest,
    request: Request,
    repo: Repo,
) -> BulkIdentifyOut:
    app_runtime = runtime(request)
    admitted, _ = _admit_library_task(
        app_runtime,
        LibraryJobState(
            library_id=library_id,
            operation="identify",
            identify=payload,
        ),
        background=False,
    )
    task = repo.get_task_run(admitted.id)
    library = repo.get_library(library_id)
    assert task is not None and library is not None
    try:
        return await _execute_identify(app_runtime, repo, library, payload, task, None)
    except Exception as exc:
        _fail_legacy_library_task(repo, task, exc)
        raise


def _fail_legacy_library_task(repo: Repository, task: TaskRun, error: Exception) -> None:
    repo.rollback()
    message = str(error.detail) if isinstance(error, HTTPException) else str(error)
    repo.finish_task_run(task, status="failed", summary={}, error=message)
    repo.commit()


@app.get("/api/assets", response_model=list[AssetOut])
def list_assets(repo: Repo, state: str | None = None) -> list[AssetOut]:
    return [AssetOut.model_validate(item) for item in repo.list_assets(state=state)]


@app.get("/api/inbox", response_model=list[AssetInboxOut])
def list_inbox_assets(repo: Repo, state: str | None = None) -> list[AssetInboxOut]:
    output: list[AssetInboxOut] = []
    for asset in repo.list_assets():
        if asset.state == "identified":
            continue
        if state is not None and asset.state != state:
            continue
        hints = IdentityHints.model_validate(asset.hints)
        media_info = MediaTechnicalInfo.model_validate(asset.media_info or {})
        top = repo.top_pending_candidate(asset.id)
        top_match = None
        if top is not None:
            record = ProviderRecord.model_validate(top.record)
            evidence = [
                InboxMatchEvidenceOut.model_validate(item)
                for item in (top.evidence or [])
                if isinstance(item, dict)
            ]
            top_match = InboxMatchSummaryOut(
                candidate_id=top.id,
                provider=top.provider,
                title=record.title,
                score=top.score,
                decision=top.decision,
                evidence=evidence,
            )
        output.append(
            AssetInboxOut(
                id=asset.id,
                library_id=asset.library_id,
                path=asset.path,
                state=asset.state,
                hints=AssetInboxHintsOut(
                    family=hints.family.value,
                    category=hints.category,
                    code=hints.code,
                    title=hints.title,
                    media_locator=hints.media_locator,
                    studio=hints.studio,
                    series=hints.series,
                    actors=hints.actors,
                ),
                media_info=AssetInboxMediaOut(
                    video_codec=media_info.video_codec,
                    audio_codec=media_info.audio_codec,
                    hdr_format=media_info.hdr_format,
                    quality_label=media_info.quality_label,
                ),
                top_match=top_match,
            )
        )
    return output


@app.post("/api/inbox/batch/accept", response_model=InboxBatchResultOut)
async def batch_accept_inbox(
    payload: InboxBatchRequest,
    request: Request,
    repo: Repo,
) -> InboxBatchResultOut:
    succeeded = 0
    skipped = 0
    errors: list[str] = []
    app_runtime = runtime(request)
    for asset_id in payload.asset_ids:
        asset = repo.get_asset(asset_id)
        if asset is None or asset.state == "identified":
            skipped += 1
            continue
        candidate = repo.top_pending_candidate(asset_id)
        if candidate and any(
            item.get("kind") in {"ambiguous_move", "ambiguous_edition", "identity_conflict"}
            for item in candidate.evidence
        ):
            skipped += 1
            continue
        if candidate is None:
            local = repo.accept_local_candidate(asset_id)
            if local is None:
                skipped += 1
                continue
            await app_runtime.translator.translate_work(repo, local)
            await _ensure_artwork_cached(local, app_runtime, repo)
            succeeded += 1
            continue
        try:
            work = repo.accept_candidate(candidate.id)
            await app_runtime.translator.translate_work(repo, work)
            await _ensure_artwork_cached(work, app_runtime, repo)
            succeeded += 1
        except LookupError as exc:
            errors.append(f"{asset_id}: {exc}")
    return InboxBatchResultOut(
        attempted=len(payload.asset_ids),
        succeeded=succeeded,
        skipped=skipped,
        errors=tuple(errors[:20]),
    )


@app.post("/api/inbox/batch/ignore", response_model=InboxBatchResultOut)
def batch_ignore_inbox(payload: InboxBatchRequest, repo: Repo) -> InboxBatchResultOut:
    succeeded = 0
    skipped = 0
    errors: list[str] = []
    for asset_id in payload.asset_ids:
        asset = repo.get_asset(asset_id)
        if asset is None:
            skipped += 1
            continue
        if asset.state == "identified":
            skipped += 1
            continue
        try:
            repo.ignore_asset(asset_id, reason="user-junk")
            succeeded += 1
        except LookupError as exc:
            errors.append(f"{asset_id}: {exc}")
    return InboxBatchResultOut(
        attempted=len(payload.asset_ids),
        succeeded=succeeded,
        skipped=skipped,
        errors=tuple(errors[:20]),
    )


@app.post("/api/inbox/batch/actor", response_model=InboxBatchResultOut)
def batch_apply_actor_inbox(
    payload: InboxBatchActorRequest,
    request: Request,
    repo: Repo,
) -> InboxBatchResultOut:
    """Apply a confirmed actor to selected no-code inbox assets without directory rules."""

    succeeded = 0
    skipped = 0
    errors: list[str] = []
    app_runtime = runtime(request)
    actor_name = payload.actor.strip()
    existing_profile = app_runtime.non_jav_actor_store.get(actor_name)
    if existing_profile is None:
        app_runtime.non_jav_actor_store.upsert(
            build_non_jav_actor_profile(
                name=actor_name,
                aliases=(),
                groups=("user-batch",),
                categories=(payload.category,),
            )
        )
    for asset_id in payload.asset_ids:
        asset = repo.get_asset(asset_id)
        if asset is None:
            skipped += 1
            continue
        library = repo.get_library(asset.library_id)
        if library is None:
            skipped += 1
            continue
        hints = IdentityHints.model_validate(asset.hints)
        if hints.code is not None:
            skipped += 1
            continue
        existing_work = repo.get_work(asset.work_id) if asset.work_id is not None else None
        if existing_work is not None and repo.work_has_verified_evidence(existing_work.id):
            skipped += 1
            continue
        try:
            root = Path(library.root_path).resolve()
            current_path = Path(asset.path).resolve()
            updated_hints = hints.model_copy(
                update={
                    "actors": (actor_name,),
                    "category": payload.category,
                    "family": family_for_category(payload.category),
                    "alias_evidence": (*hints.alias_evidence, "directory-actor:confirmed"),
                }
            )
            repo.update_asset_hints(asset, updated_hints)
            record = build_local_catalog_record(
                library_id=library.id,
                root=root,
                path=current_path,
                hints=updated_hints,
                actor_directory=current_path.parent,
            )
            repo.refresh_local_catalog_asset(asset, record)
            succeeded += 1
        except (LookupError, ValueError, OSError) as exc:
            errors.append(f"{asset_id}: {exc}")
    return InboxBatchResultOut(
        attempted=len(payload.asset_ids),
        succeeded=succeeded,
        skipped=skipped,
        errors=tuple(errors[:20]),
    )


@app.get("/api/assets/{asset_id}", response_model=AssetOut)
def get_asset(asset_id: str, repo: Repo) -> AssetOut:
    asset = repo.get_asset(asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="asset not found")
    return AssetOut.model_validate(asset)


@app.post("/api/assets/{asset_id}/identify", response_model=IdentifyOut)
async def identify_asset(
    asset_id: str,
    request: Request,
    repo: Repo,
    payload: IdentifyRequest | None = None,
) -> IdentifyOut:
    asset = repo.get_asset(asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="asset not found")
    if payload is not None and (payload.source_url or payload.title or payload.external_ids):
        hints = _override_hints(IdentityHints.model_validate(asset.hints), payload)
        repo.update_asset_hints(asset, hints)
    try:
        app_runtime = runtime(request)
        result = await IdentifyService(repo, app_runtime.providers).identify(asset_id)
    except ProviderIdentityConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    current_hints = IdentityHints.model_validate(asset.hints)
    if result.accepted_work_id is None and current_hints.code is None and not current_hints.ambiguous_move:
        local_work = repo.accept_local_candidate(asset.id)
        if local_work is not None:
            result = result.model_copy(update={"accepted_work_id": local_work.id})
    if result.accepted_work_id is not None:
        work = repo.get_work(result.accepted_work_id)
        if work is not None:
            await app_runtime.translator.translate_work(repo, work)
            await _ensure_artwork_cached(work, app_runtime, repo)
    return IdentifyOut.model_validate(result.model_dump())


@app.get("/api/assets/{asset_id}/candidates", response_model=list[CandidateOut])
def list_candidates(asset_id: str, repo: Repo) -> list[CandidateOut]:
    if repo.get_asset(asset_id) is None:
        raise HTTPException(status_code=404, detail="asset not found")
    return [_candidate_out(item) for item in repo.list_candidates(asset_id)]


@app.post(
    "/api/assets/{asset_id}/manual-candidate",
    response_model=CandidateOut,
    status_code=status.HTTP_201_CREATED,
)
def create_manual_candidate(
    asset_id: str,
    payload: ManualCandidateRequest,
    repo: Repo,
) -> CandidateOut:
    asset = repo.get_asset(asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="asset not found")
    hints = IdentityHints.model_validate(asset.hints)
    title = (payload.title or hints.title or hints.term).strip()
    if not title:
        raise HTTPException(status_code=422, detail="manual candidate requires a title")
    identity_payload = payload.model_dump_json(
        exclude_none=True,
        exclude=None if payload.independent else {"independent"},
    )
    external_id = hashlib.sha256(f"{asset.id}:{identity_payload}".encode()).hexdigest()[:24]
    record = ProviderRecord(
        provider="local-manual",
        external_id=external_id,
        code=None if payload.independent else hints.code,
        title=title,
        family=hints.family,
        category=hints.category,
        studio=payload.studio or hints.studio,
        series=payload.series or hints.series,
        plot=payload.plot,
        actors=payload.actors or hints.actors,
        tags=payload.tags,
        fingerprints={} if payload.independent else hints.fingerprints,
        language="zh" if hints.family.value == "chinese" else None,
    )
    candidate = ScoredCandidate(
        record=record,
        score=1,
        decision=MatchDecision.REVIEW,
        evidence=(
            MatchEvidence(
                kind="manual_independent" if payload.independent else "manual",
                contribution=1,
                detail="user-created local candidate",
            ),
        ),
    )
    row = repo.save_candidates(asset, [candidate])[0]
    return _candidate_out(row)


@app.get("/api/matching/replay", response_model=MatchingReplay)
def matching_replay(repo: Repo) -> MatchingReplay:
    return replay_feedback(repo.match_feedback())


@app.post("/api/candidates/{candidate_id}/accept", response_model=WorkOut)
async def accept_candidate(candidate_id: str, request: Request, repo: Repo) -> WorkOut:
    try:
        candidate = repo.get_candidate(candidate_id)
        if candidate is None:
            raise LookupError(f"candidate {candidate_id} not found")
        asset = repo.get_asset(candidate.asset_id)
        if asset is None:
            raise LookupError(f"asset {candidate.asset_id} not found")
        feedback = capture_feedback(asset.hints, candidate, repo.list_candidates(asset.id))
        work = repo.accept_candidate(candidate_id)
        if feedback is not None:
            repo.save_match_feedback(feedback)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    app_runtime = runtime(request)
    await app_runtime.translator.translate_work(repo, work)
    await _ensure_artwork_cached(work, app_runtime, repo)
    return _work_out(repo, work)


@app.get("/api/collections", response_model=list[CollectionOut])
def list_collections(
    request: Request,
    repo: Repo,
    kind: CollectionKind | None = None,
    q: str | None = None,
    seed_if_empty: bool = False,
) -> list[CollectionOut]:
    cache = runtime(request).response_cache
    cache_key = collections_list_key(kind=kind.value if kind else None, q=q)
    if seed_if_empty and not repo.list_collections():
        repo.seed_collections_from_works()
    version = library_version(repo._session, "collections")
    if not seed_if_empty:
        cached = cache.get_json(cache_key, version=version)
        if cached is not None:
            return [CollectionOut.model_validate(item) for item in cached]
    output: list[CollectionOut] = []
    counts = repo.work_counts_by_collection()
    for item in repo.list_collections(kind=kind, q=q):
        work_count = counts.get(item.id, 0)
        output.append(
            CollectionOut(
                id=item.id,
                name=item.name,
                kind=CollectionKind(item.kind),
                aliases=list(item.aliases or []),
                description=item.description,
                work_count=work_count,
                created_at=item.created_at,
                updated_at=item.updated_at,
            )
        )
    cache.set_json(
        cache_key,
        [item.model_dump(mode="json") for item in output],
        ttl_seconds=TTL_COLLECTIONS,
        version=version,
    )
    return output


@app.post("/api/collections/seed", response_model=CollectionSeedResultOut)
def seed_collections(request: Request, repo: Repo) -> CollectionSeedResultOut:
    result = repo.seed_collections_from_works()
    runtime(request).response_cache.invalidate_prefix("collections:")
    return CollectionSeedResultOut(
        collections_total=int(result.get("collections_total", 0)),
        collections_created=int(result.get("collections_created", 0)),
        links_added=int(result.get("links_added", 0)),
        kind_series=int(result.get("kind_series", 0)),
        kind_studio=int(result.get("kind_studio", 0)),
        kind_platform=int(result.get("kind_platform", 0)),
        kind_label=int(result.get("kind_label", 0)),
    )


@app.get("/api/collections/{collection_id}", response_model=CollectionOut)
def get_collection(collection_id: str, request: Request, repo: Repo) -> CollectionOut:
    cache = runtime(request).response_cache
    version = library_version(repo._session, "collections")
    cache_key = collection_detail_key(collection_id)
    cached = cache.get_json(cache_key, version=version)
    if cached is not None:
        return CollectionOut.model_validate(cached)
    item = repo.get_collection(collection_id)
    if item is None:
        raise HTTPException(status_code=404, detail="collection not found")
    output = CollectionOut(
        id=item.id,
        name=item.name,
        kind=CollectionKind(item.kind),
        aliases=list(item.aliases or []),
        description=item.description,
        work_count=repo.work_count_for_collection(item.id),
        created_at=item.created_at,
        updated_at=item.updated_at,
    )
    cache.set_json(cache_key, output.model_dump(mode="json"), ttl_seconds=TTL_COLLECTIONS, version=version)
    return output


@app.get("/api/works")
def list_works(
    request: Request,
    repo: Repo,
    collection_id: str | None = None,
    collection_kind: CollectionKind | None = None,
    collection: str | None = None,
    tag: Annotated[list[str] | None, Query()] = None,
    compact: bool = False,
) -> Response:
    """Lean library cards: slim JSON, Redis raw-byte cache, no Pydantic re-validate on hit.

    Client overlays ``want_list`` from ``/api/library-prefs`` so the shared cache stays
    user-agnostic and responses stay fast (~raw Redis GET + gzip).
    """

    app_runtime = runtime(request)
    selected_tags = tuple(sorted({item.strip() for item in (tag or []) if item and item.strip()}))
    cache = app_runtime.response_cache
    version = library_version(repo._session, "works")
    cache_key = works_list_key(
        collection_id=collection_id,
        collection_kind=collection_kind.value if collection_kind else None,
        collection=collection,
        tags=selected_tags,
    )
    if compact:
        cache_key = f"works:list:compact:{cache_key}"
    cached_raw = cache.get_raw(cache_key, version=version)
    if cached_raw is not None:
        return Response(content=cached_raw, media_type="application/json")

    works = [
        work
        for work in repo.list_works(
            collection_id=collection_id,
            collection_kind=collection_kind,
            collection_name=collection,
            lean=True,
        )
        if not selected_tags or work_matches_tags(work.tags, selected_tags)
    ]
    results = _library_cards(
        repo,
        works,
        app_runtime.settings.data_dir,
        all_works=not (collection_id or collection_kind or collection or selected_tags),
    )
    payload = [
        _slim_work_card_dict(item.model_dump(mode="json", exclude_defaults=compact)) for item in results
    ]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    cache.set_raw(cache_key, raw, ttl_seconds=TTL_WORKS, version=version)
    return Response(content=raw, media_type="application/json")


@app.get("/api/works/search", response_model=WorkSearchOut)
def search_works(
    request: Request,
    repo: Repo,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    limit: Annotated[int, Query(ge=1, le=100)] = 48,
    offset: Annotated[int, Query(ge=0)] = 0,
    category: str | None = None,
    tag: Annotated[list[str] | None, Query()] = None,
) -> WorkSearchOut:
    """Rank local metadata, returning the strongest matching field for each visible card."""

    app_runtime = runtime(request)
    selected_tags = tuple(sorted({value.strip() for value in tag or () if value.strip()}))
    hits, total = app_runtime.library_search.search_ranked(
        repo._session,
        q,
        category=category,
        tags=selected_tags,
        offset=offset,
        limit=limit,
    )
    ids = [hit.work_id for hit in hits]
    cards = _cards_by_id(repo, ids, app_runtime)
    items = [cards[key] for key in ids if key in cards]
    return WorkSearchOut(
        items=items,
        total=total,
        offset=offset,
        limit=limit,
        query=q.strip(),
        match_reasons={hit.work_id: hit.reason for hit in hits if hit.work_id in cards},
    )


@app.get("/api/works/tags", response_model=WorkTagFacetsOut)
def list_work_tag_facets(
    request: Request,
    repo: Repo,
    limit: Annotated[int, Query(ge=1, le=200)] = 40,
) -> WorkTagFacetsOut:
    """Popular normalized genre tags for the films filter bar."""

    cache = runtime(request).response_cache
    version = library_version(repo._session, "search")
    cache_key = works_tags_key(limit)
    cached = cache.get_json(cache_key, version=version)
    if cached is not None:
        return WorkTagFacetsOut.model_validate(cached)
    facets = facet_tags(repo.work_tags(), limit=limit)
    output = WorkTagFacetsOut(
        tags=[
            WorkTagFacetOut(id=tag.id, name=tag.name, count=count, aliases=list(tag.aliases))
            for name, count in facets
            if (tag := resolve_tag(name)) is not None
        ]
    )
    cache.set_json(cache_key, output.model_dump(mode="json"), ttl_seconds=TTL_TAGS, version=version)
    return output


@app.get("/api/categories", response_model=CategoriesOut)
def list_categories(
    request: Request,
    repo: Repo,
    only_with_works: Annotated[bool, Query()] = False,
) -> CategoriesOut:
    """Curated category grid: local covers + library facet counts."""

    app_runtime = runtime(request)
    cache = app_runtime.response_cache
    version = library_version(repo._session, "search")
    cache_key = categories_key(only_with_works=only_with_works)
    cached = cache.get_json(cache_key, version=version)
    if cached is not None:
        return CategoriesOut.model_validate(cached)
    counts = facet_count_map(repo.work_tags())
    rows = build_category_list(
        app_runtime.settings.data_dir,
        facet_counts=counts,
        only_with_works=only_with_works,
    )
    output = CategoriesOut(
        categories=[
            CategoryOut(
                id=row.id,
                slug=row.slug,
                label=row.label,
                image_url=row.image_url,
                work_count=row.work_count,
                aliases=list(row.aliases),
                parent_id=row.parent_id,
                path=list(row.path),
            )
            for row in rows
        ]
    )
    cache.set_json(cache_key, output.model_dump(mode="json"), ttl_seconds=TTL_CATEGORIES, version=version)
    return output


@app.get("/api/category-covers/{filename}")
def category_cover_image(filename: str, request: Request) -> Response:
    app_runtime = runtime(request)
    image_path = resolve_cover_file(app_runtime.settings.data_dir, filename)
    if image_path is None:
        raise HTTPException(status_code=404, detail="image not found")
    return FileResponse(
        image_path,
        media_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
    )


@app.post("/api/works/lookup", response_model=WorkLookupOut)
async def lookup_work_by_code(
    payload: WorkLookupRequest,
    request: Request,
    repo: Repo,
) -> WorkLookupOut:
    app_runtime = runtime(request)
    selected = select_metadata_providers(app_runtime.providers, payload.providers)
    if payload.source_url:
        hints = IdentityHints(
            term=payload.source_url,
            mode=QueryMode.URL,
            family=ContentFamily.UNKNOWN,
            category=MediaCategory.OTHER,
            source_url=payload.source_url,
            external_ids=payload.external_ids,
        )
        scope = payload.source_url
    elif payload.external_ids:
        first_value = next(iter(payload.external_ids.values()))
        hints = IdentityHints(
            term=first_value,
            mode=QueryMode.EXTERNAL_ID,
            family=ContentFamily.UNKNOWN,
            category=MediaCategory.OTHER,
            external_ids=payload.external_ids,
        )
        scope = first_value
    else:
        if not payload.code:
            raise HTTPException(status_code=422, detail="code, source_url, or external_ids required")
        code, family = parse_catalog_code(payload.code, MediaCategory.JAPAN)
        if code is None:
            raise HTTPException(status_code=422, detail="code is not a supported media identity")
        hints = IdentityHints(
            term=code,
            mode=QueryMode.CODE,
            family=family,
            category={
                ContentFamily.JAV: MediaCategory.JAPAN,
                ContentFamily.CHINESE: MediaCategory.CHINA,
                ContentFamily.KOREAN: MediaCategory.KOREA,
                ContentFamily.WESTERN: MediaCategory.EUROPE,
            }.get(family, MediaCategory.OTHER),
            code=code,
        )
        scope = code
    task = repo.create_task_run(kind="lookup", scope=scope)
    # Provider requests can take minutes; never hold SQLite's writer during I/O.
    repo.commit()

    batch = await app_runtime.providers.search(hints, provider_ids=selected)
    ranked = rank_candidates(hints, batch.records)
    accepted = [item for item in ranked if item.decision is MatchDecision.ACCEPT]
    existing = repo.find_work_by_code(hints.code) if hints.code else None
    if existing is not None:
        accepted = [item for item in accepted if repo.can_merge_provider_record(existing, item.record)]
    else:
        # Even without a local code hit, a source can reuse an external ID.
        # Check the target before an upsert can overwrite a different edition.
        for index, candidate in enumerate(accepted):
            try:
                existing = repo.provider_import_target(candidate.record)
            except ProviderIdentityConflict:
                continue
            accepted = accepted[index:]
            break
        else:
            accepted = []
    if not accepted:
        repo.finish_task_run(
            task,
            status="partial" if batch.records or batch.failures else "succeeded",
            summary={
                "records": len(batch.records),
                "accepted": 0,
                "failures": len(batch.failures),
            },
        )
        return WorkLookupOut(work=None, matched_records=len(batch.records), failures=batch.failures)
    primary = accepted[0].record
    work = (
        repo.merge_provider_into_work(existing, primary, overwrite=True, ranked_cast=True)
        if existing is not None
        else repo.upsert_provider_record(primary, overwrite=True, ranked_cast=True)
    )
    for candidate in accepted[1:]:
        record = candidate.record
        if (
            record.code
            and primary.code
            and is_format_equivalent(record.code, primary.code)
            and repo.can_merge_provider_record(work, record)
        ):
            repo.merge_provider_into_work(work, record, ranked_cast=True)
    repo.commit()
    await app_runtime.translator.translate_work(repo, work)
    await _ensure_artwork_cached(work, app_runtime, repo)
    repo.finish_task_run(
        task,
        status="partial" if batch.failures else "succeeded",
        summary={
            "records": len(batch.records),
            "accepted": len(accepted),
            "failures": len(batch.failures),
            "work_id": work.id,
        },
    )
    _invalidate_library_caches(runtime(request).response_cache)
    return WorkLookupOut(
        work=_work_out(repo, work),
        matched_records=len(accepted),
        failures=batch.failures,
    )


@app.get("/api/works/{work_id}", response_model=WorkDetailOut)
def get_work(work_id: str, request: Request, repo: Repo) -> WorkDetailOut:
    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(status_code=404, detail="work not found")
    return _work_detail_out(repo, work, runtime(request))


@app.get("/api/works/{work_id}/related", response_model=WorkRelatedOut)
def get_related_works(
    work_id: str,
    request: Request,
    repo: Repo,
    limit: Annotated[int, Query(ge=1, le=48)] = 18,
) -> WorkRelatedOut:
    """Same-actor and same-genre works for the dedicated detail page strips."""

    app_runtime = runtime(request)
    started = monotonic()
    related = app_runtime.library_search.related(repo._session, work_id, limit)
    ranked = monotonic()
    if related is None:
        raise HTTPException(status_code=404, detail="work not found")
    actors, tags = related
    cards = _cards_by_id(repo, [*actors, *tags], app_runtime)
    finished = monotonic()
    if finished - started >= 0.5:
        logger.warning(
            "Slow related lookup rank_ms=%.0f cards_ms=%.0f count=%d",
            (ranked - started) * 1000,
            (finished - ranked) * 1000,
            len(cards),
        )
    return WorkRelatedOut(
        by_actor=[cards[key] for key in actors if key in cards],
        by_tag=[cards[key] for key in tags if key in cards],
    )


@app.patch("/api/works/{work_id}", response_model=WorkDetailOut)
def update_work(work_id: str, payload: WorkUpdateRequest, request: Request) -> WorkDetailOut:
    if (
        payload.title is None
        and payload.actors is None
        and payload.studio is None
        and payload.series is None
        and payload.tags is None
        and payload.plot is None
        and payload.runtime_seconds is None
        and payload.field_locks is None
    ):
        raise HTTPException(status_code=422, detail="no editable fields provided")
    app_runtime = runtime(request)
    with app_runtime.database.session() as session:
        repo = Repository(session)
        work = repo.begin_work_update(work_id)
        if work is None:
            raise HTTPException(status_code=404, detail="work not found")
        try:
            repo.update_work_fields(
                work,
                title=payload.title,
                actors=list(payload.actors) if payload.actors is not None else None,
                studio=payload.studio,
                series=payload.series,
                tags=list(payload.tags) if payload.tags is not None else None,
                plot=payload.plot,
                runtime_seconds=payload.runtime_seconds,
                only_missing=payload.only_missing,
                lock_edited=payload.lock_edited,
            )
            if payload.field_locks is not None:
                repo.set_field_locks(work, list(payload.field_locks))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # Finish on this worker. Waiting for dependency teardown can deadlock
        # an async fill that needs SQLite's writer on the event loop.
        repo.commit()
        _invalidate_library_caches(app_runtime.response_cache)
        return _work_detail_out(repo, work, app_runtime)


@app.put("/api/works/{work_id}/locks", response_model=WorkDetailOut)
def update_work_locks(work_id: str, payload: WorkLocksRequest, request: Request) -> WorkDetailOut:
    unknown = [field for field in payload.locks if field not in LOCKABLE_WORK_FIELDS]
    if unknown:
        raise HTTPException(status_code=422, detail=f"unsupported lock fields: {', '.join(unknown)}")
    app_runtime = runtime(request)
    with app_runtime.database.session() as session:
        repo = Repository(session)
        work = repo.begin_work_update(work_id)
        if work is None:
            raise HTTPException(status_code=404, detail="work not found")
        repo.set_field_locks(work, list(payload.locks))
        repo.commit()
        return _work_detail_out(repo, work, app_runtime)


@app.post("/api/works/{work_id}/artwork/prefer", response_model=WorkDetailOut)
def prefer_work_poster(
    work_id: str,
    payload: WorkPosterPreferRequest,
    request: Request,
    repo: Repo,
) -> WorkDetailOut:
    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(status_code=404, detail="work not found")
    app_runtime = runtime(request)
    try:
        repo.prefer_work_poster(
            work,
            artwork_index=payload.artwork_index,
            artwork_root=app_runtime.settings.data_dir / "artwork",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    preferred_local = work.artwork[0].get("local_path") if work.artwork else None
    if isinstance(preferred_local, str) and preferred_local:
        poster_path = Path(preferred_local)
        directory_index.invalidate(poster_path.parent)
        ensure_list_thumbnail(poster_path.parent, poster_path)
    _invalidate_library_caches(app_runtime.response_cache)
    return _work_detail_out(repo, work, app_runtime)


_FALLBACK_QUOTA: dict[int, RescrapeQuota] = {}


def _fallback_rescrape_quota(settings: Settings) -> RescrapeQuota:
    key = id(settings)
    if key not in _FALLBACK_QUOTA:
        _FALLBACK_QUOTA[key] = RescrapeQuota(
            settings.rescrape_daily_quota, path=settings.data_dir / "rescrape-quota.json"
        )
    return _FALLBACK_QUOTA[key]


@app.post("/api/works/{work_id}/refresh", response_model=IdentifyOut)
async def refresh_work_metadata(
    work_id: str,
    request: Request,
    repo: Repo,
    payload: WorkRefreshRequest | None = None,
) -> IdentifyOut:
    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(status_code=404, detail="work not found")
    asset = repo.first_asset_for_work(work.id)
    asset_id = asset.id if asset is not None else work.id
    original_code = work.primary_code
    app_runtime = runtime(request)
    selected = select_metadata_providers(app_runtime.providers, payload.providers if payload else None)
    code, family = parse_catalog_code(original_code or "", MediaCategory(work.category))
    if code:
        hints = IdentityHints(
            term=code,
            mode=QueryMode.CODE,
            family=family,
            category=MediaCategory(work.category),
            code=code,
        )
    elif asset is not None:
        hints = IdentityHints.model_validate(asset.hints)
    else:
        raise HTTPException(status_code=409, detail="work has no refreshable identity")
    locks = set(work.field_locks or [])
    if locks >= LOCKABLE_WORK_FIELDS:
        # Nothing a rescrape could change; do not spend provider budget.
        raise HTTPException(status_code=409, detail="all metadata fields are locked")
    quota = app_runtime.rescrape_quota or _fallback_rescrape_quota(app_runtime.settings)
    eligible = app_runtime.providers.eligible_ids(hints, selected)
    exempt = [item for item in eligible if item in _RESCRAPE_QUOTA_EXEMPT]
    allowed, exhausted = quota.consume(item for item in eligible if item not in _RESCRAPE_QUOTA_EXEMPT)
    repo.commit()
    batch = (
        await app_runtime.providers.search(hints, provider_ids=tuple(allowed + exempt))
        if allowed or exempt
        else SearchBatch(records=(), failures=())
    )
    repo._session.expire_all()
    current = repo.get_work(work_id)
    if current is None:
        raise HTTPException(status_code=404, detail="work not found")
    if current.primary_code != original_code:
        raise HTTPException(status_code=409, detail="work identity changed during lookup")
    winner = next(
        (
            item.record
            for item in rank_candidates(hints, batch.records)
            if item.decision is MatchDecision.ACCEPT and repo.can_merge_provider_record(current, item.record)
        ),
        None,
    )
    if winner is None and exhausted and not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"forced rescrape daily quota exceeded: {', '.join(sorted(exhausted))}",
            headers={"Retry-After": str(quota.seconds_until_reset())},
        )
    if winner is not None:
        if set(current.field_locks or []) >= LOCKABLE_WORK_FIELDS:
            raise HTTPException(status_code=409, detail="all metadata fields are locked")
        repo.merge_provider_into_work(current, winner, overwrite=True, ranked_cast=True)
        repo.commit()
        await app_runtime.translator.translate_work(repo, current)
        await _ensure_artwork_cached(current, app_runtime, repo)
        _invalidate_library_caches(app_runtime.response_cache)
    return IdentifyOut(
        asset_id=asset_id,
        candidate_ids=(winner.external_id,) if winner is not None else (),
        accepted_work_id=work_id if winner is not None else None,
        selected_provider=winner.provider if winner is not None else None,
        failures=batch.failures,
    )


@app.post("/api/works/translate", response_model=BulkTranslateOut)
async def translate_work_titles(
    payload: BulkTranslateRequest,
    request: Request,
    repo: Repo,
) -> BulkTranslateOut:
    works = repo.list_works()
    translator = runtime(request).translator
    candidates = [work for work in works if translator.work_needs_translation(work)]
    selected = candidates[: payload.limit]
    translated = 0
    skipped = 0
    failed = 0
    errors: list[str] = []
    for work in selected:
        result = await translator.translate_work(repo, work, retry_failed_only=True)
        if result.status == "translated":
            translated += 1
        elif result.status == "skipped":
            skipped += 1
        else:
            failed += 1
            errors.append(f"{work.primary_code or work.id}: {result.detail or 'translation failed'}")
    remaining = max(0, len(candidates) - len(selected))
    task = repo.create_task_run(kind="translate:title", scope="works")
    repo.finish_task_run(
        task,
        status="partial" if failed else "succeeded",
        summary={
            "attempted": len(selected),
            "translated": translated,
            "skipped": skipped,
            "failed": failed,
            "remaining": remaining,
        },
    )
    repo.commit()
    if translated:
        _invalidate_library_caches(runtime(request).response_cache)
    return BulkTranslateOut(
        attempted=len(selected),
        translated=translated,
        skipped=skipped,
        failed=failed,
        remaining=remaining,
        errors=tuple(errors[:20]),
    )


@app.get("/api/works/{work_id}/nfo", response_class=PlainTextResponse)
def work_nfo(work_id: str, repo: Repo) -> Response:
    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(status_code=404, detail="work not found")
    return PlainTextResponse(
        build_nfo(
            work,
            repo.identities_for_work(work.id),
            series_names=repo.series_names_for_work(work.id),
        ),
        media_type="application/xml",
    )


@app.get("/api/subtitles/subtitlecat", response_model=SubtitleLookupOut)
def subtitlecat_lookup(code: str, request: Request) -> SubtitleLookupOut:
    """Read-only dry run: best SubtitleCat zh subtitle for a 番号 (nothing is written)."""

    cleaned = code.strip()
    if not cleaned or len(cleaned) > 64:
        raise HTTPException(status_code=422, detail="code required")
    fetcher = runtime(request).settings.subtitlecat_fetcher()
    fetcher.min_interval_seconds = 0
    try:
        pick = fetcher.lookup(cleaned)
    except httpx.HTTPError as exc:
        return SubtitleLookupOut(code=cleaned, found=False, error=f"{type(exc).__name__}: {exc}"[:300])
    finally:
        fetcher.close()
    if pick is None:
        return SubtitleLookupOut(code=cleaned, found=False)
    return SubtitleLookupOut(
        code=cleaned, found=True, lang=pick.lang, url=pick.url, detail_url=pick.detail_url, name=pick.name
    )


@app.get("/api/works/{work_id}/artwork/{kind}", response_class=FileResponse)
def work_artwork_file(work_id: str, kind: str, request: Request, repo: Repo) -> Response:
    if kind not in {"poster", "fanart", "thumb", "package-portrait"}:
        raise HTTPException(status_code=404, detail="artwork kind not found")
    # Ordinary covers need only an existence check. Loading the entire Work
    # also decodes plot, reviews, artwork and provider snapshots for every tile.
    root = runtime(request).settings.data_dir / "artwork" / work_id
    if kind == "package-portrait":
        work = repo._session.scalar(
            select(Work)
            .where(Work.id == work_id)
            .options(load_only(Work.artwork, Work.field_locks, raiseload=True))
        )
        if work is None:
            raise HTTPException(status_code=404, detail="work not found")
        path = package_portrait(work, root)
    else:
        if repo._session.scalar(select(Work.id).where(Work.id == work_id)) is None:
            raise HTTPException(status_code=404, detail="work not found")
        path = next((item for item in sorted(root.glob(f"{kind}.*")) if item.is_file()), None)
    if path is None:
        raise HTTPException(status_code=404, detail="cached artwork not found")
    try:
        stat = path.stat()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="cached artwork not found") from exc
    media_type, _ = mimetypes.guess_type(str(path))
    # Revalidate on each visit so a changed preference is visible immediately.
    # Nanoseconds and inode also distinguish same-sized replacements.
    signature = f"{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_size}"
    etag = '"' + hashlib.blake2s(signature.encode(), digest_size=16).hexdigest() + '"'
    headers = {"Cache-Control": "private, no-cache", "ETag": etag}
    validators = request.headers.get("if-none-match", "")
    if any(value.strip().removeprefix("W/") in {etag, "*"} for value in validators.split(",")):
        return Response(status_code=304, headers=headers)
    return FileResponse(
        path, media_type=media_type or "application/octet-stream", stat_result=stat, headers=headers
    )


@app.post("/api/works/{work_id}/artwork/download", response_model=ArtworkDownloadResult)
async def download_work_artwork(work_id: str, request: Request, repo: Repo) -> ArtworkDownloadResult:
    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(status_code=404, detail="work not found")
    app_runtime = runtime(request)
    result, local_paths = await ArtworkStore(
        app_runtime.settings.data_dir / "artwork",
        app_runtime.http,
        max_bytes=app_runtime.settings.artwork_max_bytes,
    ).acquire(work)
    # Keep network I/O outside the write transaction. A fresh, short transaction also
    # avoids SQLite read-to-write upgrade conflicts when several works are cached at once.
    with app_runtime.database.session() as write_session:
        write_repo = Repository(write_session)
        stored_work = write_repo.get_work(work_id)
        if stored_work is None:
            raise HTTPException(status_code=404, detail="work not found")
        task = write_repo.create_task_run(
            kind="artwork",
            scope=stored_work.primary_code or stored_work.title,
        )
        write_repo.update_artwork_local_paths(stored_work, local_paths)
        write_repo.finish_task_run(
            task,
            status="partial" if result.failed else "succeeded",
            summary={
                "downloaded": result.downloaded,
                "cached": result.cached,
                "failed": result.failed,
            },
        )
    _invalidate_library_caches(app_runtime.response_cache)
    return result


def _work_has_uncached_remote_artwork(work: Work) -> bool:
    return any(
        isinstance(item, dict)
        and isinstance(item.get("url"), str)
        and str(item["url"]).startswith(("http://", "https://"))
        and not (
            isinstance(item.get("local_path"), str)
            and item.get("local_path")
            and Path(str(item["local_path"])).is_file()
        )
        for item in (work.artwork or [])
    )


@app.post("/api/works/artwork/backfill", response_model=ArtworkBackfillOut)
async def backfill_recent_artwork(
    request: Request,
    repo: Repo,
    limit: int = Query(default=50, ge=1, le=200),
) -> ArtworkBackfillOut:
    """Cheap optional backfill: download covers for recent works still on remote URLs."""

    app_runtime = runtime(request)
    all_works = repo.list_works()
    eligible = [work for work in all_works if _work_has_uncached_remote_artwork(work)]
    works = eligible[:limit] if eligible else all_works[:limit]
    scanned = 0
    downloaded = 0
    cached = 0
    failed = 0
    actors_localized = 0
    for work in works:
        scanned += 1
        if _work_has_uncached_remote_artwork(work):
            result, local_paths = await ArtworkStore(
                app_runtime.settings.data_dir / "artwork",
                app_runtime.http,
                max_bytes=app_runtime.settings.artwork_max_bytes,
            ).acquire(work)
            if local_paths:
                repo.update_artwork_local_paths(work, local_paths)
            downloaded += result.downloaded
            cached += result.cached
            failed += result.failed
        actors_localized += await _localize_work_actor_images(work, repo)
    if downloaded or actors_localized:
        _invalidate_library_caches(app_runtime.response_cache)
    return ArtworkBackfillOut(
        scanned=scanned,
        downloaded=downloaded,
        cached=cached,
        failed=failed,
        actors_localized=actors_localized,
    )


@app.get("/api/works/{work_id}/samples/{index}", response_class=FileResponse)
def work_sample_file(
    work_id: str,
    index: int,
    request: Request,
    repo: Repo,
    sample_id: str | None = None,
) -> Response:
    if index < 0:
        raise HTTPException(status_code=404, detail="sample not found")
    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(status_code=404, detail="work not found")
    sample = next((s for s in sample_gallery(work, repo) if s.local_index == index), None)
    if sample is None or sample.path is None or (sample_id is not None and sample_id != sample.sample_id):
        raise HTTPException(status_code=404, detail="sample not found")
    path = sample.path.resolve()
    root = (runtime(request).settings.data_dir / "artwork" / work_id).resolve()
    if not path.is_relative_to(root):
        raise HTTPException(status_code=404, detail="sample not found")
    return FileResponse(path, headers={"Cache-Control": "private, no-store"})


@app.post("/api/works/{work_id}/samples", response_model=WorkSampleGenerateOut)
async def generate_work_samples(
    work_id: str,
    request: Request,
    repo: Repo,
    target_count: int = 5,
    asset_id: str | None = None,
) -> WorkSampleGenerateOut:
    """Provider sample galleries first; local ffmpeg only fills the gap."""

    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(status_code=404, detail="work not found")
    app_runtime = runtime(request)
    asset = None
    if asset_id is not None:
        asset = repo.get_asset(asset_id)
        if asset is None or asset.work_id != work_id or _local_play_path(repo, asset) is None:
            raise HTTPException(404, "本地文件不可用")
        if work.artwork_locked:
            raise HTTPException(409, "作品图片已锁定")
    target = max(1, min(int(target_count), 5 if asset else 12))
    result = await enrich_work_samples(
        repo,
        work,
        artwork_root=app_runtime.settings.data_dir / "artwork",
        http_client=app_runtime.http,
        max_bytes=app_runtime.settings.artwork_max_bytes,
        target_count=target,
        asset=asset,
        local_only=asset is not None,
    )
    refreshed = repo.get_work(work_id) or work
    return WorkSampleGenerateOut(
        work_id=result.work_id,
        web_downloaded=result.web_downloaded,
        web_cached=result.web_cached,
        local_generated=result.local_generated,
        sample_count=result.sample_count,
        sample_urls=sample_urls_for_work(refreshed, repo),
        skipped_strm=result.skipped_strm,
        skipped_no_media=result.skipped_no_media,
        errors=result.errors,
    )


@app.post(
    "/api/libraries/{library_id}/samples",
    response_model=SampleGenerateOut,
)
async def generate_library_samples(
    library_id: str,
    payload: SampleGenerateRequest,
    request: Request,
    repo: Repo,
) -> SampleGenerateOut:
    """Batch sample enrichment: web galleries first, local ffmpeg fallback."""

    library = repo.get_library(library_id)
    if library is None:
        raise HTTPException(status_code=404, detail="library not found")
    task = repo.create_task_run(kind="samples", scope=library.root_path)
    repo.commit()
    attempted = 0
    enriched = 0
    web_downloaded = 0
    local_generated = 0
    skipped_cached = 0
    skipped_strm = 0
    skipped_no_media = 0
    failed = 0
    errors: list[str] = []
    app_runtime = runtime(request)
    seen_works: set[str] = set()
    library_root = Path(library.root_path).resolve()
    for asset in repo.list_library_assets(library.id, identified_only=True):
        if not Path(asset.path).resolve().is_relative_to(library_root):
            continue
        if asset.work_id is None or asset.work_id in seen_works:
            continue
        work = repo.get_work(asset.work_id)
        if work is None:
            continue
        seen_works.add(work.id)
        if attempted >= payload.limit:
            continue
        # Skip when already have enough cached local/remote samples.
        existing = len(sample_gallery(work, repo))
        if existing >= payload.target_count:
            skipped_cached += 1
            continue
        attempted += 1
        try:
            result = await enrich_work_samples(
                repo,
                work,
                artwork_root=app_runtime.settings.data_dir / "artwork",
                http_client=app_runtime.http,
                max_bytes=app_runtime.settings.artwork_max_bytes,
                target_count=payload.target_count,
                asset=asset,
            )
            web_downloaded += result.web_downloaded
            local_generated += result.local_generated
            if result.skipped_strm and result.local_generated == 0 and result.sample_count == 0:
                skipped_strm += 1
            if result.skipped_no_media:
                skipped_no_media += 1
            if result.sample_count > 0 or result.web_downloaded or result.local_generated:
                enriched += 1
            if result.errors:
                failed += 1
                errors.extend(result.errors)
        except (FileNotFoundError, OSError, RuntimeError, ValueError) as exc:
            failed += 1
            errors.append(f"{asset.path}: {exc}")
    repo.finish_task_run(
        task,
        status="partial" if failed else "succeeded",
        summary={
            "attempted": attempted,
            "enriched": enriched,
            "web_downloaded": web_downloaded,
            "local_generated": local_generated,
            "skipped_cached": skipped_cached,
            "skipped_strm": skipped_strm,
            "skipped_no_media": skipped_no_media,
            "failed": failed,
        },
    )
    return SampleGenerateOut(
        attempted=attempted,
        enriched=enriched,
        web_downloaded=web_downloaded,
        local_generated=local_generated,
        skipped_cached=skipped_cached,
        skipped_strm=skipped_strm,
        skipped_no_media=skipped_no_media,
        failed=failed,
        errors=tuple(errors[:20]),
    )


@app.post(
    "/api/libraries/{library_id}/screenshots",
    response_model=ScreenshotGenerateOut,
)
async def generate_library_screenshots(
    library_id: str,
    payload: ScreenshotGenerateRequest,
    request: Request,
    repo: Repo,
) -> ScreenshotGenerateOut:
    """Generate work artwork only for trusted, identified non-JAV local videos."""

    library = repo.get_library(library_id)
    if library is None:
        raise HTTPException(status_code=404, detail="library not found")
    task = repo.create_task_run(kind="screenshots:non-jav", scope=library.root_path)
    repo.commit()
    generated = 0
    skipped_strm = 0
    skipped_cached = 0
    skipped_untrusted = 0
    failed = 0
    attempted = 0
    errors: list[str] = []
    library_root = Path(library.root_path).resolve()
    for asset in repo.list_library_assets(library.id, identified_only=True):
        if not Path(asset.path).resolve().is_relative_to(library_root):
            continue
        if asset.work_id is None:
            continue
        work = repo.get_work(asset.work_id)
        if work is None or work.family == ContentFamily.JAV.value:
            continue
        if not _strict_non_jav_organize_candidate(asset, work, require_screenshot=False):
            skipped_untrusted += 1
            continue
        if Path(asset.path).suffix.casefold() == ".strm":
            skipped_strm += 1
            continue
        if _asset_generated_artwork_ready(asset, work):
            skipped_cached += 1
            continue
        if attempted >= payload.limit:
            continue
        attempted += 1
        try:
            asset_id, input_path, duration, work_id = asset.id, asset.path, asset.duration_seconds, work.id
            repo.commit()
            output = runtime(request).settings.data_dir / "artwork" / work_id
            output.mkdir(parents=True, exist_ok=True)
            destination = Path(tempfile.mkdtemp(prefix="screenshot-", dir=output))
            capture = await asyncio.to_thread(
                capture_screenshot,
                input_path,
                destination,
                duration_seconds=duration,
            )
            current = repo.begin_work_update(work_id)
            current_asset = repo.get_asset(asset_id)
            if (
                current is None
                or current_asset is None
                or current_asset.work_id != work_id
                or current_asset.path != input_path
                or "artwork" in (current.field_locks or [])
                or _asset_generated_artwork_ready(current_asset, current)
            ):
                repo.rollback()
                skipped_cached += 1
                for path in (capture.poster, capture.fanart):
                    path.unlink(missing_ok=True)
                destination.rmdir()
                continue
            repo.set_generated_artwork(
                current,
                asset_id=asset_id,
                fanart_path=str(capture.fanart),
                poster_path=str(capture.poster),
                timestamp_seconds=capture.timestamp_seconds,
            )
            repo.commit()
            generated += 1
        except (FileNotFoundError, OSError, RuntimeError, ValueError) as exc:
            failed += 1
            errors.append(f"{asset.path}: {exc}")
    repo.finish_task_run(
        task,
        status="partial" if failed else "succeeded",
        summary={
            "attempted": attempted,
            "generated": generated,
            "skipped_strm": skipped_strm,
            "skipped_cached": skipped_cached,
            "skipped_untrusted": skipped_untrusted,
            "failed": failed,
        },
    )
    if generated:
        _invalidate_library_caches(runtime(request).response_cache)
    return ScreenshotGenerateOut(
        attempted=attempted,
        generated=generated,
        skipped_strm=skipped_strm,
        skipped_cached=skipped_cached,
        skipped_untrusted=skipped_untrusted,
        failed=failed,
        errors=tuple(errors[:20]),
    )


@app.post("/api/assets/{asset_id}/organize/plan", response_model=PlanOut)
def organize_plan(
    asset_id: str,
    payload: OrganizeRequest,
    request: Request,
    repo: Repo,
) -> PlanOut:
    asset, work, library = _organize_entities(repo, asset_id)
    try:
        plan = _asset_organize_plan(
            repo,
            asset,
            work,
            library,
            payload,
            _media_path_filter(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return PlanOut.model_validate(plan.model_dump())


@app.post("/api/assets/{asset_id}/organize/apply", response_model=PlanOut)
def organize_apply(
    asset_id: str,
    payload: OrganizeApplyRequest,
    request: Request,
    repo: Repo,
) -> PlanOut:
    asset, work, library = _organize_entities(repo, asset_id)
    app_runtime = runtime(request)
    journal = OrganizeJournal(trash_dir=app_runtime.settings.data_dir / "organize-trash" / new_id())

    def record_steps(error: str | None = None) -> None:
        if not journal.entries:
            return
        task = repo.create_task_run(kind=f"organize:{payload.mode.value}", scope=asset.id)
        saved = repo.add_organize_journal(
            task_id=task.id,
            library_id=library.id,
            mode=payload.mode.value,
            entries=journal.dump(),
        )
        repo.finish_task_run(
            task,
            status="partial" if error is not None else "succeeded",
            error=error,
            summary={
                "undo_journal_id": saved.id,
                "undo_entries": len(journal.entries),
                "attempted": 1,
                "succeeded": int(error is None),
                "failed": int(error is not None),
            },
        )
        # The filesystem cannot roll back when a later step fails. Persist the
        # actual media path and undo record before reporting an HTTP conflict.
        repo.commit()
        _invalidate_library_caches(app_runtime.response_cache)

    try:
        request_payload = OrganizeRequest(
            mode=payload.mode,
            target_root=payload.target_root,
            template=payload.template,
        )
        preview = _asset_organize_plan(
            repo,
            asset,
            work,
            library,
            request_payload,
            _media_path_filter(request),
        )
        cleanup_operations = tuple(
            operation
            for operation in preview.operations
            if operation.kind.value in {"delete_filtered_file", "remove_directory"}
        )
        plan = Organizer(repo).execute(
            asset=asset,
            work=work,
            library=library,
            identities=repo.identities_for_work(work.id),
            mode=payload.mode,
            token=payload.token,
            target_root=payload.target_root,
            template=payload.template,
            nfo_policy=payload.nfo_policy,
            extra_operations=cleanup_operations,
            journal=journal,
        )
    except (ValueError, FileExistsError, OSError) as exc:
        record_steps(str(exc))
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    record_steps()
    return PlanOut.model_validate(plan.model_dump())


@app.post("/api/libraries/{library_id}/organize/plan", response_model=BatchPlanOut)
def organize_library_plan(
    library_id: str,
    payload: OrganizeRequest,
    request: Request,
    repo: Repo,
) -> BatchPlanOut:
    library = repo.get_library(library_id)
    if library is None:
        raise HTTPException(status_code=404, detail="library not found")
    try:
        plans = _library_plans(repo, library, payload, _media_path_filter(request))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _batch_plan_out(plans)


@app.post("/api/libraries/{library_id}/organize/apply", response_model=BatchApplyOut)
async def organize_library_apply(
    library_id: str,
    payload: OrganizeApplyRequest,
    request: Request,
    repo: Repo,
) -> BatchApplyOut:
    library = repo.get_library(library_id)
    if library is None:
        raise HTTPException(status_code=404, detail="library not found")
    task = repo.create_task_run(kind=f"organize:{payload.mode.value}", scope=library.root_path)
    request_payload = OrganizeRequest(
        mode=payload.mode,
        target_root=payload.target_root,
        template=payload.template,
    )
    try:
        plan_items = _library_plan_items(
            repo,
            library,
            request_payload,
            _media_path_filter(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    plans = [item.plan for item in plan_items]
    current_token = _batch_token(plans)
    if current_token != payload.token:
        raise HTTPException(status_code=409, detail="batch plan changed; request a new preview")

    organizer = Organizer(repo)
    journal = OrganizeJournal(trash_dir=runtime(request).settings.data_dir / "organize-trash" / task.id)
    succeeded = 0
    succeeded_items: list[LibraryPlanItem] = []
    errors: list[str] = []
    completed_work_ids: set[str] = set()
    for item in plan_items:
        try:
            nfo_policy = (
                NfoPolicy.SKIP
                if item.work.id in completed_work_ids and payload.nfo_policy is NfoPolicy.ERROR
                else payload.nfo_policy
            )
            organizer.execute(
                asset=item.asset,
                work=item.work,
                library=library,
                identities=repo.identities_for_work(item.work.id),
                mode=payload.mode,
                token=item.plan.token,
                target_root=payload.target_root,
                template=payload.template,
                nfo_policy=nfo_policy,
                media_suffix=item.media_suffix,
                extra_operations=item.extra_operations,
                journal=journal,
            )
            succeeded += 1
            succeeded_items.append(item)
            completed_work_ids.add(item.work.id)
        except (ValueError, FileExistsError, OSError) as exc:
            if len(errors) < 100:
                errors.append(f"{item.asset.path}: {exc}")
    attempted = len(plans)
    refresh_ok = 0
    refresh_fail = 0
    app_runtime = runtime(request)
    if succeeded:
        _invalidate_library_caches(app_runtime.response_cache)
    media_settings = app_runtime.media_server_store.load()
    if media_settings.enabled and succeeded_items:
        # Path-only incremental notify through the durable, batched queue — never
        # a full Library/Refresh after an incremental change.
        refreshed_paths: list[str] = []
        for item in succeeded_items:
            # After move, asset.path may already be updated.
            key = str(Path(item.asset.path).parent)
            if key not in refreshed_paths:
                refreshed_paths.append(key)
        app_runtime.pan_poller.notifier.enqueue(refreshed_paths, "Modified")
        refresh_ok = len(refreshed_paths)
    journal_id: str | None = None
    if journal.entries:
        journal_id = repo.add_organize_journal(
            task_id=task.id, library_id=library.id, mode=payload.mode.value, entries=journal.dump()
        ).id
    repo.finish_task_run(
        task,
        status="partial" if attempted != succeeded else "succeeded",
        summary={
            "undo_journal_id": journal_id,
            "undo_entries": len(journal.entries),
            "attempted": attempted,
            "succeeded": succeeded,
            "failed": attempted - succeeded,
            "errors_recorded": len(errors),
            "media_server_refresh_ok": refresh_ok,
            "media_server_refresh_fail": refresh_fail,
        },
    )
    return BatchApplyOut(
        token=current_token,
        attempted=attempted,
        succeeded=succeeded,
        failed=attempted - succeeded,
        errors=tuple(errors),
    )


def _override_hints(current: IdentityHints, payload: IdentifyRequest) -> IdentityHints:
    updates: dict[str, object] = {}
    if payload.source_url:
        updates.update(term=payload.source_url, source_url=payload.source_url, mode=QueryMode.URL)
    if payload.external_ids:
        updates["external_ids"] = payload.external_ids
        if not payload.source_url:
            updates.update(
                term=next(iter(payload.external_ids.values())),
                mode=QueryMode.EXTERNAL_ID,
            )
    if payload.title:
        updates["title"] = payload.title
        if not payload.source_url and not payload.external_ids:
            updates.update(term=payload.title, mode=QueryMode.TEXT)
    return current.model_copy(update=updates)


def _candidate_out(row: MatchCandidateRow) -> CandidateOut:
    return CandidateOut(
        id=row.id,
        asset_id=row.asset_id,
        provider=row.provider,
        external_id=row.external_id,
        score=row.score,
        decision=row.decision,
        state=row.state,
        record=ProviderRecord.model_validate(row.record),
        evidence=row.evidence,
        created_at=row.created_at,
    )


def _non_jav_actor_out(
    actor: NonJavActorProfile,
    *,
    works: tuple[NonJavActorWorkOut, ...] = (),
) -> NonJavActorOut:
    # Merge works referenced by aliases / match names via caller-provided canonical bucket.
    handle = sanitize_stored_x_handle(actor.x_handle)
    return NonJavActorOut(
        name=actor.name,
        aliases=actor.aliases,
        groups=actor.groups,
        categories=actor.categories,
        match_names=actor.match_names,
        image_url=actor_image_display_url(
            f"/api/non-jav-actor-images/{actor.image_file}" if actor.image_file is not None else None,
        ),
        x_handle=handle,
        x_url=x_profile_url(handle),
        biography=actor.biography,
        notes=actor.notes,
        work_count=len(works),
        works=works,
    )


def _works_for_non_jav_actor(
    actor: NonJavActorProfile,
    works_index: dict[str, tuple[NonJavActorWorkOut, ...]],
) -> tuple[NonJavActorWorkOut, ...]:
    keys = {
        _normalize_person_name(actor.name),
        *(_normalize_person_name(alias) for alias in actor.aliases),
        *(_normalize_person_name(match_name) for match_name in actor.match_names),
    }
    merged: list[NonJavActorWorkOut] = []
    seen: set[str] = set()
    for key in keys:
        for ref in works_index.get(key, ()):
            if ref.id in seen:
                continue
            seen.add(ref.id)
            merged.append(ref)
    return tuple(sorted(merged, key=lambda item: (item.category, item.code or "", item.title)))


def _normalize_person_name(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip()


def _non_jav_works_index(
    repo: Repository, *, data_dir: Path | None = None
) -> dict[str, tuple[NonJavActorWorkOut, ...]]:
    """Map normalized actor names to non-JAV works for actor-library display."""

    buckets: dict[str, list[NonJavActorWorkOut]] = {}
    seen: dict[str, set[str]] = {}
    works = repo.list_works(lean=True, exclude_jav=True)
    images = resolve_work_display_images(works, data_dir=data_dir) if data_dir is not None else None
    for work in works:
        if work.family == ContentFamily.JAV.value:
            continue
        if work.category == MediaCategory.JAPAN.value and work.primary_code:
            # Keep JAV code-backed titles out of the non-JAV actor filmography pane.
            continue
        ref = NonJavActorWorkOut(
            id=work.id,
            title=work.title,
            code=work.primary_code,
            category=work.category,
            studio=work.studio,
            series=work.series,
            release_date=work.release_date,
            image_url=images.get(work.id) if images is not None else _work_display_artwork(work, "poster"),
        )
        for raw_name in work.actors:
            key = _normalize_person_name(raw_name)
            if not key:
                continue
            owned = seen.setdefault(key, set())
            if ref.id in owned:
                continue
            owned.add(ref.id)
            buckets.setdefault(key, []).append(ref)
    return {
        key: tuple(sorted(items, key=lambda item: (item.category, item.code or "", item.title)))
        for key, items in buckets.items()
    }


def _detect_image(content: bytes) -> tuple[str, str] | None:
    if content.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return None


def _invalidate_library_caches(cache: ResponseCache) -> None:
    """Drop short-lived library list caches after catalog mutations."""

    # Ranking list cache entries now only contain the external snapshot.
    cache.invalidate_prefix("works:list:", "works:tags:", "actors:", "categories:")


def _cards_by_id(repo: Repository, ids: list[str], app_runtime: Runtime) -> dict[str, WorkOut]:
    if not ids:
        return {}
    works = repo.list_works(work_ids=ids, lean=True)
    want = set(app_runtime.library_prefs_store.load().want_list)
    return {card.id: card for card in _library_cards(repo, works, app_runtime.settings.data_dir, want=want)}


def _library_cards(
    repo: Repository,
    works: list[Work],
    data_dir: Path,
    *,
    all_works: bool = False,
    want: set[str] | None = None,
) -> Iterator[WorkOut]:
    if not works:
        return
    ids = [work.id for work in works]
    local_ids = repo.work_ids_with_local_media(None if all_works else ids)
    collections = repo.collections_by_work_ids(ids)
    honors = JavRankingIndexCache(data_dir / "javranking").read_honors_map()
    images = resolve_work_display_images(works, data_dir=data_dir)
    for work in works:
        yield _work_list_out(
            work,
            collections=collections.get(work.id, []),
            want_list=want is not None and work.id in want,
            has_local_media=work.id in local_ids,
            data_dir=data_dir,
            ranking=honors.get(ranking_code_key(work.primary_code)) if honors and work.primary_code else None,
            image_urls=images,
        )


def _work_list_out(
    work: Work,
    *,
    collections: list[Collection] | None = None,
    want_list: bool = False,
    has_local_media: bool = False,
    data_dir: Path | None = None,
    ranking: WorkJavRankingInfo | None = None,
    image_urls: Mapping[str, str | None] | None = None,
) -> WorkOut:
    """Card-oriented WorkOut: no plot/reviews/identities/artwork blobs, no per-work DB hits.

    Passing ``data_dir`` also skips per-work artwork-list probing: the cover is
    resolved straight against ``data/artwork/<work_id>``. ``ranking`` is the
    JavRanking index entry for this code (rank / score badge) when the caller
    already looked it up.
    """

    actors = [name for name in (work.actors or [])[:6] if isinstance(name, str) and name.strip()]
    actor_entities = [
        ActorSummaryOut(
            id=f"name:{name}",
            name=name,
            image_url=None,
            x_handle=None,
            x_url=None,
        )
        for name in actors
    ]
    collection_rows = collections if collections is not None else []
    collection_outs = [
        CollectionSummaryOut(
            id=item.id,
            name=item.name,
            kind=CollectionKind(item.kind),
            aliases=[],  # aliases bloat list payloads; detail endpoints still expose them
        )
        for item in collection_rows
    ]
    tags = [tag for tag in (work.tags or [])[:16] if isinstance(tag, str) and tag.strip()]
    return WorkOut(
        id=work.id,
        title=work.title,
        original_title=work.original_title,
        primary_code=work.primary_code,
        family=work.family,
        category=MediaCategory(work.category),
        release_date=work.release_date,
        runtime_seconds=None,
        studio=work.studio,
        label=None,
        series=work.series,
        plot=None,
        original_plot=None,
        actors=actors,
        actor_entities=actor_entities,
        directors=[],
        tags=tags,
        artwork=[],
        image_url=(
            image_urls.get(work.id)
            if image_urls is not None
            else _work_display_artwork(work, "poster", data_dir=data_dir)
        ),
        fanart_url=None,
        sample_urls=[],
        rating_value=getattr(work, "rating_value", None),
        rating_max=getattr(work, "rating_max", None),
        rating_count=getattr(work, "rating_count", None),
        rating_source=getattr(work, "rating_source", None),
        javranking_rank=None if ranking is None else ranking.rank,
        javranking_score=None if ranking is None else ranking.score,
        reviews=[],
        display_tags=_display_tags(work)[:24],
        tag_refs=tag_refs(work.tags),
        field_sources={},
        field_locks=[],
        identities=[],
        collections=collection_outs,
        want_list=bool(want_list),
        has_local_media=bool(has_local_media),
        created_at=work.created_at,
        updated_at=work.updated_at,
    )


_NULLABLE_CARD_OMIT = frozenset(
    {
        "plot",
        "original_plot",
        "fanart_url",
        "label",
        "runtime_seconds",
        "rating_value",
        "rating_max",
        "rating_count",
        "rating_source",
        "javranking_rank",
        "javranking_score",
    }
)


def _slim_work_card_dict(row: dict[str, object]) -> dict[str, object]:
    """Shrink list cards: drop null extras and collection aliases (largest repeated bloat)."""

    out: dict[str, object] = {}
    for key, value in row.items():
        if key in _NULLABLE_CARD_OMIT and value is None:
            continue
        if key == "want_list" and value is False:
            continue
        if key == "has_local_media" and value is False:
            continue
        if key == "collections" and isinstance(value, list):
            out[key] = [
                {ck: cv for ck, cv in item.items() if ck != "aliases"} if isinstance(item, dict) else item
                for item in value
            ]
            continue
        out[key] = value
    return out


def _work_out(
    repo: Repository,
    work: Work,
    *,
    want_list: bool | None = None,
    has_local_media: bool | None = None,
    samples: list[Sample] | None = None,
) -> WorkOut:
    if samples is None:
        samples = sample_gallery(work, repo)
    current_samples = {sample.sample_id for sample in samples if sample.sample_id}
    # Keep the legacy artwork payload consistent with the revision-checked gallery.
    artwork = [
        item
        for item in work.artwork
        if item.get("source") != "local-sample"
        or not item.get("content_revision")
        or str(item.get("sample_id")) in current_samples
    ]
    identities = [
        IdentityOut(
            provider=item.provider,
            kind=item.kind,
            value=item.value,
            source_url=item.source_url,
        )
        for item in repo.identities_for_work(work.id)
    ]
    actor_entities = [
        ActorSummaryOut(
            id=actor.id,
            name=actor.name,
            image_url=actor_image_display_url(actor.image_url),
            x_handle=sanitize_stored_x_handle(getattr(actor, "x_handle", None)),
            x_url=x_profile_url(sanitize_stored_x_handle(getattr(actor, "x_handle", None))),
        )
        for actor in repo.actors_for_work(work.id)
    ]
    collections = [
        CollectionSummaryOut(
            id=item.id,
            name=item.name,
            kind=CollectionKind(item.kind),
            aliases=list(item.aliases or []),
        )
        for item in repo.collections_for_work(work.id)
    ]
    return WorkOut(
        id=work.id,
        title=work.title,
        original_title=work.original_title,
        primary_code=work.primary_code,
        family=work.family,
        category=MediaCategory(work.category),
        release_date=work.release_date,
        runtime_seconds=work.runtime_seconds,
        studio=work.studio,
        label=work.label,
        series=work.series,
        plot=work.plot,
        original_plot=getattr(work, "original_plot", None),
        actors=work.actors,
        actor_entities=actor_entities,
        directors=work.directors,
        tags=work.tags,
        artwork=artwork,
        image_url=_work_display_artwork(work, "poster"),
        fanart_url=_work_display_artwork(work, "fanart"),
        sample_urls=[s.url for s in samples],
        rating_value=getattr(work, "rating_value", None),
        rating_max=getattr(work, "rating_max", None),
        rating_count=getattr(work, "rating_count", None),
        rating_source=getattr(work, "rating_source", None),
        reviews=list(getattr(work, "reviews", None) or []),
        display_tags=_display_tags(work),
        tag_refs=tag_refs(work.tags),
        field_sources=dict(work.field_sources or {}),
        field_locks=list(work.field_locks or []),
        identities=identities,
        collections=collections,
        want_list=bool(want_list) if want_list is not None else False,
        has_local_media=(
            bool(has_local_media) if has_local_media is not None else bool(repo.list_assets_for_work(work.id))
        ),
        created_at=work.created_at,
        updated_at=work.updated_at,
    )


def _attach_actor_javranking(
    profiles: tuple[ActorProfile, ...],
    data_dir: Path,
) -> tuple[ActorProfile, ...]:
    """Attach ranking honors from one shared map read (not one read per profile)."""

    cache = JavRankingIndexCache(data_dir / "javranking")
    honors = cache.read_actor_honors_map()
    if not honors:
        return profiles
    enriched: list[ActorProfile] = []
    for profile in profiles:
        info = None
        for candidate in (profile.name, *profile.aliases):
            if not candidate:
                continue
            info = honors.get(normalize_actor_key(candidate))
            if info is not None:
                break
        if info is None:
            enriched.append(profile)
            continue
        enriched.append(profile.model_copy(update={"javranking": info}))
    return tuple(enriched)


def _work_detail_out(repo: Repository, work: Work, app_runtime: Runtime) -> WorkDetailOut:
    data_dir = app_runtime.settings.data_dir
    wanted = work.id in app_runtime.library_prefs_store.load().want_list
    assets = [AssetOut.model_validate(item) for item in repo.list_assets_for_work(work.id)]
    samples = sample_gallery(work, repo)
    base = _work_out(repo, work, want_list=wanted, has_local_media=bool(assets), samples=samples)
    previews = []
    playable: dict[str, bool] = {}
    for sample in samples:
        asset = sample.asset
        if asset and asset.id not in playable:
            playable[asset.id] = _local_play_path(repo, asset) is not None
        previews.append(
            WorkSamplePreviewOut(
                url=sample.url,
                sample_id=sample.sample_id,
                asset_id=asset.id if asset else None,
                content_revision=sample.revision,
                version_id=asset.id if asset and playable[asset.id] else None,
                timestamp_seconds=sample.timestamp_seconds,
            )
        )
    magnets = [WorkMagnetOut.model_validate(item) for item in repo.list_work_magnets(work.id)]
    javranking = None
    if data_dir is not None and work.primary_code:
        info = JavRankingIndexCache(data_dir / "javranking").lookup_honors(work.primary_code)
        if info is not None:
            javranking = JavRankingInfoOut(
                video_id=info.video_id,
                code=info.code,
                rank=info.rank,
                score=info.score,
                detail_url=info.detail_url,
                honors=[
                    JavRankingHonorOut(
                        slug=item.slug,
                        name=item.name,
                        source=item.source,
                        scope=item.scope,
                        year=item.year,
                        position=item.position,
                        label=item.label,
                        url=item.url,
                    )
                    for item in info.honors
                ],
                compact_badge=info.compact_badge,
            )
    return WorkDetailOut(
        **base.model_dump(),
        assets=assets,
        sample_previews=previews,
        magnets=magnets,
        javranking=javranking,
    )


def _display_tags(work: Work) -> list[str]:
    """Normalized genre chips plus light studio/series metadata for the UI."""

    return display_chips(
        category=work.category,
        family=work.family,
        studio=work.studio,
        label=work.label,
        series=work.series,
        tags=work.tags,
    )


def _javranking_thumb_url(
    *,
    seed_cover: str | None,
    work: Work | None = None,
    index_cover: str | None = None,
    data_dir: Path | None = None,
) -> str | None:
    """Best available ranking cover: seed URL, then catalog artwork, then index."""
    seed = (seed_cover or "").strip() or None
    if seed and seed.startswith(("http://", "https://", "/")):
        return seed
    if work is not None:
        catalog = _work_display_artwork(work, "poster", data_dir=data_dir)
        if catalog:
            return catalog
    index = (index_cover or "").strip() or None
    if index and index.startswith(("http://", "https://", "/")):
        return index
    return seed or index


def _work_display_artwork(work: Work, kind: str, *, data_dir: Path | None = None) -> str | None:
    """Cover URL for API payloads — delegates to shared artwork resolver."""

    return resolve_work_display_image(work, kind, data_dir=data_dir)


def _organize_entities(repo: Repository, asset_id: str) -> tuple[MediaAsset, Work, Library]:
    asset = repo.get_asset(asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="asset not found")
    if asset.work_id is None:
        raise HTTPException(status_code=409, detail="asset is not identified")
    work = repo.get_work(asset.work_id)
    library = repo.get_library(asset.library_id)
    if work is None or library is None:
        raise HTTPException(status_code=409, detail="asset references missing work or library")
    return asset, work, library


def _library_plans(
    repo: Repository,
    library: Library,
    payload: OrganizeRequest,
    path_filter: MediaPathFilter | None = None,
) -> list[OperationPlan]:
    return [item.plan for item in _library_plan_items(repo, library, payload, path_filter)]


def _library_plan_items(
    repo: Repository,
    library: Library,
    payload: OrganizeRequest,
    path_filter: MediaPathFilter | None = None,
) -> list[LibraryPlanItem]:
    organizer = Organizer(repo)
    base_items: list[tuple[MediaAsset, Work, OperationPlan]] = []
    library_root = Path(library.root_path).resolve()
    for asset in repo.list_library_assets(library.id, identified_only=True):
        asset_path = Path(asset.path).resolve()
        if not asset_path.is_relative_to(library_root):
            continue
        if asset.work_id is None:
            continue
        work = repo.get_work(asset.work_id)
        if work is None:
            continue
        if (
            library.recognition_scope == RecognitionScope.JAV_ONLY.value
            and work.family != ContentFamily.JAV.value
        ):
            continue
        if (
            library.recognition_scope == RecognitionScope.JAV_ONLY.value
            and payload.mode is OutputMode.MOVE
            and work.family == ContentFamily.JAV.value
        ):
            if not _strict_jav_organize_candidate(repo, asset, work):
                continue
        elif work.family != ContentFamily.JAV.value and not _strict_non_jav_organize_candidate(asset, work):
            continue
        plan = organizer.plan(
            asset=asset,
            work=work,
            library=library,
            mode=payload.mode,
            target_root=payload.target_root,
            template=payload.template,
        )
        base_items.append((asset, work, plan))

    destination_assets: dict[str, list[str]] = {}
    for asset, _, plan in base_items:
        media_destination = next(
            (operation.destination for operation in plan.operations if operation.detail == "media"),
            None,
        )
        if media_destination is not None:
            destination_assets.setdefault(media_destination.casefold(), []).append(asset.id)
    suffixes = {
        asset_id: f"_{index}"
        for asset_ids in destination_assets.values()
        if len(asset_ids) > 1
        for index, asset_id in enumerate(asset_ids, start=1)
    }

    items: list[LibraryPlanItem] = []
    for asset, work, base_plan in base_items:
        media_suffix = suffixes.get(asset.id)
        plan = base_plan
        if media_suffix is not None:
            plan = organizer.plan(
                asset=asset,
                work=work,
                library=library,
                mode=payload.mode,
                target_root=payload.target_root,
                template=payload.template,
                media_suffix=media_suffix,
            )
        items.append(
            LibraryPlanItem(
                asset=asset,
                work=work,
                media_suffix=media_suffix,
                plan=plan,
            )
        )
    if payload.mode is OutputMode.MOVE and items:
        cleanup_operations = plan_move_cleanup(
            library,
            (operation for item in items for operation in item.plan.operations),
            path_filter or MediaPathFilter(),
        )
        if cleanup_operations:
            last = items[-1]
            updated_plan = organizer.plan(
                asset=last.asset,
                work=last.work,
                library=library,
                mode=payload.mode,
                target_root=payload.target_root,
                template=payload.template,
                media_suffix=last.media_suffix,
                extra_operations=cleanup_operations,
            )
            items[-1] = LibraryPlanItem(
                asset=last.asset,
                work=last.work,
                media_suffix=last.media_suffix,
                plan=updated_plan,
                extra_operations=cleanup_operations,
            )
    return items


def _strict_jav_organize_candidate(
    repo: Repository,
    asset: MediaAsset,
    work: Work,
    *,
    require_cached_artwork: bool = True,
) -> bool:
    """Admit only remotely verified, internally consistent JAV works to bulk moving."""

    if (
        work.family != ContentFamily.JAV.value
        or work.category != MediaCategory.JAPAN.value
        or not work.primary_code
        or not repo.work_has_verified_evidence(work.id)
    ):
        return False
    code, family = parse_catalog_code(work.primary_code, MediaCategory.JAPAN)
    if code is None or family is not ContentFamily.JAV:
        return False
    hints = IdentityHints.model_validate(asset.hints)
    if hints.code is None or normalize_identity_value(hints.code) != normalize_identity_value(code):
        return False
    title_source = str((work.field_sources or {}).get("title", ""))
    if title_source in {"", "local-path", "local-manual"}:
        return False
    normalized_title = normalize_title(work.title)
    normalized_code = normalize_title(code)
    title_remainder = normalized_title.replace(normalized_code, "", 1)
    if len("".join(character for character in title_remainder if character.isalnum())) < 4:
        return False
    invalid_actor_names = {"unknown", "uncategorized", "未知", "未分类", "未分類"}
    if str((work.field_sources or {}).get("actors", "")) not in TRUSTED_JAV_ACTOR_SOURCES:
        return False
    valid_actors = [
        actor.strip()
        for actor in work.actors
        if actor.strip() and actor.strip().casefold() not in invalid_actor_names
    ]
    if not valid_actors:
        return False
    searchable_titles = normalize_title(
        " ".join(value for value in (work.title, work.original_title) if value)
    )
    if not any(
        (normalized_actor := normalize_title(actor))
        and len(normalized_actor) >= 2
        and normalized_actor in searchable_titles
        for actor in valid_actors
    ):
        return False
    if require_cached_artwork:
        return any(
            isinstance((local_path := item.get("local_path")), str) and Path(local_path).is_file()
            for item in work.artwork
        )
    return any(isinstance(item.get("url"), str) for item in work.artwork)


def _strict_non_jav_organize_candidate(
    asset: MediaAsset,
    work: Work,
    *,
    require_screenshot: bool = True,
) -> bool:
    """Admit only actor-backed local works; real videos also need their own screenshot."""

    try:
        family = ContentFamily(work.family)
    except ValueError:
        return False
    if family is ContentFamily.JAV or work.category != category_for_family(family).value or work.primary_code:
        return False

    hints = IdentityHints.model_validate(asset.hints)
    if hints.code is not None or hints.category.value != work.category:
        return False
    evidence = set(hints.alias_evidence)
    if not evidence.intersection({"directory-actor:confirmed", "directory-actor:catalog"}):
        return False

    invalid_actor_names = {"unknown", "uncategorized", "未知", "未分类", "未分類"}
    work_actors = {
        normalize_title(actor): actor
        for actor in work.actors
        if actor.strip() and actor.strip().casefold() not in invalid_actor_names
    }
    hint_actors = {normalize_title(actor) for actor in hints.actors if actor.strip()}
    matching_actors = hint_actors.intersection(work_actors)
    if not matching_actors:
        return False

    normalized_title = normalize_title(work.title)
    if len("".join(character for character in normalized_title if character.isalnum())) < 2:
        return False
    if is_generic_file_name(Path(asset.path).stem) and not any(
        actor and actor in normalized_title for actor in matching_actors
    ):
        return False

    source = Path(asset.path)
    if source.suffix.casefold() == ".strm":
        return bool(hints.media_locator)
    if not source.is_file():
        return False
    if not require_screenshot:
        return True
    return _asset_generated_artwork_ready(asset, work)


def _asset_generated_artwork_ready(asset: MediaAsset, work: Work) -> bool:
    generated = {
        str(item.get("kind", "")).casefold()
        for item in work.artwork
        if item.get("source") == "local-screenshot"
        and item.get("asset_id") == asset.id
        and isinstance((local_path := item.get("local_path")), str)
        and Path(local_path).is_file()
    }
    return {"fanart", "poster"}.issubset(generated)


def _asset_organize_plan(
    repo: Repository,
    asset: MediaAsset,
    work: Work,
    library: Library,
    payload: OrganizeRequest,
    path_filter: MediaPathFilter,
) -> OperationPlan:
    if (
        library.recognition_scope == RecognitionScope.JAV_ONLY.value
        and payload.mode is OutputMode.MOVE
        and work.family == ContentFamily.JAV.value
    ):
        if not _strict_jav_organize_candidate(repo, asset, work):
            raise ValueError("JAV work is not remotely verified or has incomplete metadata/artwork")
    elif work.family != ContentFamily.JAV.value and not _strict_non_jav_organize_candidate(asset, work):
        requirement = "confirmed directory actor and local screenshot"
        if Path(asset.path).suffix.casefold() == ".strm":
            requirement = "confirmed directory actor and a valid STRM locator"
        raise ValueError(f"non-JAV work requires {requirement}")
    organizer = Organizer(repo)
    plan = organizer.plan(
        asset=asset,
        work=work,
        library=library,
        mode=payload.mode,
        target_root=payload.target_root,
        template=payload.template,
    )
    if payload.mode is not OutputMode.MOVE:
        return plan
    cleanup_operations = plan_move_cleanup(library, plan.operations, path_filter)
    if not cleanup_operations:
        return plan
    return organizer.plan(
        asset=asset,
        work=work,
        library=library,
        mode=payload.mode,
        target_root=payload.target_root,
        template=payload.template,
        extra_operations=cleanup_operations,
    )


def _media_path_filter(request: Request) -> MediaPathFilter:
    return MediaPathFilter(runtime(request).filter_words_store.load().words)


def _library_works(repo: Repository, library: Library) -> list[Work]:
    works: list[Work] = []
    emitted: set[str] = set()
    for asset in repo.list_library_assets(library.id, identified_only=True):
        if asset.work_id is None or asset.work_id in emitted:
            continue
        work = repo.get_work(asset.work_id)
        if work is not None:
            works.append(work)
            emitted.add(work.id)
    return works


async def _ensure_artwork_cached(work: Work, app_runtime: Runtime, repo: Repository) -> None:
    """Download remote work/actor covers into local artwork at ingest time.

    Catalog cards and STRM/NFO export require local files; remote links alone are
    not enough (NFO never embeds http URLs). Actor CDN portraits are localized
    into ``data/actor-images/`` so the API serves ``/api/actor-images/...``.
    """

    if work.artwork:
        needs = any(
            isinstance(item, dict)
            and isinstance(item.get("url"), str)
            and str(item.get("url")).startswith(("http://", "https://"))
            and not (
                isinstance(item.get("local_path"), str)
                and item.get("local_path")
                and Path(str(item["local_path"])).is_file()
            )
            for item in work.artwork
        )
        # Still run acquire when local_path is set but file missing, or to adopt cache.
        if needs or any(isinstance(item, dict) and isinstance(item.get("url"), str) for item in work.artwork):
            repo.commit()
            _, local_paths = await ArtworkStore(
                app_runtime.settings.data_dir / "artwork",
                app_runtime.http,
                max_bytes=app_runtime.settings.artwork_max_bytes,
            ).acquire(work)
            if local_paths:
                repo.update_artwork_local_paths(work, local_paths)
    await _localize_work_actor_images(work, repo)


async def _localize_work_actor_images(work: Work, repo: Repository) -> int:
    """Eagerly download remote actor portraits linked to ``work`` (ingest-time)."""

    cache = actor_images()
    localized = 0
    for actor in repo.actors_for_work(work.id):
        url = actor.image_url
        if not is_remote_url(url):
            continue
        assert url is not None
        key = remote_key(url)
        cache.display_url(url)  # register key → url for localize
        repo.commit()
        path = await cache.localize(key)
        if path is None:
            continue
        actor.image_url = f"{LOCAL_ROUTE}{path.name}"
        localized += 1
    return localized


def _batch_token(plans: list[OperationPlan]) -> str:
    encoded = "\n".join(f"{plan.asset_id}:{plan.token}" for plan in plans).encode()
    return hashlib.sha256(encoded).hexdigest()


def _batch_plan_out(plans: list[OperationPlan]) -> BatchPlanOut:
    operation_count = sum(len(plan.operations) for plan in plans)
    conflict_count = sum(1 for plan in plans for operation in plan.operations if operation.conflict)
    sample_limit = 50
    return BatchPlanOut(
        token=_batch_token(plans),
        asset_count=len(plans),
        operation_count=operation_count,
        conflict_count=conflict_count,
        samples=tuple(plans[:sample_limit]),
        truncated=len(plans) > sample_limit,
    )


_SWIPE_ENTRY_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <title>Shadow MDC · 刷流</title>
  <meta http-equiv="refresh" content="0;url=../?view=swipe" />
  <script>
    (function () {
      try {
        var target = new URL("../?view=swipe", window.location.href);
        window.location.replace(target.pathname + target.search + target.hash);
      } catch (e) {
        window.location.href = "../?view=swipe";
      }
    })();
  </script>
</head>
<body>
  <p style="font-family:system-ui;padding:24px;color:#9fb2b9;background:#080b0d">
    正在进入刷流…若未跳转请 <a href="../?view=swipe">点此打开</a>。
  </p>
</body>
</html>
"""


@app.get("/swipe", include_in_schema=False)
@app.get("/swipe/", include_in_schema=False)
def swipe_feed_entry() -> HTMLResponse:
    """Swipe-feed entry (SPA ``?view=swipe``: 外站 tube + 本库).

    Served as HTML (relative redirect) so the nginx ``/mdc/`` prefix is preserved.
    Same OIDC cookie/session as the main UI. Service Bearer authentication is
    used only by the CLI HTTP endpoints.
    """

    return HTMLResponse(content=_SWIPE_ENTRY_HTML)


from .intake_api import router as _intake_router  # noqa: E402
from .intake_core import router as _intake_core_router  # noqa: E402 - needs route helpers above
from .swipe_proxy import create_swipe_proxy_router  # noqa: E402

app.include_router(build_catalog_router(runtime))
app.include_router(build_scene_router(runtime, _LOCAL_WEB_VIDEO))
app.include_router(build_tag_dictionary_router(runtime))
app.include_router(build_media_router(runtime))
app.include_router(build_tvbox_router(runtime, management=True))
app.include_router(build_tvbox_feed_router(runtime))
app.include_router(build_skill_router(runtime))
app.include_router(build_operator_router(runtime))
app.include_router(_intake_router)
app.include_router(_intake_core_router)
app.include_router(build_swipe_router(runtime, mobile=False))
app.include_router(build_queue_router(runtime, mobile=False))
app.include_router(create_swipe_proxy_router(Settings()))

source_web_dist = Path(__file__).resolve().parents[2] / "web" / "dist"
packaged_web_dist = Path(__file__).resolve().parent / "static"
web_dist = source_web_dist if source_web_dist.is_dir() else packaged_web_dist
if web_dist.is_dir():
    app.mount("/", StaticFiles(directory=web_dist, html=True), name="web")
