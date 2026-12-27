import { orderedSources } from "../lib/playbackSources";
import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { invalidateCatalogReturn } from "../lib/catalogFilters";
import {
  appendCatalogItems,
  InvalidCatalogCursor,
  queryCatalog,
  type CatalogCard,
  type CatalogPage,
} from "../lib/catalogQuery";
import { InAppPlayer, type PlayerSource } from "../components/InAppPlayer";
import type { CatalogFeedStart } from "./UnifiedCatalogView";

type Props = {
  initial: CatalogFeedStart;
  onState: (state: CatalogFeedStart) => void;
  onClose: () => void;
  onOpenWork: (id: string) => void;
};
export function CatalogFeedView({ initial, onState, onClose, onOpenWork }: Props) {
  const [items, setItems] = useState(initial.items);
  const [cursor, setCursor] = useState(initial.nextCursor);
  const [index, setIndex] = useState(initial.index ?? 0);
  const currentIndex = useRef(index);
  const [error, setError] = useState("");
  const [loadingMore, setLoadingMore] = useState(false);
  const pageRequest = useRef<AbortController | null>(null);
  useEffect(() => () => pageRequest.current?.abort(), []);
  const touchStart = useRef<number | null>(null);
  const lastGesture = useRef(0);
  const current = items[index];
  function move(delta: number) {
    const next = index + delta;
    if (next < 0 || next >= items.length) return;
    setIndex(next);
    currentIndex.current = next;
    onState({ ...initial, items, nextCursor: cursor, index: next });
  }
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
      const target = event.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable)
      ) {
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
      } else if (event.key === "ArrowDown" || event.key === "ArrowRight" || event.key === "j") {
        event.preventDefault();
        move(1);
      } else if (event.key === "ArrowUp" || event.key === "ArrowLeft" || event.key === "k") {
        event.preventDefault();
        move(-1);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });
  async function more() {
    if (!cursor || pageRequest.current) return;
    setLoadingMore(true);
    setError("");
    const controller = new AbortController();
    pageRequest.current = controller;
    try {
      const page = await queryCatalog<CatalogPage>(
        "works/query",
        { ...initial.filters, cursor },
        controller.signal,
      );
      if (controller.signal.aborted) return;
      const next = appendCatalogItems(items, page.items);
      setItems(next);
      setCursor(page.next_cursor);
      onState({ ...initial, items: next, nextCursor: page.next_cursor, index: currentIndex.current });
    } catch (e) {
      if (controller.signal.aborted) return;
      if (e instanceof InvalidCatalogCursor) {
        invalidateCatalogReturn();
        setCursor(null);
        onState({ ...initial, items, nextCursor: null, index: currentIndex.current });
        setError(e.message + "请返回筛选结果重新加载。");
      } else setError(String(e));
    } finally {
      pageRequest.current = null;
      if (!controller.signal.aborted) setLoadingMore(false);
    }
  }
  return (
    <section
      className="panel-section catalog-feed"
      onTouchStart={(e) => {
        touchStart.current = e.touches[0]?.clientY ?? null;
      }}
      onTouchEnd={(e) => {
        const end = e.changedTouches[0]?.clientY;
        if (touchStart.current !== null && end !== undefined && Math.abs(end - touchStart.current) > 70) {
          const target = e.target as HTMLElement;
          if (!target.closest("button,input,select,textarea")) move(end < touchStart.current ? 1 : -1);
        }
        touchStart.current = null;
      }}
      onWheel={(e) => {
        const target = e.target as HTMLElement;
        if (
          e.ctrlKey ||
          e.metaKey ||
          e.defaultPrevented ||
          target.closest("button,input,select,textarea") ||
          Math.abs(e.deltaY) < 35 ||
          Date.now() - lastGesture.current < 700
        )
          return;
        lastGesture.current = Date.now();
        move(e.deltaY > 0 ? 1 : -1);
      }}
    >
      <header>
        <button type="button" className="ghost" onClick={onClose}>
          ← 返回筛选结果
        </button>
        <span className="muted">
          {index + 1} / {items.length}
        </span>
      </header>
      {current && (
        <>
          <div className="catalog-feed-title-row">
            <div>
              <h1>{current.title}</h1>
              <p className="muted">
                {[current.code, current.year ?? "年份待补", current.actors.join(" / ")]
                  .filter(Boolean)
                  .join(" · ")}
              </p>
            </div>
            <button type="button" className="secondary" onClick={() => onOpenWork(current.id)}>
              作品详情
            </button>
          </div>
          <FeedPlayer key={current.id} work={current} onClose={onClose} />
        </>
      )}
      {error && <p role="alert">{error}</p>}
      <footer>
        <button type="button" className="ghost" disabled={index === 0} onClick={() => move(-1)}>
          上一部
        </button>
        <button type="button" className="ghost" disabled={index >= items.length - 1} onClick={() => move(1)}>
          下一部
        </button>
        {cursor && (
          <button type="button" className="secondary" disabled={loadingMore} onClick={() => void more()}>
            {loadingMore ? "正在追加…" : "继续加载同一筛选"}
          </button>
        )}
      </footer>
    </section>
  );
}

// Keep the resolved sources and playback key in the same per-work lifetime.
function FeedPlayer({ work, onClose }: { work: CatalogCard; onClose: () => void }) {
  const [sources, setSources] = useState<PlayerSource[] | null>(null);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [message, setMessage] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    api
      .workPlayResolve(work.id, controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setSources(orderedSources(result));
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(String(e));
      });
    return () => controller.abort();
  }, [work.id, retry]);
  if (error)
    return (
      <p role="alert">
        {error}{" "}
        <button
          type="button"
          className="ghost"
          onClick={() => {
            setError("");
            setRetry((value) => value + 1);
          }}
        >
          重试播放来源
        </button>
      </p>
    );
  if (!sources) return <p role="status">正在读取播放来源…</p>;
  if (!sources.length) return <p className="muted">暂无已配置的播放来源，可查看作品详情。</p>;
  return (
    <>
      <InAppPlayer
        title={work.title}
        playbackKey={"work:" + work.id}
        sources={sources}
        onRefreshSource={async (source, signal) => {
          const result = await api.workPlayResolve(work.id, signal);
          return (
            result.sources.find(
              (item) => item.source_id === source.source_id && item.version_id === source.version_id,
            ) ?? null
          );
        }}
        onClose={onClose}
        onReport={setMessage}
      />
      {message && <p role="alert">{message}</p>}
    </>
  );
}
