import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";

import { api, appUrl } from "../api";
import { CoverImage } from "../components/CoverImage";
import { InAppPlayer, type PlayerSource } from "../components/InAppPlayer";
import { OfflineDownloadDialog, offlineDirectoryLabel, offlineTaskLabel } from "../components/OfflineDownloadDialog";
import { mediaUrl } from "../lib/mediaUrl";
import type { Work } from "../model";

type Props = {
  works?: Work[];
  loading?: boolean;
  pagedLibrary?: boolean;
  initialLibrary?: SwipeLibrarySnapshot;
  onOpenDetail: (workId: string, state?: SwipeLibrarySnapshot) => void;
  report: (message: string) => void;
};

type Mode = "tube" | "library";
type LibraryFilter = "all" | "local" | "want";
type LibraryCard = Pick<Work, "id" | "title" | "primary_code" | "image_url" | "studio" | "actors" | "has_local_media">;
type LibraryPage = { items: LibraryCard[]; next: string | null; total: number };
export type SwipeLibrarySnapshot = LibraryPage & { filter: LibraryFilter; seed: number; activeId: string };
const EMPTY_WORKS: Work[] = [];
const MAX_RESOLVE_CACHE = 48;
const RESOLVE_TTL_MS = 5 * 60 * 1000;

type TubeItem = {
  site: string;
  id: string;
  title?: string;
  cover?: string;
  pageUrl?: string;
  duration?: string | number;
  views?: string | number;
  [key: string]: unknown;
};

function shuffle<T>(items: readonly T[]): T[] {
  const next = [...items];
  for (let i = next.length - 1; i > 0; i -= 1) {
    const j = Math.floor(Math.random() * (i + 1));
    const a = next[i];
    const b = next[j];
    if (a === undefined || b === undefined) continue;
    next[i] = b;
    next[j] = a;
  }
  return next;
}

function rankWorks(works: readonly Work[]): Work[] {
  const withPoster = works.filter((w) => Boolean(w.image_url));
  const without = works.filter((w) => !w.image_url);
  const sortBucket = (bucket: Work[]) => {
    const local = bucket.filter((w) => w.has_local_media);
    const remote = bucket.filter((w) => !w.has_local_media);
    return [...shuffle(local), ...shuffle(remote)];
  };
  return [...sortBucket(withPoster), ...sortBucket(without)];
}

function tubeKey(item: TubeItem): string {
  return `${item.site}::${item.id}`;
}

const TubeCard = memo(function TubeCard({ item, index, sources, resolving, report }: {
  item: TubeItem;
  index: number;
  sources?: PlayerSource[];
  resolving: boolean;
  report: Props["report"];
}) {
  return (
    <article className="swipe-card" data-swipe-key={tubeKey(item)} data-index={index}>
      <div className="swipe-card-stage">
        {sources?.length ? (
          <InAppPlayer embedded title={item.title} sources={sources} onReport={report} />
        ) : item.cover ? (
          <CoverImage src={item.cover} className="swipe-card-cover" loading={index < 3 ? "eager" : "lazy"} />
        ) : (
          <div className="poster-fallback swipe-card-fallback" aria-hidden />
        )}
        <div className="swipe-card-gradient" aria-hidden />
        <div className="swipe-card-hud">
          <div className="swipe-card-code">{item.site}</div>
          <h2 className="swipe-card-title">{item.title || item.id}</h2>
          <p className="swipe-card-meta">
            {[item.duration, item.views].filter(Boolean).join(" · ")}
            {resolving ? " · 解析中…" : ""}
          </p>
        </div>
      </div>
    </article>
  );
});

function sourcesFromResolve(payload: Record<string, unknown>, pageUrl?: string): PlayerSource[] {
  const out: PlayerSource[] = [];
  const qualities = Array.isArray(payload.qualities) ? payload.qualities : [];
  for (const q of qualities) {
    if (!q || typeof q !== "object") continue;
    const row = q as Record<string, unknown>;
    const url = typeof row.url === "string" ? row.url : typeof row.src === "string" ? row.src : "";
    if (!url) continue;
    out.push({
      kind: "tube",
      label: String(row.label || row.quality || row.name || `源 ${out.length + 1}`),
      url,
      playable_in_app: true,
      referer: pageUrl || (typeof row.referer === "string" ? row.referer : null),
      provider: typeof row.provider === "string" ? row.provider : null,
    });
  }
  const direct =
    (typeof payload.directUrl === "string" && payload.directUrl) ||
    (typeof payload.url === "string" && payload.url) ||
    "";
  if (direct && !out.some((s) => s.url === direct)) {
    out.unshift({
      kind: "tube",
      label: String(payload.type || "默认"),
      url: direct,
      playable_in_app: true,
      referer: pageUrl || null,
    });
  }
  return out;
}

