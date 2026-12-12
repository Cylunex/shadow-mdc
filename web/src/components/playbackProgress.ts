/** Browser-only progress: stable work IDs, bounded retention, no media URLs. */
const STORAGE_KEY = "shadow-mdc:playback:v1";
const MAX_ENTRIES = 200;
const MAX_AGE = 90 * 24 * 60 * 60 * 1000;
const WRITE_INTERVAL = 5000;

type Position = { key: string; seconds: number; updatedAt: number; duration?: number };
export type WorkPosition = { seconds: number; fraction?: number };

function readPositions(): Position[] {
  try {
    const parsed: unknown = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "[]");
    if (!Array.isArray(parsed)) return [];
    const cutoff = Date.now() - MAX_AGE;
    return parsed.filter((item): item is Position =>
      item !== null && typeof item === "object"
      && typeof item.key === "string" && item.key.length > 0
      && typeof item.seconds === "number" && Number.isFinite(item.seconds) && item.seconds >= 0
      && typeof item.updatedAt === "number" && Number.isFinite(item.updatedAt)
      && item.updatedAt >= cutoff && item.updatedAt <= Date.now(),
    ).slice(-MAX_ENTRIES);
  } catch {
    return [];
  }
}

/** Read the bounded local history once per library view. Use the actual cut's duration only. */
export function workPositions(): Map<string, WorkPosition> {
  const positions = new Map<string, WorkPosition>();
  for (const item of readPositions().sort((a, b) => a.updatedAt - b.updatedAt)) {
    if (!item.key.startsWith("work:") || item.seconds < 5) continue;
    const id = item.key.slice(5).split(":version:")[0];
    if (!id) continue;
    const fraction = typeof item.duration === "number" && Number.isFinite(item.duration) && item.duration > item.seconds
      ? item.seconds / item.duration : undefined;
    positions.set(id, { seconds: item.seconds, fraction });
  }
  return positions;
}

export function playbackTime(seconds: number): string {
  const minutes = Math.floor(seconds / 60);
  return [Math.floor(minutes / 60) || null, minutes % 60, Math.floor(seconds % 60)]
    .filter(part => part !== null).map(part => String(part).padStart(2, "0")).join(":");
}

function storePosition(key: string, seconds: number, duration?: number): void {
  try {
    const positions = readPositions().filter((item) => item.key !== key);
    if (seconds >= 5) positions.push({ key, seconds, duration, updatedAt: Date.now() });
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(positions.slice(-MAX_ENTRIES)));
  } catch {
    // Private browsing, disabled storage and quota errors must not stop playback.
  }
}

/** Match only a version still available for this exact work, never a signed URL. */
export function mostRecentVersion(key: string | undefined, versions: (string | null | undefined)[]): string | undefined {
  if (!key || !versions.some(Boolean)) return;
  const keys = new Map(versions.filter(Boolean).map(version => [key + ":version:" + version, version]));
  let latest: Position | undefined;
  for (const item of readPositions()) {
    if (item.seconds >= 5 && keys.has(item.key) && (!latest || item.updatedAt >= latest.updatedAt)) latest = item;
  }
  return latest ? keys.get(latest.key) ?? undefined : undefined;
}

/** Bind before attaching a source; dispose before clearing it to avoid saving reset events. */
export function trackPlaybackProgress(video: HTMLVideoElement, key?: string, sourcePosition = 0): () => void {
  const remembered = key ? readPositions().find((item) => item.key === key)?.seconds || 0 : 0;
  const transferring = sourcePosition > 0 && Number.isFinite(sourcePosition);
  const resumeAt = transferring ? sourcePosition : remembered;
  let ready = false;
  let pending = transferring || remembered >= 5;
  let completed = false;
  let lastWrite = 0;
  let lastSaved = remembered;

  const restore = () => {
    const duration = video.duration;
    // Some HLS manifests expose Infinity until a later durationchange event.
    if (!ready || !pending || !Number.isFinite(duration) || duration <= 0) return;
    pending = false;
    if (video.currentTime >= 5 || duration <= resumeAt + (transferring ? 0 : 10)) return;
    try { video.currentTime = resumeAt; } catch { /* Keep the previous point if the seek fails. */ }
  };
  const onMetadata = () => { ready = true; restore(); };
  const save = (force: boolean, seek = false) => {
    if (!key || !ready || pending || completed || video.seeking) return;
    const seconds = video.currentTime;
    const duration = video.duration;
    if (!Number.isFinite(seconds) || seconds < 0 || !Number.isFinite(duration) || duration <= 0) return;
    // A short or failed replacement may emit pause/timeupdate at zero during teardown.
    // A deliberate seek back to the start still clears the stored point.
    if (seconds < 5 && !seek && lastSaved >= 5) return;
    const value = seconds < 5 || duration - seconds <= 10 ? 0 : seconds;
    if (value === lastSaved || (!force && Date.now() - lastWrite < WRITE_INTERVAL)) return;
    storePosition(key, value, duration);
    lastSaved = value;
    lastWrite = Date.now();
  };
  const onTime = () => save(false);
  const onPause = () => save(true);
  const onSeek = () => { completed = false; pending = false; save(true, true); };
  const onEnded = () => {
    completed = true;
    pending = false;
    if (key && ready) storePosition(key, 0);
    lastSaved = 0;
  };
  const onVisibility = () => { if (document.visibilityState === "hidden") save(true); };
  video.addEventListener("loadedmetadata", onMetadata);
  video.addEventListener("durationchange", restore);
  video.addEventListener("timeupdate", onTime);
  video.addEventListener("pause", onPause);
  video.addEventListener("seeked", onSeek);
  video.addEventListener("ended", onEnded);
  window.addEventListener("pagehide", onPause);
  document.addEventListener("visibilitychange", onVisibility);
  return () => {
    save(true);
    video.removeEventListener("loadedmetadata", onMetadata);
    video.removeEventListener("durationchange", restore);
    video.removeEventListener("timeupdate", onTime);
    video.removeEventListener("pause", onPause);
    video.removeEventListener("seeked", onSeek);
    video.removeEventListener("ended", onEnded);
    window.removeEventListener("pagehide", onPause);
    document.removeEventListener("visibilitychange", onVisibility);
  };
}
