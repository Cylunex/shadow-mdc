import { ActionMenu } from "../components/ActionMenu";
import { Icon } from "../components/Icon";
import { playbackTime, workPositions } from "../components/playbackProgress";
import { mediaCategoryNames } from "../lib/catalogTypes";
import { orderedSources } from "../lib/playbackSources";
import { canPlaySample, sampleGallery, sampleSource, type LocalTarget } from "../lib/samplePlayback";
import { DialogueSearch } from "./DialogueSearch";
import { ClassificationDetails } from "./ClassificationDetails";
import { WorkVersions } from "./WorkVersions";
import { CatalogWorkCredits } from "./CatalogManagement";
import { Lightbox } from "../components/Lightbox";
import { CoverImage } from "../components/CoverImage";
import { InAppPlayer, type PlayerSource } from "../components/InAppPlayer";
import {
  OfflineDownloadDialog,
  offlineDirectoryLabel,
  offlineTaskLabel,
} from "../components/OfflineDownloadDialog";
import { lazy, Suspense, useEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { api, appUrl, type ChannelCard, type WorkUpdate } from "../api";
import { copyToClipboard } from "../lib/clipboard";
import { mediaUrl } from "../lib/mediaUrl";
import { StatusBadges } from "../components/StatusBadges";
import { useWorkPage } from "../hooks/useWorkPage";
import type { Work, WorkDetail } from "../model";

const EDITABLE_LOCK_FIELDS = ["title", "actors", "studio", "series", "tags", "plot"] as const;

function sameLocks(left: string[], right: string[]): boolean {
  return left.length === right.length && left.every((field) => right.includes(field));
}

type LangMode = "translated" | "original";

function formatRuntime(seconds: number | null | undefined): string | null {
  if (seconds == null || seconds <= 0) return null;
  const mins = Math.round(seconds / 60);
  if (mins < 60) return `${mins} 分钟`;
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return m ? `${h} 小时 ${m} 分钟` : `${h} 小时`;
}

function sourceOf(work: WorkDetail, field: string): string {
  return work.field_sources[field] ?? "—";
}

function LangToggle(props: {
  mode: LangMode;
  onChange: (mode: LangMode) => void;
  hasOriginal: boolean;
  label?: string;
}) {
  if (!props.hasOriginal) return null;
  return (
    <div className="lang-toggle" role="group" aria-label={props.label ?? "语言切换"}>
      <button
        type="button"
        className={props.mode === "translated" ? "lang-toggle-btn active" : "lang-toggle-btn"}
        onClick={() => props.onChange("translated")}
      >
        译文
      </button>
      <button
        type="button"
        className={props.mode === "original" ? "lang-toggle-btn active" : "lang-toggle-btn"}
        onClick={() => props.onChange("original")}
      >
        原文
      </button>
    </div>
  );
}

function RelatedStrip(props: {
  title: string;
  empty: string;
  works: Work[];
  onOpenWork: (workId: string) => void;
}) {
  const rail = useRef<HTMLDivElement>(null);
  const [range, setRange] = useState({ previous: false, next: false });
  useEffect(() => {
    const el = rail.current;
    if (!el) return;
    const refresh = () => {
      const previous = el.scrollLeft > 2;
      const next = el.scrollLeft + el.clientWidth < el.scrollWidth - 2;
      setRange((old) => (old.previous === previous && old.next === next ? old : { previous, next }));
    };
    refresh();
    el.addEventListener("scroll", refresh, { passive: true });
    const resize = typeof ResizeObserver !== "undefined" ? new ResizeObserver(refresh) : null;
    resize?.observe(el);
    return () => {
      el.removeEventListener("scroll", refresh);
      resize?.disconnect();
    };
  }, [props.works]);
  function move(direction: number) {
    const el = rail.current;
    if (el) el.scrollBy({ left: direction * el.clientWidth * 0.9 });
  }
  return (
    <section className="work-page-section work-related-strip">
      <div className="work-related-head">
        <h2>{props.title}</h2>
        {props.works.length > 0 && <span className="related-count">{props.works.length}</span>}
        {(range.next || range.previous) && (
          <div className="rail-actions">
            <button
              type="button"
              className="ghost"
              disabled={!range.previous}
              aria-label={props.title + "上一组"}
              onClick={() => move(-1)}
            >
              <Icon name="prev" size={17} />
            </button>
            <button
              type="button"
              className="ghost"
              disabled={!range.next}
              aria-label={props.title + "下一组"}
              onClick={() => move(1)}
            >
              <Icon name="next" size={17} />
            </button>
          </div>
        )}
      </div>
      {props.works.length === 0 ? (
        <p className="muted">{props.empty}</p>
      ) : (
        <div ref={rail} className="work-related-rail" role="list" aria-label={props.title}>
          {props.works.map((item) => {
            const thumb = mediaUrl(item.image_url);
            return (
              <button
                key={item.id}
                type="button"
                className="work-related-card"
                role="listitem"
                onClick={() => props.onOpenWork(item.id)}
                title={item.title}
              >
                <div className="work-related-poster">
                  {thumb ? <CoverImage src={thumb} /> : <div className="poster-fallback" aria-hidden />}
                </div>
                <div className="work-related-meta">
                  {item.primary_code && <strong>{item.primary_code}</strong>}
                  <span>{item.title}</span>
                </div>
              </button>
            );
          })}
        </div>
      )}
    </section>
  );
}

function MetaRow(props: { label: string; children: ReactNode; empty?: boolean }) {
  return (
    <div className="work-page-meta-row">
      <dt>{props.label}</dt>
      <dd className={props.empty ? "meta-empty" : undefined}>{props.children}</dd>
    </div>
  );
}

function visibleIdentities(items: WorkDetail["identities"]) {
  const covered = new Set(
    items
      .filter((item) => item.kind !== "source_url" && item.source_url)
      .map((item) => `${item.provider}|${item.source_url}`),
  );
  return items.filter((item) => {
    if (item.kind !== "source_url") return true;
    const key = `${item.provider}|${item.source_url ?? item.value}`;
    return !covered.has(key);
  });
}

async function copyText(value: string, label: string, report?: (message: string) => void) {
  const ok = await copyToClipboard(value);
  report?.(ok ? `已复制${label}` : `复制${label}失败`);
}

export function WorkDetailView(props: {
  workId: string;
  busy: string | null;
  backLabel?: string;
  onBack: () => void;
  onCollect?: (title: string) => void;
  onFindOnline?: (query: string, alternative?: string) => void;
  onOpenWork: (workId: string) => void;
  onToggleWant?: (workId: string, wanted: boolean) => void | Promise<void>;
  onSave: (workId: string, payload: WorkUpdate) => Promise<void>;
  onLocks: (workId: string, locks: string[]) => Promise<void>;
  onPreferPoster: (workId: string, index: number) => Promise<void>;
  onDeleteMagnet: (workId: string, magnetId: string) => Promise<void>;
  onRefresh: (workId: string) => void;
  onDownload: (workId: string) => void;
  onSelectGenreTag?: (id: string, name?: string) => void;
  onSelectStudio?: (studio: string) => void;
  onSelectSeries?: (series: string) => void;
  onSelectYear?: (year: string) => void;
  onSelectCategory?: (category: string) => void;
  onOpenActor?: (name: string) => void;
  report?: (message: string) => void;
}) {
  const {
    detail,
    related,
    relatedLoading,
    relatedError,
    retryRelated,
    offlineTasks,
    setOfflineTasks,
    loadError,
    loading,
    reload,
  } = useWorkPage(props.workId);
  const [editOpen, setEditOpen] = useState(false);
  const editHeading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (editOpen) {
      editHeading.current?.focus({ preventScroll: true });
      editHeading.current?.scrollIntoView?.({ block: "center" });
    }
  }, [editOpen]);
  const [offlineMagnet, setOfflineMagnet] = useState<{ workId: string; id: string; name: string } | null>(
    null,
  );
  const [queueCard, setQueueCard] = useState<ChannelCard>();
  const [playerOpen, setPlayerOpen] = useState(false);
  const lastPosition = useMemo(
    () => (playerOpen ? undefined : workPositions().get(props.workId)),
    [props.workId, playerOpen],
  );
  const [playerSources, setPlayerSources] = useState<PlayerSource[]>([]);
  const [playerStart, setPlayerStart] = useState<number | null>(null);
  const [playerTitle, setPlayerTitle] = useState("");
  const playbackRequest = useRef<AbortController | null>(null);
  const [playerBusy, setPlayerBusy] = useState(false);
  const [samplesBusy, setSamplesBusy] = useState(false);
  const [titleMode, setTitleMode] = useState<LangMode>("translated");
  const [plotMode, setPlotMode] = useState<LangMode>("translated");
  const [coverIndex, setCoverIndex] = useState<number | null>(null);
  const [lightboxIndex, setLightboxIndex] = useState<number | null>(null);

  useEffect(() => {
    if (!playerOpen) return;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = previousOverflow;
    };
  }, [playerOpen]);

  useEffect(() => {
    setQueueCard(undefined);
    setPlayerOpen(false);
    setPlayerBusy(false);
    setPlayerSources([]);
    setTitleMode("translated");
    setPlotMode("translated");
    window.scrollTo(0, 0);
    return () => playbackRequest.current?.abort();
  }, [props.workId]);

  const work = detail;
  const [title, setTitle] = useState("");
  const [actors, setActors] = useState("");
  const [studio, setStudio] = useState("");
  const [series, setSeries] = useState("");
  const [tags, setTags] = useState("");
  const [plot, setPlot] = useState("");
  const [locks, setLocks] = useState<string[]>([]);
  const persistedLocks = useRef<string[]>([]);

  // Seed edit drafts from the loaded work. While the editor is open, keep
  // unsaved actress/title drafts across metadata refresh so a late reload
  // cannot wipe in-progress credits (javinizer-go idea; original UI).
  useEffect(() => {
    if (!work) return;
    const previousLocks = persistedLocks.current;
    const currentLocks = work.field_locks ?? [];
    persistedLocks.current = currentLocks;
    setLocks((draft) => (!editOpen || sameLocks(draft, previousLocks) ? currentLocks : draft));
    if (editOpen) {
      return;
    }
    setTitle(work.title);
    setActors(work.actors.join(", "));
    setStudio(work.studio ?? "");
    setSeries(work.series ?? "");
    setTags(work.tags.join(", "));
    setPlot(work.plot ?? "");
  }, [work, editOpen]);

  const posterUrl = useMemo(() => {
    if (!work) return null;
    return mediaUrl(work.image_url);
  }, [work]);

  const fanartUrl = useMemo(() => {
    if (!work?.fanart_url) return null;
    return appUrl(work.fanart_url);
  }, [work]);

  const runtimeLabel = formatRuntime(work?.runtime_seconds);

  const hasOriginalTitle = Boolean(
    work?.original_title && work.original_title.trim() && work.original_title !== work.title,
  );
  const hasOriginalPlot = Boolean(
    work?.original_plot && work.original_plot.trim() && work.original_plot !== (work.plot ?? ""),
  );

  const displayTitle = useMemo(() => {
    if (!work) return "";
    if (titleMode === "original" && hasOriginalTitle) return work.original_title ?? work.title;
    return work.title;
  }, [work, titleMode, hasOriginalTitle]);

  const displayPlot = useMemo(() => {
    if (!work) return null;
    if (plotMode === "original" && hasOriginalPlot) return work.original_plot ?? null;
    return work.plot ?? null;
  }, [work, plotMode, hasOriginalPlot]);

  const ratingLabel = useMemo(() => {
    if (!work) return null;
    const parts: string[] = [];
    if (work.rating_value != null) {
      parts.push(
        `★ ${work.rating_value}${work.rating_max != null ? `/${work.rating_max}` : ""}` +
          (work.rating_count != null ? ` · ${work.rating_count}` : ""),
      );
    }
    if (work.javranking?.score != null) {
      parts.push(
        `JR ${work.javranking.score}` + (work.javranking.rank != null ? ` · #${work.javranking.rank}` : ""),
      );
    }
    return parts.length ? parts.join(" · ") : null;
  }, [work]);

  const bestMagnetHash = useMemo(() => {
    const magnets = work?.magnets ?? [];
    if (magnets.length === 0) return null;
    return (
      [...magnets].sort((a, b) => {
        const score = (m: typeof a) =>
          (m.has_subtitle ? 4 : 0) + (m.hd ? 2 : 0) + Math.min((m.size_bytes ?? 0) / 1e12, 1);
        return score(b) - score(a);
      })[0]?.info_hash ?? null
    );
  }, [work?.magnets]);

  async function openVersions() {
    playbackRequest.current?.abort();
    const request = new AbortController();
    playbackRequest.current = request;
    setPlayerBusy(true);
    try {
      const result = await api.swipeFeed({ mode: "mixed", workId: props.workId }, request.signal);
      if (request.signal.aborted) return;
      if (result.items[0]) setQueueCard(result.items[0]);
      else props.report?.("暂无本地、网盘或已关联的在线来源，可从在线找片关联站点。");
    } catch {
      if (!request.signal.aborted) props.report?.("读取作品来源失败，请重试");
    } finally {
      if (!request.signal.aborted) setPlayerBusy(false);
    }
  }

  async function startOnlinePlayback(sample?: LocalTarget) {
    if (!work || work.id !== props.workId) return;
    playbackRequest.current?.abort();
    const request = new AbortController();
    playbackRequest.current = request;
    setPlayerBusy(true);
    try {
      const resolved = await api.workPlayResolve(work.id, request.signal, Boolean(sample));
      if (request.signal.aborted) return;
      if (sample) {
        const source = sampleSource(sample, resolved.sources);
        if (!source || sample.timestamp_seconds == null) {
          props.report?.("对应的本地文件或字幕已不可用，请重新定位");
          return;
        }
        setPlayerStart(sample.timestamp_seconds);
        setPlayerTitle(work.title);
        setPlayerSources([source]);
        setPlayerOpen(true);
        return;
      }
      const list = orderedSources(resolved);
      if (!list.length) {
        props.report?.("暂无可用片源，请检查本地文件、Emby 或已配置的播放来源");
        return;
      }
      setPlayerStart(null);
      setPlayerTitle(work.title || work.primary_code || "在线播放");
      setPlayerSources(list);
      setPlayerOpen(true);
      const failures = resolved.failures?.length ?? 0;
      const local = list.filter((item) => item.kind === "local").length;
      const cloud = list.filter((item) => item.kind === "cloud").length;
      const external = list.filter((item) => item.kind === "external_site").length;
      const vod = list.filter((item) => ["vod_m3u8", "vod", "m3u8"].includes(item.kind)).length;
      props.report?.(
        `片源 ${list.length}（本地 ${local} / 网盘 ${cloud} / 外站 ${external} / VOD ${vod}）` +
          (failures ? `，${failures} 路探测失败` : ""),
      );
    } catch (err) {
      if (!request.signal.aborted)
        props.report?.(`播放解析失败，${err instanceof Error ? err.message : String(err)}`);
    } finally {
      if (!request.signal.aborted) setPlayerBusy(false);
    }
  }

  function jumpTo(id: string) {
    const heading = document.getElementById(id);
    heading?.focus({ preventScroll: true });
    heading?.scrollIntoView?.({ block: "center" });
  }

  const backText = props.backLabel ?? "← 返回影片列表";

  if (loading && !work) {
    return (
      <section className="work-page">
        <div className="work-page-toolbar">
          <button type="button" className="ghost" onClick={props.onBack}>
            {backText}
          </button>
        </div>
        <p className="muted">正在加载作品详情…</p>
      </section>
    );
  }

  if (!work) {
    return (
      <section className="work-page">
        <div className="work-page-toolbar">
          <button type="button" className="ghost" onClick={props.onBack}>
            {backText}
          </button>
        </div>
        <div className="empty">
          <div>!</div>
          <h2>无法打开作品</h2>
          <p>{loadError ?? "作品不存在或已被删除"}</p>
          {loadError && (
            <button type="button" className="ghost" onClick={() => void reload(props.workId)}>
              重试作品详情
            </button>
          )}
        </div>
      </section>
    );
  }

  const covers = [...new Set([fanartUrl, posterUrl].filter((url): url is string => !!url))];
  const displayTags = work.display_tags ?? work.tags ?? [];
  const previews = sampleGallery(work);
  const currentWork = work;
  function displayTagAction(name: string): (() => void) | undefined {
    const ref = currentWork.tag_refs.find((tag) => tag.name === name);
    if (ref && props.onSelectGenreTag) return () => props.onSelectGenreTag?.(ref.id, name);
    if (name === currentWork.category && props.onSelectCategory) return () => props.onSelectCategory?.(name);
    if (name === currentWork.studio && props.onSelectStudio) return () => props.onSelectStudio?.(name);
    if (name === currentWork.series && props.onSelectSeries) return () => props.onSelectSeries?.(name);
    if (!currentWork.tag_refs.length && props.onSelectGenreTag)
      return () => props.onSelectGenreTag?.(name, name);
    return undefined;
  }

  return (
    <section className="work-page library-detail">
      <div className="work-page-toolbar">
        <button type="button" className="ghost work-page-back" onClick={props.onBack}>
          {backText}
        </button>
        <div className="work-page-toolbar-actions">
          <select
            aria-label="跳至作品详情章节"
            value=""
            onChange={(event) => jumpTo(event.currentTarget.value)}
          >
            <option value="">跳至章节…</option>
            <option value="work-plot">简介</option>
            <option value="work-samples">片段图片</option>
            <option value="work-reviews">精选评价</option>
            <option value="work-magnets">磁力链接</option>
            <option value="work-assets">关联资产</option>
            <option value="work-credits">制作与作品归属</option>
          </select>
          <ActionMenu label="管理作品" text="管理">
            <button
              type="button"
              className="secondary"
              disabled={props.busy === `work-${work.id}`}
              onClick={() => props.onRefresh(work.id)}
            >
              刷新元数据
            </button>
            <button
              type="button"
              className="ghost"
              disabled={props.busy === `artwork-${work.id}`}
              onClick={() => props.onDownload(work.id)}
            >
              缓存图片
            </button>
            <button
              type="button"
              className="ghost"
              disabled={samplesBusy}
              onClick={() => {
                void (async () => {
                  setSamplesBusy(true);
                  try {
                    const result = await api.generateWorkSamples(work.id);
                    await reload(work.id);
                    props.report?.(
                      `样本：网页 ${result.web_downloaded}，本地补帧 ${result.local_generated}，合计 ${result.sample_count}`,
                    );
                  } catch (error) {
                    props.report?.(
                      `生成样本帧失败：${error instanceof Error ? error.message : String(error)}`,
                    );
                  } finally {
                    setSamplesBusy(false);
                  }
                })();
              }}
            >
              {samplesBusy ? "生成样本帧中…" : "生成样本帧"}
            </button>
            <button
              type="button"
              aria-expanded={editOpen}
              className={editOpen ? "secondary" : "ghost"}
              onClick={() => setEditOpen((current) => !current)}
            >
              {editOpen ? "收起编辑" : "编辑"}
            </button>
          </ActionMenu>
        </div>
      </div>

      <div className="work-page-scroll">
        <header className="work-page-hero">
          {covers[0] && (
            <div className="detail-backdrop" aria-hidden="true">
              <img src={covers[0]} alt="" />
            </div>
          )}
          <div className="work-page-poster-wrap">
            {fanartUrl || posterUrl ? (
              <button
                type="button"
                className="work-page-cover"
                aria-label="放大查看封面"
                onClick={() => setCoverIndex(0)}
              >
                <CoverImage src={(fanartUrl || posterUrl)!} loading="eager" />
              </button>
            ) : (
              <div className="work-page-poster fallback" aria-hidden />
            )}
            {fanartUrl && posterUrl && fanartUrl !== posterUrl && (
              <button
                type="button"
                className="work-page-front"
                aria-label="放大查看正面封面"
                onClick={() => setCoverIndex(1)}
              >
                <CoverImage src={posterUrl} frontCrop loading="eager" />
              </button>
            )}
            {coverIndex !== null && (
              <Lightbox
                urls={covers}
                index={coverIndex}
                onIndex={setCoverIndex}
                onClose={() => setCoverIndex(null)}
              />
            )}
          </div>

          <div className="work-page-hero-meta">
            <div className="detail-title-line">
              {work.primary_code && (
                <button
                  type="button"
                  className="work-page-code-inline"
                  title="复制番号"
                  aria-label={`复制番号 ${work.primary_code}`}
                  onClick={() => void copyText(work.primary_code!, "番号", props.report)}
                >
                  {work.primary_code}
                  <Icon name="copy" size={14} />
                </button>
              )}
              <StatusBadges wantList={work.want_list} hasLocalMedia={work.has_local_media} inCatalog />
              {work.javranking?.compact_badge && (
                <a
                  className="javranking-badge compact"
                  href={work.javranking.detail_url}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {work.javranking.compact_badge}
                </a>
              )}
              <LangToggle
                mode={titleMode}
                onChange={setTitleMode}
                hasOriginal={hasOriginalTitle}
                label="标题语言"
              />
            </div>
            <h1 className="work-page-title">{displayTitle}</h1>
            <div className="detail-summary">
              {work.release_date &&
                (props.onSelectYear && work.release_date.length >= 4 ? (
                  <button
                    type="button"
                    title={`按年份「${work.release_date.slice(0, 4)}」筛选`}
                    onClick={() => props.onSelectYear?.(work.release_date!.slice(0, 4))}
                  >
                    {work.release_date}
                  </button>
                ) : (
                  <span>{work.release_date}</span>
                ))}
              {runtimeLabel && (
                <span>
                  <Icon name="time" size={15} />
                  {runtimeLabel}
                </span>
              )}
              {ratingLabel && <span className="detail-rating">{ratingLabel}</span>}
            </div>
            <div className="detail-actions">
              <button
                type="button"
                className="detail-play"
                disabled={playerBusy}
                onClick={() => void startOnlinePlayback()}
              >
                <Icon name="play" filled />
                {playerBusy
                  ? "查找片源中…"
                  : lastPosition
                    ? `继续播放 · ${playbackTime(lastPosition.seconds)}`
                    : "播放"}
              </button>
              <button type="button" className="ghost" disabled={playerBusy} onClick={openVersions}>
                全部来源
              </button>
              {props.onFindOnline && (work.primary_code || work.title) && (
                <button
                  type="button"
                  className="ghost"
                  title="使用番号或片名搜索在线站点"
                  onClick={() => props.onFindOnline?.(work.primary_code || work.title, work.title)}
                >
                  <Icon name="search" />
                  在线找片
                </button>
              )}
              {props.onToggleWant && (
                <button
                  type="button"
                  className="ghost detail-want"
                  aria-pressed={work.want_list}
                  disabled={props.busy === `want-${work.id}`}
                  onClick={() => void props.onToggleWant?.(work.id, !work.want_list)}
                >
                  <Icon name="book" filled={work.want_list} />
                  {work.want_list ? "取消想看" : "想看"}
                </button>
              )}
            </div>
            <div className="work-resources" aria-label="作品资源">
              <button type="button" className="ghost" onClick={() => jumpTo("work-assets")}>
                本地文件 {work.assets.length}
              </button>
              {offlineTasks.some((t) => t.strm_path && ["done", "completed"].includes(t.status)) && (
                <button type="button" className="ghost" onClick={() => jumpTo("work-offline")}>
                  已导出 STRM
                </button>
              )}
              <button type="button" className="ghost" onClick={() => jumpTo("work-magnets")}>
                磁力 {work.magnets.length}
              </button>
              {offlineTasks.length > 0 && (
                <button type="button" className="ghost" onClick={() => jumpTo("work-offline")}>
                  离线任务 {offlineTasks.length}
                </button>
              )}
              {props.onCollect && (
                <button
                  type="button"
                  className="ghost"
                  onClick={() =>
                    props.onCollect?.([work.primary_code, work.title].filter(Boolean).join(" · "))
                  }
                >
                  添加资源
                </button>
              )}
            </div>
            <dl className="work-page-meta-table work-page-meta-table--labeled">
              <MetaRow label="演职员">
                <CatalogWorkCredits workId={work.id} fallback={work.actors} onOpen={props.onOpenActor} />
              </MetaRow>

              <MetaRow label="导演" empty={work.directors.length === 0}>
                {work.directors.length > 0 ? work.directors.join("、") : "—"}
              </MetaRow>

              <MetaRow label="片商" empty={!work.studio && !work.label}>
                {work.studio ? (
                  props.onSelectStudio ? (
                    <button
                      type="button"
                      className="display-tag-chip"
                      title={`按片商「${work.studio}」筛选`}
                      onClick={() => props.onSelectStudio?.(work.studio!)}
                    >
                      {work.studio}
                    </button>
                  ) : (
                    work.studio
                  )
                ) : (
                  "—"
                )}
                {work.label && work.label !== work.studio ? (
                  <span className="muted-hint"> · 厂牌 {work.label}</span>
                ) : null}
              </MetaRow>

              <MetaRow label="系列" empty={!work.series}>
                {work.series ? (
                  props.onSelectSeries ? (
                    <button
                      type="button"
                      className="display-tag-chip"
                      title={`按系列「${work.series}」筛选`}
                      onClick={() => props.onSelectSeries?.(work.series!)}
                    >
                      {work.series}
                    </button>
                  ) : (
                    work.series
                  )
                ) : (
                  "—"
                )}
              </MetaRow>

              <MetaRow label="分类" empty={!work.category}>
                {work.category ? (
                  props.onSelectCategory ? (
                    <button
                      type="button"
                      className="display-tag-chip"
                      title={`按分类「${mediaCategoryNames[work.category]}」筛选`}
                      onClick={() => props.onSelectCategory?.(work.category)}
                    >
                      {mediaCategoryNames[work.category]}
                    </button>
                  ) : (
                    <span className="pill">{mediaCategoryNames[work.category]}</span>
                  )
                ) : (
                  "—"
                )}
              </MetaRow>

              <MetaRow label="标签" empty={displayTags.length === 0}>
                {displayTags.length === 0 ? (
                  "—"
                ) : (
                  <div className="tags display-tags" aria-label="作品标签">
                    {displayTags.map((tag) => {
                      const action = displayTagAction(tag);
                      return action ? (
                        <button
                          key={tag}
                          type="button"
                          className="display-tag-chip"
                          onClick={action}
                          title={`按「${tag}」筛选影片`}
                        >
                          {tag}
                        </button>
                      ) : (
                        <span key={tag}>{tag}</span>
                      );
                    })}
                  </div>
                )}
              </MetaRow>
            </dl>

            {work.javranking && (work.javranking.honors ?? []).length > 0 && (
              <section className="javranking-honors">
                <div className="javranking-honors-head">
                  <h3>荣誉徽章</h3>
                </div>
                <div className="tags javranking-badges">
                  {(work.javranking.honors ?? []).map((honor) => (
                    <a
                      key={`${honor.slug}-${honor.position}`}
                      className="javranking-badge"
                      href={honor.url || work.javranking?.detail_url || "#"}
                      target="_blank"
                      rel="noopener noreferrer"
                      title={honor.source ? `${honor.label} · ${honor.source}` : honor.label}
                    >
                      {honor.label}
                    </a>
                  ))}
                </div>
              </section>
            )}
          </div>
        </header>

        <div className="work-page-body">
          <section className="work-page-section plot-bilingual">
            <div className="section-head-row">
              <h2 id="work-plot" tabIndex={-1}>
                简介
              </h2>
              <LangToggle
                mode={plotMode}
                onChange={setPlotMode}
                hasOriginal={hasOriginalPlot}
                label="简介语言"
              />
            </div>
            <div className="work-page-plot">
              {displayPlot ? (
                <p>{displayPlot}</p>
              ) : (
                <p className="muted">{plotMode === "original" ? "暂无原文简介" : "暂无简介译文"}</p>
              )}
              {hasOriginalPlot && (
                <p className="muted-hint plot-lang-hint">
                  当前显示{plotMode === "original" ? "原文" : "译文"}
                  {plotMode === "translated"
                    ? ` · 来源 ${sourceOf(work, "plot")}`
                    : ` · 来源 ${sourceOf(work, "original_plot")}`}
                </p>
              )}
            </div>
          </section>

          <ClassificationDetails key={work.id} work={work} />
          <WorkVersions key={"versions-" + work.id} workId={work.id} onOpenWork={props.onOpenWork} />
          {work.has_local_media && (
            <DialogueSearch
              key={work.id}
              workId={work.id}
              playerBusy={playerBusy}
              play={startOnlinePlayback}
            />
          )}
          <section className="work-page-section sample-gallery">
            <h2 id="work-samples" tabIndex={-1}>
              片段图片 {previews.length > 0 ? `(${previews.length})` : ""}
            </h2>
            {previews.length === 0 ? (
              <p className="muted">暂无样本帧。可在「管理」中生成样本帧。</p>
            ) : (
              <div className="sample-grid work-page-sample-grid">
                {previews.map((sample, index) => (
                  <div key={sample.sample_id ?? `${sample.url}-${index}`}>
                    <a
                      href={appUrl(sample.url) ?? sample.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="sample-thumb"
                      aria-label={`查看样本图 ${index + 1}`}
                      onClick={(event) => {
                        if (event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) return;
                        event.preventDefault();
                        setLightboxIndex(index);
                      }}
                    >
                      <img
                        src={appUrl(sample.url) ?? sample.url}
                        alt={`样本图 ${index + 1}`}
                        loading="lazy"
                        decoding="async"
                      />
                    </a>
                    {canPlaySample(sample) && sample.timestamp_seconds != null && (
                      <button
                        className="ghost"
                        type="button"
                        disabled={playerBusy}
                        onClick={() => void startOnlinePlayback(sample)}
                      >
                        <Icon name="play" />从 {playbackTime(sample.timestamp_seconds)} 播放
                      </button>
                    )}
                  </div>
                ))}
              </div>
            )}
            {lightboxIndex != null && (
              <Lightbox
                urls={previews.map(({ url }) => appUrl(url) ?? url)}
                index={lightboxIndex}
                onIndex={setLightboxIndex}
                onClose={() => setLightboxIndex(null)}
              />
            )}
          </section>

          <section className="work-page-section review-highlights">
            <h2 id="work-reviews" tabIndex={-1}>
              精选评价 {(work.reviews ?? []).length > 0 ? `(${(work.reviews ?? []).length})` : ""}
            </h2>
            {(work.reviews ?? []).length === 0 ? (
              <p className="muted">暂无短评摘录</p>
            ) : (
              <ul className="review-list">
                {(work.reviews ?? []).map((item, index) => (
                  <li key={`${String(item.provider)}-${index}`}>
                    <p>{String(item.text ?? "")}</p>
                    <small className="muted">
                      {[item.provider, item.author, item.score != null ? `★ ${item.score}` : undefined]
                        .filter((value): value is string | number => value != null && value !== "")
                        .map(String)
                        .join(" · ")}
                    </small>
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section className="work-page-section magnet-panel">
            <div className="magnet-panel-head">
              <h2 id="work-magnets" tabIndex={-1}>
                磁力链接 ({(work.magnets ?? []).length})
              </h2>
              <button
                type="button"
                className="secondary"
                onClick={() => {
                  void (async () => {
                    try {
                      const url = await api.workEmbyLink(work.id);
                      if (url) window.open(url, "_blank", "noopener,noreferrer");
                      else props.report?.("无法打开：尚未配置 Emby/Jellyfin 地址");
                    } catch (error) {
                      props.report?.(
                        `读取 Emby 链接失败：${error instanceof Error ? error.message : String(error)}`,
                      );
                    }
                  })();
                }}
              >
                打开 Emby
              </button>
              <button
                type="button"
                className="secondary"
                disabled={playerBusy}
                onClick={() => void startOnlinePlayback()}
              >
                {playerBusy ? "解析中…" : "在线播放"}
              </button>
            </div>
            {(work.magnets ?? []).length === 0 ? (
              <p className="muted">暂无已保存磁力。可在「发现 → 榜单」搜索番号，勾选磁力后保存。</p>
            ) : (
              <div className="magnet-list">
                {(work.magnets ?? []).map((magnet) => {
                  const offline = offlineTasks.find(
                    (task) =>
                      task.magnet_id === magnet.id ||
                      (task.info_hash &&
                        magnet.info_hash &&
                        task.info_hash.toLowerCase() === magnet.info_hash.toLowerCase()),
                  );
                  const submitted = offline && ["running", "done", "completed"].includes(offline.status);
                  return (
                    <div className="magnet-row" key={magnet.id}>
                      <span>
                        {(magnet.name || magnet.info_hash.slice(0, 12)) +
                          (magnet.has_subtitle ? " · 字幕" : "") +
                          (magnet.hd ? " · HD" : "") +
                          (magnet.size_bytes ? ` · ${(magnet.size_bytes / 1024 ** 3).toFixed(2)} GiB` : "") +
                          (bestMagnetHash && magnet.info_hash === bestMagnetHash ? " · 推荐" : "")}
                      </span>
                      <small className="muted">{magnet.provider}</small>
                      {offline && (
                        <span
                          className={`offline-chip status-${offline.status}`}
                          title={offline.error ?? offlineDirectoryLabel(offline)}
                        >
                          {offlineTaskLabel(offline)}
                        </span>
                      )}
                      <button
                        type="button"
                        className="ghost"
                        onClick={() => void copyText(magnet.uri, "磁力链接", props.report)}
                      >
                        复制
                      </button>
                      <button
                        type="button"
                        className="secondary"
                        disabled={Boolean(submitted)}
                        onClick={() =>
                          setOfflineMagnet({
                            workId: work.id,
                            id: magnet.id,
                            name: magnet.name || work.title,
                          })
                        }
                      >
                        {submitted ? "已提交" : "离线下载"}
                      </button>
                      <button
                        type="button"
                        className="ghost"
                        disabled={props.busy === `magnet-del-${magnet.id}`}
                        onClick={() => {
                          void (async () => {
                            await props.onDeleteMagnet(work.id, magnet.id);
                            await reload(work.id);
                          })();
                        }}
                      >
                        移除
                      </button>
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          {offlineMagnet?.workId === work.id && (
            <OfflineDownloadDialog
              name={offlineMagnet.name}
              onClose={() => setOfflineMagnet(null)}
              submit={async (directory_id) => {
                const task = await api.submitWorkOffline(work.id, {
                  magnet_id: offlineMagnet.id,
                  directory_id,
                });
                setOfflineTasks((current) => [
                  task,
                  ...current.filter((item) => item.id !== task.id && item.info_hash !== task.info_hash),
                ]);
                props.report?.(`${offlineTaskLabel(task)} · ${offlineDirectoryLabel(task)}`);
              }}
            />
          )}

          {offlineTasks.length > 0 && (
            <section className="work-page-section work-offline-strip">
              <div className="work-related-head">
                <h2 id="work-offline" tabIndex={-1}>
                  离线任务
                </h2>
                <span className="muted">{offlineTasks.length}</span>
              </div>
              <div className="magnet-list">
                {offlineTasks.slice(0, 8).map((task) => (
                  <div className="magnet-row" key={task.id}>
                    <span>{task.remote_name || task.info_hash.slice(0, 16)}</span>
                    <small className="muted">
                      {offlineTaskLabel(task)} · {offlineDirectoryLabel(task)}
                    </small>
                    {task.strm_path && <small className="muted">STRM: {task.strm_path}</small>}
                    {task.error && <small className="danger-text">{task.error}</small>}
                  </div>
                ))}
              </div>
            </section>
          )}

          {relatedLoading ? (
            <section className="work-page-section related-loading" role="status" aria-busy="true">
              <h2>正在查找关联作品…</h2>
              <div aria-hidden="true">
                <i />
                <i />
                <i />
                <i />
              </div>
            </section>
          ) : relatedError ? (
            <div className="work-page-section related-error" role="alert">
              <span>暂时无法读取关联作品</span>
              <button type="button" className="ghost" onClick={() => void retryRelated()}>
                重新加载关联作品
              </button>
            </div>
          ) : (
            <>
              <RelatedStrip
                title="同演员作品"
                empty="库中暂无其他同演员作品"
                works={related.by_actor}
                onOpenWork={props.onOpenWork}
              />
              <RelatedStrip
                title="同类型作品"
                empty="库中暂无其他同类型作品"
                works={related.by_tag}
                onOpenWork={props.onOpenWork}
              />
            </>
          )}

          {editOpen && (
            <section className="work-page-section work-page-edit">
              <h2 ref={editHeading} tabIndex={-1}>
                编辑字段
              </h2>
              <label>
                <span>
                  标题 <small>来源 {sourceOf(work, "title")}</small>
                </span>
                <input value={title} onChange={(event) => setTitle(event.target.value)} />
              </label>
              <label>
                <span>
                  演员 <small>来源 {sourceOf(work, "actors")}</small>
                </span>
                <input
                  value={actors}
                  onChange={(event) => setActors(event.target.value)}
                  placeholder="逗号分隔"
                />
              </label>
              <label>
                <span>
                  片商 <small>来源 {sourceOf(work, "studio")}</small>
                </span>
                <input value={studio} onChange={(event) => setStudio(event.target.value)} />
              </label>
              <label>
                <span>
                  系列 <small>来源 {sourceOf(work, "series")}</small>
                </span>
                <input value={series} onChange={(event) => setSeries(event.target.value)} />
              </label>
              <label>
                <span>
                  标签 <small>来源 {sourceOf(work, "tags")}</small>
                </span>
                <input
                  value={tags}
                  onChange={(event) => setTags(event.target.value)}
                  placeholder="逗号分隔"
                />
              </label>
              <label>
                <span>
                  剧情 · 译文 <small>来源 {sourceOf(work, "plot")}</small>
                </span>
                <textarea value={plot} onChange={(event) => setPlot(event.target.value)} rows={5} />
              </label>
              <div className="lock-grid">
                <strong>字段锁</strong>
                <small>锁定后刷新/再刮削不会覆盖该字段</small>
                {EDITABLE_LOCK_FIELDS.map((field) => (
                  <label key={field} className="check-line">
                    <input
                      type="checkbox"
                      checked={locks.includes(field)}
                      onChange={(event) => {
                        setLocks((current) =>
                          event.target.checked
                            ? [...current, field]
                            : current.filter((item) => item !== field),
                        );
                      }}
                    />
                    {field}
                  </label>
                ))}
              </div>
              <div className="work-detail-actions">
                <button
                  type="button"
                  disabled={props.busy === `edit-${work.id}` || props.busy === `locks-${work.id}`}
                  onClick={() => {
                    void (async () => {
                      const locksChanged = !sameLocks(locks, work.field_locks ?? []);
                      await props.onSave(work.id, {
                        title,
                        actors: actors
                          .split(/[,，]/)
                          .map((item) => item.trim())
                          .filter(Boolean),
                        studio: studio.trim() || null,
                        series: series.trim() || null,
                        tags: tags
                          .split(/[,，]/)
                          .map((item) => item.trim())
                          .filter(Boolean),
                        plot: plot.trim() || null,
                        field_locks: locksChanged ? locks : undefined,
                      });
                    })();
                  }}
                >
                  保存到 Work
                </button>
                <button
                  type="button"
                  className="secondary"
                  disabled={props.busy === `locks-${work.id}` || props.busy === `edit-${work.id}`}
                  onClick={() => {
                    void (async () => {
                      await props.onLocks(work.id, locks);
                      await reload(work.id);
                    })();
                  }}
                >
                  保存锁
                </button>
              </div>

              <h3>缓存海报</h3>
              <div className="poster-pick">
                {work.artwork.map((item, index) => {
                  const local = typeof item.local_path === "string" ? item.local_path : null;
                  const preferred = item.preferred === true;
                  return (
                    <button
                      key={`${index}-${String(item.url ?? local ?? index)}`}
                      type="button"
                      className={preferred ? "secondary" : "ghost"}
                      disabled={!local || props.busy === `poster-${work.id}`}
                      onClick={() => {
                        void (async () => {
                          await props.onPreferPoster(work.id, index);
                          await reload(work.id);
                        })();
                      }}
                    >
                      {preferred ? "当前海报" : local ? `选用 #${index + 1}` : `无缓存 #${index + 1}`}
                    </button>
                  );
                })}
                {work.artwork.length === 0 && <p className="muted">暂无图片条目</p>}
              </div>
            </section>
          )}

          <section className="work-page-section work-page-aux">
            <h2 id="work-assets" tabIndex={-1}>
              关联资产 ({work.assets.length})
            </h2>
            {work.assets.length === 0 ? (
              <p className="muted">暂无本地媒体文件</p>
            ) : (
              <ul className="asset-list">
                {work.assets.map((asset) => (
                  <li key={asset.id}>
                    <code>{asset.path}</code>
                    <span>{asset.state}</span>
                    {/\.(mp4|m4v|webm)$/i.test(asset.path) && asset.state !== "ignored" && (
                      <button
                        type="button"
                        className="ghost"
                        disabled={samplesBusy}
                        title="仅从这个文件补足 5 张定位截图，不下载网页图片"
                        onClick={async () => {
                          setSamplesBusy(true);
                          try {
                            const result = await api.generateWorkSamples(work.id, 5, asset.id);
                            await reload(work.id);
                            props.report?.(
                              result.errors[0] ??
                                (result.local_generated
                                  ? "已生成 " + result.local_generated + " 张本地截图"
                                  : "这个文件已有足够的截图"),
                            );
                          } catch (error) {
                            props.report?.(error instanceof Error ? error.message : "生成截图失败");
                          } finally {
                            setSamplesBusy(false);
                          }
                        }}
                      >
                        从此文件补帧
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section className="work-page-section work-page-aux">
            <h2 id="work-credits" tabIndex={-1}>
              制作与作品归属
            </h2>
            <dl>
              <MetaRow
                label="机构署名"
                empty={!(work.collections ?? []).some((item) => item.kind !== "series")}
              >
                {(work.collections ?? [])
                  .filter((item) => item.kind !== "series")
                  .map((item) => (
                    <span key={item.id}>
                      {
                        (
                          {
                            organization: "片商 / 公司",
                            studio: "制作方",
                            label: "厂牌",
                            platform: "发布平台",
                          } as Record<string, string>
                        )[item.kind]
                      }{" "}
                      · {item.name}{" "}
                    </span>
                  ))}
              </MetaRow>
              <MetaRow
                label="所属系列"
                empty={!(work.collections ?? []).some((item) => item.kind === "series")}
              >
                {(work.collections ?? [])
                  .filter((item) => item.kind === "series")
                  .map((item) => (
                    <span key={item.id}>{item.name} </span>
                  ))}
              </MetaRow>
            </dl>
          </section>

          <section className="work-page-section work-page-aux">
            <h2>资料站 / 身份</h2>
            {work.identities.length === 0 ? (
              <p className="muted">暂无外部身份</p>
            ) : (
              <ul className="identity-chip-list">
                {visibleIdentities(work.identities).map((identity) => {
                  const href =
                    identity.source_url && /^https?:/i.test(identity.source_url) ? identity.source_url : null;
                  return (
                    <li
                      key={`${identity.provider}-${identity.kind}-${identity.value}`}
                      className="identity-chip"
                    >
                      <span className="identity-chip-provider">{identity.provider}</span>
                      {href ? (
                        <a href={href} target="_blank" rel="noopener noreferrer" title={href}>
                          {identity.value}
                        </a>
                      ) : (
                        <span className="identity-chip-value">{identity.value}</span>
                      )}
                      <button
                        type="button"
                        className="ghost"
                        title="复制"
                        onClick={() => void copyText(identity.value, identity.provider, props.report)}
                      >
                        复制
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </section>
        </div>
      </div>
      {queueCard && (
        <Suspense fallback={<span role="status">载入来源…</span>}>
          <WorkSources start={queueCard} close={() => setQueueCard(undefined)} />
        </Suspense>
      )}
      {playerOpen && playerSources.length > 0 ? (
        <div
          className="in-app-player-portal"
          role="dialog"
          aria-modal="true"
          aria-label="在线播放"
          onClick={(event) => {
            if (event.target === event.currentTarget) {
              setPlayerOpen(false);
              setPlayerSources([]);
            }
          }}
        >
          <InAppPlayer
            playbackKey={`work:${props.workId}`}
            title={playerTitle}
            sources={playerSources}
            initialPosition={playerStart}
            onRefreshSource={
              playerStart != null
                ? undefined
                : async (source, signal) => {
                    const result = await api.workPlayResolve(props.workId, signal);
                    return (
                      result.sources.find(
                        (candidate) =>
                          candidate.source_id === source.source_id &&
                          candidate.version_id === source.version_id,
                      ) ?? null
                    );
                  }
            }
            onClose={() => {
              setPlayerOpen(false);
              setPlayerSources([]);
            }}
            onReport={props.report}
          />
        </div>
      ) : null}
    </section>
  );
}

const WorkSources = lazy(() => import("./FindView").then((m) => ({ default: m.StationPanel })));
