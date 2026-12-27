"""TVBox configuration normalization, durable site state and on-demand CMS browsing."""

import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urljoin

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from selectolax.parser import HTMLParser
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import TvBoxPack, TvBoxPackSnapshot, TvBoxRevision, TvBoxSite, TvBoxSiteProbe, utc_now
from ..db.repository import Database
from ..singleflight import SingleFlight
from .playback import type_name_banned
from .tvbox_http import TvBoxError, download, http_url, playback_mime, trace_media
from .tvbox_proxy import connect_proxy
from .tvbox_relay import FORMAT as RELAY_TRANSFER_FORMAT
from .tvbox_relay import RelayTransfer, archive_transfer, prepare_transfer, relay_config
from .tvbox_stream import BrowserStreams
from .tvbox_xml import normalize_xml

logger = logging.getLogger(__name__)

MAX_SITES = 100
MAX_CONFIGS = 32
MAX_PAGE = 500
POSTER_CACHE_BYTES = 32 * 1024 * 1024
POSTER_CACHE_ENTRIES = 128
JsonRecord = dict[str, object]
# Match strings before comments and commas, so URLs and string literals are kept intact.
_JSONC = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/')
_TRAILING_COMMA = re.compile(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])')
_INLINE_HEADERS = {"referer": "Referer", "origin": "Origin", "user-agent": "User-Agent"}


def identity(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:32]


def _rejected_envelope(payload: JsonRecord) -> bool:
    """Failure responses can contain empty lists that are unsafe to publish."""
    status = str(payload.get("status", "")).strip().lower()
    return (
        ("code" in payload and str(payload["code"]) not in ("1", "200"))
        or any(str(payload.get(key, "")).lower() in {"0", "false", "no"} for key in ("success", "ok"))
        or status in {"false", "error", "failed", "fail", "denied", "forbidden", "unauthorized"}
        or bool(re.fullmatch(r"[45][0-9]{2}(?:\D.*)?", status))
        or any(payload.get(key) and payload[key] != "0" for key in ("error", "errors"))
    )


def config_json(content: str) -> JsonRecord:
    stripped = _JSONC.sub(lambda m: m[0] if m[0].startswith('"') else " ", content.lstrip("\ufeff"))
    stripped = _TRAILING_COMMA.sub(lambda m: m[0] if m[0].startswith('"') else "", stripped)
    try:
        value = json.loads(stripped)
    except (ValueError, RecursionError) as exc:
        raise TvBoxError("配置不是有效的 JSON/JSONC") from exc
    if not isinstance(value, dict):
        raise TvBoxError("需要 TVBox 配置对象")
    return value


class Category(BaseModel):
    id: str = Field(validation_alias="type_id", min_length=1, max_length=100)
    name: str = Field(validation_alias="type_name", min_length=1, max_length=200)
    model_config = ConfigDict(coerce_numbers_to_str=True, validate_by_name=True)


class Vod(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True)
    vod_id: str = Field(min_length=1, max_length=200)
    vod_name: str = Field(min_length=1, max_length=400)
    type_id: str = ""
    type_name: str = ""
    vod_pic: str = ""
    vod_year: str = ""
    vod_remarks: str = ""
    vod_content: str = ""
    vod_actor: str = ""
    vod_director: str = ""
    vod_tag: str = ""
    vod_class: str = ""
    vod_play_from: str = ""
    vod_play_url: str = ""

    @field_validator("vod_actor", "vod_director", "vod_class", "vod_tag", mode="before")
    @classmethod
    def optional_labels(cls, value: object) -> str:
        # Some CMS feeds use arrays. Bad optional metadata must not lose a playable item.
        if isinstance(value, list):
            return ",".join(item for item in value[:100] if isinstance(item, str))
        return value if isinstance(value, str) else ""

    @field_validator(
        "type_id",
        "type_name",
        "vod_pic",
        "vod_content",
        "vod_play_from",
        "vod_play_url",
        "vod_year",
        "vod_remarks",
        mode="before",
    )
    @classmethod
    def empty_if_null(cls, value: object) -> object:
        return "" if value is None else value


class SiteInput(BaseModel):
    protocol_type: int = 1
    name: str
    endpoint: str
    allow_http: bool
    searchable: bool = True
    inferred_cms: bool = False


ProbeName = Literal["catalog", "categories", "listing", "detail", "episodes", "media"]
_PROBE_STAGES: tuple[ProbeName, ...] = ("catalog", "categories", "listing", "detail", "episodes", "media")


class ProbeStage(BaseModel):
    name: ProbeName
    state: Literal["pending", "passed", "failed"] = "pending"
    attempts: int = 0
    note: str = ""


class _Trace:
    def __init__(self) -> None:
        self.steps = {name: ProbeStage(name=name) for name in _PROBE_STAGES}
        self.current = self.steps["catalog"]

    def begin(self, name: ProbeName) -> None:
        self.current = self.steps[name]
        self.current.attempts += 1

    def passed(self, note: str = "") -> None:
        self.current.state = "passed"
        self.current.note = note

    def failed(self, reason: str) -> None:
        if self.current.state != "passed":
            self.current.state = "failed"
            self.current.note = reason[:120]


@dataclass(slots=True)
class _CheckedSite:
    source: SiteInput
    baseline: str | None
    categories: list[Category]
    failure: str | None
    stages: list[ProbeStage]


