import { useEffect, useRef, useState, type ReactNode } from "react";
import { OriginalPlayer } from "../components/OriginalPlayer";
import { InAppPlayer, type PlayerSource } from "../components/InAppPlayer";
import { mostRecentVersion } from "../components/playbackProgress";
import type { TvBoxEpisode, TvBoxPolicy } from "./tvboxApi";

type WatchResult = { officialPage?: string | null; sources: PlayerSource[]; chosen?: TvBoxEpisode };
type Playing = {
  officialPage?: string | null;
  episode: TvBoxEpisode;
  sources: PlayerSource[];
  verified: boolean;
  previousLine?: string;
  policy: TvBoxPolicy;
  requested: TvBoxEpisode;
  generation: number;
  position?: number;
  paused?: boolean;
};

// A line may represent a season or an edit, even if every episode label is identical.
const variantLine =
  /[季版篇]|[上中下]部|第[0-9一二三四五六七八九十百两]+部|(?:season|part|vol\.?)\s*[._-]?\s*\d|(?:^|[^a-z])s\d|director'?s cut|extended|remaster/i;

function matchesEpisode(left: TvBoxEpisode, right: TvBoxEpisode, episodes: TvBoxEpisode[]) {
  if (left.ambiguous_line || right.ambiguous_line || left.truncated_line || right.truncated_line)
    return false;
  if (!left.line || !right.line || left.title.length >= 200 || right.title.length >= 200) return false;
  if (left.line !== right.line && (variantLine.test(left.line) || variantLine.test(right.line))) return false;
  if (left.season !== right.season || left.number !== right.number || left.season === 0 || left.number === 0)
    return false;
  if (left.season == null && episodes.some((ep) => ep.season != null)) return false;
  if (left.number != null) return left.number > 0;
  if (left.title !== right.title) return false;
  if (left.title === "正片") {
    return (
      episodes.filter((ep) => ep.line === left.line).length === 1 &&
      episodes.filter((ep) => ep.line === right.line).length === 1
    );
  }
  return /^(?:第(?:[一二三四五六七八九十百千两]+|0*[1-9]\d{0,3})集|EP?0*[1-9]\d{0,3})$/i.test(left.title);
}