export function SwipeFeedView({ works = EMPTY_WORKS, loading, pagedLibrary, initialLibrary, onOpenDetail, report }: Props) {
  const [mode, setMode] = useState<Mode>(initialLibrary ? "library" : "tube");
  const [orderKey, setOrderKey] = useState(() => initialLibrary?.seed ?? Math.floor(Math.random() * 1_000_000));
  const [filter, setFilter] = useState<LibraryFilter>(initialLibrary?.filter ?? "all");
  const [page, setPage] = useState<LibraryPage | null>(initialLibrary ?? null);
  const [pageError, setPageError] = useState("");
  const pageRequest = useRef<AbortController | null>(null);
  const restoreCard = useRef(initialLibrary?.activeId);
  const [activeLibId, setActiveLibId] = useState<string | null>(null);
  const [libSources, setLibSources] = useState<PlayerSource[]>([]);
  const [libResolving, setLibResolving] = useState(false);
  const [offlineWork, setOfflineWork] = useState<LibraryCard | null>(null);

  const [tubeItems, setTubeItems] = useState<TubeItem[]>([]);
  const [tubeCursor, setTubeCursor] = useState<string | number | Record<string, unknown> | null>(null);
  const [tubeHasMore, setTubeHasMore] = useState(true);
  const [tubeLoading, setTubeLoading] = useState(false);
  const [tubeReady, setTubeReady] = useState(false);
  const [tubeError, setTubeError] = useState<string | null>(null);
  const [activeTubeKey, setActiveTubeKey] = useState<string | null>(null);
  const [tubePlayback, setTubePlayback] = useState<{ key: string; sources: PlayerSource[] } | null>(null);
  const [tubeResolving, setTubeResolving] = useState(false);
  const [tubeSites, setTubeSites] = useState<{ id: string; label: string }[]>([]);
  const [selectedSiteIds, setSelectedSiteIds] = useState<string[]>([]);
  const resolveCache = useRef<Map<string, { sources: PlayerSource[]; expiresAt: number }>>(new Map());
  const libraryRequest = useRef<{ workId: string; controller: AbortController } | null>(null);
  const tubeRequest = useRef<AbortController | null>(null);
  const scrollerRef = useRef<HTMLDivElement | null>(null);
  const loadingMoreRef = useRef(false);

  const filtered = useMemo(() => {
    if (filter === "local") return works.filter((w) => w.has_local_media);
    if (filter === "want") return works.filter((w) => Boolean(w.want_list));
    return works;
  }, [works, filter]);

  const rankedWorks = useMemo(() => pagedLibrary ? EMPTY_WORKS : rankWorks(filtered), [filtered, orderKey, pagedLibrary]);
  const libraryFeed = pagedLibrary ? page?.items ?? EMPTY_WORKS : rankedWorks;
  const nextPage = page?.next ?? null;
  const loadLibrary = useCallback(async (cursor: string | null) => {
    if (pageRequest.current) return;
    const controller = new AbortController();
    pageRequest.current = controller;
    setPageError("");
    try {
      const path = "/api/catalog/works/query";
      const response = await fetch(appUrl(path) ?? path, {
        method: "POST", headers: { "Content-Type": "application/json" }, signal: controller.signal,
        body: JSON.stringify({
          sort: "swipe", seed: orderKey, cursor, limit: 18,
          status: filter === "local" ? "files" : filter,
        }),
      });
      if (!response.ok) throw new Error("片库读取失败");
      const result: {
        items: (Pick<LibraryCard, "id" | "title" | "studio" | "actors" | "has_local_media"> & {
          code: string | null; poster: string;
        })[];
        next_cursor: string | null;
        total: number;
      } = await response.json();
      if (controller.signal.aborted) return;
      const added = result.items.map(item => ({ ...item, primary_code: item.code, image_url: item.poster }));
      setPage(previous => ({
        items: [...new Map([...(cursor ? previous?.items ?? [] : []), ...added].map(item => [item.id, item])).values()],
        next: result.next_cursor, total: result.total,
      }));
    } catch (error) {
      if (!controller.signal.aborted) setPageError(error instanceof Error ? error.message : String(error));
    } finally {
      if (pageRequest.current === controller) pageRequest.current = null;
    }
  }, [filter, orderKey]);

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
    scroller.scrollTo({ top: card.offsetTop - (scroller.firstElementChild as HTMLElement).offsetTop, behavior: "instant" });
    restoreCard.current = undefined;
  }, [libraryFeed, mode]);

  function changeFilter(value: LibraryFilter) {
    if (value === filter) return;
    setPage(null);
    setPageError("");
    setFilter(value);
  }
  const tubeByKey = useMemo(() => new Map(tubeItems.map(item => [tubeKey(item), item])), [tubeItems]);
  const activeTubeItem = activeTubeKey ? tubeByKey.get(activeTubeKey) : undefined;
  const tubeSources = tubePlayback?.key === activeTubeKey ? tubePlayback.sources : undefined;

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
    async (opts: { reset?: boolean } = {}) => {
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
        const cursor = opts.reset ? null : tubeCursor;
        const res = await api.swipeFeed(
          { cursor, limit: 12, mode: "random", sites: selectedSiteIds.length ? selectedSiteIds : undefined },
          controller.signal,
        );
        if (controller.signal.aborted) return;
        const rawItems = Array.isArray(res.items) ? res.items : [];
        const mapped: TubeItem[] = rawItems
          .map((row) => {
            const r = row as Record<string, unknown>;
            const site = String(r.site || r.plugin || "");
            const id = String(r.id === 0 ? 0 : r.id || r.videoId || r.vid || "");
            if (!site || !id) return null;
            return {
              site,
              id,
              title: typeof r.title === "string" ? r.title : undefined,
              cover: typeof r.cover === "string" ? r.cover : typeof r.thumb === "string" ? r.thumb : undefined,
              pageUrl: typeof r.pageUrl === "string" ? r.pageUrl : typeof r.url === "string" ? r.url : undefined,
              duration: (r.duration as string | number | undefined) ?? undefined,
              views: (r.views as string | number | undefined) ?? undefined,
            } as TubeItem;
          })
          .filter(Boolean) as TubeItem[];
        setTubeItems((prev) => {
          const next = opts.reset ? [] : prev;
          const seen = new Set(next.map(tubeKey));
          return [...next, ...mapped.filter((item) => {
            const key = tubeKey(item);
            if (seen.has(key)) return false;
            seen.add(key);
            return true;
          })];
        });
        setTubeCursor(res.nextCursor ?? null);
        setTubeHasMore(Boolean(res.hasMore ?? res.nextCursor));
        if (res.error) setTubeError(String(res.error));
        setTubeReady(true);
      } catch (err) {
        if (controller.signal.aborted) return;
        const msg = err instanceof Error ? err.message : String(err);
        setTubeError(msg);
        setTubeReady(true);
        report(`刷流 feed 失败：${msg}`);
      } finally {
        if (tubeRequest.current === controller) {
          tubeRequest.current = null;
          setTubeLoading(false);
          loadingMoreRef.current = false;
        }
      }
    },
    [report, tubeCursor, selectedSiteIds],
  );

  useEffect(() => {
    tubeRequest.current?.abort();
    tubeRequest.current = null;
    loadingMoreRef.current = false;
    setTubeLoading(false);
    if (mode !== "tube") return;
    setTubeReady(false);
    setTubeItems([]);
    setTubeCursor(null);
    setTubeHasMore(true);
    setActiveTubeKey(null);
    setTubePlayback(null);
    resolveCache.current.clear();
    return () => {
      tubeRequest.current?.abort();
      tubeRequest.current = null;
    };
  }, [selectedSiteIds, mode]);


  useEffect(() => {
    if (mode !== "tube") return;
    let cancelled = false;
    void (async () => {
      try {
        const raw = await api.swipeSites();
        const rows = Array.isArray(raw)
          ? raw
          : Array.isArray((raw as { sites?: unknown }).sites)
            ? (raw as { sites: unknown[] }).sites
            : [];
        const mapped = rows
          .map((row) => {
            if (!row || typeof row !== "object") return null;
            const r = row as Record<string, unknown>;
            const id = String(r.id || "");
            if (!id || id === "demo") return null;
            if (r.enabled === false) return null;
            const label = String(r.displayName || r.name || r.label || id);
            return { id, label };
          })
          .filter(Boolean) as { id: string; label: string }[];
        if (!cancelled) setTubeSites(mapped);
      } catch {
        // Sites picker is optional; feed still works with sidecar defaults.
        if (!cancelled) setTubeSites([]);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [mode, report]);

  useEffect(() => {
    if (mode !== "tube") return;
    if (tubeReady || tubeLoading) return;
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
    if (!el) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "ArrowDown" && event.key !== "ArrowUp" && event.key !== "j" && event.key !== "k") return;
      const target = event.target as HTMLElement | null;
      if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable)) return;
      event.preventDefault();
      const height = el.clientHeight || window.innerHeight;
      const dir = event.key === "ArrowDown" || event.key === "j" ? 1 : -1;
      el.scrollBy({ top: dir * height, behavior: "smooth" });
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [mode]);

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
        if (mode === "tube") {
          setActiveTubeKey(key);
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
  }, [mode, tubeItems, libraryFeed, tubeHasMore, tubeLoading, tubeError, loadTube, orderKey,
    stopLibraryPlay, pagedLibrary, nextPage, pageError, loadLibrary]);

  // Resolve active tube item
  useEffect(() => {
    if (mode !== "tube" || !activeTubeKey || !activeTubeItem) return;
    const item = activeTubeItem;
    const cached = resolveCache.current.get(activeTubeKey);
    if (cached && cached.expiresAt > Date.now()) {
      setTubePlayback({ key: activeTubeKey, sources: cached.sources });
      setTubeResolving(false);
      return;
    }
    resolveCache.current.delete(activeTubeKey);
    const controller = new AbortController();
    setTubeResolving(true);
    setTubePlayback(null);
    void (async () => {
      try {
        const res = await api.swipeResolve({
          site: item.site,
          id: item.id,
          pageUrl: item.pageUrl,
        }, controller.signal);
        if (controller.signal.aborted) return;
        if (res.error) {
          report(`${item.title || item.id}: ${res.error}`);
          return;
        }
        const sources = sourcesFromResolve(res as Record<string, unknown>, item.pageUrl);
        if (sources.length) {
          resolveCache.current.set(activeTubeKey, { sources, expiresAt: Date.now() + RESOLVE_TTL_MS });
          if (resolveCache.current.size > MAX_RESOLVE_CACHE) {
            const oldest = resolveCache.current.keys().next().value;
            if (oldest !== undefined) resolveCache.current.delete(oldest);
          }
        }
        setTubePlayback({ key: activeTubeKey, sources });
        if (!sources.length) report(`${item.title || item.id}: 无可用直链`);
      } catch (err) {
        if (!controller.signal.aborted) report(err instanceof Error ? err.message : String(err));
      } finally {
        if (!controller.signal.aborted) setTubeResolving(false);
      }
    })();
    return () => {
      controller.abort();
    };
  }, [activeTubeKey, activeTubeItem, mode, report]);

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
      const preferred = resolved.chosen || resolved.preferred;
      const list = (resolved.sources ?? []).map((s) => ({
        mime_type: s.mime_type, subtitle_url: s.subtitle_url, source_id: s.source_id, version_id: s.version_id,
        kind: s.kind,
        label: s.label,
        url: s.url,
        playable_in_app: s.playable_in_app,
        app_scheme: s.app_scheme,
        provider: s.provider,
        note: s.note,
        probe_ok: s.probe_ok,
        probe_reason: s.probe_reason,
      })) as PlayerSource[];

      if (preferred?.url) {
        const idx = list.findIndex((s) => s.url === preferred.url);
        if (idx > 0) {
          const [hit] = list.splice(idx, 1);
          if (hit) list.unshift(hit);
        }
      }

      if (list.length) {
        setLibSources(list);
        const fails = resolved.failures ?? [];
        const ext = list.filter((s) => s.kind === "external_site").length;
        report(
          `片源 ${list.length}（外站 ${ext}）`
          + (fails.length ? `；${fails.length} 路探测失败` : ""),
        );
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
      <div className="swipe-feed-filters" role="group" aria-label="刷流模式">
        <button type="button" className={mode === "tube" ? "warm" : "ghost"} onClick={() => setMode("tube")}>
          外站
        </button>
        <button type="button" className={mode === "library" ? "warm" : "ghost"} onClick={() => setMode("library")}>
          本库
        </button>
      </div>
      {mode === "library" ? (
        <>
          <span className="swipe-feed-hint">上下滑 · J/K · {page?.total ?? libraryFeed.length} 部</span>
          <div className="swipe-feed-filters" role="group" aria-label="本库筛选">
            <button type="button" className={filter === "all" ? "warm" : "ghost"} onClick={() => changeFilter("all")}>
              全部
            </button>
            <button type="button" className={filter === "local" ? "warm" : "ghost"} onClick={() => changeFilter("local")}>
              本地
            </button>
            <button type="button" className={filter === "want" ? "warm" : "ghost"} onClick={() => changeFilter("want")}>
              想看
            </button>
          </div>
          <button type="button" className="ghost" onClick={reshuffle}>
            打乱
          </button>
          {pageError && <button type="button" className="secondary" onClick={() => void loadLibrary(nextPage)}>重试加载</button>}
        </>
      ) : (
        <>
          <span className="swipe-feed-hint">
            外站 tube · 滑到卡片自动解析播放
            {tubeLoading ? " · 加载中…" : ""}
            {tubeItems.length ? ` · ${tubeItems.length}` : ""}
          </span>
          {tubeSites.length ? (
            <div className="swipe-feed-filters swipe-feed-sites" role="group" aria-label="站点筛选">
              <button
                type="button"
                className={selectedSiteIds.length === 0 ? "warm" : "ghost"}
                onClick={() => setSelectedSiteIds([])}
              >
                全部
              </button>
              {tubeSites.slice(0, 24).map((site) => {
                const on = selectedSiteIds.includes(site.id);
                return (
                  <button
                    key={site.id}
                    type="button"
                    className={on ? "warm" : "ghost"}
                    title={site.id}
                    onClick={() => {
                      setSelectedSiteIds((prev) => {
                        if (prev.includes(site.id)) return prev.filter((id) => id !== site.id);
                        return [...prev, site.id];
                      });
                    }}
                  >
                    {site.label}
                  </button>
                );
              })}
            </div>
          ) : null}
        </>
      )}
      {mode === "tube" && tubeItems.length > 0 && tubeError && !tubeLoading ? (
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

  if (mode === "tube" && tubeReady && !tubeItems.length && !tubeLoading) {
    return (
      <section className="swipe-feed swipe-feed--empty" aria-label="外站刷流">
        {toolbar}
        <p>{tubeError || "外站 feed 为空。检查 sidecar / 站点配置（site-settings，本地-only）。"}</p>
        <button type="button" className="secondary" onClick={() => { setTubeReady(false); void loadTube({ reset: true }); }}>
          重试
        </button>
        <button type="button" className="ghost" onClick={() => setMode("library")}>
          改用本库
        </button>
      </section>
    );
  }

  return (
    <section className="swipe-feed" aria-label={mode === "tube" ? "外站刷流" : "本库刷流"}>
      {toolbar}
      <div className="swipe-feed-scroller" ref={scrollerRef}>
        {mode === "tube"
          ? tubeItems.map((item, index) => {
              const key = tubeKey(item);
              const active = activeTubeKey === key;
              return (
                <TubeCard
                  key={key}
                  item={item}
                  index={index}
                  sources={active ? tubeSources : undefined}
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
                        onRefreshSource={async source => {
                          const result = await api.workPlayResolve(work.id);
                          return result.sources.find(candidate => candidate.source_id === source.source_id
                            && candidate.version_id === source.version_id) ?? null;
                        }}
                        onReport={report}
                        onClose={stopLibraryPlay}
                      />
                    ) : thumb ? (
                      <CoverImage src={thumb} className="swipe-card-cover" loading={index < 3 ? "eager" : "lazy"} />
                    ) : (
                      <div className="poster-fallback swipe-card-fallback" aria-hidden />
                    )}
                    <div className="swipe-card-gradient" aria-hidden />
                    <div className="swipe-card-hud">
                      <div className="swipe-card-code">{code}</div>
                      <h2 className="swipe-card-title">{title}</h2>
                      <p className="swipe-card-meta">
                        {[work.studio, (work.actors ?? []).slice(0, 3).join(" / "), work.has_local_media ? "本地媒资" : null]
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
                          <button
                            type="button"
                            className="secondary"
                            onClick={() => setOfflineWork(work)}
                          >
                            入库
                          </button>
                          <button type="button" className="secondary" onClick={() => onOpenDetail(
                            work.id, page ? { ...page, filter, seed: orderKey, activeId: work.id } : undefined,
                          )}>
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
