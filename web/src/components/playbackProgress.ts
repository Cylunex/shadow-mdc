/** Browser-only progress: stable work IDs, bounded retention, no media URLs. */
const STORAGE_KEY = "shadow-mdc:playback:v1";
const MAX_ENTRIES = 200;
const MAX_AGE = 90 * 24 * 60 * 60 * 1000;
const WRITE_INTERVAL = 5000;
const writers = new Map<string, symbol>();

// Some station adapters use a page URL as the item, playlist or episode ID.
const URL_PARTS = /[/?#]|%2f|%3f/i;

type Position = { key: string; seconds: number; updatedAt: number; duration?: number };
export type WorkPosition = { seconds: number; fraction?: number };

// Earlier multi-episode details included the same ID in both the episode and version slots.
function canonicalKey(key: string): string {
  const separator = key.indexOf(":version:");
  if (separator < 0) return key;
  const version = key.slice(separator + ":version:".length);
  const suffix = ":ep:" + version;
  return key.endsWith(suffix, separator)
    ? key.slice(0, separator - suffix.length) + key.slice(separator)
    : key;
}

function readPositions(): Position[] {
  try {
    const parsed: unknown = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "[]");
    if (!Array.isArray(parsed)) return [];
    const now = Date.now();
    const cutoff = now - MAX_AGE;
    const valid = parsed
      .filter(
        (item): item is Position =>
          item !== null &&
          typeof item === "object" &&
          typeof item.key === "string" &&
          item.key.length > 0 &&
          !URL_PARTS.test(item.key) &&
          typeof item.seconds === "number" &&
          Number.isFinite(item.seconds) &&
          item.seconds >= 0 &&
          typeof item.updatedAt === "number" &&
          Number.isFinite(item.updatedAt) &&
          item.updatedAt >= cutoff &&
          item.updatedAt <= now,
      )
      .slice(-MAX_ENTRIES);
    const positions = new Map<string, Position>();
    for (const item of valid) {
      const key = canonicalKey(item.key);
      const previous = positions.get(key);
      if (previous && previous.updatedAt > item.updatedAt) continue;
      if (previous) positions.delete(key);
      positions.set(key, item.key === key ? item : { ...item, key });
    }
    return [...positions.values()];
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
    const fraction =
      typeof item.duration === "number" && Number.isFinite(item.duration) && item.duration > item.seconds
        ? item.seconds / item.duration
        : undefined;
    positions.set(id, { seconds: item.seconds, fraction });
  }
  return positions;
}

export function playbackTime(seconds: number): string {
  const minutes = Math.floor(seconds / 60);
  return [Math.floor(minutes / 60) || null, minutes % 60, Math.floor(seconds % 60)]
    .filter((part) => part !== null)
    .map((part) => String(part).padStart(2, "0"))
    .join(":");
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
export function mostRecentVersion(
  key: string | undefined,
  versions: (string | null | undefined)[],
  since = 0,
): string | undefined {
  if (!key || !versions.some(Boolean)) return;
  const keys = new Map(versions.filter(Boolean).map((version) => [key + ":version:" + version, version]));
  let latest: Position | undefined;
  for (const item of readPositions()) {
    if (item.seconds < 5 || item.updatedAt < since || !keys.has(item.key)) continue;
    if (!latest || item.updatedAt >= latest.updatedAt) latest = item;
  }
  return latest ? (keys.get(latest.key) ?? undefined) : undefined;
}

/** Bind before attaching a source; dispose before clearing it to avoid saving reset events. */
export function trackPlaybackProgress(
  video: HTMLVideoElement,
  key?: string,
  sourcePosition: number | null = null,
  onPositionUnavailable?: () => void,
): () => void {
  if (key && URL_PARTS.test(key)) key = undefined;
  const writer = Symbol();
  if (key) writers.set(key, writer);
  const remembered = key ? readPositions().find((item) => item.key === key)?.seconds || 0 : 0;
  const transferring = sourcePosition != null;
  const resumeAt = sourcePosition ?? remembered;
  let ready = false;
  let pending = transferring || remembered >= 5;
  let recordProgress = !transferring;
  let unavailable = false;
  let completed = false;
  let lastWrite = 0;
  let lastSaved = remembered;

  const restore = () => {
    const duration = video.duration;
    // Some HLS manifests expose Infinity until a later durationchange event.
    if (!ready || !pending || !Number.isFinite(duration) || duration <= 0) return;
    pending = false;
    if (!transferring && (video.currentTime >= 5 || duration <= resumeAt + 10)) return;
    if (Number.isFinite(resumeAt) && resumeAt >= 0 && resumeAt < duration) {
      try {
        video.currentTime = resumeAt;
        return;
      } catch {
        /* Keep history until there is a valid playback position. */
      }
    }
    if (transferring) {
      unavailable = true;
      onPositionUnavailable?.();
    }
  };
  const onMetadata = () => {
    ready = true;
    restore();
  };
  // Automatic seeked, pause or teardown events while previewing must leave history intact.
  const onPlaying = () => {
    if (!pending && ready && !unavailable) recordProgress = true;
  };
  const save = (force: boolean, seek = false) => {
    if (
      !key ||
      writers.get(key) !== writer ||
      !recordProgress ||
      !ready ||
      pending ||
      completed ||
      video.seeking
    )
      return;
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
  const onSeek = () => {
    if (transferring && !recordProgress) return;
    completed = false;
    pending = false;
    save(true, true);
  };
  const onEnded = () => {
    completed = true;
    pending = false;
    if (key && writers.get(key) === writer && ready && recordProgress) storePosition(key, 0);
    lastSaved = 0;
  };
  const onVisibility = () => {
    if (document.visibilityState === "hidden") save(true);
  };
  video.addEventListener("loadedmetadata", onMetadata);
  video.addEventListener("playing", onPlaying);
  video.addEventListener("durationchange", restore);
  video.addEventListener("timeupdate", onTime);
  video.addEventListener("pause", onPause);
  video.addEventListener("seeked", onSeek);
  video.addEventListener("ended", onEnded);
  window.addEventListener("pagehide", onPause);
  document.addEventListener("visibilitychange", onVisibility);
  return () => {
    save(true);
    if (key && writers.get(key) === writer) writers.delete(key);
    video.removeEventListener("loadedmetadata", onMetadata);
    video.removeEventListener("playing", onPlaying);
    video.removeEventListener("durationchange", restore);
    video.removeEventListener("timeupdate", onTime);
    video.removeEventListener("pause", onPause);
    video.removeEventListener("seeked", onSeek);
    video.removeEventListener("ended", onEnded);
    window.removeEventListener("pagehide", onPause);
    document.removeEventListener("visibilitychange", onVisibility);
  };
}