export function TvBoxPlayer({
  episodes,
  savedId,
  savedAt,
  savedPlaylist,
  title,
  subtitle,
  poster,
  playbackKey,
  article,
  loading,
  problem,
  retry,
  resolve,
  favorite,
  onFavorite,
  onBack,
  onPlay,
  children,
  allowLineMatch = true,
  explicitHistory = false,
}: {
  episodes: TvBoxEpisode[];
  savedId?: string;
  savedAt?: number;
  title: string;
  subtitle?: string;
  poster: ReactNode;
  savedPlaylist?: string | null;
  explicitHistory?: boolean;
  playbackKey?: string;
  article?: boolean;
  loading: boolean;
  problem?: Error | null;
  retry: () => void;
  resolve(
    episode: TvBoxEpisode,
    signal: AbortSignal,
    refresh?: boolean,
    policy?: TvBoxPolicy,
  ): Promise<PlayerSource[] | WatchResult>;
  favorite?: boolean;
  onFavorite?: () => void;
  onBack: () => void;
  onPlay?: (episode: TvBoxEpisode) => void;
  children?: ReactNode;
  allowLineMatch?: boolean;
}) {
  const [line, setLine] = useState<string>();
  const [playing, setPlaying] = useState<Playing>();
  const [failed, setFailed] = useState<{ episode: TvBoxEpisode; policy: TvBoxPolicy }>();
  const [policy, setPolicy] = useState<TvBoxPolicy>("auto");
  const [preference, setPreference] = useState<string>();
  const [confirmed, setConfirmed] = useState<Playing>();
  const current = useRef<Playing | undefined>(undefined);
  const lastConfirmed = useRef<Playing | undefined>(undefined);
  const deferredFrame = useRef<Playing | undefined>(undefined);
  const lastPosition = useRef<{ seconds: number; paused: boolean } | undefined>(undefined);
  const generation = useRef(0);
  const ended = useRef<Playing | undefined>(undefined);
  const screen = useRef<HTMLDivElement>(null);
  const [autoNext, setAutoNext] = useState(true);
  const [error, setError] = useState("");
  const [pending, setPending] = useState<string>();
  const controller = useRef<AbortController | undefined>(undefined);
  useEffect(
    () => () => {
      controller.current?.abort();
      current.current = undefined;
    },
    [],
  );
  const lines = [...new Set(episodes.map((episode) => episode.line))];
  const history = episodes.find(
    (ep) => ep.id === savedId && (savedPlaylist ? ep.playlist_id === savedPlaylist : !ep.ambiguous_line),
  );
  const missingHistory = Boolean(savedId && !history && !loading && !problem);
  const resumeId =
    playing || missingHistory || explicitHistory
      ? undefined
      : mostRecentVersion(
          playbackKey,
          episodes.filter((ep) => !ep.ambiguous_line).map((ep) => ep.id),
          history && savedAt,
        );
  const saved = episodes.find((ep) => ep.id === resumeId) ?? history;
  const chosenLine = line !== undefined && lines.includes(line) ? line : (saved?.line ?? lines[0] ?? "");
  const selected = episodes.filter((episode) => episode.line === chosenLine);
  const queue = playing
    ? episodes.filter((episode) =>
        playing.episode.playlist_id
          ? episode.playlist_id === playing.episode.playlist_id
          : episode.line === playing.episode.line,
      )
    : [];
  const index = queue.findIndex((episode) => episode.id === playing?.episode.id);

  function confirmFrame(session: Playing) {
    if (current.current !== session || !session.verified || lastConfirmed.current === session) return;
    if (controller.current) {
      deferredFrame.current = session;
      return;
    }
    deferredFrame.current = undefined;
    lastConfirmed.current = session;
    lastPosition.current = undefined;
    setLine((previous) => (previous === session.requested.line ? session.episode.line : previous));
    setConfirmed(session);
    onPlay?.(session.episode);
  }

  function cancelPending() {
    controller.current?.abort();
    controller.current = undefined;
    deferredFrame.current = undefined;
    setPending(undefined);
    setFailed(undefined);
    setError("");
  }

  function restoreConfirmed() {
    const prior = lastConfirmed.current;
    if (!prior || prior === current.current) return;
    cancelPending();
    const restored = {
      ...prior,
      generation: ++generation.current,
      position: lastPosition.current?.seconds,
      paused: lastPosition.current?.paused,
      previousLine: undefined,
    };
    current.current = lastConfirmed.current = restored;
    setLine(restored.episode.line);
    setPolicy(restored.policy);
    setPreference(restored.policy === "prefer" ? restored.requested.line : undefined);
    setPlaying(restored);
    setConfirmed(restored);
  }

  function corresponding(episode: TvBoxEpisode, target: string) {
    if (!allowLineMatch || target === episode.line) return undefined;
    const targets = episodes.filter((ep) => ep.line === target && matchesEpisode(ep, episode, episodes));
    if (targets.length !== 1) return undefined;
    const originals = episodes.filter(
      (ep) => ep.line === episode.line && matchesEpisode(ep, episode, episodes),
    );
    return originals.length === 1 ? targets[0] : undefined;
  }

  function nextTarget(episode: TvBoxEpisode | undefined) {
    if (!episode || !allowLineMatch || policy !== "prefer" || !preference || preference === episode.line) {
      return episode;
    }
    return corresponding(episode, preference) ?? episode;
  }

  async function play(episode: TvBoxEpisode | undefined, intent: TvBoxPolicy = "locked") {
    if (!episode) return;
    controller.current?.abort();
    const request = new AbortController();
    controller.current = request;
    setPending(episode.id);
    setFailed(undefined);
    setError("");
    setLine(episode.line);
    try {
      const result = await resolve(episode, request.signal, false, intent);
      if (request.signal.aborted) return;
      const { sources, chosen } = Array.isArray(result) ? { sources: result, chosen: episode } : result;
      const officialPage = Array.isArray(result) ? null : result.officialPage;
      if (!sources.length && !officialPage) throw new Error("线路暂时无法播放");
      if (intent === "locked" && !chosen) {
        throw new Error("服务端无法确认指定线路，请更新服务端或恢复自动选择");
      }
      if (
        chosen &&
        (chosen.id !== episode.id || chosen.playlist_id !== episode.playlist_id) &&
        (intent === "locked" || corresponding(episode, chosen.line)?.id !== chosen.id)
      ) {
        throw new Error("指定线路已变更，请重新选择");
      }
      const actual = chosen ?? episode;
      if (current.current && current.current === lastConfirmed.current) {
        const video = screen.current?.querySelector("video");
        lastPosition.current =
          video && !video.ended && Number.isFinite(video.currentTime)
            ? { seconds: video.currentTime, paused: video.paused }
            : undefined;
      }
      setPolicy(intent);
      if (intent !== "prefer") setPreference(undefined);
      else if (!preference) setPreference(episode.line);
      const session: Playing = {
        episode: actual,
        sources,
        officialPage,
        verified: Boolean(chosen),
        policy: intent,
        generation: ++generation.current,
        requested: episode,
        previousLine: chosen && actual.line !== episode.line ? episode.line : undefined,
      };
      deferredFrame.current = undefined;
      current.current = session;
      setPlaying(session);
    } catch (problem) {
      if (!request.signal.aborted) {
        const active = current.current;
        if (active) {
          setLine(active.episode.line);
          setPolicy(active.policy);
          setPreference(active.policy === "prefer" ? active.requested.line : undefined);
        }
        setFailed({ episode, policy: intent });
        setError(problem instanceof Error ? problem.message : "线路暂时无法播放");
      }
    } finally {
      if (controller.current === request) {
        controller.current = undefined;
        if (deferredFrame.current) confirmFrame(deferredFrame.current);
        setPending(undefined);
      }
    }
  }

  return (
    <section className="tvbox-detail">
      <div className="tvbox-actions">
        <button
          type="button"
          className="ghost"
          onClick={() => {
            cancelPending();
            current.current = undefined;
            onBack();
          }}
        >
          ‹ 返回目录
        </button>
        {onFavorite && (
          <button type="button" className="ghost" aria-pressed={favorite} onClick={onFavorite}>
            {favorite ? "取消收藏" : "收藏"}
          </button>
        )}
      </div>
      <header>
        <h1>{title}</h1>
        <p className="muted">{subtitle}</p>
      </header>
      <div className={lines.length && !article ? "tvbox-watch-layout" : "tvbox-watch-main"}>
        <div className="tvbox-watch-main">
          {playing ? (
            <div className="tvbox-screen" ref={screen}>
              {!playing.verified && <p role="status">实际线路未确认</p>}
              {playing.previousLine !== undefined && (confirmed === playing || !failed) && (
                <p role="status">
                  {playing.previousLine || "原线路"} 探测失败，
                  {confirmed === playing
                    ? "已切换到 " + (playing.episode.line || "默认线路")
                    : "等待备选线路 " + (playing.episode.line || "默认线路") + " 的首帧"}
                </p>
              )}
              {playing.officialPage ? (
                <OriginalPlayer key={playing.generation} page={playing.officialPage} />
              ) : (
                <InAppPlayer
                  key={playing.generation}
                  title={`${title} · ${playing.episode.title}`}
                  confirmOnFirstFrame
                  initialPosition={playing.position}
                  autoPlay={!playing.paused}
                  playbackKey={playing.verified ? playbackKey : undefined}
                  sources={playing.sources}
                  onClose={() => {
                    cancelPending();
                    current.current = lastConfirmed.current = undefined;
                    lastPosition.current = undefined;
                    setPlaying(undefined);
                    setConfirmed(undefined);
                  }}
                  onRefreshSource={async (source, signal) => {
                    const result = await resolve(playing.episode, signal, true, "locked");
                    if (
                      signal.aborted ||
                      current.current !== playing ||
                      (!Array.isArray(result) && result.chosen?.id !== playing.episode.id)
                    )
                      return null;
                    const fresh = Array.isArray(result) ? result : result.sources;
                    return fresh.find((row) => row.source_id === source.source_id) ?? fresh[0] ?? null;
                  }}
                  onPlaybackStarted={() => {
                    if (current.current !== playing) return;
                    ended.current = undefined;
                    confirmFrame(playing);
                  }}
                  onPlaybackError={(reason) => {
                    if (current.current !== playing) return;
                    deferredFrame.current = undefined;
                    if (controller.current) return;
                    const canRestore = lastConfirmed.current && lastConfirmed.current !== playing;
                    if (canRestore) restoreConfirmed();
                    setFailed({ episode: playing.requested, policy: playing.policy });
                    setError(canRestore ? `${reason}，已恢复上次播放` : reason);
                  }}
                  onEnded={() => {
                    if (current.current !== playing || ended.current === playing) return;
                    ended.current = playing;
                    if (
                      autoNext &&
                      playing.verified &&
                      lastConfirmed.current === playing &&
                      !controller.current &&
                      !failed &&
                      index >= 0 &&
                      chosenLine === playing.episode.line
                    ) {
                      void play(nextTarget(queue[index + 1]), policy);
                    }
                  }}
                />
              )}
              {confirmed && confirmed !== playing && (
                <button className="ghost" onClick={restoreConfirmed}>
                  恢复上次播放
                </button>
              )}
            </div>
          ) : (
            <div className="tvbox-feature">
              {poster}
              <div>
                <h2>{title}</h2>
                {loading && <p role="status">正在读取分集…</p>}
                {missingHistory && <p role="status">上次播放的分集已不在当前列表，请重新选集</p>}
                {!missingHistory && selected.length > 0 && (
                  <button
                    onClick={() => void play(saved?.line === chosenLine ? saved : selected[0], policy)}
                    disabled={Boolean(pending)}
                  >
                    {saved?.line === chosenLine ? "继续播放" : "立即播放"}
                  </button>
                )}
                {!loading && !problem && !article && episodes.length === 0 && <p>暂无可用线路</p>}
              </div>
            </div>
          )}
          {problem && (
            <p role="alert" className="tvbox-error">
              {problem.message}{" "}
              <button className="ghost" disabled={loading} onClick={retry}>
                重新读取
              </button>
            </p>
          )}
          {error && (
            <div role="alert" className="tvbox-error">
              {error}
              {failed && (
                <button className="ghost" onClick={() => void play(failed.episode, failed.policy)}>
                  重试
                </button>
              )}
              {failed?.policy === "locked" && (
                <button className="ghost" onClick={() => void play(failed.episode, "auto")}>
                  恢复自动
                </button>
              )}
            </div>
          )}
          {children}
        </div>
        {!article && lines.length > 0 && (
          <aside className="tvbox-surface tvbox-episodes">
            <h2>线路与分集</h2>
            <label>
              播放线路
              <select
                value={chosenLine}
                onChange={(event) => {
                  const next = event.target.value;
                  cancelPending();
                  setLine(next);
                  const intent = policy === "prefer" ? "prefer" : "locked";
                  setPreference(intent === "prefer" ? next : undefined);
                  setPolicy(intent);
                  if (playing) {
                    const target = corresponding(playing.episode, next);
                    if (playing.verified && target) {
                      void play(target, intent);
                    } else if (next !== playing.episode.line) setError("该线路没有唯一对应分集，请手动选集");
                  }
                }}
              >
                {lines.map((name) => (
                  <option key={name} value={name}>
                    {name || "默认线路"}
                  </option>
                ))}
              </select>
            </label>
            {allowLineMatch && lines.length > 1 && (
              <label>
                线路策略
                <select
                  value={policy}
                  onChange={(event) => {
                    cancelPending();
                    const intent = event.target.value as TvBoxPolicy;
                    setPolicy(intent);
                    setPreference(intent === "prefer" ? chosenLine : undefined);
                  }}
                >
                  <option value="auto">自动选择</option>
                  <option value="prefer">优先所选线路，失败可换线</option>
                  <option value="locked">只播放所选线路</option>
                </select>
              </label>
            )}
            {allowLineMatch && policy === "prefer" && preference && (
              <p className="muted">优先线路 · {preference}</p>
            )}
            <div className="tvbox-episode-list">
              {selected.map((episode) => (
                <button
                  key={episode.id}
                  type="button"
                  className="ghost"
                  aria-current={episode.id === confirmed?.episode.id ? "true" : undefined}
                  onClick={() => {
                    if (policy === "prefer") setPreference(episode.line);
                    void play(episode, policy === "prefer" ? "prefer" : "locked");
                  }}
                >
                  {episode.id === pending ? "加载中…" : episode.title}
                </button>
              ))}
            </div>
            {playing && (
              <div className="tvbox-actions">
                <button
                  className="ghost"
                  disabled={index < 1 || chosenLine !== playing.episode.line}
                  onClick={() => void play(nextTarget(queue[index - 1]), policy)}
                >
                  上一集
                </button>
                <button
                  className="ghost"
                  disabled={index < 0 || !queue[index + 1] || chosenLine !== playing.episode.line}
                  onClick={() => void play(nextTarget(queue[index + 1]), policy)}
                >
                  下一集
                </button>
                <label>
                  <input
                    type="checkbox"
                    checked={autoNext}
                    onChange={(event) => setAutoNext(event.target.checked)}
                  />{" "}
                  连播
                </label>
              </div>
            )}
          </aside>
        )}
      </div>
    </section>
  );
}
