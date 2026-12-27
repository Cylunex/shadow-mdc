"""One queue per MDC runtime. No permanent media URLs or file paths in page tokens."""

from __future__ import annotations

import asyncio
import hashlib
import random
import re
import secrets
import unicodedata
from collections import Counter, OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal

import httpx
from pydantic import Field
from sqlalchemy import and_, exists, false, func, or_, select, tuple_

from ...catalog_management import resolve_catalog_codes
from ...db.models import ExternalIdentity, MediaAsset, PanOfflineTask, SwipeWorkLink, Work
from ...db.repository import Repository
from ...enums import IdentityKind
from ...media.local_playback import LocalSubtitle, WorkSubtitle, local_media_path, local_playback
from ...normalize_code import catalog_code_key, normalize_query
from ..pan import SourceChangedError
from ..pan_common import PanNotConfiguredError
from ..strm_export import export_source_scope, read_sidecar
from ..tvbox_stream import playback_account
from .catalog import PlayRequest, Quality, Resolved
from .content import Card, Detail, Episode, EpisodePage, Playlist
from .feed import EpisodeRequest, FeedPage, FeedRequest, ItemRequest, ResolveRequest, Retry, Stop
from .tube import ExternalPlayback, TubeItem

if TYPE_CHECKING:
    from ...api import Runtime

MIMES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm"}


class QueuePlayback(Resolved):
    subtitles: list[WorkSubtitle] = Field(default_factory=list)


class QueueRequest(FeedRequest):
    mode: Literal["mixed", "library"] = "mixed"
    seed: int = Field(default=0, ge=0, le=1_000_000)
    workId: str | None = Field(default=None, min_length=1, max_length=36)


@dataclass(frozen=True)
class Location:
    kind: Literal["local", "115", "openlist"]
    identity: str
    name: str
    path: Path | None = None
    scope: str = ""
    revision: tuple[int, int, int, int, int] | None = None

    @property
    def key(self) -> str:
        return (
            self.identity
            if self.kind == "local"
            else self.kind + "-" + hashlib.sha256((self.scope + self.identity).encode()).hexdigest()[:32]
        )

    @property
    def mime(self) -> str:
        return MIMES.get(Path(self.name).suffix.lower(), "video/mp4")


@dataclass
class Group:
    work_id: str
    title: str
    locations: list[Location]
    online: list[Card] = field(default_factory=list)
    episodes: dict[tuple[str, str], list[Episode]] = field(default_factory=dict)
    playlists: dict[tuple[str, str], list[Playlist]] = field(default_factory=dict)

    @staticmethod
    def playlist_key(card: Card, playlist: str) -> str:
        return "list-" + link_key(card.site + "\0" + card.id + "\0" + playlist)

    def lists(self) -> list[tuple[Playlist, Card, Playlist]]:
        result = []
        for card in self.online:
            for line in self.playlists.get((card.site, card.id), []):
                label = " · ".join(filter(None, (card.siteName or card.site, line.label)))[:128]
                public = line.model_copy(update={"id": self.playlist_key(card, line.id), "label": label})
                result.append((public, card, line))
        return result

    def streams(self) -> list[tuple[Episode, Card, Episode | None]]:
        streams: list[tuple[Episode, Card, Episode | None]] = []
        totals = Counter(card.site for card in self.online)
        positions: Counter[str] = Counter()
        for card in self.online:
            key = link_key(card.site + "\0" + card.id)[:32]
            name = card.siteName or card.site
            if totals[card.site] > 1:
                positions[card.site] += 1
                name = f"{name} · 来源 {positions[card.site]}"
            choices = self.episodes.get((card.site, card.id), [])
            if not choices:
                streams.append((Episode(id="entry-" + key, line="在线", title=name[:200]), card, None))
            for ep in choices:
                suffix = "-" + link_key((ep.playlistId or "") + "\0" + ep.id)[:20]
                title = " · ".join(filter(None, [name, ep.line, ep.title]))
                row = ep.model_copy(
                    update={
                        "id": "site-" + key + suffix,
                        "line": "在线",
                        "title": title[:200],
                        "playlistId": self.playlist_key(card, ep.playlistId) if ep.playlistId else None,
                    }
                )
                streams.append((row, card, ep))
        return streams

    def metadata(self) -> dict[str, Any]:
        if not self.online:
            return {}
        return self.online[0].model_dump(
            include={"people", "tags", "author", "year", "score", "description", "badge", "type"}
        )

    def choices(self, streams: list[tuple[Episode, Card, Episode | None]] | None = None) -> list[Episode]:
        rows = [
            Episode(id=loc.key, line="本库" if loc.kind == "local" else "网盘", title=loc.name[:200])
            for loc in self.locations
        ]
        rows.extend(entry[0] for entry in (self.streams() if streams is None else streams))
        return rows


