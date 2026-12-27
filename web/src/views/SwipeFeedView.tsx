import { channelPlaybackKey, channelVersionId, orderedSources } from "../lib/playbackSources";
import { lazy, Suspense, memo, useCallback, useEffect, useMemo, useRef, useState } from "react";

import { api, appUrl, type ChannelCard } from "../api";
import { OriginalPlayer } from "../components/OriginalPlayer";
import { Icon } from "../components/Icon";
import { SwipeSources, initialSwipeFilter, type SwipeFilter } from "./SwipeSources";
import { seededRandom, shuffleInPlace } from "../lib/shuffle";
import {
  appendCatalogItems,
  InvalidCatalogCursor,
  queryCatalog,
  type CatalogPage,
} from "../lib/catalogQuery";
import { CoverImage } from "../components/CoverImage";
import { InAppPlayer, prepareSwipePlayer, type PlayerSource } from "../components/InAppPlayer";
import {
  OfflineDownloadDialog,
  offlineDirectoryLabel,
  offlineTaskLabel,
} from "../components/OfflineDownloadDialog";
import { ExternalPlaybackError } from "../lib/httpError";
import { mediaUrl } from "../lib/mediaUrl";
import type { Work } from "../model";

type Props = {
  works?: Work[];
  initialSources?: SwipeFilter;
  onExit?: () => void;
  loading?: boolean;
  pagedLibrary?: boolean;
  initialLibrary?: SwipeLibrarySnapshot;
  onOpenDetail: (workId: string, state?: SwipeLibrarySnapshot) => void;
  report: (message: string) => void;
};

const StationPanel = lazy(() => import("./FindView").then((m) => ({ default: m.StationPanel })));
type Mode = "tube" | "library" | "mixed";
type LibraryFilter = "all" | "local" | "want";
type LibraryCard = Pick<
  Work,
  "id" | "title" | "primary_code" | "image_url" | "studio" | "actors" | "has_local_media"
> & { has_strm?: boolean };
type LibraryPage = { items: LibraryCard[]; next: string | null; total: number };
export type SwipeLibrarySnapshot = LibraryPage & { filter: LibraryFilter; seed: number; activeId: string };
const EMPTY_WORKS: Work[] = [];
const MAX_RESOLVE_CACHE = 48;
const RESOLVE_TTL_MS = 5 * 60 * 1000;

type TubeItem = ChannelCard;
type RetryPage = NonNullable<Awaited<ReturnType<typeof api.swipeFeed>>["retries"]>[number];

function rankWorks(works: readonly Work[], seed: number): Work[] {
  const withPoster = { local: [] as Work[], remote: [] as Work[] };
  const withoutPoster = { local: [] as Work[], remote: [] as Work[] };
  for (const work of works) {
    const group = work.image_url ? withPoster : withoutPoster;
    (work.has_local_media ? group.local : group.remote).push(work);
  }
  const buckets = [withPoster.local, withPoster.remote, withoutPoster.local, withoutPoster.remote];
  const random = seededRandom(seed);
  for (const bucket of buckets) shuffleInPlace(bucket, random);
  return buckets.flat();
}

function tubeKey(item: TubeItem): string {
  return `${item.site}::${item.id}`;
}

type Resolution = Awaited<ReturnType<typeof api.swipeResolve>>;
type Episode = Resolution["chosen"];
type Playback = {
  officialPage?: string | null;
  sources: PlayerSource[];
  episodes: Episode[];
  chosen: Episode;
  verified: boolean;
  fallback: boolean;
};
function episodeKey(episode: Episode) {
  return JSON.stringify([episode.playlistId, episode.id]);
}
async function resolveItem(
  item: TubeItem,
  signal: AbortSignal,
  episode?: Episode,
  reason: "play" | "refresh" | "preload" = "play",
) {
  const result = await api.swipeResolve(
    {
      site: item.site,
      ticket: item.ticket,
      reason,
      ...(item.recovery ? { recovery: item.recovery } : {}),
      ...(item.site === "queue" || item.site.startsWith("tvbox:")
        ? { policy: episode ? "locked" : "auto" }
        : {}),
      selection: episode ? { id: episode.id, playlistId: episode.playlistId ?? null } : undefined,
    },
    signal,
  );
  const { episodes, chosen } = result;
  if (episode && episodeKey(chosen) !== episodeKey(episode)) throw new Error("指定分集不可用，请重新选择");
  const verified = !item.site.startsWith("tvbox:") || result.actual_source_id === chosen.id;
  const sources: PlayerSource[] = result.qualities.map((row) => ({
    ...row,
    kind: item.site === "queue" && chosen.line === "本库" ? "local" : "tube",
    subtitles: result.subtitles,
    playable_in_app: true,
    url: appUrl(row.url)!,
    skip_proxy: true,
    version_id: channelVersionId(item.site, chosen),
  }));
  return {
    episodes,
    chosen,
    sources,
    officialPage: result.official_page,
    verified,
    fallback: !!result.fallback_reason,
    expiresAt: Math.min(result.expiresAt ?? Infinity, Date.now() + RESOLVE_TTL_MS),
  };
}

function durationLabel(duration: TubeItem["duration"]) {
  if (typeof duration !== "number") return duration;
  return `${Math.floor(duration / 60)}:${String(duration % 60).padStart(2, "0")}`;
}

