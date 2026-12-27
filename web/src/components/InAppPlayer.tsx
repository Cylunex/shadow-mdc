import { useStableCallback } from "../hooks/useStableCallback";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { api, appUrl } from "../api";
import { Icon } from "./Icon";
import type { PlaySource } from "../lib/playbackSources";
import { mostRecentVersion, trackPlaybackProgress } from "./playbackProgress";
import { useLocalSubtitles } from "./useLocalSubtitles";
import { observePlayback } from "../lib/playbackMetrics";

export type PlayerSource = PlaySource & {
  /** When set, skip auto-proxy (already same-origin). */
  skip_proxy?: boolean;
  referer?: string | null;
};

type Props = {
  title?: string;
  /** Stable work identity; signed media URLs are never used as storage keys. */
  playbackKey?: string;
  sources: PlayerSource[];
  initialIndex?: number;
  /** An explicit timestamp for the selected version. Zero means the first frame. */
  initialPosition?: number | null;
  autoPlay?: boolean;
  onClose?: () => void;
  onReport?: (message: string) => void;
  onEnded?: () => void;
  onPlaybackStarted?: () => void;
  confirmOnFirstFrame?: boolean;
  onPlaybackError?: (reason: string) => void;
  onRefreshSource?: (source: PlayerSource, signal: AbortSignal) => Promise<PlayerSource | null>;
  className?: string;
  /** Compact mode for swipe cards. */
  embedded?: boolean;
};

type HlsCtor = new (config?: Record<string, unknown>) => {
  audioTrack?: number;
  audioTracks?: { lang?: string }[];
  loadSource: (url: string) => void;
  attachMedia: (media: HTMLMediaElement) => void;
  destroy: () => void;
  on: (event: string, cb: (...args: unknown[]) => void) => void;
  startLoad: (startPosition?: number) => void;
  recoverMediaError?: () => void;
};

declare global {
  interface Window {
    Hls?: HlsCtor & { isSupported: () => boolean; Events: Record<string, string> };
  }
}

let hlsLoader: Promise<void> | null = null;

function ensureHls(): Promise<typeof window.Hls | undefined> {
  if (window.Hls) return Promise.resolve(window.Hls);
  if (!hlsLoader) {
    hlsLoader = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = appUrl("/vendor/hls.min.js") ?? "/vendor/hls.min.js";
      script.async = true;
      script.onload = () => resolve();
      script.onerror = () => {
        hlsLoader = null;
        script.remove();
        reject(new Error("hls.js 加载失败"));
      };
      document.head.appendChild(script);
    });
  }
  return hlsLoader.then(() => window.Hls);
}

// Overlap loading the local player bundle with feed retrieval. No media is
// requested until the active card has been resolved.
export function prepareSwipePlayer() {
  if (
    document.hidden ||
    (navigator as Navigator & { connection?: { saveData?: boolean } }).connection?.saveData
  )
    return;
  void ensureHls().catch(() => {
    // The active player will retry and report an error if still unavailable.
  });
}

function looksLikeHls(url: string): boolean {
  return /\.m3u8($|\?)/i.test(url) || /\/hls(\?|$)/i.test(url);
}

const DEEP_LINK_KINDS = new Set(["emby", "jellyfin", "external_site", "external", "app"]);

/** Emby / Jellyfin / external playback-site deep links open in a new tab. */
export function isDeepLinkSource(source: PlayerSource): boolean {
  if (DEEP_LINK_KINDS.has(source.kind)) return true;
  if (
    source.playable_in_app === false &&
    !looksLikeHls(source.url) &&
    !/\.(mp4|mkv|webm)($|\?)/i.test(source.url)
  ) {
    return true;
  }
  return false;
}

/** HLS / mp4 / VOD rows that the in-app video element can play. */
export function isInAppMediaSource(source: PlayerSource): boolean {
  if (!source.url || isDeepLinkSource(source)) return false;
  return (
    source.playable_in_app === true ||
    source.kind === "vod" ||
    source.kind === "m3u8" ||
    source.kind === "vod_m3u8" ||
    source.kind === "tube" ||
    looksLikeHls(source.url) ||
    /\.(mp4|mkv|webm)($|\?)/i.test(source.url)
  );
}

function isSameOrigin(url: string): boolean {
  try {
    const u = new URL(url, window.location.href);
    return u.origin === window.location.origin;
  } catch {
    return true;
  }
}