@dataclass(frozen=True)
class Position:
    scope: str
    deadline: float
    library: tuple[str, str] | None
    online: str | None
    sites: list[str]
    seen: dict[str, str]
    prefer_online: bool = False


@dataclass(frozen=True)
class Ticket:
    prefix: str
    deadline: float
    group: Group
    owner: str = ""


def local_locations(files: Iterable[tuple[str, Path]]) -> list[Location]:
    result: list[Location] = []
    seen: set[tuple[int, int]] = set()
    for asset_id, path in files:
        try:
            stat = path.stat()
        except OSError:
            continue
        inode = (stat.st_dev, stat.st_ino)
        if stat.st_ino and inode in seen:
            continue
        seen.add(inode)
        result.append(
            Location(
                "local",
                asset_id,
                path.name,
                path,
                revision=(
                    stat.st_dev,
                    stat.st_ino,
                    stat.st_size,
                    stat.st_mtime_ns,
                    stat.st_ctime_ns,
                ),
            )
        )
    return result


def locations(rt: Runtime, work_id: str) -> list[Location]:
    with rt.database.session() as db:
        files = Repository(db).playback_files(work_id)
        exports = list(
            db.scalars(
                select(PanOfflineTask.strm_path)
                .where(
                    PanOfflineTask.work_id == work_id,
                    PanOfflineTask.status.in_(["done", "completed"]),
                    PanOfflineTask.strm_path.is_not(None),
                )
                .order_by(PanOfflineTask.id)
            )
        )
    result = local_locations(
        (row.asset_id, path)
        for row in files
        if (path := local_media_path(row.root, row.path, MIMES)) is not None
    )
    if not exports:
        return result
    try:
        cfg = rt.pan_service.config_store.load()
        if not cfg.strm_output_root:
            return result
        root = Path(cfg.strm_output_root).resolve()
        scope = export_source_scope(rt.pan_service.source_fingerprint())
        for directory in dict.fromkeys(Path(p).parent.resolve() for p in exports if p):
            if not directory.is_relative_to(root):
                continue
            for entry in read_sidecar(directory, work_id=work_id, source_scope=scope):
                if entry.is_openlist != (cfg.pan_backend == "openlist"):
                    continue
                if not entry.is_openlist and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", entry.file_id):
                    continue
                if any(loc.kind != "local" and loc.identity == entry.file_id for loc in result):
                    continue
                result.append(
                    Location(
                        "openlist" if entry.is_openlist else "115", entry.file_id, entry.name, scope=scope
                    )
                )
    except (OSError, ValueError, PanNotConfiguredError, SourceChangedError):
        pass
    return result


def queue_tracks(rt: Runtime, work: str, loc: Location) -> tuple[LocalSubtitle, ...]:
    if not loc.path:
        return ()
    with rt.database.session() as db:
        code = db.scalar(select(Work.primary_code).where(Work.id == work))
        files = Repository(db).playback_files(work)
    try:
        return next(
            (
                cut.subtitles
                for cut in local_playback(files, code, MIMES)
                if cut.asset_id == loc.key and cut.path == loc.path
            ),
            (),
        )
    except (OSError, ValueError):
        return ()