const TubeCard = memo(function TubeCard({
  item,
  index,
  posterPriority,
  playback,
  resolving,
  failed,
  originalPage,
  onSelect,
  onEnded,
  onRefresh,
  onStarted,
  onStation,
  onFailed,
  onAuto,
  report,
}: {
  item: TubeItem;
  index: number;
  posterPriority?: "high" | "low";
  playback?: Playback;
  resolving: boolean;
  failed: boolean;
  originalPage?: string;
  onSelect?: (episode?: Episode) => void;
  onEnded?: () => void;
  onStarted?: () => void;
  onFailed?: () => void;
  onAuto?: () => void;
  onStation?: () => void;
  onRefresh?: (source: PlayerSource, signal: AbortSignal) => Promise<PlayerSource | null>;
  report: Props["report"];
}) {
  return (
    <article className="swipe-card" data-swipe-key={tubeKey(item)} data-index={index}>
      <div className="swipe-card-stage">
        {playback?.officialPage ? (
          <OriginalPlayer page={playback.officialPage} />
        ) : playback?.sources.length ? (
          <InAppPlayer
            key={episodeKey(playback.chosen)}
            embedded
            confirmOnFirstFrame
            title={item.title}
            sources={playback.sources}
            onReport={report}
            onPlaybackError={onFailed}
            playbackKey={playback.verified ? channelPlaybackKey(item) : undefined}
            onRefreshSource={onRefresh}
            onEnded={onEnded}
            onPlaybackStarted={onStarted}
          />
        ) : item.cover && posterPriority ? (
          <CoverImage
            src={appUrl(item.cover)!}
            className="swipe-card-cover"
            loading="eager"
            fetchPriority={posterPriority}
          />
        ) : (
          <div className="poster-fallback swipe-card-fallback" aria-hidden />
        )}
        {!playback?.officialPage && <div className="swipe-card-gradient" aria-hidden />}
        <div className="swipe-card-hud" data-official={!!playback?.officialPage}>
          <div className="swipe-card-code">{item.siteName || item.site}</div>
          <h2 className="swipe-card-title">
            {item.title || item.id}
            {item.season != null && " · 第 " + item.season + " 季"}
          </h2>
          <div className="swipe-card-info">
            <span>
              {[durationLabel(item.duration), item.views, resolving && "解析中…"].filter(Boolean).join(" · ")}
            </span>
            {playback && !playback.verified && <span>实际线路未确认</span>}
            {playback?.fallback && <span>已自动切换到 {playback.chosen.line}</span>}
            {playback && playback.episodes.length > 1 && (
              <select
                aria-label="线路与分集"
                value={episodeKey(playback.chosen)}
                onChange={(event) => {
                  const next = playback.episodes.find((ep) => episodeKey(ep) === event.target.value);
                  if (next) onSelect?.(next);
                }}
              >
                {playback.episodes.map((ep) => (
                  <option key={episodeKey(ep)} value={episodeKey(ep)}>
                    {[ep.line, ep.title].filter(Boolean).join(" · ")}
                  </option>
                ))}
              </select>
            )}
            {item.site === "queue" ? (
              <a
                className="flow-link"
                href={"?work=" + encodeURIComponent(item.id)}
                target="_blank"
                rel="noopener"
              >
                作品详情 ↗
              </a>
            ) : null}
            {onStation && (
              <button type="button" className="ghost" onClick={onStation}>
                {item.site === "queue" ? "全部来源" : "站点详情"}
              </button>
            )}
            {failed && originalPage && (
              <a className="flow-link" href={originalPage} target="_blank" rel="noopener noreferrer">
                在原站观看 ↗
              </a>
            )}
            {failed && (
              <button type="button" className="secondary" onClick={() => onSelect?.()}>
                重新解析
              </button>
            )}
            {onAuto && (
              <button type="button" className="ghost" onClick={onAuto}>
                恢复自动
              </button>
            )}
          </div>
        </div>
      </div>
    </article>
  );
});

