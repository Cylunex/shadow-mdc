import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { playbackTime } from "../components/playbackProgress";
import type { LocalTarget } from "../lib/samplePlayback";

type Page = Awaited<ReturnType<typeof api.searchDialogue>>;

export function DialogueSearch({
  workId,
  playerBusy,
  play,
}: {
  workId: string;
  playerBusy: boolean;
  play: (target: LocalTarget) => void;
}) {
  const [query, setQuery] = useState("");
  const [result, setResult] = useState<Page>();
  const [status, setStatus] = useState("");
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);

  async function search() {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setResult(undefined);
    setStatus("正在查找本片的本地字幕…");
    try {
      const page = await api.searchDialogue(workId, query.trim(), controller.signal);
      if (controller.signal.aborted) return;
      setResult(page);
      setStatus(
        page.partial
          ? "仅显示部分结果，部分轨道无法读取或超出检索上限"
          : page.hits.length
            ? `找到 ${page.hits.length} 处`
            : "可用的本地字幕中没有匹配台词",
      );
    } catch {
      if (!controller.signal.aborted) setStatus("无法读取本地字幕，请重试");
    }
  }

  return (
    <section className="work-page-section">
      <h2>查找本片台词</h2>
      <form
        className="discover-toolbar wrap"
        onSubmit={(event) => {
          event.preventDefault();
          if (query.trim()) void search();
        }}
      >
        <input
          type="search"
          aria-label="本片台词"
          maxLength={200}
          value={query}
          placeholder="搜索本地 SRT 或 VTT 字幕"
          onChange={(event) => {
            pending.current?.abort();
            setQuery(event.target.value);
            setStatus("");
            setResult(undefined);
          }}
        />
        <button className="secondary" disabled={!query.trim()}>
          查找
        </button>
      </form>
      <span role="status" className="muted">
        {status}
      </span>
      {result?.hits.map((hit, index) => (
        <button
          key={index}
          type="button"
          className="ghost"
          disabled={playerBusy}
          onClick={() => play({ ...hit, timestamp_seconds: hit.start_ms / 1000 })}
        >
          {playbackTime(hit.start_ms / 1000)} · {hit.label} · {hit.excerpt}
        </button>
      ))}
    </section>
  );
}