/** Route external playable URLs through swipe media proxy (Referer/CORS/ORB). */
export function proxiedPlayUrl(source: PlayerSource): string {
  const raw = source.url;
  if (!raw || source.skip_proxy) return raw;
  if (source.kind === "local") return appUrl(raw) ?? raw;
  // Resolve / HLS rewrite emit absolute `/api/swipe/...`. Under the /mdc SPA that
  // hits host nginx (OIDC 401). Prefix via appUrl → `./api/swipe/...` → `/mdc/api/swipe/...`.
  try {
    const u = new URL(raw, window.location.href);
    if (
      u.origin === window.location.origin &&
      (u.pathname === "/api/swipe" || u.pathname.startsWith("/api/swipe/"))
    ) {
      return appUrl(`${u.pathname}${u.search}${u.hash}`) ?? raw;
    }
  } catch {
    /* ignore */
  }
  if (isSameOrigin(raw)) return raw;
  // Emby / deep-links that are not direct media stay as-is (browser navigation).
  if (isDeepLinkSource(source)) {
    // Only proxy when the URL looks like raw media.
    if (!looksLikeHls(raw) && !/\.(mp4|mkv|webm|ts)($|\?)/i.test(raw)) {
      return raw;
    }
  }
  const type = looksLikeHls(raw) || source.mime_type?.includes("mpegurl") ? "hls" : "stream";
  return api.swipeMediaProxyUrl(raw, {
    type,
    referer: source.referer ?? undefined,
  });
}

function sourceKey(source: PlayerSource) {
  return JSON.stringify([source.version_id, source.source_id ?? source.url]);
}

function transferPosition(video: HTMLVideoElement | null): number | null {
  if (!video || !Number.isFinite(video.currentTime)) return null;
  return video.readyState > 0 || video.currentTime > 0 ? video.currentTime : null;
}

function pickInitialIndex(sources: PlayerSource[], preferred?: number): number {
  if (typeof preferred === "number" && preferred >= 0 && preferred < sources.length) return preferred;
  const healthy = sources.findIndex((s) => s.probe_ok !== false && s.playable_in_app !== false);
  return healthy >= 0 ? healthy : 0;
}

export function InAppPlayer(props: Props) {
  const sessionKey = JSON.stringify([
    props.playbackKey,
    props.initialPosition,
    props.sources.map((source) => [
      source.url,
      source.kind,
      source.referer,
      source.skip_proxy,
      source.playable_in_app,
      source.version_id,
      source.source_id,
      source.mime_type,
    ]),
  ]);
  return <PlayerSession key={sessionKey} {...props} />;
}