class SiteStatus(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    enabled: bool
    checked_at: datetime | None = None
    failure: str | None = None
    active_revision: str | None = None
    previous_revision: str | None = None
    priority: int = 0
    hidden: bool = False
    pinned: bool = False
    searchable: bool = True
    withdrawn: bool = False
    stale: bool = False
    stages: list[ProbeStage] = Field(default_factory=list)


class PackView(BaseModel):
    id: str
    label: str
    site_count: int
    checked_at: datetime
    sync_minutes: int
    remote: bool
    status: str = "unknown"
    warnings: list[str] = Field(default_factory=list)
    stale_count: int = 0
    site_ids: list[str] = Field(default_factory=list)
    stale_ids: list[str] = Field(default_factory=list)


class RevisionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    created_at: datetime
    categories: list[Category]


class ImportResult(BaseModel):
    status: Literal["complete", "partial", "empty", "invalid", "failed", "truncated"] = "invalid"
    origins: dict[str, list[str]] = Field(default_factory=dict, exclude=True)
    sites: list[SiteStatus] = Field(default_factory=list)
    skipped: int = 0
    discovered: int = 0
    withdrawn: list[str] = Field(default_factory=list)
    retained_shared: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    migrated: dict[str, int] = Field(default_factory=dict)


class ImportJob(BaseModel):
    id: str
    result: ImportResult | None = None


class Card(BaseModel):
    id: str
    site_id: str
    title: str
    overview: str = ""
    image: bool = False
    year: str = ""
    remarks: str = ""
    actors: str = ""
    director: str = ""
    tags: str = ""


class Episode(BaseModel):
    id: str
    title: str
    line: str
    season: int | None = None
    number: int | None = None
    playlist_id: str | None = None
    ambiguous_line: bool = False
    truncated_line: bool = False


PlaybackPolicy = Literal["auto", "prefer", "locked"]


class Detail(Card):
    episodes: list[Episode]
    truncated: bool = False


class Tracks(BaseModel):
    entry: Episode
    url: str
    headers: dict[str, str]


class Playback(BaseModel):
    url: str
    mime_type: str
    headers: dict[str, str]
    requested_episode_id: str
    chosen: Episode
    actual_source_id: str
    fallback_reason: str | None = None
    attempt_id: str = Field(default_factory=lambda: secrets.token_hex(16))
    fallback_variants: dict[str, tuple[str, str]] = Field(default_factory=dict, exclude=True)


class SearchRetry(BaseModel):
    site_id: str
    name: str
    token: str


class SearchSite(BaseModel):
    site_id: str
    name: str
    state: Literal["pending", "complete", "failed"]
    count: int = 0
    reason: str = ""


@dataclass(frozen=True, slots=True)
class _SearchRequest:
    site: SiteStatus
    query: str
    page: int
    scope: str
    deadline: float


class Page(BaseModel):
    items: list[Card]
    next_page: int | None = None
    failures: list[str] = Field(default_factory=list)
    retries: list[SearchRetry] = Field(default_factory=list)
    sources: list[SearchSite] = Field(default_factory=list)


@dataclass(slots=True)
class _PendingRead:
    task: asyncio.Task[JsonRecord]
    waiting: int = 0


class SiteCatalog:
    def __init__(
        self,
        site: SiteInput,
        categories: list[Category],
        proxy: httpx.URL | None = None,
        revision: str = "",
    ) -> None:
        self.site = site
        self.categories = categories
        self.allowed = {c.id for c in categories}
        self.proxy = proxy
        self.revision = revision

    def endpoint(self) -> httpx.URL:
        url = httpx.URL(self.site.endpoint)
        for key in ("ac", "pg", "wd", "t", "ids"):
            url = url.copy_remove_param(key)
        return url

    async def fetch(self, **params: str | int) -> JsonRecord:
        url = self.endpoint()
        if self.site.protocol_type == 0 and params.get("ac") == "detail":
            params["ac"] = "videolist"
        response = await download(
            str(url.copy_merge_params(params)),
            allow_http=self.site.allow_http,
            proxy=self.proxy,
        )
        if self.site.protocol_type == 0:
            return normalize_xml(response.body)
        payload = config_json(response.body.decode("utf-8", errors="replace"))
        if _rejected_envelope(payload):
            raise TvBoxError("上游未返回成功的 CMS 响应")
        return payload

    def accepts(self, row: Vod) -> bool:
        return row.type_id in self.allowed and not type_name_banned(row.type_name)

    async def detail(self, item_id: str) -> Vod:
        return self.detail_row(item_id, await self.fetch(ac="detail", ids=self.validate_item_id(item_id)))

    @staticmethod
    def validate_item_id(item_id: str) -> str:
        if not item_id or len(item_id) > 200 or "," in item_id:
            raise TvBoxError("影片标识无效")
        return item_id

    def detail_row(self, item_id: str, payload: JsonRecord) -> Vod:
        row = next((row for row in _records(payload) if row.vod_id == item_id and self.accepts(row)), None)
        if row is None:
            raise TvBoxError("影片不存在或所在分类不可用")
        return row

    def tracks(self, row: Vod) -> list[Tracks]:
        names = row.vod_play_from.split("$$$")
        tracks: list[Tracks] = []
        groups = row.vod_play_url.split("$$$", 32)[:32]
        labels = [names[i].strip() if i < len(names) else "" for i in range(len(groups))]
        duplicates = Counter(label[:200] for label in labels)
        used: set[str] = set()
        lines: list[list[Tracks]] = []
        for label, group in zip(labels, groups, strict=True):
            start = len(tracks)
            ambiguous = duplicates[label[:200]] > 1
            display = label[:200]
            if ambiguous:
                # Only the display name uses a suffix. Never include the ordinal in an ID.
                suffix = 1
                while True:
                    display = f"{label[:180] or '默认线路'} · {suffix}"
                    if display not in used and display not in duplicates:
                        break
                    suffix += 1
            used.add(display)
            entries = group.split("#", 500)
            for entry in entries[:500]:
                title, separator, locator = entry.strip().partition("$")
                if not separator or title.startswith(("http://", "https://")):
                    title, locator = "正片", entry.strip()
                if not locator or not title:
                    continue
                source, _, raw_headers = locator.partition("|")
                try:
                    url = http_url(
                        urljoin(self.site.endpoint, source.strip()), allow_http=self.site.allow_http
                    )
                except ValueError:
                    continue
                headers = {
                    _INLINE_HEADERS[key.lower()]: value
                    for key, value in parse_qsl(raw_headers)
                    if key.lower() in _INLINE_HEADERS
                    and value.isascii()
                    and value.isprintable()
                    and len(value) < 1024
                }
                # A source label is stable across reordering and signed URL refreshes.
                # Unnamed or ambiguous lines require a path identity.
                hint = label if label and names.count(label) == 1 else f"{label}:{url.host}{url.path}"
                season, number = _episode_numbers(title)
                item = Episode(
                    id=identity(row.vod_id, title, hint),
                    title=title[:200],
                    line=display,
                    season=season,
                    number=number,
                    ambiguous_line=ambiguous,
                    truncated_line=len(entries) > 500,
                )
                tracks.append(Tracks(entry=item, url=str(url), headers=headers))
            lines.append(tracks[start:])
        counts = Counter(track.entry.id for track in tracks)
        for track in tracks:
            if counts[track.entry.id] > 1:
                url = httpx.URL(track.url)
                track.entry.id = identity(
                    track.entry.id, url.host, url.path, url.query.decode(errors="replace")
                )
        for label, line in zip(labels, lines, strict=True):
            if not line:
                continue
            evidence = sorted(track.entry.id for track in line) if line[0].entry.ambiguous_line else []
            key = identity(row.vod_id, "playlist", label, *evidence)
            for track in line:
                track.entry.playlist_id = key
        return list({track.entry.id: track for track in tracks}.values())


def _episode_numbers(title: str) -> tuple[int | None, int | None]:
    match = re.fullmatch(r"S([0-9]{1,3})\s*E([0-9]{1,4})|第([0-9]{1,3})季\s*第([0-9]{1,4})集", title, re.I)
    if match:
        return int(match[1] or match[3]), int(match[2] or match[4])
    episode = re.fullmatch(r"(?:第([0-9]{1,4})集|E(?:P)?([0-9]{1,4}))", title, re.I)
    return (None, int(episode[1] or episode[2])) if episode else (None, None)


_VARIANT_LINE = re.compile(
    r"[季版篇]|[上中下]部|第[0-9一二三四五六七八九十百两]+部|"
    r"(?:season|part|vol\.?)\s*[._-]?\s*\d|(?<![a-z])s\d|director'?s cut|extended|remaster",
    re.I,
)


def _backups(tracks: list[Tracks], selected: Episode) -> list[Tracks]:
    # Never infer episode numbers from position, years, specials or version suffixes.
    if (
        not selected.line
        or len(selected.title) >= 200
        or selected.season == 0
        or selected.number == 0
        or selected.ambiguous_line
        or selected.truncated_line
        or _VARIANT_LINE.search(selected.line)
    ):
        return []
    if selected.season is None and any(track.entry.season is not None for track in tracks):
        return []
    if selected.number is not None:
        matching = [
            track
            for track in tracks
            if selected.season == track.entry.season and selected.number == track.entry.number
        ]
    else:
        feature = selected.title == "正片"
        if not feature and not re.fullmatch(r"第[一二三四五六七八九十百千两]+集", selected.title):
            return []
        sizes = Counter(track.entry.line for track in tracks)
        matching = [
            track
            for track in tracks
            if track.entry.title == selected.title and (not feature or sizes[track.entry.line] == 1)
        ]
    counts = Counter(track.entry.line for track in matching)
    if counts[selected.line] != 1:
        return []
    return [
        track
        for track in matching
        if track.entry.line
        and track.entry.line != selected.line
        and not track.entry.ambiguous_line
        and not track.entry.truncated_line
        and counts[track.entry.line] == 1
        and not _VARIANT_LINE.search(track.entry.line)
    ][:2]


def _records(payload: JsonRecord) -> list[Vod]:
    rows = payload.get("list")
    if not isinstance(rows, list):
        return []
    result: list[Vod] = []
    for row in rows[:120]:
        try:
            result.append(Vod.model_validate(row))
        except ValidationError:
            continue
    return result


def _card(site_id: str, row: Vod) -> Card:
    key = base64.urlsafe_b64encode(row.vod_id.encode()).decode().rstrip("=")
    return Card(
        id=key,
        site_id=site_id,
        title=row.vod_name,
        image=bool(row.vod_pic),
        year=row.vod_year[:20],
        remarks=row.vod_remarks[:100],
        actors=row.vod_actor[:1000],
        director=row.vod_director[:300],
        tags=",".join(filter(None, (row.type_name, row.vod_class, row.vod_tag)))[:1200],
    )


def _item_id(key: str) -> str:
    if len(key) > 1100 or not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
        raise LookupError("影片标识无效")
    try:
        return base64.b64decode(key + "=" * (-len(key) % 4), altchars=b"-_", validate=True).decode()
    except ValueError as exc:
        raise LookupError("影片标识无效") from exc


def _integer(value: object) -> int:
    try:
        return int(str(value))
    except ValueError:
        return 0


async def _discover(
    url: str | None,
    content: str | None,
    allow_http: bool,
    *,
    base_url: str | None = None,
) -> tuple[list[SiteInput], ImportResult]:
    result = ImportResult()
    pending = [(url, content, 0, frozenset[str]())]
    seen: set[str] = set()
    branches: dict[str, list[SiteInput]] = {}
    truncated = False
    invalid = False
    failed = False
    explicit_empty = False

    def warn(message: str) -> None:
        nonlocal invalid
        invalid = True
        if message not in result.warnings:
            result.warnings.append(message)

    while pending and len(seen) < MAX_CONFIGS:
        source, inline, depth, ancestors = pending.pop(0)
        try:
            if source:
                source = str(http_url(source, allow_http=allow_http))
                if source in seen:
                    continue
                seen.add(source)
                ancestors = ancestors | {source}
            origin = identity(source or "inline")
            if inline is None:
                if source is None:
                    raise TvBoxError("请提供配置地址或文件")
                try:
                    fetched = await download(source, allow_http=allow_http)
                except TvBoxError:
                    failed = True
                    raise
                inline = fetched.body.decode("utf-8", errors="replace")
                source = fetched.url
                ancestors = ancestors | {source}
            if source and inline.lstrip("\ufeff \r\n\t").startswith(("<rss", "<?xml")):
                normalize_xml(inline.encode("utf-8"))
                branches[origin] = [
                    SiteInput(
                        name=httpx.URL(source).host,
                        endpoint=source,
                        allow_http=allow_http,
                        protocol_type=0,
                        inferred_cms=True,
                    )
                ]
                continue
            parsed = config_json(inline)
        except TvBoxError as exc:
            warn(str(exc))
            continue
        base = source or base_url or ""
        if _rejected_envelope(parsed):
            warn("上游拒绝了配置请求")
            continue
        if (
            source
            and not any(field in parsed for field in ("sites", "urls", "storeHouse"))
            and (isinstance(parsed.get("class"), list) or isinstance(parsed.get("list"), list))
        ):
            branches[origin] = [
                SiteInput(
                    name=httpx.URL(source).host,
                    endpoint=source,
                    allow_http=allow_http,
                    inferred_cms=True,
                )
            ]
            continue
        if not any(isinstance(parsed.get(field), list) for field in ("sites", "urls", "storeHouse")):
            warn("配置缺少可识别的站点或子仓清单")
            continue
        explicit_empty |= any(parsed.get(field) == [] for field in ("sites", "urls", "storeHouse"))
        branches[origin] = []
        for field, link in (("urls", "url"), ("storeHouse", "sourceUrl")):
            nested = parsed.get(field, [])
            if not isinstance(nested, list):
                warn("子仓清单格式无效")
                continue
            if len(nested) > MAX_CONFIGS:
                truncated = True
                result.skipped += len(nested) - MAX_CONFIGS
            for row in nested[:MAX_CONFIGS]:
                address = row.get(link) if isinstance(row, dict) else None
                if not isinstance(address, str) or not address.strip():
                    warn("子仓地址无效")
                    result.skipped += 1
                    continue
                try:
                    child = str(http_url(urljoin(base, address.strip()), allow_http=allow_http))
                except ValueError:
                    warn("子仓地址无效")
                    result.skipped += 1
                    continue
                if child in ancestors:
                    if "sites" not in parsed:
                        warn("子仓清单存在循环引用。保留上次确认的成员")
                    continue
                if child in seen or any(node[0] == child for node in pending):
                    continue
                if depth >= 3 or len(seen) + len(pending) >= MAX_CONFIGS:
                    truncated = True
                    result.skipped += 1
                    continue
                pending.append((child, None, depth + 1, ancestors))
        sites = parsed.get("sites", [])
        if not isinstance(sites, list):
            warn("站点清单格式无效")
            continue
        # Bound memory per branch, then give each child a turn before applying the global cap.
        for index, row in enumerate(sites):
            if len(branches[origin]) >= MAX_SITES:
                result.skipped += len(sites) - index
                truncated = True
                break
            if not isinstance(row, dict) or str(row.get("type")) not in ("0", "1"):
                result.skipped += 1
                warn("清单包含无法检查的站点类型")
                continue
            api = row.get("api")
            try:
                if not isinstance(api, str) or not api.strip():
                    raise ValueError
                endpoint = str(http_url(urljoin(base, api.strip()), allow_http=allow_http))
            except ValueError:
                result.skipped += 1
                warn("站点地址无效")
                continue
            name = str(row.get("name") or row.get("key") or httpx.URL(endpoint).host)
            branches[origin].append(
                SiteInput(
                    name=name[:200],
                    endpoint=endpoint,
                    allow_http=allow_http,
                    protocol_type=int(row["type"]),
                    searchable=str(row.get("searchable", 1)).strip().lower()
                    not in ("0", "false", "no", "off"),
                )
            )
        lives = parsed.get("lives")
        if isinstance(lives, list):
            result.skipped += len(lives)
    found: dict[str, SiteInput] = {}
    conflicting: set[str] = set()
    for index in range(max(map(len, branches.values()), default=0)):
        for origin, candidates in branches.items():
            if index >= len(candidates):
                continue
            site = candidates[index]
            if site.endpoint in conflicting:
                result.skipped += 1
                continue
            previous = found.get(site.endpoint)
            if previous and previous.protocol_type != site.protocol_type:
                conflicting.add(site.endpoint)
                del found[site.endpoint]
                result.skipped += 2
                warn("同一地址声明了不同协议。已跳过冲突站点")
                continue
            if site.endpoint not in found and len(found) >= MAX_SITES:
                truncated = True
                result.skipped += 1
                continue
            chosen = found.setdefault(site.endpoint, site)
            chosen.searchable &= site.searchable
            chosen.inferred_cms &= site.inferred_cms
            result.origins.setdefault(origin, []).append(identity(site.endpoint))
    if conflicting:
        excluded = {identity(endpoint) for endpoint in conflicting}
        result.origins = {
            key: [site_id for site_id in ids if site_id not in excluded]
            for key, ids in result.origins.items()
        }
    if truncated or pending:
        result.warnings.append("多仓目录达到导入数量或深度上限。保留未确认的旧成员")
        result.status = "truncated"
    elif failed and not found:
        result.status = "failed"
    elif invalid:
        result.status = "partial" if found else "invalid"
    elif found:
        result.status = "complete"
    elif explicit_empty:
        result.status = "empty"
    else:
        warn("配置里没有可测试的 CMS 站点")
    result.discovered = len(found)
    return list(found.values()), result


def browse_only_ids(session: Session) -> set[str]:
    return {site for ids in session.scalars(select(TvBoxPackSnapshot.browse_only)) for site in ids}


class ProxySelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site_ids: set[Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]] = Field(max_length=1000)


