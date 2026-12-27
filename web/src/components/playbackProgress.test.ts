import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { memoryStorage } from "../test/storage";
import { playbackTime, trackPlaybackProgress, workPositions } from "./playbackProgress";

function media(duration = 300): HTMLVideoElement {
  const video = document.createElement("video");
  Object.defineProperty(video, "duration", { configurable: true, value: duration });
  return video;
}

describe("browser playback progress", () => {
  const disposers: (() => void)[] = [];
  function bind(video: HTMLVideoElement, key?: string, position?: number | null) {
    const dispose = trackPlaybackProgress(video, key, position);
    disposers.push(dispose);
    return () => {
      dispose();
      disposers.splice(disposers.indexOf(dispose), 1);
    };
  }
  beforeEach(() => vi.stubGlobal("localStorage", memoryStorage()));
  afterEach(() => {
    disposers.splice(0).forEach((dispose) => dispose());
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  function remember(key = "work:a", seconds = 80) {
    const video = media();
    const dispose = bind(video, key);
    video.dispatchEvent(new Event("loadedmetadata"));
    video.currentTime = seconds;
    video.dispatchEvent(new Event("timeupdate"));
    dispose();
  }

  it("restores the same work after recreation and isolates other works", () => {
    remember();
    const video = media();
    bind(video, "work:a");
    expect(video.currentTime).toBe(0);
    video.dispatchEvent(new Event("loadedmetadata"));
    expect(video.currentTime).toBe(80);
    const other = media();
    bind(other, "work:b");
    other.dispatchEvent(new Event("loadedmetadata"));
    expect(other.currentTime).toBe(0);
  });

  it("does not erase progress if the next source never loads metadata", () => {
    remember();
    const video = media();
    const dispose = bind(video, "work:a");
    video.dispatchEvent(new Event("pause"));
    dispose();
    const retry = media();
    bind(retry, "work:a");
    retry.dispatchEvent(new Event("loadedmetadata"));
    expect(retry.currentTime).toBe(80);
  });

  it.each([null, 0, 12.5])("distinguishes a requested time %s from ordinary resume", (position) => {
    remember();
    const video = media();
    const stop = bind(video, "work:a", position);
    video.dispatchEvent(new Event("loadedmetadata"));
    expect(video.currentTime).toBe(position ?? 80);
    video.dispatchEvent(new Event("seeked"));
    video.dispatchEvent(new Event("pause"));
    stop();
    expect(workPositions().get("a")?.seconds).toBe(80);
  });

  it("records an explicit jump only after playback starts", () => {
    remember();
    const video = media();
    const stop = bind(video, "work:a", 12.5);
    video.dispatchEvent(new Event("loadedmetadata"));
    video.dispatchEvent(new Event("seeked"));
    video.dispatchEvent(new Event("timeupdate"));
    expect(workPositions().get("a")?.seconds).toBe(80);
    video.dispatchEvent(new Event("playing"));
    video.currentTime = 16;
    stop();
    expect(workPositions().get("a")?.seconds).toBe(16);
  });

  it("reports an invalid explicit jump and preserves history", () => {
    remember();
    const video = media(70);
    const unavailable = vi.fn();
    const stop = trackPlaybackProgress(video, "work:a", 70, unavailable);
    video.dispatchEvent(new Event("loadedmetadata"));
    expect(unavailable).toHaveBeenCalledOnce();
    video.dispatchEvent(new Event("pause"));
    stop();
    expect(workPositions().get("a")?.seconds).toBe(80);
  });

  it("clears completed progress and ignores late pause events", () => {
    remember();
    const video = media();
    const dispose = bind(video, "work:a");
    video.dispatchEvent(new Event("loadedmetadata"));
    video.currentTime = 300;
    video.dispatchEvent(new Event("ended"));
    video.dispatchEvent(new Event("pause"));
    dispose();
    const next = media();
    bind(next, "work:a");
    next.dispatchEvent(new Event("loadedmetadata"));
    expect(next.currentTime).toBe(0);
  });

  it("prefers the current source position and does not resume beyond a shorter replacement", () => {
    remember();
    const failover = media();
    bind(failover, "work:a", 2);
    failover.dispatchEvent(new Event("loadedmetadata"));
    expect(failover.currentTime).toBe(2);
    const shorter = media(50);
    bind(shorter, "work:a");
    shorter.dispatchEvent(new Event("loadedmetadata"));
    expect(shorter.currentTime).toBe(0);
  });

  it("throttles time updates but flushes pagehide and removes listeners before teardown", () => {
    const write = vi.spyOn(window.localStorage, "setItem");
    const video = media();
    const dispose = bind(video, "work:a");
    video.dispatchEvent(new Event("loadedmetadata"));
    for (let time = 10; time < 20; time++) {
      video.currentTime = time;
      video.dispatchEvent(new Event("timeupdate"));
    }
    expect(write).toHaveBeenCalledTimes(1);
    window.dispatchEvent(new Event("pagehide"));
    expect(JSON.parse(window.localStorage.getItem("shadow-mdc:playback:v1")!)[0].seconds).toBe(19);
    dispose();
    const count = write.mock.calls.length;
    video.currentTime = 0;
    video.dispatchEvent(new Event("pause"));
    window.dispatchEvent(new Event("pagehide"));
    expect(write).toHaveBeenCalledTimes(count);
  });

  it("bounds retained positions and discards expired or invalid entries", () => {
    const entries = Array.from({ length: 210 }, (_, i) => ({
      key: `work:${i}`,
      seconds: 50,
      updatedAt: Date.now(),
    }));
    entries.push({ key: "expired", seconds: 80, updatedAt: 1 });
    entries.push({ key: "invalid", seconds: -1, updatedAt: Date.now() });
    window.localStorage.setItem("shadow-mdc:playback:v1", JSON.stringify(entries));
    remember();
    const stored = JSON.parse(window.localStorage.getItem("shadow-mdc:playback:v1")!);
    expect(stored).toHaveLength(200);
    expect(stored.at(-1).key).toBe("work:a");
    expect(stored.some((entry: { key: string }) => ["expired", "invalid"].includes(entry.key))).toBe(false);
  });

  it("keeps playback usable when storage is corrupt or unavailable", () => {
    window.localStorage.setItem("shadow-mdc:playback:v1", "bad json");
    expect(() => remember()).not.toThrow();
    vi.spyOn(window.localStorage, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(window.localStorage, "setItem").mockImplementation(() => {
      throw new Error("quota");
    });
    expect(() => remember()).not.toThrow();
  });

  it.each([Infinity, NaN, 0])("waits for a real duration after metadata reported %s", (initial) => {
    remember();
    const video = media(initial);
    bind(video, "work:a");
    video.dispatchEvent(new Event("loadedmetadata"));
    video.dispatchEvent(new Event("pause"));
    Object.defineProperty(video, "duration", { value: 300 });
    video.dispatchEvent(new Event("durationchange"));
    expect(video.currentTime).toBe(80);
    video.currentTime = 131;
    video.dispatchEvent(new Event("durationchange"));
    expect(video.currentTime).toBe(131);
  });

  it("preserves a point across a short replacement and allows a deliberate restart", () => {
    remember();
    const short = media(40);
    const stop = bind(short, "work:a");
    short.dispatchEvent(new Event("loadedmetadata"));
    short.dispatchEvent(new Event("timeupdate"));
    short.dispatchEvent(new Event("pause"));
    stop();
    const normal = media();
    const finish = bind(normal, "work:a");
    normal.dispatchEvent(new Event("loadedmetadata"));
    expect(normal.currentTime).toBe(80);
    normal.currentTime = 0;
    normal.dispatchEvent(new Event("seeked"));
    finish();
    const fresh = media();
    bind(fresh, "work:a");
    fresh.dispatchEvent(new Event("loadedmetadata"));
    expect(fresh.currentTime).toBe(0);
  });

  it("does not repeat storage writes for the same point across pause, pagehide and teardown", () => {
    const write = vi.spyOn(window.localStorage, "setItem");
    const video = media();
    const stop = bind(video, "work:a");
    video.dispatchEvent(new Event("loadedmetadata"));
    video.currentTime = 38;
    video.dispatchEvent(new Event("pause"));
    window.dispatchEvent(new Event("pagehide"));
    stop();
    expect(write).toHaveBeenCalledTimes(1);
  });

  it("shows recent library positions, including legacy entries with no duration", () => {
    const now = Date.now();
    localStorage.setItem(
      "shadow-mdc:playback:v1",
      JSON.stringify([
        { key: "work:a:version:cut", seconds: 63, updatedAt: now },
        { key: "work:a:version:old", seconds: 91, duration: 180, updatedAt: now - 100 },
        { key: "tvbox:a", seconds: 55, updatedAt: now },
        { key: "work:b", seconds: 200, duration: 100, updatedAt: now },
        { key: "work:c", seconds: 1, updatedAt: now },
        { key: "work:d", seconds: 10, updatedAt: 1 },
      ]),
    );
    expect([...workPositions()]).toEqual([
      ["a", { seconds: 63 }],
      ["b", { seconds: 200 }],
    ]);
    expect(playbackTime(63.5)).toBe("01:03");
    expect(playbackTime(3661)).toBe("01:01:01");
  });

  it("stores the actual duration, independent of library metadata", () => {
    remember("work:abc:version:long", 180);
    expect(workPositions().get("abc")).toEqual({ seconds: 180, fraction: 0.6 });
  });

  it("merges legacy episode keys with the newest point and clears both on completion", () => {
    const video = media();
    const key = "work:abc:version:part-2";
    const now = Date.now();
    localStorage.setItem(
      "shadow-mdc:playback:v1",
      JSON.stringify([
        { key, seconds: 43, updatedAt: now - 1 },
        { key: "work:abc:ep:part-2:version:part-2", seconds: 96, updatedAt: now },
      ]),
    );
    bind(video, key);
    video.dispatchEvent(new Event("loadedmetadata"));
    expect(video.currentTime).toBe(96);
    expect([...workPositions()]).toEqual([["abc", { seconds: 96 }]]);
    video.dispatchEvent(new Event("ended"));
    expect(workPositions().size).toBe(0);
  });

  it("never stores a station URL in place of an item or episode ID", () => {
    remember("tube:demo:https://example.com/watch?session=example");
    remember('hpp:demo:item:version:["line","/watch?id=123"]');
    expect(localStorage.getItem("shadow-mdc:playback:v1")).toBeNull();
  });
});
