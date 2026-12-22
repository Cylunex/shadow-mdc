import { useEffect, useRef, useState, type ReactNode } from "react";
import { InAppPlayer, type PlayerSource } from "../components/InAppPlayer";
import { mostRecentVersion } from "../components/playbackProgress";
import type { TvBoxEpisode } from "./tvboxApi";

export function TvBoxPlayer({
  episodes, savedId, savedAt, title, subtitle, poster, playbackKey, article, loading, problem, retry,
  resolve, favorite, onFavorite, onBack, onPlay, children,
}: {
  episodes: TvBoxEpisode[]; savedId?: string; savedAt?: number; title: string; subtitle?: string; poster: ReactNode;
  playbackKey?: string; article?: boolean; loading: boolean; problem?: Error | null; retry: () => void;
  resolve: (episode: TvBoxEpisode, signal: AbortSignal, refresh?: boolean) => Promise<PlayerSource[]>;
  favorite?: boolean; onFavorite?: () => void; onBack: () => void; onPlay?: (episode: TvBoxEpisode) => void;
  children?: ReactNode;
}) {
  const [line, setLine] = useState<string>();
  const [playing, setPlaying] = useState<{ episode: TvBoxEpisode; sources: PlayerSource[] }>();
  const [autoNext, setAutoNext] = useState(true);
  const [error, setError] = useState("");
  const [pending, setPending] = useState<string>();
  const controller = useRef<AbortController | undefined>(undefined);
  useEffect(() => () => controller.current?.abort(), []);
  const lines = [...new Set(episodes.map((episode) => episode.line))];
  const history = episodes.find(ep => ep.id === savedId);
  const resumeId = playing ? undefined : mostRecentVersion(playbackKey, episodes.map(ep => ep.id), history && savedAt);
  const saved = episodes.find(ep => ep.id === resumeId) ?? history;
  const chosenLine = line !== undefined && lines.includes(line) ? line : saved?.line ?? lines[0] ?? "";
  const selected = episodes.filter((episode) => episode.line === chosenLine);
  const queue = playing ? episodes.filter((episode) => episode.line === playing.episode.line) : [];
  const index = queue.findIndex((episode) => episode.id === playing?.episode.id);

  function cancelPending() {
    controller.current?.abort();
    controller.current = undefined;
    setPending(undefined);
    setError("");
  }

  async function play(episode: TvBoxEpisode | undefined) {
    if (!episode) return;
    controller.current?.abort();
    const request = new AbortController();
    controller.current = request;
    setPending(episode.id);
    setError("");
    setLine(episode.line);
    try {
      const sources = await resolve(episode, request.signal);
      if (!request.signal.aborted) setPlaying({ episode, sources });
    } catch (problem) {
      if (!request.signal.aborted) setError(problem instanceof Error ? problem.message : "线路暂时无法播放");
    } finally {
      if (controller.current === request) {
        controller.current = undefined;
        setPending(undefined);
      }
    }
  }

  return <section className="tvbox-detail">
    <div className="tvbox-actions"><button type="button" className="ghost" onClick={onBack}>‹ 返回目录</button>
      {onFavorite && <button type="button" className="ghost" aria-pressed={favorite} onClick={onFavorite}>
        {favorite ? "取消收藏" : "收藏"}</button>}</div>
    <header><h1>{title}</h1>
      <p className="muted">{subtitle}</p></header>
    <div className={lines.length && !article ? "tvbox-watch-layout" : "tvbox-watch-main"}>
      <div className="tvbox-watch-main">
        {playing ? <div className="tvbox-screen">
          <InAppPlayer title={`${title} · ${playing.episode.title}`}
            playbackKey={playbackKey}
            sources={playing.sources}
            onClose={() => { cancelPending(); setPlaying(undefined); }}
            onRefreshSource={async (source, signal) => {
              const fresh = await resolve(playing.episode, signal, true);
              return fresh.find(row => row.source_id === source.source_id) ?? fresh[0] ?? null;
            }}
            onPlaybackStarted={() => onPlay?.(playing.episode)}
            onEnded={() => {
              if (autoNext && !controller.current && index >= 0 && chosenLine === playing.episode.line) {
                void play(queue[index + 1]);
              }
            }} />
        </div> : <div className="tvbox-feature">
          {poster}
          <div><h2>{title}</h2>
            {loading && <p role="status">正在读取分集…</p>}
            {selected.length > 0 && <button onClick={() => void play(saved?.line === chosenLine ? saved : selected[0])}
              disabled={Boolean(pending)}>{saved?.line === chosenLine ? "继续播放" : "立即播放"}</button>}
            {!loading && !problem && !article && episodes.length === 0 && <p>暂无可用线路</p>}</div>
        </div>}
        {problem && <p role="alert" className="tvbox-error">{problem.message} <button className="ghost"
          disabled={loading} onClick={retry}>重新读取</button></p>}
        {error && <p role="alert" className="tvbox-error">{error}</p>}
        {children}
      </div>
      {!article && lines.length > 0 && <aside className="tvbox-surface tvbox-episodes">
        <h2>线路与分集</h2>
        <label>播放线路<select value={chosenLine} onChange={(event) => {
          const next = event.target.value;
          cancelPending();
          setLine(next);
          if (playing) {
            const matches = episodes.filter((ep) => ep.line === next && ep.title === playing.episode.title);
            if (matches.length === 1) void play(matches[0]);
          }
        }}>{lines.map((name) => <option key={name} value={name}>{name || "默认线路"}</option>)}</select></label>
        <div className="tvbox-episode-list">{selected.map((episode) => <button key={episode.id}
          type="button" className="ghost" aria-current={episode.id === playing?.episode.id ? "true" : undefined}
          onClick={() => void play(episode)}>{episode.id === pending ? "加载中…" : episode.title}</button>)}</div>
        {playing && <div className="tvbox-actions">
          <button className="ghost" disabled={index < 1} onClick={() => void play(queue[index - 1])}>上一集</button>
          <button className="ghost" disabled={!queue[index + 1]} onClick={() => void play(queue[index + 1])}>下一集</button>
          <label><input type="checkbox" checked={autoNext} onChange={(event) => setAutoNext(event.target.checked)} /> 连播</label>
        </div>}
      </aside>}
    </div>
  </section>;
}