def tvbox_proxy_routes(path: Path, proxy_url: str | None) -> dict[str, httpx.URL]:
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return {}
    try:
        selection = ProxySelection.model_validate_json(content)
        if not selection.site_ids:
            return {}
        proxy = connect_proxy(proxy_url)
    except (httpx.InvalidURL, ValueError):
        raise ValueError("TVBox 代理站点配置无效") from None
    return dict.fromkeys(selection.site_ids, proxy)


class TvBoxService:
    def __init__(self, database: Database, *, proxy_routes: dict[str, httpx.URL] | None = None) -> None:
        self.database = database
        self.proxy_routes = proxy_routes or {}
        self.browser_streams = BrowserStreams()
        self._posters: OrderedDict[tuple[str, str], tuple[float, str, str]] = OrderedDict()
        self._poster_images: OrderedDict[tuple[str, str], tuple[float, bytes, str, str]] = OrderedDict()
        self._updates = asyncio.Lock()
        self._requests = asyncio.Semaphore(8)
        self._site_checks = asyncio.Semaphore(4)
        self._image_requests = asyncio.Semaphore(8)
        self._image_flights = SingleFlight[tuple[bytes, str]](cancel_when_unused=True)
        self._imports: dict[str, asyncio.Task[ImportResult]] = {}
        self._pending: dict[str, _PendingRead] = {}
        self._pages: OrderedDict[tuple[str, int], tuple[float, frozenset[str]]] = OrderedDict()
        self._retries: OrderedDict[str, _SearchRequest] = OrderedDict()
        self._withdrawals: dict[str, int] = {}
        self._generation = 0

    def submit_import(
        self,
        url: str | None,
        content: str | None,
        allow_http: bool,
        base_url: str | None,
    ) -> ImportJob:
        generation = self._generation
        revision = self._withdrawals.get(identity(url or content or ""), 0)
        key = identity(url or "", content or "", str(allow_http), base_url or "", str(revision))
        previous = self._imports.get(key)
        if previous and not previous.done():
            return ImportJob(id=key)
        if sum(not task.done() for task in self._imports.values()) >= 4:
            raise TvBoxError("已有导入在处理")
        for job_id, task in list(self._imports.items())[:-15]:
            if task.done():
                self._imports.pop(job_id)
        self._imports[key] = asyncio.create_task(
            self._run_import(url, content, allow_http, base_url, generation=generation)
        )
        return ImportJob(id=key)

    async def _run_import(
        self,
        url: str | None,
        content: str | None,
        allow_http: bool,
        base_url: str | None,
        *,
        generation: int | None = None,
    ) -> ImportResult:
        try:
            if content:
                parsed = config_json(content)
                if parsed.get("format") in (RELAY_TRANSFER_FORMAT, "shadow-relay-data/v1"):
                    transfer = RelayTransfer.model_validate(parsed)
                    if transfer.format != RELAY_TRANSFER_FORMAT:
                        transfer = prepare_transfer(transfer)
                    result = await self.import_config(
                        None,
                        relay_config(transfer, allow_http),
                        allow_http,
                        generation=generation,
                    )
                    if result.status == "failed":
                        return result
                    result.migrated = await asyncio.to_thread(
                        archive_transfer, self.database, transfer, allow_http
                    )
                    return result
            return await self.import_config(
                url, content, allow_http, base_url=base_url, generation=generation
            )
        except TvBoxError as exc:
            return ImportResult(warnings=[str(exc)])
        except Exception as exc:
            logger.warning("TVBox import failed: %s", type(exc).__name__)
            return ImportResult(warnings=["导入中断。请重试"])

    def import_job(self, key: str) -> ImportJob:
        task = self._imports.get(key)
        if not task or task.cancelled():
            raise LookupError("导入任务不存在或已中断")
        return ImportJob(id=key, result=task.result() if task.done() else None)

    async def close(self) -> None:
        pending = [read.task for read in self._pending.values()]
        for task in [*self._imports.values(), *pending]:
            task.cancel()
        await asyncio.gather(*self._imports.values(), *pending, return_exceptions=True)

    def sites(self, *, all_sites: bool = False) -> list[SiteStatus]:
        with self.database.session() as session:
            query = select(TvBoxSite).order_by(TvBoxSite.priority.desc(), TvBoxSite.name, TvBoxSite.id)
            if not all_sites:
                query = query.where(
                    TvBoxSite.enabled, ~TvBoxSite.hidden, TvBoxSite.active_revision.is_not(None)
                )
            restrictions = browse_only_ids(session)
            result = [SiteStatus.model_validate(site) for site in session.scalars(query)]
            reports = (
                {report.site_id: report for report in session.scalars(select(TvBoxSiteProbe))}
                if all_sites
                else {}
            )
            stale = {key for ids in session.scalars(select(TvBoxPackSnapshot.stale)) for key in ids}
            for status in result:
                status.searchable = status.id not in restrictions
                status.stale = status.id in stale or bool(status.active_revision and status.failure)
                if report := reports.get(status.id):
                    status.withdrawn = report.withdrawn
                    status.stages = [ProbeStage.model_validate(step) for step in report.stages]
            return result

    def _site(self, site_id: str) -> TvBoxSite:
        with self.database.session() as session:
            site = session.get(TvBoxSite, site_id)
            if site is None:
                raise LookupError("站点不存在")
            return site

    def _catalog(self, site_id: str) -> SiteCatalog:
        with self.database.session() as session:
            site = session.get(TvBoxSite, site_id)
            revision = (
                session.get(TvBoxRevision, site.active_revision) if site and site.active_revision else None
            )
            if site is None or not site.enabled or site.hidden or revision is None:
                raise LookupError("站点不可用")
            source = SiteInput(
                name=site.name,
                endpoint=site.endpoint,
                allow_http=site.allow_http,
                protocol_type=site.protocol_type,
                searchable=site_id not in browse_only_ids(session),
            )
            return SiteCatalog(
                source,
                [Category.model_validate(c) for c in revision.categories],
                self.proxy_routes.get(site_id),
                revision.id,
            )

    async def _check(self, source: SiteInput, trace: _Trace | None = None) -> list[Category]:
        trace = trace or _Trace()
        proxy = self.proxy_routes.get(identity(source.endpoint))
        async with self._site_checks, self._requests, asyncio.timeout(22):
            initial = SiteCatalog(source, [], proxy)
            trace.begin("catalog")
            payload = await initial.fetch()
            trace.passed("XML" if source.protocol_type == 0 else "JSON")
            trace.begin("categories")
            candidates = payload.get("class")
            if source.protocol_type == 1 and (
                candidates == [] or ("class" not in payload and isinstance(payload.get("list"), list))
            ):
                trace.begin("categories")
                payload = await initial.fetch(ac="list")
                candidates = payload.get("class")
            categories: list[Category] = []
            if isinstance(candidates, list):
                for row in candidates[:200]:
                    try:
                        category = Category.model_validate(row)
                    except ValidationError:
                        continue
                    if category.name.strip() and not type_name_banned(category.name):
                        categories.append(category)
            if not categories:
                raise TvBoxError("上游未返回可用分类")
            trace.passed(f"{len(categories)} 个可用分类")
            trace.begin("listing")
            catalog = SiteCatalog(source, categories, proxy)
            rows = [row for row in _records(payload) if catalog.accepts(row)]
            if not rows:
                rows = _records(await catalog.fetch(ac="detail", t=categories[0].id, pg=1))
            samples = [row for row in rows if catalog.accepts(row)][:2]
            if not samples:
                raise TvBoxError("抽样分类未返回可用影片")
            trace.passed(f"抽样 {len(samples)} 部")
            for row in samples:
                trace.begin("detail")
                try:
                    detail = await catalog.detail(row.vod_id)
                except TvBoxError as exc:
                    trace.failed(str(exc))
                    continue
                trace.passed()
                trace.begin("episodes")
                tracks = catalog.tracks(detail)
                if not tracks:
                    trace.failed("未找到可解析的分集")
                    continue
                trace.passed(f"{len(tracks)} 个候选")
                for track in tracks[:2]:
                    trace.begin("media")
                    with trace_media() as media:
                        try:
                            mime = await playback_mime(
                                track.url,
                                allow_http=source.allow_http,
                                headers=track.headers,
                                proxy=proxy,
                            )
                        except TvBoxError as exc:
                            trace.failed(" · ".join([*media.steps[-5:], str(exc)]))
                            continue
                    trace.passed(
                        " · ".join(media.steps) or ("MP4 文件头" if mime == "video/mp4" else "HLS 清单与分片")
                    )
                    return categories
            failed = [step.note for step in trace.steps.values() if step.state == "failed"]
            raise TvBoxError(failed[-1] if failed else "抽样影片未找到通过测试的线路")

    async def _probe(self, source: SiteInput) -> _CheckedSite:
        with self.database.session() as session:
            existing = session.get(TvBoxSite, identity(source.endpoint))
            baseline = existing.active_revision if existing else None
        trace = _Trace()
        try:
            categories = await self._check(source, trace)
            failure = None
        except TvBoxError as exc:
            categories, failure = [], str(exc)
            if trace.current.state == "pending":
                trace.failed(failure)
        except TimeoutError:
            categories, failure = [], "站点测试超时"
            trace.failed(failure)
        return _CheckedSite(source, baseline, categories, failure, list(trace.steps.values()))

    @staticmethod
    def _apply_probe(session: Session, checked: _CheckedSite) -> SiteStatus:
        source = checked.source
        site_id = identity(source.endpoint)
        site = session.get(TvBoxSite, site_id)
        if site is None:
            site = TvBoxSite(
                id=site_id,
                name=source.name,
                endpoint=source.endpoint,
                allow_http=source.allow_http,
                enabled=True,
                protocol_type=source.protocol_type,
                priority=0,
            )
            session.add(site)
            session.flush()
        site.checked_at = utc_now()
        site.failure = checked.failure
        session.merge(
            TvBoxSiteProbe(
                site_id=site_id,
                stages=[step.model_dump() for step in checked.stages],
                withdrawn=False,
            )
        )
        if (
            checked.categories
            and site.active_revision == checked.baseline
            and (not site.pinned or not site.active_revision)
        ):
            data = [category.model_dump() for category in checked.categories]
            revision = identity(
                site_id,
                str(source.protocol_type),
                str(source.allow_http),
                json.dumps(data, sort_keys=True),
            )
            if session.get(TvBoxRevision, revision) is None:
                session.add(
                    TvBoxRevision(
                        id=revision,
                        site_id=site_id,
                        categories=data,
                        protocol_type=source.protocol_type,
                        allow_http=source.allow_http,
                    )
                )
            if site.active_revision != revision:
                site.previous_revision = site.active_revision
                site.active_revision = revision
            site.allow_http = source.allow_http
            site.protocol_type = source.protocol_type
        status = SiteStatus.model_validate(site)
        status.stages = checked.stages
        status.stale = bool(checked.failure and status.active_revision)
        return status

    async def _refresh(self, source: SiteInput) -> SiteStatus:
        checked = await self._probe(source)
        with self.database.session() as session:
            report = session.get(TvBoxSiteProbe, identity(source.endpoint))
            if report and report.withdrawn:
                raise LookupError("站点已撤回。请重新导入配置")
            status = self._apply_probe(session, checked)
            status.searchable = status.id not in browse_only_ids(session)
            return status

    async def import_config(
        self,
        url: str | None,
        content: str | None,
        allow_http: bool,
        *,
        base_url: str | None = None,
        generation: int | None = None,
    ) -> ImportResult:
        pack_id = identity(url or content or "")
        if generation is None:
            generation = self._withdrawals.get(pack_id, 0)
        async with self._updates:
            if self._withdrawals.get(pack_id, 0) > generation:
                return ImportResult(status="failed", warnings=["配置已移除。本次更新已取消"])
            with self.database.session() as session:
                initial = session.get(TvBoxPack, pack_id)
                baseline = (initial.checked_at, tuple(initial.site_ids)) if initial else None
            sites, result = await _discover(url, content, allow_http, base_url=base_url)
            checked = await asyncio.gather(*(self._probe(site) for site in sites))
            # A generic {"list": []} response may be an error envelope. Only a successful
            # catalog probe can establish that the manifest changed to a direct CMS.
            unverified = {
                identity(probe.source.endpoint)
                for probe in checked
                if probe.source.inferred_cms and probe.failure
            }
            if unverified:
                checked = [probe for probe in checked if identity(probe.source.endpoint) not in unverified]
                if result.status != "truncated":
                    result.status = "partial" if checked else "failed"
                result.warnings.append("未能验证直连 CMS 目录。保留上次确认的成员")
                result.origins = {
                    key: [site_id for site_id in ids if site_id not in unverified]
                    for key, ids in result.origins.items()
                }
            # Never hold a write transaction during network I/O. Publish revisions and
            # membership in one commit so concurrent searches cannot see a half-refresh.
            with self.database.session() as session:
                pack = session.get(TvBoxPack, pack_id)
                latest = (pack.checked_at, tuple(pack.site_ids)) if pack else None
                if latest != baseline or self._withdrawals.get(pack_id, 0) > generation:
                    return ImportResult(status="failed", warnings=["配置已移除或更新。本次结果已忽略"])
                if pack is None:
                    if not checked and result.status != "empty":
                        return result
                    pack = TvBoxPack(id=pack_id, url=url, site_ids=[])
                    session.add(pack)
                previous = list(baseline[1]) if baseline else []
                pack.allow_http = allow_http
                pack.checked_at = utc_now()
                session.flush()
                snapshot = session.get(TvBoxPackSnapshot, pack_id)
                result.sites = [self._apply_probe(session, probe) for probe in checked]
                ids = [site.id for site in result.sites]
                blocked = {identity(site.endpoint) for site in sites if not site.searchable}
                origins = result.origins.copy()
                stale: list[str] = []
                if result.status not in ("complete", "empty"):
                    stale = sorted(set(previous) - set(ids))
                    ids = list(dict.fromkeys(previous + ids))
                    if snapshot:
                        blocked.update(snapshot.browse_only)
                        for key, old_ids in snapshot.origins.items():
                            origins[key] = list(dict.fromkeys(old_ids + origins.get(key, [])))
                pack.site_ids = ids
                session.merge(
                    TvBoxPackSnapshot(
                        pack_id=pack_id,
                        status=result.status,
                        warnings=result.warnings,
                        origins=origins,
                        browse_only=sorted(blocked),
                        stale=stale,
                    )
                )
                self._withdraw_members(session, pack_id, set(previous) - set(ids), result)
                restrictions = browse_only_ids(session)
                for status in result.sites:
                    status.searchable = status.id not in restrictions
            self._expire_sites(result.withdrawn)
            return result

    @staticmethod
    def _withdraw_members(
        session: Session,
        pack_id: str,
        removed: set[str],
        result: ImportResult,
    ) -> None:
        if not removed:
            return
        others = session.scalars(select(TvBoxPack).where(TvBoxPack.id != pack_id))
        retained = {site for other in others for site in other.site_ids}
        result.retained_shared = sorted(removed & retained)
        result.withdrawn = sorted(removed - retained)
        for missing in result.withdrawn:
            row = session.get(TvBoxSite, missing)
            if row:
                row.active_revision = None
                report = session.get(TvBoxSiteProbe, missing)
                if report:
                    report.withdrawn = True
                else:
                    session.add(TvBoxSiteProbe(site_id=missing, withdrawn=True))

    def _expire_sites(self, site_ids: list[str]) -> None:
        if not site_ids:
            return
        expired = set(site_ids)
        for token, playback in list(self.browser_streams.sessions.items()):
            if playback.site_id in expired:
                self.browser_streams.sessions.pop(token, None)
        for token, retry in list(self._retries.items()):
            if retry.site.id in expired:
                self._retries.pop(token, None)
        for key in list(self._posters):
            if key[0] in expired:
                self._posters.pop(key, None)
        for key in list(self._poster_images):
            if key[0] in expired:
                self._poster_images.pop(key, None)

    def remove_pack(self, pack_id: str, checked_at: datetime) -> ImportResult:
        # Called synchronously on the event loop. A queued or in-flight refresh
        # of this pack must not be able to put the deleted membership back.
        result = ImportResult(status="empty")
        with self.database.session() as session:
            pack = session.get(TvBoxPack, pack_id)
            if not pack:
                raise LookupError("配置已移除")
            if pack.checked_at.replace(tzinfo=UTC) != checked_at.replace(tzinfo=UTC):
                raise TvBoxError("配置已更新。请刷新并重新确认要移除的站点")
            self._withdraw_members(session, pack_id, set(pack.site_ids), result)
            snapshot = session.get(TvBoxPackSnapshot, pack_id)
            if snapshot:
                session.delete(snapshot)
                session.flush()
            session.delete(pack)
        self._generation += 1
        self._withdrawals[pack_id] = self._generation
        self._expire_sites(result.withdrawn)
        return result

    def packs(self) -> list[PackView]:
        with self.database.session() as session:
            query = (
                select(TvBoxPack, TvBoxPackSnapshot)
                .outerjoin(TvBoxPackSnapshot)
                .order_by(TvBoxPack.checked_at.desc())
            )
            return [
                PackView(
                    id=row.id,
                    label=httpx.URL(row.url).host if row.url else "本地导入",
                    site_count=len(row.site_ids),
                    checked_at=row.checked_at,
                    sync_minutes=row.sync_minutes,
                    remote=row.url is not None,
                    status=state.status if state else "unknown",
                    warnings=state.warnings if state else [],
                    stale_count=len(state.stale) if state else 0,
                    site_ids=row.site_ids,
                    stale_ids=state.stale if state else [],
                )
                for row, state in session.execute(query)
            ]

    def refresh_pack(self, pack_id: str) -> ImportJob:
        with self.database.session() as session:
            row = session.get(TvBoxPack, pack_id)
            if row is None or not row.url:
                raise LookupError("此配置没有可刷新的上游地址")
            return self.submit_import(row.url, None, row.allow_http, None)

    async def schedule(self) -> None:
        while True:
            await asyncio.sleep(60)
            with self.database.session() as session:
                packs = [
                    (pack.url, pack.allow_http, self._withdrawals.get(pack.id, 0))
                    for pack in session.scalars(select(TvBoxPack))
                    if pack.url
                    and pack.sync_minutes > 0
                    and (utc_now() - pack.checked_at.replace(tzinfo=UTC)).total_seconds()
                    >= pack.sync_minutes * 60
                ]
            for url, allow_http, generation in packs:
                await self._run_import(url, None, allow_http, None, generation=generation)
            await self._check_inline_sites()

    async def _check_inline_sites(self) -> None:
        async with self._updates:
            with self.database.session() as session:
                # File imports have no remote manifest, but their CMS endpoints can still be checked.
                inline = {
                    site_id
                    for pack in session.scalars(select(TvBoxPack).where(TvBoxPack.url.is_(None)))
                    for site_id in pack.site_ids
                }
                now = utc_now()
                sites = [
                    SiteInput(
                        name=site.name,
                        endpoint=site.endpoint,
                        allow_http=site.allow_http,
                        protocol_type=site.protocol_type,
                    )
                    for site in session.scalars(select(TvBoxSite).where(TvBoxSite.enabled))
                    if site.id in inline
                    and (
                        site.checked_at is None
                        or (now - site.checked_at.replace(tzinfo=UTC)).total_seconds() >= 86400
                    )
                ]
            for site in sites[:8]:
                try:
                    await self._refresh(site)
                except Exception as exc:
                    logger.warning("TVBox health check failed: %s", type(exc).__name__)

    async def refresh(self, site_id: str) -> SiteStatus:
        async with self._updates:
            with self.database.session() as session:
                report = session.get(TvBoxSiteProbe, site_id)
                if report and report.withdrawn:
                    raise LookupError("站点已撤回。请重新导入配置")
            site = self._site(site_id)
            return await self._refresh(
                SiteInput(
                    name=site.name,
                    endpoint=site.endpoint,
                    allow_http=site.allow_http,
                    protocol_type=site.protocol_type,
                )
            )

    def revisions(self, site_id: str) -> list[RevisionView]:
        self._site(site_id)
        with self.database.session() as session:
            query = (
                select(TvBoxRevision)
                .where(TvBoxRevision.site_id == site_id)
                .order_by(
                    TvBoxRevision.created_at.desc(),
                    TvBoxRevision.id,
                )
            )
            return [RevisionView.model_validate(row) for row in session.scalars(query.limit(30))]

    def update(
        self,
        site_id: str,
        *,
        enabled: bool | None,
        name: str | None,
        priority: int | None,
        rollback: bool,
        hidden: bool | None = None,
        pinned: bool | None = None,
        revision_id: str | None = None,
    ) -> SiteStatus:
        with self.database.session() as session:
            site = session.get(TvBoxSite, site_id)
            if site is None:
                raise LookupError("站点不存在")
            desired = site.previous_revision if rollback else revision_id
            report = session.get(TvBoxSiteProbe, site_id)
            if desired and report and report.withdrawn:
                raise TvBoxError("站点已撤回。请重新导入配置")
            if rollback and not desired:
                raise TvBoxError("没有上一可用修订")
            if desired and desired != site.active_revision:
                revision = session.get(TvBoxRevision, desired)
                if revision is None or revision.site_id != site_id:
                    raise LookupError("修订不存在")
                site.previous_revision, site.active_revision = site.active_revision, desired
                if revision.protocol_type is not None:
                    site.protocol_type = revision.protocol_type
                if revision.allow_http is not None:
                    site.allow_http = revision.allow_http
                site.pinned = True
            if hidden is not None:
                site.hidden = hidden
            if pinned is not None:
                site.pinned = pinned
            if enabled is not None:
                site.enabled = enabled
            if name is not None:
                site.name = name
            if priority is not None:
                site.priority = priority
            status = SiteStatus.model_validate(site)
            status.searchable = site_id not in browse_only_ids(session)
            if report:
                status.withdrawn = report.withdrawn
                status.stages = [ProbeStage.model_validate(step) for step in report.stages]
        if not status.enabled or status.hidden or desired:
            self._expire_sites([site_id])
        return status

    def categories(self, site_id: str) -> list[Category]:
        return self._catalog(site_id).categories

    async def _read(
        self,
        catalog: SiteCatalog,
        scope: str,
        **params: str | int,
    ) -> JsonRecord:
        async def fetch() -> JsonRecord:
            async with self._requests:
                if "wd" in params:
                    current = self._catalog(identity(catalog.site.endpoint))
                    if current.revision != catalog.revision or not current.site.searchable:
                        raise LookupError("目录已变更")
                return await catalog.fetch(**params)

        key = identity(
            scope,
            catalog.revision,
            catalog.site.endpoint,
            str(catalog.proxy),
            json.dumps(params),
        )
        read = self._pending.get(key)
        if read is None or read.task.done():
            read = _PendingRead(asyncio.create_task(fetch()))
            self._pending[key] = read
        read.waiting += 1
        try:
            return await asyncio.shield(read.task)
        finally:
            read.waiting -= 1
            if not read.waiting:
                if self._pending.get(key) is read:
                    del self._pending[key]
                if not read.task.done():
                    read.task.cancel()
                    await asyncio.gather(read.task, return_exceptions=True)

    async def page(
        self,
        site_id: str,
        category: str | None,
        query: str,
        page: int,
        *,
        scope: str = "",
    ) -> Page:
        catalog = self._catalog(site_id)
        params: dict[str, str | int] = {"ac": "detail", "pg": page}
        if category:
            if category not in catalog.allowed:
                raise LookupError("分类不可用")
            params["t"] = category
        if query:
            if not catalog.site.searchable:
                raise LookupError("该站点仅支持浏览")
            params["wd"] = query
        series = identity(scope, site_id, catalog.revision, str(catalog.proxy), category or "", query)
        payload = await self._read(catalog, series, **params)
        current = self._catalog(site_id)
        if current.revision != catalog.revision or (query and not current.site.searchable):
            raise LookupError("目录已变更")
        if not isinstance(payload.get("list"), list):
            raise TvBoxError("上游未返回有效的影片列表")
        rows = _records(payload)
        if payload["list"] and not rows:
            raise TvBoxError("上游影片格式无效")
        # Scope short-lived page fingerprints to this exact catalog and query. Re-reading
        # the same page must be idempotent, including when an earlier request failed.
        now = monotonic()
        raw_ids = frozenset(row.vod_id for row in rows)
        previous: set[str] = set()
        repeated = False
        changed = self._pages.get((series, page), (0, None))[1] != raw_ids
        for key, (expiry, ids) in list(self._pages.items()):
            if expiry < now or (key[0] == series and key[1] > page and changed):
                del self._pages[key]
            elif key[0] == series and key[1] < page:
                previous.update(ids)
                repeated |= ids == raw_ids
        self._pages[series, page] = (now + 300, raw_ids)
        self._pages.move_to_end((series, page))
        if len(self._pages) > 1024:
            self._pages.popitem(last=False)
        accepted = {row.vod_id: row for row in rows if row.vod_id not in previous and current.accepts(row)}
        count = _integer(payload.get("pagecount"))
        more = page < MAX_PAGE and (page < count if count > 0 else bool(rows) and not repeated)
        return Page(
            items=[self.card(site_id, row) for row in accepted.values()], next_page=page + 1 if more else None
        )

    @staticmethod
    def _search_scope(scope: str, site_ids: set[str] | None) -> str:
        return identity(scope, json.dumps(sorted(site_ids) if site_ids is not None else None))

    async def _search_site(self, request: _SearchRequest) -> Page:
        site = request.site
        try:
            async with asyncio.timeout(8):
                page = await self.page(site.id, None, request.query, request.page, scope=request.scope)
            page.sources = [
                SearchSite(site_id=site.id, name=site.name, state="complete", count=len(page.items))
            ]
            return page
        except (TvBoxError, LookupError, TimeoutError) as exc:
            token = secrets.token_urlsafe(24)
            self._retries[token] = request
            if len(self._retries) > 512:
                self._retries.popitem(last=False)
            reason = "查询超时" if isinstance(exc, TimeoutError) else str(exc)
            return Page(
                items=[],
                failures=[site.name],
                retries=[SearchRetry(site_id=site.id, name=site.name, token=token)],
                sources=[SearchSite(site_id=site.id, name=site.name, state="failed", reason=reason[:120])],
            )

    async def retry_search(
        self,
        token: str,
        *,
        site_ids: set[str] | None = None,
        scope: str = "",
    ) -> Page:
        request = self._retries.get(token)
        if not request or request.scope != self._search_scope(scope, site_ids):
            raise LookupError("找不到原搜索请求")
        self._retries.pop(token)
        current = next((site for site in self.sites() if site.id == request.site.id), None)
        if (
            request.deadline <= monotonic()
            or not current
            or not current.searchable
            or current.active_revision != request.site.active_revision
        ):
            raise LookupError("重试已过期或站点已变更。请重新搜索")
        return await self._search_site(request)

    def _search_requests(
        self,
        query: str,
        page: int,
        site_ids: set[str] | None,
        scope: str,
    ) -> list[_SearchRequest]:
        scope = self._search_scope(scope, site_ids)
        sites: list[SiteStatus] = []
        seen: set[tuple[int, httpx.URL, bool, httpx.URL | None, frozenset[str]]] = set()
        for site in self.sites():
            if not site.searchable or (site_ids is not None and site.id not in site_ids):
                continue
            try:
                catalog = self._catalog(site.id)
            except LookupError:
                continue
            route = (
                catalog.site.protocol_type,
                catalog.endpoint(),
                catalog.site.allow_http,
                catalog.proxy,
                frozenset(catalog.allowed),
            )
            if route not in seen:
                seen.add(route)
                sites.append(site)
            if len(sites) >= MAX_SITES:
                break

        deadline = monotonic() + 300
        return [_SearchRequest(site, query, page, scope, deadline) for site in sites]

    async def search_updates(
        self,
        query: str,
        page: int,
        *,
        site_ids: set[str] | None,
        scope: str,
    ) -> AsyncIterator[bytes]:
        requests = self._search_requests(query, page, site_ids, scope)
        initial = Page(
            items=[],
            sources=[
                SearchSite(site_id=req.site.id, name=req.site.name, state="pending") for req in requests
            ],
        )
        yield (initial.model_dump_json() + "\n").encode()
        tasks = [asyncio.create_task(self._search_site(req)) for req in requests]
        try:
            for ready in asyncio.as_completed(tasks):
                result = await ready
                yield (result.model_dump_json() + "\n").encode()
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def search(
        self,
        query: str,
        page: int,
        *,
        site_ids: set[str] | None = None,
        scope: str = "",
    ) -> Page:
        requests = self._search_requests(query, page, site_ids, scope)
        results = await asyncio.gather(*(self._search_site(req) for req in requests))
        return Page(
            items=[row for result in results for row in result.items],
            failures=[failure for result in results for failure in result.failures],
            retries=[retry for result in results for retry in result.retries],
            sources=[source for result in results for source in result.sources],
            next_page=page + 1 if any(result.next_page for result in results) else None,
        )

    async def detail(self, site_id: str, item_id: str, *, scope: str = "") -> Detail:
        catalog = self._catalog(site_id)
        native_id = catalog.validate_item_id(_item_id(item_id))
        payload = await self._read(catalog, scope, ac="detail", ids=native_id)
        row = catalog.detail_row(native_id, payload)
        current = self._catalog(site_id)
        if current.revision != catalog.revision or not current.accepts(row):
            raise LookupError("分类已变更")
        episodes = [track.entry for track in current.tracks(row)]
        return Detail(
            **self.card(site_id, row).model_dump(),
            episodes=episodes,
            truncated=row.vod_play_url.count("$$$") >= 32 or any(ep.truncated_line for ep in episodes),
        ).model_copy(update={"overview": HTMLParser(row.vod_content).text(separator=" ", strip=True)[:4000]})

    async def resolve(
        self,
        site_id: str,
        item_id: str,
        episode_id: str,
        *,
        policy: PlaybackPolicy = "auto",
        playlist_id: str | None = None,
    ) -> Playback:
        catalog = self._catalog(site_id)
        async with self._requests:
            row = await catalog.detail(_item_id(item_id))
            tracks = catalog.tracks(row)
            selected = next((track for track in tracks if track.entry.id == episode_id), None)
            if selected is None or (playlist_id and selected.entry.playlist_id != playlist_id):
                raise LookupError("分集或线路已变更")
            backups = [] if policy == "locked" else _backups(tracks, selected.entry)
            try:
                async with asyncio.timeout(16):
                    for index, track in enumerate([selected, *backups]):
                        try:
                            with trace_media() as media:
                                async with asyncio.timeout(7 if index < len(backups) else 16):
                                    mime = await playback_mime(
                                        track.url,
                                        allow_http=catalog.site.allow_http,
                                        headers=track.headers,
                                        proxy=catalog.proxy,
                                    )
                        except (TvBoxError, TimeoutError):
                            continue
                        current = self._catalog(site_id)
                        if current.revision != catalog.revision or not current.accepts(row):
                            raise LookupError("分类已变更")
                        return Playback(
                            url=track.url,
                            mime_type=mime,
                            headers=track.headers,
                            chosen=track.entry,
                            actual_source_id=track.entry.id,
                            requested_episode_id=episode_id,
                            fallback_reason="probe_failed" if track is not selected else None,
                            fallback_variants=media.fallback_variants,
                        )
            except TimeoutError as exc:
                raise TvBoxError("分集线路读取超时") from exc
        raise TvBoxError("这集暂时没有可播放的线路")

    async def watch(
        self,
        site_id: str,
        item_id: str,
        episode_id: str,
        *,
        stream_prefix: str,
        policy: PlaybackPolicy = "auto",
        playlist_id: str | None = None,
    ) -> Playback:
        stream = await self.resolve(site_id, item_id, episode_id, policy=policy, playlist_id=playlist_id)
        site = self._catalog(site_id).site
        path = self.browser_streams.issue(
            site_id,
            stream.url,
            stream.mime_type,
            stream.headers,
            fallback_variants=stream.fallback_variants,
            allow_http=site.allow_http,
            prefix=stream_prefix,
            proxy=self.proxy_routes.get(site_id),
        )
        return stream.model_copy(update={"url": path, "headers": {}})

    def check_stream_site(self, site_id: str) -> None:
        self._catalog(site_id)

    def card(self, site_id: str, row: Vod) -> Card:
        card = _card(site_id, row)
        key = (site_id, card.id)
        previous = self._posters.get(key)
        if previous and previous[1:] != (row.vod_pic, row.type_id):
            self._posters.pop(key, None)
            self._poster_images.pop(key, None)
        if row.vod_pic:
            self._posters[(site_id, card.id)] = (monotonic() + 300, row.vod_pic, row.type_id)
            if len(self._posters) > 3000:
                self._posters.popitem(last=False)
        return card

    async def image(self, site_id: str, item_id: str) -> tuple[bytes, str]:
        key = (site_id, item_id)
        # Concurrent tabs, card/detail and swipe requests share a single
        # bounded download. The last departing waiter cancels the request.
        return await self._image_flights.run(json.dumps(key), lambda: self._load_image(site_id, item_id))

    async def _load_image(self, site_id: str, item_id: str) -> tuple[bytes, str]:
        key = (site_id, item_id)
        image = self._poster_images.get(key)
        if image and image[0] > monotonic():
            catalog = await asyncio.to_thread(self._catalog, site_id)
            if image[3] in catalog.allowed and self._poster_images.get(key) is image:
                self._poster_images.move_to_end(key)
                return image[1], image[2]
        async with self._image_requests:
            catalog = await asyncio.to_thread(self._catalog, site_id)
            revision = catalog.revision
            cached = self._posters.get(key)
            if cached and cached[0] > monotonic() and cached[2] in catalog.allowed:
                _, poster, category = cached
            else:
                row = await catalog.detail(_item_id(item_id))
                poster = row.vod_pic
                category = row.type_id
            if not poster:
                raise LookupError("没有封面")
            try:
                response = await download(
                    urljoin(catalog.site.endpoint, poster),
                    allow_http=catalog.site.allow_http,
                    proxy=catalog.proxy,
                )
            except TvBoxError as exc:
                logger.warning(
                    "TVBox poster fetch failed site=%s proxy=%s error=%s cause=%s",
                    site_id,
                    catalog.proxy is not None,
                    exc,
                    type(exc.__cause__).__name__,
                )
                raise
            current = await asyncio.to_thread(self._catalog, site_id)
            latest = self._posters.get(key)
            if (
                current.revision != revision
                or category not in current.allowed
                or (latest and latest != cached and latest[1:] != (poster, category))
            ):
                raise LookupError("分类或封面已变更")
            if response.mime not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
                raise LookupError("封面格式不受支持")
            self._poster_images[key] = (monotonic() + 300, response.body, response.mime, category)
            cache_bytes = sum(len(entry[1]) for entry in self._poster_images.values())
            while len(self._poster_images) > POSTER_CACHE_ENTRIES or cache_bytes > POSTER_CACHE_BYTES:
                _, removed = self._poster_images.popitem(last=False)
                cache_bytes -= len(removed[1])
            return response.body, response.mime