export function SwipeFeedView({
  works = EMPTY_WORKS,
  loading,
  pagedLibrary,
  initialLibrary,
  onOpenDetail,
  report,
  initialSources,
  onExit,
}: Props) {
  const [mode, setMode] = useState<Mode>(initialLibrary ? "library" : "tube");
  const [orderKey, setOrderKey] = useState(
    () => initialLibrary?.seed ?? Math.floor(Math.random() * 1_000_000),
  );
  const [filter, setFilter] = useState<LibraryFilter>(initialLibrary?.filter ?? "all");
  const [page, setPage] = useState<LibraryPage | null>(initialLibrary ?? null);
  const [pageError, setPageError] = useState("");
  const pageRequest = useRef<AbortController | null>(null);
  const restoreCard = useRef(initialLibrary?.activeId);
  const [activeLibId, setActiveLibId] = useState<string | null>(null);
  const [libSources, setLibSources] = useState<PlayerSource[]>([]);
  const [libResolving, setLibResolving] = useState(false);
  const [offlineWork, setOfflineWork] = useState<LibraryCard | null>(null);

  const [mixedSeed, setMixedSeed] = useState(orderKey);
  const [station, setStation] = useState<ChannelCard>();
  const [tubeItems, setTubeItems] = useState<TubeItem[]>([]);
  const [tubeCursor, setTubeCursor] = useState<string | null>(null);
  const [tubeHasMore, setTubeHasMore] = useState(true);
  const [tubeLoading, setTubeLoading] = useState(false);
  const [tubeReady, setTubeReady] = useState(false);
  const [tubeError, setTubeError] = useState<string | null>(null);
  const [activeTubeKey, setActiveTubeKey] = useState<string | null>(null);
  const [tubePlayback, setTubePlayback] = useState<(Playback & { key: string }) | null>(null);
  const [tubeResolving, setTubeResolving] = useState(false);
  const [failedKey, setFailedKey] = useState("");
  const [external, setExternal] = useState<{ key: string; page: string }>();
  const [selection, setSelection] = useState<{ episode?: Episode; refresh?: boolean }>();
  const [options, setOptions] = useState(() => initialSources ?? initialSwipeFilter());
  const [picker, setPicker] = useState(false);
  const [continuous, setContinuous] = useState(true);
  const [started, setStarted] = useState<string>();
  const confirmed = useRef<(Playback & { key: string }) | null>(null);
  const ended = useRef<Playback | undefined>(undefined);
  const [buffering, setBuffering] = useState(false);
  const preparing = useRef<{
    key: string;
    controller: AbortController;
    result: ReturnType<typeof resolveItem>;
  } | null>(null);
  const [advanceFrom, setAdvanceFrom] = useState<string>();
  const [failures, setFailures] = useState<string[]>([]);
  const [retryPages, setRetryPages] = useState<RetryPage[]>([]);
  const [stopNotice, setStopNotice] = useState("");
  const resolveCache = useRef<Map<string, Playback & { expiresAt: number }>>(new Map());
  const libraryRequest = useRef<{ workId: string; controller: AbortController } | null>(null);
  const tubeRequest = useRef<AbortController | null>(null);
  const scrollerRef = useRef<HTMLDivElement | null>(null);
  const loadingMoreRef = useRef(false);

  const filtered = useMemo(() => {
    if (filter === "local") return works.filter((w) => w.has_local_media);
    if (filter === "want") return works.filter((w) => Boolean(w.want_list));
    return works;
  }, [works, filter]);

  const rankedWorks = useMemo(
    () => (pagedLibrary ? EMPTY_WORKS : rankWorks(filtered, orderKey)),
    [filtered, orderKey, pagedLibrary],
  );
  const libraryFeed = pagedLibrary ? (page?.items ?? EMPTY_WORKS) : rankedWorks;
  const hasLibraryCards = libraryFeed.length > 0;
  const nextPage = page?.next ?? null;
  const loadLibrary = useCallback(
    async (cursor: string | null) => {
      if (pageRequest.current) return;
      const controller = new AbortController();
      pageRequest.current = controller;
      setPageError("");
      try {
        const result = await queryCatalog<CatalogPage>(
          "works/query",
          {
            sort: "swipe",
            seed: orderKey,
            cursor,
            limit: 18,
            status: filter === "local" ? "files" : filter,
          },
          controller.signal,
        );
        if (controller.signal.aborted) return;
        const added = result.items.map((item) => ({
          ...item,
          primary_code: item.code,
          image_url: item.poster,
        }));
        setPage((previous) => ({
          items: appendCatalogItems(cursor ? (previous?.items ?? []) : [], added),
          next: result.next_cursor,
          total: result.total,
        }));
      } catch (error) {
        if (controller.signal.aborted) return;
        if (cursor && error instanceof InvalidCatalogCursor) {
          setPage((previous) => previous && { ...previous, next: null });
        }
        setPageError(error instanceof Error ? error.message : String(error));
      } finally {
        if (pageRequest.current === controller) pageRequest.current = null;
      }
    },
    [filter, orderKey],
  );

  useEffect(() => {
    if (!pagedLibrary || mode !== "library") return;
    if (!restoreCard.current) void loadLibrary(null);
    return () => {
      pageRequest.current?.abort();
      pageRequest.current = null;
    };
  }, [loadLibrary, mode, pagedLibrary]);

  useEffect(() => {
    const id = restoreCard.current;
    const scroller = scrollerRef.current;
    if (mode !== "library" || !id || !scroller) return;
    const card = document.getElementById(`swipe-card-${id}`);
    if (!card) return;
    scroller.scrollTo({
      top: card.offsetTop - (scroller.firstElementChild as HTMLElement).offsetTop,
      behavior: "instant",
    });
    restoreCard.current = undefined;
  }, [libraryFeed, mode]);

  function changeFilter(value: LibraryFilter) {
    if (value === filter) return;
    setPage(null);
    setPageError("");
    setFilter(value);
  }
  const tubeByKey = useMemo(() => new Map(tubeItems.map((item) => [tubeKey(item), item])), [tubeItems]);
  const activeTubeItem = activeTubeKey ? tubeByKey.get(activeTubeKey) : undefined;
  const activeIndex = activeTubeItem ? tubeItems.indexOf(activeTubeItem) : 0;
  const followingItem = activeTubeItem ? tubeItems[activeIndex + 1] : undefined;
  const canWarmPoster =
    !!activeTubeKey &&
    !picker &&
    !station &&
    !buffering &&
    (started === activeTubeKey || failedKey === activeTubeKey);
  const current = tubePlayback?.key === activeTubeKey ? tubePlayback : undefined;
  const displayed = useRef(current);
  useEffect(() => {
    displayed.current = current;
    if (confirmed.current?.key !== activeTubeKey) confirmed.current = null;
    ended.current = undefined;
    setBuffering(false);
  }, [activeTubeKey, current]);

  useEffect(() => {
    const scroller = scrollerRef.current;
    if (!scroller || mode === "library") return;
    const connection = (navigator as Navigator & { connection?: EventTarget & { saveData?: boolean } })
      .connection;
    const hold = () => {
      preparing.current?.controller.abort();
      preparing.current = null;
      setBuffering(true);
    };
    const resume = () => setBuffering(false);
    const changed = () => {
      if (document.hidden || connection?.saveData || !navigator.onLine) hold();
      else if ((scroller.querySelector("video")?.readyState ?? 0) >= 3) resume();
    };
    scroller.addEventListener("waiting", hold, true);
    scroller.addEventListener("stalled", hold, true);
    scroller.addEventListener("playing", resume, true);
    document.addEventListener("visibilitychange", changed);
    window.addEventListener("offline", hold);
    window.addEventListener("online", changed);
    connection?.addEventListener?.("change", changed);
    return () => {
      scroller.removeEventListener("waiting", hold, true);
      scroller.removeEventListener("stalled", hold, true);
      scroller.removeEventListener("playing", resume, true);
      document.removeEventListener("visibilitychange", changed);
      window.removeEventListener("offline", hold);
      window.removeEventListener("online", changed);
      connection?.removeEventListener?.("change", changed);
    };
  }, [mode, tubeReady, tubeItems.length]);

  const stopLibraryPlay = useCallback(() => {
    libraryRequest.current?.controller.abort();
    libraryRequest.current = null;
    setActiveLibId(null);
    setLibSources([]);
    setLibResolving(false);
  }, []);

  useEffect(() => {
    stopLibraryPlay();
    return () => libraryRequest.current?.controller.abort();
  }, [mode, filter, orderKey, stopLibraryPlay]);

  const loadTube = useCallback(
    async (opts: { reset?: boolean; retry?: RetryPage } = {}) => {
      if (opts.reset) {
        tubeRequest.current?.abort();
        tubeRequest.current = null;
        loadingMoreRef.current = false;
      } else if (loadingMoreRef.current) {
        return;
      }
      const controller = new AbortController();
      tubeRequest.current = controller;
      loadingMoreRef.current = true;
      setTubeLoading(true);
      setTubeError(null);
      try {
        const cursor = opts.reset ? null : (opts.retry?.cursor ?? tubeCursor);
        const res = await api.swipeFeed(
          {
            cursor,
            limit: 12,
            retryPages: true,
            ...options,
            ...(mode === "mixed" ? { mode, seed: mixedSeed } : {}),
          },
          controller.signal,
        );
        if (controller.signal.aborted) return;
        const mapped = res.items;
        setTubeItems((prev) => {
          const next = opts.reset ? [] : prev;
          const seen = new Set(next.map(tubeKey));
          return [
            ...next,
            ...mapped.filter((item) => {
              const key = tubeKey(item);
              if (seen.has(key)) return false;
              seen.add(key);
              return true;
            }),
          ];
        });
        // Retrying a single lane must never replace the main feed's cursor.
        const retry = opts.retry;
        if (!retry) {
          setTubeCursor(res.nextCursor ?? null);
          setTubeHasMore(Boolean(res.hasMore ?? res.nextCursor));
          if (cursor && res.hasMore && (!mapped.length || cursor === res.nextCursor)) {
            setTubeError("这一批没有新内容");
          }
        }
        const pages = [...(res.retries ?? [])];
        if (retry && res.nextCursor && res.nextCursor !== cursor) {
          pages.push({ ...retry, cursor: res.nextCursor });
        }
        setRetryPages((prev) => [
          ...(opts.reset ? [] : prev.filter((row) => row.cursor !== retry?.cursor)),
          ...pages,
        ]);
        setFailures((prev) => [
          ...new Set([
            ...(opts.reset ? [] : prev.filter((name) => name !== retry?.name)),
            ...(res.failures ?? []),
          ]),
        ]);
        setStopNotice(
          (res.stops ?? [])
            .map(
              (stop) =>
                stop.site +
                " · " +
                (stop.reason === "cursor_cycle"
                  ? "游标重复"
                  : stop.reason === "source_changed"
                    ? "来源已变更"
                    : stop.reason === "no_new_items"
                      ? "连续无新增"
                      : "已达到翻页上限"),
            )
            .join("、"),
        );
        setTubeReady(true);
      } catch (err) {
        if (controller.signal.aborted) return;
        const msg = err instanceof Error ? err.message : String(err);
        if (!opts.retry) setTubeError(msg);
        setTubeReady(true);
        report(`刷流加载失败：${msg}`);
      } finally {
        if (tubeRequest.current === controller) {
          tubeRequest.current = null;
          setTubeLoading(false);
          loadingMoreRef.current = false;
        }
      }
    },
    [report, tubeCursor, options, mode, mixedSeed],
  );

  useEffect(() => {
    tubeRequest.current?.abort();
    tubeRequest.current = null;
    loadingMoreRef.current = false;
    setTubeLoading(false);
    if (mode === "library") return;
    setTubeReady(false);
    setSelection(undefined);
    setAdvanceFrom(undefined);
    setFailedKey("");
    setFailures([]);
    setRetryPages([]);
    setStopNotice("");
    setTubeError(null);
    setTubeItems([]);
    setTubeCursor(null);
    setTubeHasMore(true);
    setActiveTubeKey(null);
    setTubePlayback(null);
    resolveCache.current.clear();
    return () => {
      preparing.current?.controller.abort();
      preparing.current = null;
      tubeRequest.current?.abort();
      tubeRequest.current = null;
    };
  }, [options, mode]);

  useEffect(() => {
    if (mode === "library") return;
    if (tubeReady || tubeLoading) return;
    prepareSwipePlayer();
    void loadTube({ reset: true });
  }, [mode, tubeReady, tubeLoading, loadTube]);

  const reshuffle = useCallback(() => {
    setPage(null);
    setPageError("");
    setOrderKey((value) => (value + 1) % 1_000_000);
    requestAnimationFrame(() => {
      scrollerRef.current?.scrollTo({ top: 0 });
    });
  }, []);

  useEffect(() => {
    const el = scrollerRef.current;
    if (!el || picker || station) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "ArrowDown" && event.key !== "ArrowUp" && event.key !== "j" && event.key !== "k")
        return;
      // Leave browser and OS shortcuts such as Ctrl/Cmd+K alone.
      if (event.ctrlKey || event.metaKey || event.altKey || event.defaultPrevented) return;
      const target = event.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "SELECT" ||
          target.tagName === "TEXTAREA" ||
          target.isContentEditable)
      )
        return;
      event.preventDefault();
      const height = el.clientHeight || window.innerHeight;
      const dir = event.key === "ArrowDown" || event.key === "j" ? 1 : -1;
      el.scrollBy({ top: dir * height, behavior: "smooth" });
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [mode, picker, tubeReady, hasLibraryCards, station]);

  // Keep the same media element and time position while inspecting the station.
  // A late autoplay callback must not play behind the dialog.
  useEffect(() => {
    const scroller = scrollerRef.current;
    if (!scroller || !station) return;
    let paused: HTMLVideoElement | null = null;
    const pause = () => {
      const video = scroller.querySelector("video");
      if (video && !video.paused && !video.ended) {
        paused = video;
        video.pause();
      }
    };
    scroller.addEventListener("play", pause, true);
    pause();
    return () => {
      scroller.removeEventListener("play", pause, true);
      if (paused?.isConnected && !document.hidden) void paused.play().catch(() => undefined);
    };
  }, [station]);

  // IntersectionObserver: active card + prefetch more tube
  useEffect(() => {
    const root = scrollerRef.current;
    if (!root) return;
    const cards = Array.from(root.querySelectorAll<HTMLElement>("[data-swipe-key]"));
    if (!cards.length) return;
    const io = new IntersectionObserver(
      (entries) => {
        const visible = entries
          .filter((e) => e.isIntersecting && e.intersectionRatio >= 0.55)
          .sort((a, b) => b.intersectionRatio - a.intersectionRatio)[0];
        if (!visible) return;
        const { swipeKey, index: cardIndex } = (visible.target as HTMLElement).dataset;
        const key = swipeKey || null;
        const index = Number(cardIndex);
        if (mode !== "library") {
          if (key !== activeTubeKey) {
            setSelection(undefined);
            setAdvanceFrom(undefined);
            setActiveTubeKey(key);
          }
          if (index >= cards.length - 3 && tubeHasMore && !tubeLoading && !tubeError) {
            void loadTube();
          }
        } else {
          if (libraryRequest.current && libraryRequest.current.workId !== key) stopLibraryPlay();
          if (index >= cards.length - 4 && pagedLibrary && nextPage && !pageError) void loadLibrary(nextPage);
        }
      },
      { root, threshold: [0.55, 0.75] },
    );
    cards.forEach((c) => io.observe(c));
    return () => io.disconnect();
  }, [
    mode,
    activeTubeKey,
    tubeItems,
    libraryFeed,
    tubeHasMore,
    tubeLoading,
    tubeError,
    loadTube,
    orderKey,
    stopLibraryPlay,
    pagedLibrary,
    nextPage,
    pageError,
    loadLibrary,
  ]);

  useEffect(() => {
    if (
      station ||
      !advanceFrom ||
      advanceFrom !== activeTubeKey ||
      picker ||
      mode === "library" ||
      !continuous
    )
      return;
    const index = tubeItems.findIndex((item) => tubeKey(item) === advanceFrom);
    if (index >= 0 && index + 1 < tubeItems.length) {
      scrollerRef.current?.scrollBy({ top: scrollerRef.current.clientHeight, behavior: "smooth" });
      setAdvanceFrom(undefined);
    }
  }, [advanceFrom, activeTubeKey, picker, mode, continuous, tubeItems, station]);

  useEffect(() => {
    if (mode === "library" || !activeTubeKey || !activeTubeItem) return;
    const ready = preparing.current;
    preparing.current = null;
    setStarted(undefined);
    const cached = resolveCache.current.get(activeTubeKey);
    setFailedKey("");
    setExternal(undefined);
    if (!selection && cached && cached.expiresAt > Date.now()) {
      ready?.controller.abort();
      setTubePlayback({ key: activeTubeKey, ...cached });
      setTubeResolving(false);
      return;
    }
    resolveCache.current.delete(activeTubeKey);
    const prepared = !selection && ready?.key === activeTubeKey ? ready : null;
    if (!prepared) ready?.controller.abort();
    const controller = prepared?.controller ?? new AbortController();
    setTubeResolving(true);
    if (!selection) setTubePlayback(null);
    const load = () =>
      resolveItem(
        activeTubeItem,
        controller.signal,
        selection?.episode,
        selection?.refresh ? "refresh" : "play",
      );
    const pending = prepared
      ? prepared.result
          .catch((error) => {
            if (controller.signal.aborted || error instanceof ExternalPlaybackError) throw error;
            return load();
          })
          .then((result) => (result.expiresAt > Date.now() ? result : load()))
      : load();
    void pending
      .then((result) => {
        if (controller.signal.aborted) return;
        if (!result.sources.length && !result.officialPage) throw new Error("没有可播放的线路");
        resolveCache.current.set(activeTubeKey, result);
        if (resolveCache.current.size > MAX_RESOLVE_CACHE) {
          const oldest = resolveCache.current.keys().next().value;
          if (oldest !== undefined) resolveCache.current.delete(oldest);
        }
        setTubePlayback({ key: activeTubeKey, ...result });
      })
      .catch((error) => {
        if (controller.signal.aborted) return;
        if (error instanceof ExternalPlaybackError) setExternal({ key: activeTubeKey, page: error.page });
        setFailedKey(activeTubeKey);
        report(error instanceof Error ? error.message : String(error));
      })
      .finally(() => {
        if (!controller.signal.aborted) setTubeResolving(false);
      });
    return () => controller.abort();
  }, [activeTubeKey, activeTubeItem, mode, report, selection]);

  // A completed first frame is the only trigger for warming the next card.
  // On a forward swipe the resolve effect above takes ownership of this request.
  useEffect(() => {
    const key = followingItem && tubeKey(followingItem);
    const enabled =
      mode !== "library" &&
      continuous &&
      !picker &&
      !station &&
      !buffering &&
      !tubeResolving &&
      started === activeTubeKey &&
      current;
    const ready = preparing.current;
    if (ready && (!enabled || ready.key !== key)) {
      ready.controller.abort();
      preparing.current = null;
    }
    if (!enabled || !key || !followingItem || preparing.current) return;
    const timer = window.setTimeout(() => {
      const connection = (navigator as Navigator & { connection?: { saveData?: boolean } }).connection;
      if (document.hidden || connection?.saveData || navigator.onLine === false) return;
      if ((resolveCache.current.get(key)?.expiresAt ?? 0) > Date.now()) return;
      const controller = new AbortController();
      const result = resolveItem(followingItem, controller.signal, undefined, "preload");
      preparing.current = { key, controller, result };
      void result.catch((error: unknown) => {
        if (!(error instanceof ExternalPlaybackError) && preparing.current?.controller === controller)
          preparing.current = null;
      });
    }, 350);
    return () => window.clearTimeout(timer);
  }, [
    followingItem,
    continuous,
    picker,
    started,
    activeTubeKey,
    current,
    mode,
    station,
    buffering,
    tubeResolving,
  ]);

  const openLibraryPlay = async (work: LibraryCard) => {
    libraryRequest.current?.controller.abort();
    const controller = new AbortController();
    libraryRequest.current = { workId: work.id, controller };
    setLibResolving(true);
    setActiveLibId(work.id);
    setLibSources([]);
    try {
      const resolved = await api.workPlayResolve(work.id, controller.signal);
      if (controller.signal.aborted) return;
      const list = orderedSources(resolved);
      if (list.length) {
        setLibSources(list);
        const fails = resolved.failures ?? [];
        const ext = list.filter((s) => s.kind === "external_site").length;
        report(`片源 ${list.length}（外站 ${ext}）` + (fails.length ? `；${fails.length} 路探测失败` : ""));
        return;
      }

      report("暂无可用片源（需 Emby 或本地 playback-sites）");
      setActiveLibId(null);
    } catch (err) {
      if (controller.signal.aborted) return;
      report(err instanceof Error ? err.message : String(err));
      setActiveLibId(null);
    } finally {
      if (!controller.signal.aborted) setLibResolving(false);
    }
  };

  const toolbar = (
    <div className="swipe-feed-toolbar">
      {onExit ? (
        <button className="ghost" type="button" onClick={onExit}>
          ‹ 返回列表
        </button>
      ) : (
        <div className="swipe-feed-filters" role="group" aria-label="刷流模式">
          <button
            type="button"
            className={mode === "tube" ? "warm" : "ghost"}
            onClick={() => setMode("tube")}
          >
            外站
          </button>
          <button
            type="button"
            className={mode === "library" ? "warm" : "ghost"}
            onClick={() => setMode("library")}
          >
            本库
          </button>
          {pagedLibrary && (
            <button
              type="button"
              className={mode === "mixed" ? "warm" : "ghost"}
              onClick={() => setMode("mixed")}
              aria-pressed={mode === "mixed"}
              title="按作品混刷本地、网盘与在线站点"
            >
              混刷
            </button>
          )}
        </div>
      )}
      {mode === "library" ? (
        <>
          <span className="swipe-feed-hint">上下滑 · J/K · {page?.total ?? libraryFeed.length} 部</span>
          <div className="swipe-feed-filters" role="group" aria-label="本库筛选">
            <button
              type="button"
              className={filter === "all" ? "warm" : "ghost"}
              onClick={() => changeFilter("all")}
            >
              全部
            </button>
            <button
              type="button"
              className={filter === "local" ? "warm" : "ghost"}
              onClick={() => changeFilter("local")}
            >
              有文件
            </button>
            <button
              type="button"
              className={filter === "want" ? "warm" : "ghost"}
              onClick={() => changeFilter("want")}
            >
              想看
            </button>
          </div>
          <button type="button" className="ghost" onClick={reshuffle}>
            打乱
          </button>
          {pageError && (
            <button
              type="button"
              className="secondary"
              title={pageError}
              onClick={() => {
                if (!nextPage) {
                  stopLibraryPlay();
                  setPage(null);
                  scrollerRef.current?.scrollTo?.({ top: 0 });
                }
                void loadLibrary(nextPage);
              }}
            >
              {page && !nextPage ? "分页已失效，重新加载" : "重试加载"}
            </button>
          )}
        </>
      ) : (
        <>
          <button type="button" className="ghost swipe-choose" onClick={() => setPicker(true)}>
            <Icon name="filter" size={16} />
            选源{options.sites.length ? ` · ${options.sites.length}` : ""}
          </button>
          <span className="swipe-feed-hint">
            {mode === "mixed" && "本地与网盘 + "}
            {options.query ||
              (options.category
                ? "分类"
                : options.sites.length
                  ? "已选来源"
                  : mode === "mixed"
                    ? "全部推荐"
                    : "默认推荐")}
            {tubeLoading ? " · 加载中…" : ` · ${tubeItems.length} 条`}
          </span>
          <button
            type="button"
            className="ghost swipe-continuous"
            aria-pressed={continuous}
            onClick={() => {
              setAdvanceFrom(undefined);
              setContinuous((v) => !v);
            }}
          >
            连播
          </button>
          <button
            type="button"
            className="ghost"
            aria-label="换一批"
            onClick={() => {
              if (mode === "mixed") setMixedSeed((n) => (n + 1) % 1_000_000);
              setOptions({ ...options });
            }}
          >
            <Icon name="shuffle" size={17} />
          </button>
          {picker && (
            <SwipeSources
              mixed={mode === "mixed"}
              value={options}
              onClose={() => setPicker(false)}
              onApply={(next) => {
                setPicker(false);
                setOptions(next);
              }}
            />
          )}
          {!!retryPages.length && (
            <div className="swipe-retries" aria-label="来源重试">
              {retryPages.map((row) => (
                <button
                  key={row.cursor}
                  type="button"
                  className="ghost"
                  disabled={tubeLoading}
                  onClick={() => void loadTube({ retry: row })}
                >
                  {failures.includes(row.name) ? "重试" : "继续"} · {row.name}
                  {row.message && <span> · {row.message}</span>}
                </button>
              ))}
            </div>
          )}
          {stopNotice && (
            <span className="swipe-warning" title={stopNotice}>
              {stopNotice}
            </span>
          )}
          {failures.length > 0 && (
            <span className="swipe-warning" title={failures.join("、")}>
              {failures.length} 个来源暂不可用
            </span>
          )}
        </>
      )}
      {mode !== "library" && tubeItems.length > 0 && tubeError && !tubeLoading ? (
        <button type="button" className="secondary" onClick={() => void loadTube()}>
          重试加载
        </button>
      ) : null}
    </div>
  );

  if (mode === "library") {
    if (loading || (pagedLibrary && !page && !pageError)) {
      return (
        <section className="swipe-feed swipe-feed--loading" aria-busy="true" aria-label="刷流加载中">
          {toolbar}
          <p className="muted">正在加载片库…</p>
        </section>
      );
    }
    if (libraryFeed.length === 0) {
      return (
        <section className="swipe-feed swipe-feed--empty">
          {toolbar}
          <p>{pageError || "没有符合筛选的作品。"}</p>
        </section>
      );
    }
  }

  if (mode !== "library" && tubeReady && !tubeItems.length && !tubeLoading) {
    return (
      <section className="swipe-feed swipe-feed--empty" aria-label="外站刷流">
        {toolbar}
        <p>
          {tubeError ||
            (failures.length ? "来源暂不可用，可单独重试。" : "没有找到影片。试试其他站点或关键词。")}
        </p>
        <button type="button" className="secondary" onClick={() => void loadTube({ reset: !tubeHasMore })}>
          {tubeHasMore && tubeCursor ? "再加载一批" : "重试"}
        </button>
        {!onExit && (
          <button type="button" className="ghost" onClick={() => setMode("library")}>
            改用本库
          </button>
        )}
      </section>
    );
  }

  return (
    <section
      className="swipe-feed"
      aria-label={mode === "mixed" ? "本库与在线混刷" : mode === "tube" ? "外站刷流" : "本库刷流"}
    >
      {station && (
        <Suspense fallback={<button onClick={() => setStation(undefined)}>返回刷流</button>}>
          <StationPanel start={station} close={() => setStation(undefined)} />
        </Suspense>
      )}
      {toolbar}
      {mode !== "library" && !tubeItems.length && (
        <p className="swipe-wait" role="status">
          正在加载影片…
        </p>
      )}
      <div className="swipe-feed-scroller" ref={scrollerRef}>
        {mode !== "library"
          ? tubeItems.map((item, index) => {
              const key = tubeKey(item);
              const active = activeTubeKey === key;
              return (
                <TubeCard
                  key={key}
                  item={item}
                  index={index}
                  posterPriority={
                    index === activeIndex
                      ? "high"
                      : canWarmPoster && index === activeIndex + 1
                        ? "low"
                        : undefined
                  }
                  playback={active ? current : undefined}
                  failed={active && failedKey === key && !tubeResolving}
                  originalPage={active && external?.key === key ? external.page : undefined}
                  onSelect={
                    active
                      ? (episode) => {
                          preparing.current?.controller.abort();
                          preparing.current = null;
                          setAdvanceFrom(undefined);
                          setSelection({ episode: episode ?? selection?.episode, refresh: !episode });
                        }
                      : undefined
                  }
                  onAuto={
                    active && selection?.episode
                      ? () => {
                          setAdvanceFrom(undefined);
                          setSelection({ refresh: true });
                        }
                      : undefined
                  }
                  onStation={active ? () => setStation(item) : undefined}
                  onStarted={
                    active && current
                      ? () => {
                          if (current !== displayed.current) return;
                          confirmed.current = current;
                          setStarted(key);
                        }
                      : undefined
                  }
                  onFailed={
                    active && current
                      ? () => {
                          if (current !== displayed.current || tubeResolving) return;
                          resolveCache.current.delete(key);
                          setFailedKey(key);
                          setStarted(undefined);
                          const previous = confirmed.current;
                          if (previous?.key === key && previous !== current) {
                            setTubePlayback(previous);
                            report("切换失败，已恢复上次播放的分集");
                          }
                        }
                      : undefined
                  }
                  onEnded={
                    active && continuous && current
                      ? () => {
                          if (current !== displayed.current || ended.current === current || tubeResolving)
                            return;
                          ended.current = current;
                          setAdvanceFrom(key);
                        }
                      : undefined
                  }
                  onRefresh={
                    active
                      ? async (source, signal) => {
                          resolveCache.current.delete(key);
                          const updated = await resolveItem(item, signal, current?.chosen, "refresh");
                          return (
                            updated.sources.find((candidate) => candidate.source_id === source.source_id) ??
                            null
                          );
                        }
                      : undefined
                  }
                  resolving={active && tubeResolving}
                  report={report}
                />
              );
            })
          : libraryFeed.map((work, index) => {
              const thumb = mediaUrl(work.image_url);
              const code = work.primary_code || work.id.slice(0, 8);
              const title = work.title || code;
              const playing = activeLibId === work.id && libSources.length > 0;
              return (
                <article
                  key={`${work.id}-${orderKey}`}
                  className="swipe-card swipe-card--library"
                  data-swipe-key={work.id}
                  data-index={index}
                  id={`swipe-card-${work.id}`}
                >
                  <div className="swipe-card-stage">
                    {playing ? (
                      <InAppPlayer
                        embedded
                        title={title}
                        playbackKey={`work:${work.id}`}
                        sources={libSources}
                        onRefreshSource={async (source, signal) => {
                          const result = await api.workPlayResolve(work.id, signal);
                          return (
                            result.sources.find(
                              (candidate) =>
                                candidate.source_id === source.source_id &&
                                candidate.version_id === source.version_id,
                            ) ?? null
                          );
                        }}
                        onReport={report}
                        onClose={stopLibraryPlay}
                      />
                    ) : thumb ? (
                      <CoverImage
                        src={thumb}
                        className="swipe-card-cover"
                        loading={index < 3 ? "eager" : "lazy"}
                      />
                    ) : (
                      <div className="poster-fallback swipe-card-fallback" aria-hidden />
                    )}
                    <div className="swipe-card-gradient" aria-hidden />
                    <div className="swipe-card-hud">
                      <div className="swipe-card-code">{code}</div>
                      <h2 className="swipe-card-title">{title}</h2>
                      <p className="swipe-card-meta">
                        {[
                          work.studio,
                          (work.actors ?? []).slice(0, 3).join(" / "),
                          work.has_local_media ? "本地媒资" : null,
                          "has_strm" in work && work.has_strm ? "已导出 STRM" : null,
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </p>
                      {!playing ? (
                        <div className="swipe-card-actions">
                          <button
                            type="button"
                            className="warm"
                            disabled={libResolving && activeLibId === work.id}
                            onClick={() => void openLibraryPlay(work)}
                          >
                            {libResolving && activeLibId === work.id ? "解析中…" : "在线播放"}
                          </button>
                          <button type="button" className="secondary" onClick={() => setOfflineWork(work)}>
                            入库
                          </button>
                          <button
                            type="button"
                            className="secondary"
                            onClick={() =>
                              onOpenDetail(
                                work.id,
                                page ? { ...page, filter, seed: orderKey, activeId: work.id } : undefined,
                              )
                            }
                          >
                            详情
                          </button>
                        </div>
                      ) : null}
                    </div>
                  </div>
                </article>
              );
            })}
      </div>
      {offlineWork && (
        <OfflineDownloadDialog
          name={offlineWork.title}
          onClose={() => setOfflineWork(null)}
          submit={async (directory_id) => {
            const task = await api.submitWorkOffline(offlineWork.id, { directory_id });
            report(`${offlineTaskLabel(task)} · ${offlineDirectoryLabel(task)}`);
          }}
        />
      )}
    </section>
  );
}