def _library(
    rt: Runtime, params: QueueRequest, after: tuple[str, str] | None, size: int
) -> tuple[dict[str, list[Location]], tuple[str, str] | None]:
    if after is None:
        return {}, None
    order = func.mdc_shuffle_key(Work.id, params.seed)
    attached = exists().where(SwipeWorkLink.work_id == Work.id, SwipeWorkLink.stable_id.is_not(None))
    if params.sites:
        attached = attached.where(SwipeWorkLink.site.in_(params.sites))
    online = attached if params.mode == "mixed" else false()
    statement = select(Work.id, order, online).where(
        or_(
            online,
            exists().where(
                MediaAsset.work_id == Work.id,
                MediaAsset.visible,
                or_(*(MediaAsset.path.iendswith(extension) for extension in MIMES)),
            ),
            exists().where(
                PanOfflineTask.work_id == Work.id,
                PanOfflineTask.strm_path.is_not(None),
                PanOfflineTask.status.in_(["done", "completed"]),
            ),
        )
    )
    if params.query:
        needle = normalize_query(params.query)
        if not needle:
            return {}, None
        code = catalog_code_key(needle)
        statement = statement.where(
            or_(
                func.instr(func.mdc_query(Work.title), needle) > 0,
                func.instr(func.mdc_query(Work.original_title), needle) > 0,
                func.mdc_code_key(Work.primary_code) == code
                if code
                else func.instr(func.mdc_query(Work.primary_code), needle) > 0,
            )
        )
    if after[1]:
        statement = statement.where(or_(order > after[0], and_(order == after[0], Work.id > after[1])))
    # Skip stale paths and exports from another account. Keep a scan budget even
    # if a volume has been unplugged, and leave the cursor at the last checked work.
    budget = max(32, size * 3)
    with rt.database.session() as db:
        rows = db.execute(statement.order_by(order, Work.id).limit(budget + 1)).all()
    valid: dict[str, list[Location]] = {}
    for index, (work, rank, linked) in enumerate(rows[:budget]):
        available = locations(rt, work)
        if available or linked:
            valid[work] = available
        if len(valid) == size or index + 1 == budget:
            return valid, (rank, work) if index + 1 < len(rows) else None
    return valid, None


def link_key(item_id: str) -> str:
    return hashlib.sha256(item_id.encode()).hexdigest()


_NUMBER = r"(?:[0-9]{0,4}[A-Za-z]{2,12}|FC2)[-_]\d{2,10}[A-Za-z]?"
_LEADING = re.compile(rf"^({_NUMBER})(?=$|\s|[【\[(:])", re.I)
_BRACKETED = re.compile(rf"[\[【(]({_NUMBER})[\]】)]", re.I)
_LABEL = re.compile(r"^(?:【[^【】]{1,20}】|\[[^\[\]]{1,20}\])\s*")
_MENTION = re.compile(rf"(?<![A-Za-z0-9])({_NUMBER})(?![A-Za-z0-9])", re.I)


def _card_codes(card: Card) -> set[str]:
    """Only a full, bracketed or leading catalogue number can establish a match."""
    if card.season is not None:
        # A series code by itself cannot authorize merging two seasons into one work.
        return set()
    title = unicodedata.normalize("NFKC", card.title).strip()
    hints = [title, *_BRACKETED.findall(title)]
    if leading := _LEADING.match(_LABEL.sub("", title, count=1)):
        hints.append(leading[1])
    if "-" in card.id or "_" in card.id:
        hints.append(card.id)
    codes = {key for hint in hints if (key := catalog_code_key(hint))}
    # A second number in the description can veto a match, never create one.
    if codes:
        codes.update(key for hint in _MENTION.findall(title) if (key := catalog_code_key(hint)))
    return codes