function PlayerSession({
  title,
  playbackKey,
  sources,
  initialIndex,
  initialPosition,
  autoPlay = true,
  onClose,
  onReport: report,
  onEnded,
  onPlaybackStarted,
  confirmOnFirstFrame = false,
  onPlaybackError,
  onRefreshSource,
  className,
  embedded = false,
}: Props) {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const frame = useRef<number | null>(null);
  const onReport = useStableCallback((message: string) => report?.(message));
  const terminalError = useRef(onPlaybackError);
  useEffect(() => {
    terminalError.current = onPlaybackError;
  }, [onPlaybackError]);
  const hlsRef = useRef<{ destroy: () => void } | null>(null);
  const [refreshed, setRefreshed] = useState<Record<string, PlayerSource>>({});
  const [recoveryEpoch, setRecoveryEpoch] = useState(0);
  const refreshAttempts = useRef(new Set<string>());
  const refreshing = useRef<AbortController | null>(null);
  const allSources = useMemo(
    () => sources.filter((s) => Boolean(s.url)).map((source) => refreshed[sourceKey(source)] ?? source),
    [sources, refreshed],
  );
  useEffect(() => () => refreshing.current?.abort(), []);
  const playable = useMemo(() => allSources.filter(isInAppMediaSource), [allSources]);
  const [index, setIndex] = useState(() => {
    const preferred = initialIndex === undefined ? undefined : sources[initialIndex];
    if (preferred && isInAppMediaSource(preferred)) {
      const idx = playable.indexOf(preferred);
      if (idx >= 0) return idx;
    }
    const recent = mostRecentVersion(
      playbackKey,
      playable.filter((item) => item.probe_ok !== false).map((item) => item.version_id),
    );
    const remembered = recent
      ? playable.findIndex((item) => item.version_id === recent && item.probe_ok !== false)
      : -1;
    return pickInitialIndex(playable, remembered);
  });
  const [status, setStatus] = useState<"idle" | "loading" | "playing" | "error">("idle");
  const [errorText, setErrorText] = useState<string | null>(null);
  const [muted, setMuted] = useState(() => Boolean(embedded));
  const triedRef = useRef<Set<number>>(new Set(playable.length ? [index] : []));
  const resumeAtRef = useRef<number | null>(initialPosition ?? null);

  const current = playable[index] ?? playable[0] ?? null;
  const [audioLanguage, setAudioLanguage] = useState<string>();
  const subtitles = useLocalSubtitles(current, embedded, onReport, playbackKey, audioLanguage);

  const destroyHls = useCallback(() => {
    if (hlsRef.current) {
      try {
        hlsRef.current.destroy();
      } catch {
        /* ignore */
      }
      hlsRef.current = null;
    }
  }, []);

  const switchAfterFailure = useCallback(
    (reason: string) => {
      if (!playable.length) return;
      triedRef.current.add(index);
      const currentVersion = playable[index]?.version_id;
      const next = playable.findIndex(
        (candidate, i) =>
          candidate.probe_ok !== false &&
          !triedRef.current.has(i) &&
          (currentVersion ? candidate.version_id === currentVersion : !candidate.version_id),
      );
      if (next < 0) {
        setStatus("error");
        setErrorText(reason || "全部片源播放失败");
        onReport?.(reason || "全部片源播放失败");
        terminalError.current?.(reason || "全部片源播放失败");
        return;
      }
      const label = playable[next]?.label || `源 ${next + 1}`;
      onReport?.(`播放失败，自动切换：${label}`);
      // The failover filter already excludes different cuts, including mixed
      // versioned and legacy sources. Legacy mirrors also share a timeline.
      resumeAtRef.current = transferPosition(videoRef.current) ?? resumeAtRef.current;
      setIndex(next);
    },
    [index, onReport, playable],
  );

  const tryFailover = useStableCallback((reason: string) => {
    if (refreshing.current) return;
    const source = playable[index];
    if (
      !onRefreshSource ||
      !source?.source_id ||
      !source.version_id ||
      refreshAttempts.current.has(sourceKey(source))
    ) {
      switchAfterFailure(reason);
      return;
    }
    const key = sourceKey(source);
    refreshAttempts.current.add(key);
    const request = new AbortController();
    refreshing.current = request;
    resumeAtRef.current = transferPosition(videoRef.current) ?? resumeAtRef.current;
    setStatus("loading");
    void onRefreshSource(source, request.signal)
      .then((replacement) => {
        if (request.signal.aborted) return;
        if (
          !replacement ||
          replacement.version_id !== source.version_id ||
          !isInAppMediaSource(replacement)
        ) {
          switchAfterFailure(reason);
          return;
        }
        setRefreshed((previous) => ({ ...previous, [key]: replacement }));
        setRecoveryEpoch((epoch) => epoch + 1);
        onReport?.("已刷新当前版本播放地址");
      })
      .catch(() => {
        if (!request.signal.aborted) switchAfterFailure(reason);
      })
      .finally(() => {
        if (refreshing.current === request) refreshing.current = null;
      });
  });

  const attachSource = useCallback(
    async (source: PlayerSource, signal: AbortSignal) => {
      const video = videoRef.current;
      if (!video || !source?.url) return;
      destroyHls();
      setStatus("loading");
      setErrorText(null);
      const mediaUrl = proxiedPlayUrl(source);
      setAudioLanguage(undefined);
      type AudioList = Partial<EventTarget> & ArrayLike<{ enabled: boolean; language?: string }>;
      const audio = (video as HTMLVideoElement & { audioTracks?: AudioList }).audioTracks;
      if (audio) {
        const update = () => {
          if (!signal.aborted && !hlsRef.current) {
            setAudioLanguage(Array.from(audio).find((track) => track.enabled)?.language);
          }
        };
        // Some engines expose a list without the AudioTrackList event API.
        audio.addEventListener?.("change", update, { signal });
        video.addEventListener("loadedmetadata", update, { signal });
      }

      const startPlayback = async () => {
        if (signal.aborted) return;
        if (autoPlay) {
          try {
            await video.play();
            return;
          } catch {
            if (signal.aborted) return;
            if (!video.muted) {
              video.muted = true;
              setMuted(true);
              try {
                await video.play();
                if (!signal.aborted) onReport?.("浏览器限制自动有声播放，已静音启动");
                return;
              } catch {
                // Leave the controls available for a manual start.
              }
            }
          }
        }
        if (!signal.aborted) setStatus("idle");
      };

      try {
        if (source.mime_type?.includes("mpegurl") || looksLikeHls(source.url) || looksLikeHls(mediaUrl)) {
          const Hls = await ensureHls();
          if (signal.aborted) return;
          if (Hls?.isSupported()) {
            const hls = new Hls({
              enableWorker: true,
              lowLatencyMode: false,
              maxBufferLength: 30,
              // Use the first rendition only for startup, then let ABR take over.
              ...(embedded && confirmOnFirstFrame ? { startLevel: 0, progressive: true } : {}),
            });
            hlsRef.current = hls;
            const updateLanguage = () => {
              if (!signal.aborted && hlsRef.current === hls) {
                setAudioLanguage(hls.audioTracks?.[hls.audioTrack ?? -1]?.lang);
              }
            };
            hls.on(Hls.Events.AUDIO_TRACK_SWITCHED || "hlsAudioTrackSwitched", updateLanguage);
            hls.loadSource(mediaUrl);
            hls.attachMedia(video);
            hls.on(Hls.Events.MANIFEST_PARSED || "hlsManifestParsed", () => {
              if (signal.aborted) return;
              updateLanguage();
              void startPlayback();
            });
            let mediaRecovered = false;
            hls.on(Hls.Events.ERROR || "hlsError", (_evt, data) => {
              const d = data as { fatal?: boolean; type?: string; details?: string };
              if (signal.aborted || !d?.fatal) return;
              // A fatal decode/append error is often transient: let hls.js rebuild the
              // media buffer once before abandoning a source that otherwise works.
              if (d.type === "mediaError" && !mediaRecovered && hls.recoverMediaError) {
                mediaRecovered = true;
                hls.recoverMediaError();
                return;
              }
              destroyHls();
              tryFailover(d.details || d.type || "HLS 错误");
            });
            return;
          }
        }
        // Native media, including HLS on Safari.
        video.src = mediaUrl;
        await startPlayback();
      } catch (err) {
        if (!signal.aborted) tryFailover(err instanceof Error ? err.message : String(err));
      }
    },
    [autoPlay, destroyHls, tryFailover, onReport, embedded, confirmOnFirstFrame],
  );

  const bindSource = useStableCallback(() => {
    if (!current) {
      // Deep-link-only resolve: chips still work; do not flash a fatal empty error.
      if (!playable.length && allSources.length) {
        setStatus("idle");
        setErrorText(null);
        return;
      }
      setStatus("error");
      setErrorText("无可用片源");
      terminalError.current?.("无可用片源");
      return;
    }
    const startAt = resumeAtRef.current;
    const controller = new AbortController();
    const video = videoRef.current;
    const progressKey =
      playbackKey && current.version_id ? playbackKey + ":version:" + current.version_id : playbackKey;
    const stopTracking = video
      ? trackPlaybackProgress(video, progressKey, startAt, () => {
          video.pause();
          const message = "无法定位到指定时间，请检查播放版本和片长";
          setErrorText(message);
          setStatus("error");
          onReport?.(message);
          terminalError.current?.(message);
        })
      : undefined;
    if (video && autoPlay) observePlayback(video, controller.signal);
    void attachSource(current, controller.signal);
    return () => {
      stopTracking?.();
      controller.abort();
      destroyHls();
      if (video) {
        if (frame.current != null) {
          video.cancelVideoFrameCallback?.(frame.current);
          frame.current = null;
        }
        video.pause();
        video.removeAttribute("src");
        video.load();
      }
    };
  });
  // Parent renders can replace the callback props without changing the media session.
  useEffect(
    () => bindSource(),
    [bindSource, current?.url, current?.label, current?.version_id, playbackKey, index, recoveryEpoch],
  );

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    video.muted = muted;
  }, [muted]);

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    const onError = () => tryFailover(video.error?.message || "媒体错误");
    const onPlaying = () => setStatus("playing");
    video.addEventListener("error", onError);
    video.addEventListener("playing", onPlaying);
    return () => {
      video.removeEventListener("error", onError);
      video.removeEventListener("playing", onPlaying);
    };
  }, [tryFailover]);

  useEffect(() => {
    if (embedded || !onClose) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [embedded, onClose]);

  const switchSource = (next: number) => {
    if (next === index || next < 0 || next >= playable.length) return;
    refreshing.current?.abort();
    refreshing.current = null;
    const sameVersion = (playable[next]?.version_id || null) === (playable[index]?.version_id || null);
    resumeAtRef.current = sameVersion ? (transferPosition(videoRef.current) ?? resumeAtRef.current) : null;
    triedRef.current.add(next);
    setIndex(next);
    onReport?.(`已切换：${playable[next]?.label || `源 ${next + 1}`}`);
  };

  const openDeepLink = (source: PlayerSource) => {
    window.open(source.url, "_blank", "noopener,noreferrer");
    onReport?.(`已打开：${source.label}`);
  };

  if (!allSources.length) {
    return (
      <div className={`in-app-player in-app-player--empty ${className || ""}`}>
        <p>暂无可用片源</p>
        {onClose ? (
          <button type="button" className="ghost" onClick={onClose}>
            关闭
          </button>
        ) : null}
      </div>
    );
  }

  return (
    <div
      className={`in-app-player ${embedded ? "in-app-player--embedded" : "in-app-player--overlay"} ${className || ""}`}
    >
      {!embedded ? (
        <div className="in-app-player-chrome">
          <div className="in-app-player-title">{title || current?.label || "在线播放"}</div>
          <div className="in-app-player-actions">
            {subtitles.controls}
            <button type="button" className="ghost" onClick={() => setMuted((m) => !m)}>
              {muted ? "取消静音" : "静音"}
            </button>
            {onClose ? (
              <button type="button" className="ghost" onClick={onClose}>
                关闭
              </button>
            ) : null}
          </div>
        </div>
      ) : null}
      <div className="in-app-player-stage">
        {playable.length ? (
          <video
            ref={videoRef}
            className="in-app-player-video"
            playsInline
            controls={!embedded}
            muted={muted}
            preload="metadata"
            onEnded={onEnded}
            onPlaying={(event) => {
              const video = event.currentTarget;
              if (!confirmOnFirstFrame || typeof video.requestVideoFrameCallback !== "function") {
                onPlaybackStarted?.();
                return;
              }
              if (frame.current != null) video.cancelVideoFrameCallback?.(frame.current);
              const id = video.requestVideoFrameCallback(() => {
                if (frame.current !== id || videoRef.current !== video || video.error) return;
                frame.current = null;
                onPlaybackStarted?.();
              });
              frame.current = id;
            }}
            onPause={embedded ? () => setStatus((prev) => (prev === "playing" ? "idle" : prev)) : undefined}
            onClick={
              embedded
                ? (event) => {
                    const video = event.currentTarget;
                    if (!video.paused) video.pause();
                    else void video.play().catch(() => onReport?.("无法恢复播放"));
                  }
                : undefined
            }
          >
            {subtitles.track}
          </video>
        ) : (
          <div className="in-app-player-status">无应用内片源 — 下方选择外站 / Emby 打开</div>
        )}
        {playable.length && status === "loading" ? (
          <div className="in-app-player-status">解析 / 缓冲中…</div>
        ) : null}
        {playable.length && status === "error" ? (
          <div className="in-app-player-status in-app-player-status--error">
            {errorText || "播放失败"}
            {onClose ? (
              <button type="button" className="secondary" onClick={onClose}>
                关闭
              </button>
            ) : null}
          </div>
        ) : null}
        {embedded && playable.length > 0 && status === "idle" && (
          <button
            type="button"
            className="swipe-resume"
            aria-label="播放"
            onClick={() => void videoRef.current?.play().catch(() => onReport?.("无法恢复播放"))}
          >
            <Icon name="play" size={28} />
          </button>
        )}
        {embedded && playable.length ? (
          <button
            type="button"
            className="in-app-player-mute"
            onClick={() => setMuted((m) => !m)}
            aria-label={muted ? "取消静音" : "静音"}
          >
            {muted ? "🔇" : "🔊"}
          </button>
        ) : null}
        {embedded && subtitles.controls}
      </div>
      {allSources.length ? (
        <div className="in-app-player-sources" role="group" aria-label="片源">
          {allSources.map((s, i) => {
            const deep = isDeepLinkSource(s);
            const playableIdx = deep ? -1 : playable.indexOf(s);
            const active = !deep && playableIdx === index;
            return (
              <button
                key={`${s.kind}-${s.label}-${i}`}
                type="button"
                className={active ? "warm" : "ghost"}
                onClick={() => {
                  if (deep) openDeepLink(s);
                  else if (playableIdx >= 0) switchSource(playableIdx);
                }}
                title={deep ? `外开 · ${s.kind}` : s.probe_reason || s.note || undefined}
              >
                {s.label}
                {deep ? " ↗" : ""}
                {s.probe_ok === false ? " !" : ""}
              </button>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}
