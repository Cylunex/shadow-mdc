// In-memory aggregates only. No titles, URLs, account or work IDs.
type Sample = { frameMs?: number; stalls: number; failed: boolean; left: boolean };
const recent: Sample[] = [];

export function observePlayback(video: HTMLVideoElement, signal: AbortSignal) {
  const started = performance.now();
  const sample: Sample = { stalls: 0, failed: false, left: false };
  let waiting = false;
  let frame: number | undefined;
  const supported = typeof video.requestVideoFrameCallback === "function";
  const options = { signal };
  const stall = () => {
    if (!waiting && sample.frameMs != null && !video.paused && !video.seeking) {
      ++sample.stalls;
      waiting = true;
    }
  };
  video.addEventListener("waiting", stall, options);
  video.addEventListener("stalled", stall, options);
  video.addEventListener(
    "error",
    () => {
      sample.failed = true;
    },
    options,
  );
  video.addEventListener(
    "playing",
    () => {
      waiting = false;
      if (!supported || frame != null || sample.frameMs != null) return;
      frame = video.requestVideoFrameCallback(() => {
        if (!signal.aborted) sample.frameMs = Math.round(performance.now() - started);
      });
    },
    options,
  );
  signal.addEventListener(
    "abort",
    () => {
      if (frame != null) video.cancelVideoFrameCallback?.(frame);
      sample.left = supported && sample.frameMs == null && !sample.failed;
      if (performance.now() - started < 25 && sample.frameMs == null && !sample.failed) return;
      recent.push(sample);
      if (recent.length > 200) recent.shift();
    },
    { once: true },
  );
}

export function playbackMetrics() {
  const frames = recent.flatMap((s) => (s.frameMs == null ? [] : [s.frameMs])).sort((a, b) => a - b);
  const percentile = (p: number) => frames[Math.ceil(frames.length * p) - 1];
  return {
    attempts: recent.length,
    frames: frames.length,
    p50: percentile(0.5),
    p95: percentile(0.95),
    stalls: recent.reduce((n, s) => n + s.stalls, 0),
    failed: recent.filter((s) => s.failed).length,
    left: recent.filter((s) => s.left).length,
  };
}