def _associate(
    rt: Runtime,
    local: dict[str, list[Location]],
    cards: list[Card],
    focus: str | None = None,
    recent: list[Card] | None = None,
) -> tuple[list[Group], dict[tuple[str, str], str]]:
    unique = {(c.site, c.id): c for c in cards}
    requested = list(unique)
    if recent:
        valid = rt.swipe.plugins.current_tickets(recent)
        for card in recent:
            if not card.site.startswith("hpp:") or card.ticket in valid:
                unique.setdefault((card.site, card.id), card)
    keys = list(unique)
    numbers = {k: _card_codes(c) for k, c in unique.items()}
    hashes = {(site, link_key(item)): (site, item) for site, item in keys}
    codes = sorted({code for values in numbers.values() for code in values})
    with rt.database.session() as db:
        saved = (
            {
                hashes[link.site, link.item_id]: link.work_id
                for link in db.scalars(
                    select(SwipeWorkLink).where(
                        tuple_(SwipeWorkLink.site, SwipeWorkLink.item_id).in_(list(hashes))
                    )
                )
            }
            if keys
            else {}
        )
        links = {key: work for key, work in saved.items() if work is not None}
        matches = (
            {m.code: m.work.id for m in resolve_catalog_codes(db, codes) if m.status == "matched" and m.work}
            if codes
            else {}
        )
        # Provider IDs are only comparable within the exact station namespace.
        identities: dict[tuple[str, str], set[str]] = {}
        if keys:
            for site, item, work in db.execute(
                select(
                    ExternalIdentity.provider,
                    ExternalIdentity.value,
                    ExternalIdentity.work_id,
                ).where(
                    ExternalIdentity.kind == IdentityKind.PROVIDER_ID.value,
                    tuple_(ExternalIdentity.provider, ExternalIdentity.value).in_(keys),
                )
            ):
                identities.setdefault((site, item), set()).add(work)
        for key, values in numbers.items():
            if key in saved or len(values) > 1:
                continue
            possible = identities.get(key, set()) | {matches[code] for code in values if code in matches}
            if len(possible) == 1:
                links[key] = next(iter(possible))
        ids = list(dict.fromkeys([*local, *(links[k] for k in requested if k in links)]))
        if focus:
            ids = [focus]
        titles = dict(db.execute(select(Work.id, Work.title).where(Work.id.in_(ids))).tuples().all())
    groups = {
        w: Group(w, titles[w], local[w] if w in local else locations(rt, w)) for w in ids if w in titles
    }
    for card in unique.values():
        group = groups.get(links.get((card.site, card.id), ""))
        if group:
            group.online.append(card)
    return list(groups.values()), links


def _saved(rt: Runtime, ids: list[str]) -> list[tuple[str, str, str, str | None]]:
    with rt.database.session() as db:
        rows = db.execute(
            select(
                SwipeWorkLink.work_id,
                SwipeWorkLink.site,
                SwipeWorkLink.stable_id,
                SwipeWorkLink.entry_episode,
            )
            .where(SwipeWorkLink.work_id.in_(ids), SwipeWorkLink.stable_id.is_not(None))
            .order_by(SwipeWorkLink.site, SwipeWorkLink.item_id)
            .limit(128)
        )
        return [(w, site, item, ep) for w, site, item, ep in rows if w and item]


async def _restore(
    rt: Runtime, client: httpx.AsyncClient, prefix: str, groups: dict[str, Group], sites: list[str]
) -> None:
    if not groups:
        return
    known = {(card.site, card.id) for g in groups.values() for card in g.online}
    pending = [
        row
        for row in await asyncio.to_thread(_saved, rt, list(groups))
        if (row[1], row[2]) not in known and (not sites or row[1] in sites)
    ]
    if not pending:
        return
    try:
        available = {s.id: s.name for s in (await rt.swipe.directory(client, rt.tvbox)).sites}
    except (OSError, ValueError, LookupError, httpx.HTTPError, TimeoutError):
        return
    for work, site, item, episode in pending:
        if site not in available:
            continue
        group = groups[work]
        kind, key = site.split(":", 1)
        try:
            if kind == "hpp":
                card = await rt.swipe.plugins.restore(key, item, group.title, episode, prefix + "/plugins")
            elif kind == "tube":
                card = rt.swipe.tube.issue(key, TubeItem(id=item, title=group.title[:1024]), prefix)
            else:
                card = Card(site=site, title=group.title, id=item, ticket=item, cover=None)
        except (OSError, LookupError, ValueError):
            continue
        group.online.append(card.model_copy(update={"siteName": available[site]}))


class PlaybackQueue:
    def __init__(self) -> None:
        self.recent: OrderedDict[tuple[str, str, str, str], tuple[float, Card]] = OrderedDict()
        self.pages: OrderedDict[str, Position] = OrderedDict()
        self.tickets: OrderedDict[str, Ticket] = OrderedDict()

    def remember(self, prefix: str, card: Card, *, owner: str = "") -> None:
        key = prefix, owner, card.site, card.id
        if card.kind != "video":
            return
        self.recent[key] = monotonic() + 1800, Card.model_validate(card.model_dump())
        self.recent.move_to_end(key)
        if len(self.recent) > 256:
            self.recent.popitem(last=False)

    def detach(self, site: str, item: str) -> None:
        for ticket in self.tickets.values():
            group = ticket.group
            group.online[:] = [c for c in group.online if (c.site, c.id) != (site, item)]
            group.episodes.pop((site, item), None)
            group.playlists.pop((site, item), None)

    def get(self, key: str, prefix: str) -> Group:
        ticket = self.tickets[key]
        if ticket.prefix != prefix or ticket.owner != playback_account.get() or ticket.deadline < monotonic():
            raise LookupError
        self.tickets.move_to_end(key)
        return ticket.group

    def issue_ticket(self, prefix: str, group: Group) -> str:
        token = secrets.token_urlsafe(24)
        self.tickets[token] = Ticket(prefix, monotonic() + 86400, group, playback_account.get())
        while len(self.tickets) > 2048:
            self.tickets.popitem(last=False)
        return token

    def issue(self, prefix: str, group: Group) -> Card:
        token = self.issue_ticket(prefix, group)
        labels = list(dict.fromkeys(e.line or "" for e in group.choices()))
        return Card(
            **group.metadata(),
            id=group.work_id,
            title=group.title,
            site="queue",
            ticket=token,
            siteName=" · ".join(labels),
            cover=f"{prefix}/queue/poster/{token}",
        )

    def _save(self, state: Position) -> str:
        handle = secrets.token_urlsafe(24)
        self.pages[handle] = state
        while len(self.pages) > 128:
            self.pages.popitem(last=False)
        return handle

    async def page(
        self, rt: Runtime, client: httpx.AsyncClient, params: QueueRequest, prefix: str, *, owner: str = ""
    ) -> FeedPage:
        scope = prefix + owner + params.model_dump_json(exclude={"cursor"})
        count = max(1, params.limit // 2) if params.mode == "mixed" else params.limit
        state = (
            self.pages[params.cursor]
            if params.cursor
            else Position(
                scope, monotonic() + 3600, ("", ""), "" if params.mode == "mixed" else None, params.sites, {}
            )
        )
        if state.scope != scope or state.deadline < monotonic():
            raise LookupError
        seen = state.seen.copy()
        sites = state.sites
        failures: list[str] = []
        retries: list[Retry] = []
        stops: list[Stop] = []
        if params.workId:
            files, after = {params.workId: await asyncio.to_thread(locations, rt, params.workId)}, None
        elif params.limit == 1 and state.online is not None and state.prefer_online:
            files, after = {}, state.library
        else:
            files, after = await asyncio.to_thread(_library, rt, params, state.library, count)
        local = list(files)
        remote: list[Card] = []
        cursor = state.online if not params.workId else None
        if state.online is not None and not params.workId and len(local) < params.limit:
            cursor = None
            try:
                if not sites:
                    directory = await rt.swipe.directory(client, rt.tvbox)
                    if directory.unavailable:
                        failures.append("站点目录")
                    sites = [
                        s.id
                        for s in directory.sites
                        if (
                            "search" in s.capabilities
                            if params.query
                            else bool({"feed", "home"}.intersection(s.capabilities))
                        )
                    ]
                    random.Random(params.seed).shuffle(sites)
                if sites:
                    data = FeedRequest.model_validate(params.model_dump(exclude={"seed", "mode", "workId"}))
                    data.sites = sites[:512]
                    data.cursor = state.online or None
                    data.limit = max(1, params.limit - len(local))
                    page = await rt.swipe.feed(client, rt.tvbox, data, prefix, owner=owner)
                    remote, cursor = page.items, page.nextCursor
                    failures.extend(page.failures)
                    retries = page.retries
                    stops = page.stops
                    for card in remote:
                        self.remember(prefix, card, owner=owner)
            except (OSError, ValueError, LookupError, httpx.HTTPError, TimeoutError):
                if state.online and not local and not after:
                    raise
                failures.append("在线站点")
        if not local and not remote and after and params.limit == 1 and state.prefer_online:
            files, after = await asyncio.to_thread(_library, rt, params, after, 1)
            local = list(files)
        # A local card can arrive on a later mixed page than its online sources.
        # Recheck current identity and unlink rules before reusing those tickets.
        recent = []
        if files and params.mode == "mixed":
            included = set(sites)
            current = {(c.site, c.id) for c in remote}
            now = monotonic()
            recent = [
                card
                for (scope_prefix, account, site, item), (expiry, card) in self.recent.items()
                if scope_prefix == prefix
                and account == owner
                and expiry > now
                and (not included or site in included)
                and (site, item) not in current
            ]
        groups, links = await asyncio.to_thread(_associate, rt, files, remote, params.workId, recent)
        by_id = {g.work_id: g for g in groups}
        if params.mode == "mixed":
            await _restore(rt, client, prefix, by_id, params.sites)
        items: list[Card] = []
        for i in range(max(len(local), len(remote))):
            entries = [local[i]] if i < len(local) else []
            if i < len(remote):
                online = remote[i]
                linked = links.get((online.site, online.id))
                if linked:
                    entries.append(linked)
                else:
                    entries.append("")
            for work_id in entries:
                if not work_id:
                    items.append(remote[i])
                    continue
                group = by_id.get(work_id)
                if not group or not (group.locations or group.online):
                    continue
                if work_id in seen:
                    old = self.tickets.get(seen[work_id])
                    if old and old.group is not group:
                        known = {(c.site, c.id) for c in old.group.online}
                        old.group.online.extend(c for c in group.online if (c.site, c.id) not in known)
                    continue
                item = self.issue(prefix, group)
                items.append(item)
                seen[work_id] = item.ticket
        handle = None
        recent_tickets = dict(list(seen.items())[-2048:])
        for retry in retries:
            retry.cursor = self._save(
                Position(scope, monotonic() + 3600, None, retry.cursor, sites, recent_tickets)
            )
        if after or cursor is not None:
            handle = self._save(
                Position(scope, monotonic() + 3600, after, cursor, sites, recent_tickets, bool(local))
            )
        return FeedPage(
            items=items,
            failures=failures,
            nextCursor=handle,
            hasMore=bool(handle),
            retries=retries,
            stops=stops,
        )

    @staticmethod
    async def _expand(rt: Runtime, client: httpx.AsyncClient, prefix: str, group: Group, card: Card) -> None:
        key = card.site, card.id
        if key in group.playlists or card.site.startswith("tube:"):
            return
        try:
            async with asyncio.timeout(8):
                detail = await rt.swipe.detail(
                    client, rt.tvbox, ItemRequest(site=card.site, ticket=card.ticket), prefix
                )
            if detail.id == card.id:
                group.episodes[key] = detail.episodes
                group.playlists[key] = detail.playlists
        except (OSError, ValueError, LookupError, httpx.HTTPError, TimeoutError):
            # The local file and the other sites are independent of this one.
            return

    async def detail(
        self,
        rt: Runtime,
        client: httpx.AsyncClient,
        prefix: str,
        ticket: str,
    ) -> Detail:
        group = self.get(ticket, prefix)

        await asyncio.gather(*(self._expand(rt, client, prefix, group, c) for c in group.online[:6]))
        return Detail(
            **group.metadata(),
            siteName=" · ".join(dict.fromkeys(e.line or "" for e in group.choices())),
            id=group.work_id,
            title=group.title,
            site="queue",
            ticket=ticket,
            cover=f"{prefix}/queue/poster/{ticket}",
            episodes=group.choices(),
            playlists=[public for public, _, _ in group.lists()],
            related=group.online,
        )

    async def episodes(
        self,
        rt: Runtime,
        prefix: str,
        request: EpisodeRequest,
    ) -> EpisodePage:
        group = self.get(request.ticket, prefix)
        for public, card, line in group.lists():
            if public.id != request.playlistId or line.nextCursor != request.cursor:
                continue
            page = await rt.swipe.plugins.episodes(
                card.site.removeprefix("hpp:"),
                card.ticket,
                line.id,
                request.cursor,
                prefix=prefix + "/plugins",
            )
            key = card.site, card.id
            if card not in group.online or line not in group.playlists[key]:
                raise LookupError
            group.playlists[key] = [page.playlist if row == line else row for row in group.playlists[key]]
            group.episodes[key].extend(page.episodes)
            ids = {ep.id for ep in page.episodes}
            return EpisodePage(
                playlist=page.playlist.model_copy(update={"id": public.id, "label": public.label}),
                episodes=[
                    row
                    for row, source, ep in group.streams()
                    if source is card and ep and ep.playlistId == line.id and ep.id in ids
                ],
            )
        raise LookupError

    async def resolve(
        self,
        rt: Runtime,
        client: httpx.AsyncClient,
        params: PlayRequest,
        prefix: str,
    ) -> QueuePlayback:
        group = self.get(params.ticket, prefix)
        current = await asyncio.to_thread(locations, rt, group.work_id) if group.locations else []
        available = set(current)
        selected = params.selection.id if params.selection else None
        if selected and selected.startswith("site-"):
            # A renewed queue ticket has not necessarily been expanded by this client.
            for card in group.online:
                namespace = "site-" + link_key(card.site + "\0" + card.id)[:32] + "-"
                if selected.startswith(namespace) and (card.site, card.id) not in group.episodes:
                    await self._expand(rt, client, prefix, group, card)
                    break
            if params.selection and params.selection.playlistId:
                # A new card may only have the first page. Locate a previously selected
                # episode by its full stable key, never by its old position in the list.
                async with asyncio.timeout(10):
                    for _ in range(4):
                        if any(row.id == selected for row, _, _ in group.streams()):
                            break
                        line = next(
                            (item for item, _, _ in group.lists() if item.id == params.selection.playlistId),
                            None,
                        )
                        if not line or not line.nextCursor:
                            break
                        await self.episodes(
                            rt,
                            prefix,
                            EpisodeRequest(
                                ticket=params.ticket,
                                playlistId=line.id,
                                cursor=line.nextCursor,
                            ),
                        )
            elif params.selection:
                # Older TVBox cards had no explicit playlist. Only their full,
                # independently identifiable episode IDs have a safe upgrade path.
                matches = [
                    row.id
                    for row, card, ep in group.streams()
                    if card.site.startswith("tvbox:")
                    and ep
                    and not ep.ambiguous_line
                    and selected
                    == "site-" + link_key(card.site + "\0" + card.id)[:32] + "-" + link_key("\0" + ep.id)[:20]
                ]
                if len(matches) == 1:
                    selected = matches[0]
        for loc in group.locations:
            if loc not in available or (selected and selected != loc.key):
                continue
            if params.selection and params.selection.playlistId:
                raise LookupError
            url = f"{prefix}/queue/file/{params.ticket}/{loc.key}"
            episodes = group.choices()
            ep = next(e for e in episodes if e.id == loc.key)
            choices = [Quality(url=url, source_id=loc.key, mime_type=loc.mime, label=ep.title)]
            tracks = [
                track.public(f"{prefix}/queue/subtitle/{params.ticket}/{loc.key}/{track.key}.vtt")
                for track in await asyncio.to_thread(queue_tracks, rt, group.work_id, loc)
            ]
            return QueuePlayback(
                episodes=episodes, chosen=ep, qualities=choices, expiresAt=None, subtitles=tracks
            )
        fallback: tuple[Card, QueuePlayback] | None = None
        attempted: set[tuple[str, str]] = set()
        for row, card, choice in group.streams():
            key = card.site, card.id
            default = "entry-" + link_key(card.site + "\0" + card.id)[:32]
            if (selected and row.id != selected and selected != default) or key in attempted:
                continue
            if (
                params.selection
                and params.selection.playlistId
                and row.playlistId != params.selection.playlistId
            ):
                raise LookupError
            attempted.add(key)
            try:
                if choice is None and params.reason != "preload":
                    await self._expand(rt, client, prefix, group, card)
                    options = group.episodes.get(key)
                    if options:
                        choice = options[0]
                resolved = await rt.swipe.resolve(
                    client,
                    rt.tvbox,
                    ResolveRequest(
                        ticket=card.ticket,
                        site=card.site,
                        reason=params.reason,
                        selection=choice,
                        policy=params.policy or ("locked" if selected else "auto"),
                    ),
                    prefix,
                )
            except ExternalPlayback as exc:
                # The adapter already verified this page against the original card.
                main = Episode(id="main", title="正片")
                resolved = Resolved(
                    chosen=main, episodes=[main], qualities=[], expiresAt=None, official_page=exc.url
                )
            except (OSError, ValueError, LookupError, httpx.HTTPError, TimeoutError):
                if selected or len(attempted) >= min(3, len(group.online)):
                    if fallback is not None:
                        break
                    raise
                continue
            if card not in group.online:
                raise LookupError
            if not group.episodes.get(key) or card.site.startswith("tvbox:"):
                group.episodes[key] = resolved.episodes
            streams = group.streams()
            picked = next(
                (
                    option
                    for option, source, episode in streams
                    if source is card
                    and episode
                    and episode.id == resolved.chosen.id
                    and episode.playlistId == resolved.chosen.playlistId
                ),
                None,
            )
            if picked is None or (
                choice
                and selected
                and selected.startswith("site-")
                and picked.id != selected
                and params.policy not in ("auto", "prefer")
            ):
                raise LookupError("分集已变化。请重新选择")
            playback = QueuePlayback(
                episodes=group.choices(streams),
                chosen=picked,
                official_page=resolved.official_page,
                qualities=resolved.qualities,
                expiresAt=resolved.expiresAt,
                subtitles=resolved.subtitles,
                requested_episode_id=row.id,
                actual_source_id=resolved.actual_source_id,
                fallback_reason=resolved.fallback_reason,
                attempt_id=resolved.attempt_id,
            )
            if playback.qualities or selected:
                return playback
            # Automatic playback prefers a stream. Never open an external page automatically.
            if playback.official_page and fallback is None:
                fallback = (card, playback)
            if len(attempted) >= 3:
                break
        if fallback is not None and fallback[0] in group.online:
            playback = fallback[1]
            playback.episodes = group.choices()
            if playback.chosen in playback.episodes:
                return playback
        raise LookupError
