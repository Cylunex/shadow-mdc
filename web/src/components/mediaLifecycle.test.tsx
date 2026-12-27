import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { memoryStorage } from "../test/storage";
import { orderedSources, playSourceSchema } from "../lib/playbackSources";
import { CoverImage } from "./CoverImage";
import { InAppPlayer, type PlayerSource } from "./InAppPlayer";
import { Lightbox } from "./Lightbox";

vi.mock("../api", () => ({
  appUrl: (path: string) => path,
  api: { swipeMediaProxyUrl: (path: string) => path },
}));

class FakeHls {
  static Events = { MANIFEST_PARSED: "manifest", ERROR: "error" };
  static isSupported = () => true;
  static instances: FakeHls[] = [];
  callbacks = new Map<string, (...args: unknown[]) => void>();
  loadSource = vi.fn();
  attachMedia = vi.fn();
  destroy = vi.fn();
  startLoad = vi.fn();
  constructor() {
    FakeHls.instances.push(this);
  }
  on(event: string, callback: (...args: unknown[]) => void) {
    this.callbacks.set(event, callback);
  }
}

const source = (url: string): PlayerSource => ({ kind: "vod", label: url, url, playable_in_app: true });

describe("media component lifecycle", () => {
  let container: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    vi.stubGlobal("localStorage", memoryStorage());
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal("Hls", FakeHls);
    FakeHls.instances = [];
    vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
    vi.spyOn(HTMLMediaElement.prototype, "pause").mockImplementation(() => undefined);
    vi.spyOn(HTMLMediaElement.prototype, "load").mockImplementation(() => undefined);
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    document.querySelectorAll('script[src="/vendor/hls.min.js"]').forEach((script) => script.remove());
  });

  it("retries a new cover after the previous image failed", async () => {
    await act(async () => root.render(<CoverImage src="/missing.jpg" />));
    await act(async () => container.querySelector("img")!.dispatchEvent(new Event("error")));
    expect(container.querySelector("img")).toBeNull();
    await act(async () => root.render(<CoverImage src="/replacement.jpg" />));
    expect(container.querySelector("img")?.getAttribute("src")).toBe("/replacement.jpg");
  });

  it("does not attach HLS after a delayed loader finishes on an unmounted player", async () => {
    vi.stubGlobal("Hls", undefined);
    await act(async () => root.render(<InAppPlayer sources={[source("/a.m3u8")]} />));
    const script = document.querySelector<HTMLScriptElement>('script[src="/vendor/hls.min.js"]')!;
    expect(script).not.toBeNull();
    await act(async () => root.render(null));
    vi.stubGlobal("Hls", FakeHls);
    await act(async () => script.dispatchEvent(new Event("load")));
    expect(FakeHls.instances).toHaveLength(0);
  });

  it("destroys the old HLS session and ignores its late error callbacks", async () => {
    const report = vi.fn();
    await act(async () => root.render(<InAppPlayer sources={[source("/a.m3u8")]} onReport={report} />));
    const old = FakeHls.instances[0]!;
    await act(async () => root.render(<InAppPlayer sources={[source("/b.m3u8")]} onReport={report} />));
    expect(old.destroy).toHaveBeenCalledOnce();
    expect(FakeHls.instances[1]?.loadSource).toHaveBeenCalledWith("/b.m3u8");
    await act(async () => old.callbacks.get("error")?.("error", { fatal: true, details: "late" }));
    expect(report).not.toHaveBeenCalled();
    expect(FakeHls.instances[1]?.destroy).not.toHaveBeenCalled();
  });

  it("resets source selection when the movie changes", async () => {
    await act(async () => root.render(<InAppPlayer sources={[source("/a.mp4"), source("/b.mp4")]} />));
    const video = container.querySelector("video")!;
    await act(async () => video.dispatchEvent(new Event("error")));
    expect(container.querySelector("video")?.getAttribute("src")).toBe("/b.mp4");
    await act(async () => root.render(<InAppPlayer sources={[source("/c.mp4")]} />));
    expect(container.querySelector("video")?.getAttribute("src")).toBe("/c.mp4");
    expect(HTMLMediaElement.prototype.pause).toHaveBeenCalled();
  });

  it("does not revisit failed sources when the parent recreates the same list", async () => {
    const render = () => <InAppPlayer sources={[source("/a.mp4"), source("/b.mp4")]} />;
    await act(async () => root.render(render()));
    await act(async () => container.querySelector("video")!.dispatchEvent(new Event("error")));
    expect(container.querySelector("video")?.getAttribute("src")).toBe("/b.mp4");
    await act(async () => root.render(render()));
    await act(async () => container.querySelector("video")!.dispatchEvent(new Event("error")));
    expect(container.querySelector("video")?.getAttribute("src")).toBe("/b.mp4");
    expect(container.textContent).toContain("媒体错误");
  });

  it("continues a work across refreshed URLs and resets when the work identity changes", async () => {
    await act(async () => root.render(<InAppPlayer playbackKey="work:a" sources={[source("/a.mp4?v=1")]} />));
    const first = container.querySelector("video")!;
    Object.defineProperty(first, "duration", { value: 600 });
    await act(async () => first.dispatchEvent(new Event("loadedmetadata")));
    first.currentTime = 120;
    await act(async () => root.render(<InAppPlayer playbackKey="work:a" sources={[source("/a.mp4?v=2")]} />));
    const refreshed = container.querySelector("video")!;
    Object.defineProperty(refreshed, "duration", { value: 600 });
    await act(async () => refreshed.dispatchEvent(new Event("loadedmetadata")));
    expect(refreshed.currentTime).toBe(120);
    await act(async () => root.render(<InAppPlayer playbackKey="work:b" sources={[source("/a.mp4?v=2")]} />));
    const other = container.querySelector("video")!;
    expect(other).not.toBe(refreshed);
    Object.defineProperty(other, "duration", { value: 600 });
    await act(async () => other.dispatchEvent(new Event("loadedmetadata")));
    expect(other.currentTime).toBe(0);
  });

  it.each(["manual", "failover"])(
    "preserves position during %s source changes without stored progress",
    async (mode) => {
      await act(async () => root.render(<InAppPlayer sources={[source("/a.mp4"), source("/b.mp4")]} />));
      const video = container.querySelector("video")!;
      Object.defineProperty(video, "duration", { value: 600 });
      await act(async () => video.dispatchEvent(new Event("loadedmetadata")));
      video.currentTime = 72;
      await act(async () => {
        if (mode === "manual") {
          const buttons = container.querySelectorAll<HTMLButtonElement>(".in-app-player-sources button");
          buttons[1]!.click();
        } else {
          video.dispatchEvent(new Event("error"));
        }
      });
      expect(video.getAttribute("src")).toBe("/b.mp4");
      video.currentTime = 0;
      await act(async () => video.dispatchEvent(new Event("loadedmetadata")));
      expect(video.currentTime).toBe(72);
    },
  );

  it("keeps a requested timestamp if a mirror fails before metadata arrives", async () => {
    const sources = [source("/first.mp4"), source("/second.mp4")];
    await act(async () => root.render(<InAppPlayer initialPosition={42} sources={sources} />));
    const video = container.querySelector("video")!;
    await act(async () => video.dispatchEvent(new Event("error")));
    expect(video.getAttribute("src")).toBe("/second.mp4");
    Object.defineProperty(video, "duration", { value: 600 });
    await act(async () => video.dispatchEvent(new Event("loadedmetadata")));
    expect(video.currentTime).toBe(42);
  });

  it.each(["other", null])("does not transfer a position from a named cut to %s", async (version) => {
    const sources = [
      { ...source("/a.mp4"), version_id: "main" },
      { ...source("/b.mp4"), version_id: version },
    ];
    await act(async () => root.render(<InAppPlayer sources={sources} />));
    const video = container.querySelector("video")!;
    Object.defineProperty(video, "duration", { value: 600 });
    await act(async () => video.dispatchEvent(new Event("loadedmetadata")));
    video.currentTime = 72;
    await act(async () =>
      container.querySelectorAll<HTMLButtonElement>(".in-app-player-sources button")[1]!.click(),
    );
    video.currentTime = 0;
    await act(async () => video.dispatchEvent(new Event("loadedmetadata")));
    expect(video.currentTime).toBe(0);
  });

  it("focuses the lightbox, keeps keys inside it and restores focus on close", async () => {
    const opener = document.createElement("button");
    document.body.append(opener);
    opener.focus();
    const close = vi.fn();
    const index = vi.fn();
    const pageKey = vi.fn();
    window.addEventListener("keydown", pageKey);
    await act(async () =>
      root.render(<Lightbox urls={["/a.jpg", "/b.jpg"]} index={5} onClose={close} onIndex={index} />),
    );
    const dialog = container.querySelector<HTMLElement>('[role="dialog"]')!;
    expect(document.activeElement).toBe(dialog);
    expect(document.body.style.overflow).toBe("hidden");
    expect(container.querySelector("img")?.getAttribute("src")).toBe("/b.jpg");
    await act(async () =>
      dialog.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })),
    );
    expect(index).toHaveBeenCalledWith(0);
    expect(pageKey).not.toHaveBeenCalled();
    await act(async () => dialog.dispatchEvent(new KeyboardEvent("keydown", { key: "Tab", bubbles: true })));
    expect(document.activeElement?.getAttribute("aria-label")).toBe("关闭预览");
    await act(async () => (document.activeElement as HTMLElement).click());
    expect(close).toHaveBeenCalledOnce();
    await act(async () => root.render(null));
    expect(document.activeElement).toBe(opener);
    expect(document.body.style.overflow).toBe("");
    window.removeEventListener("keydown", pageKey);
    opener.remove();
  });
  it("refreshes an expired address once and does not jump to another cut", async () => {
    const original = { ...source("/original.m3u8"), version_id: "cd1", source_id: "source-a" };
    const otherCut = { ...source("/other.m3u8"), version_id: "cd2", source_id: "source-b" };
    const refresh = vi.fn().mockResolvedValue({ ...original, url: "/refreshed.m3u8" });
    await act(async () =>
      root.render(
        <InAppPlayer playbackKey="work:one" sources={[original, otherCut]} onRefreshSource={refresh} />,
      ),
    );
    await act(async () => FakeHls.instances[0]!.callbacks.get("error")?.("error", { fatal: true }));
    expect(refresh).toHaveBeenCalledOnce();
    expect(FakeHls.instances[1]?.loadSource).toHaveBeenCalledWith("/refreshed.m3u8");
    await act(async () => FakeHls.instances[1]!.callbacks.get("error")?.("error", { fatal: true }));
    expect(refresh).toHaveBeenCalledOnce();
    expect(FakeHls.instances).toHaveLength(2);
    expect(container.textContent).toContain("HLS");
  });

  it("uses explicit HLS format for an address without an extension", async () => {
    await act(async () =>
      root.render(
        <InAppPlayer
          sources={[
            {
              ...source("/signed?id=one"),
              mime_type: "application/vnd.apple.mpegurl",
            },
          ]}
        />,
      ),
    );
    expect(FakeHls.instances[0]?.loadSource).toHaveBeenCalledWith("/signed?id=one");
  });

  it.each([true, false])(
    "switches local tracks without restarting the video (embedded=%s)",
    async (embedded) => {
      const local = playSourceSchema.parse({
        ...source("/local.mp4"),
        kind: "local",
        subtitle_url: "/legacy",
        subtitles: [
          { url: "/broken", label: "missing.srt", language: "ja", default: true },
          { url: "/zh", label: "film.zh.srt", language: "zh-Hans" },
          { url: "/zh2", label: "film.zh.vtt", language: "zh-Hans" },
          { url: "/en", label: "film.eng.sdh.vtt", language: "en", hearing_impaired: true },
        ],
      });
      const sources = orderedSources({ sources: [source("/other.mp4"), local], chosen: local });
      const report = vi.fn();
      await act(async () =>
        root.render(<InAppPlayer embedded={embedded} sources={sources} onReport={report} />),
      );
      const video = container.querySelector("video")!;
      video.currentTime = 48;
      const track = () => video.querySelector("track")!;
      expect(track().getAttribute("src")).toBe("/broken");
      await act(async () => track().dispatchEvent(new Event("error", { bubbles: false })));
      expect(track().getAttribute("src")).toBe("/zh");
      expect(track().getAttribute("srclang")).toBe("zh-Hans");
      expect(report).toHaveBeenCalledWith(expect.stringContaining("简体中文"));
      const select = container.querySelector<HTMLSelectElement>('select[aria-label="选择字幕"]')!;
      expect(select.options[1]?.textContent).toBe("简体中文 · film.zh.srt");
      expect(select.options[2]?.textContent).toBe("简体中文 · film.zh.vtt");
      await act(async () => {
        select.value = "/en";
        select.dispatchEvent(new Event("change", { bubbles: true }));
      });
      expect(track().getAttribute("src")).toBe("/en");
      expect(track().getAttribute("kind")).toBe("captions");
      await act(async () => container.querySelector<HTMLButtonElement>('[aria-label="隐藏字幕"]')!.click());
      expect(track()).toBeNull();
      await act(async () => container.querySelector<HTMLButtonElement>('[aria-label="显示字幕"]')!.click());
      expect(track().getAttribute("src")).toBe("/en");
      expect(video.currentTime).toBe(48);
      expect(video.getAttribute("src")).toBe("/local.mp4");
      expect(video.play).toHaveBeenCalledTimes(1);
    },
  );

  it("keeps playing after all sidecars fail and allows retry without fetching another source", async () => {
    const local = { ...source("/film.mp4"), kind: "local", subtitle_url: "/sidecar" };
    await act(async () => root.render(<InAppPlayer sources={[local, source("/other.mp4")]} />));
    await act(async () => container.querySelector("track")!.dispatchEvent(new Event("error")));
    expect(container.querySelector("track")).toBeNull();
    await act(async () => container.querySelector<HTMLButtonElement>('[aria-label="重试字幕"]')!.click());
    expect(container.querySelector("track")?.getAttribute("src")).toBe("/sidecar");
    expect(container.querySelector("video")?.getAttribute("src")).toBe("/film.mp4");
  });

  it("opens a timed frame at zero and leaves the old point intact on early exit", async () => {
    const playback = { ...source("/local/a?revision=r1"), kind: "local", version_id: "a" };
    const history = JSON.stringify([{ key: "work:one:version:a", seconds: 42, updatedAt: Date.now() }]);
    localStorage.setItem("shadow-mdc:playback:v1", history);
    await act(async () =>
      root.render(<InAppPlayer playbackKey="work:one" initialPosition={0} sources={[playback]} />),
    );
    const video = container.querySelector("video")!;
    Object.defineProperty(video, "duration", { value: 70 });
    await act(async () => video.dispatchEvent(new Event("loadedmetadata")));
    expect(video.currentTime).toBe(0);
    await act(async () => video.dispatchEvent(new Event("seeked")));
    await act(async () => root.render(null));
    expect(localStorage.getItem("shadow-mdc:playback:v1")).toBe(history);
  });

  it("chooses the latest available cut unless explicitly overridden and isolates other works", async () => {
    const sources = [
      { ...source("/a.mp4"), version_id: "a" },
      { ...source("/b.mp4"), version_id: "b" },
      { ...source("/failed.mp4"), version_id: "failed", probe_ok: false },
    ];
    const entry = (key: string, seconds: number) => ({ key, seconds, updatedAt: Date.now() });
    localStorage.setItem(
      "shadow-mdc:playback:v1",
      JSON.stringify([
        entry("work:one:version:a", 15),
        entry("work:one:version:b", 72),
        entry("work:one:version:failed", 81),
        entry("work:one:version:absent", 110),
        entry("work:other:version:a", 95),
      ]),
    );
    await act(async () => root.render(<InAppPlayer playbackKey="work:one" sources={sources} />));
    const video = container.querySelector("video")!;
    expect(video.getAttribute("src")).toBe("/b.mp4");
    Object.defineProperty(video, "duration", { value: 600 });
    await act(async () => video.dispatchEvent(new Event("loadedmetadata")));
    expect(video.currentTime).toBe(72);
    await act(async () => root.render(null));
    await act(async () =>
      root.render(<InAppPlayer playbackKey="work:one" initialIndex={0} sources={sources} />),
    );
    expect(container.querySelector("video")?.getAttribute("src")).toBe("/a.mp4");
  });

  it("discards a late refresh when manually switching versions and allows the new source to recover", async () => {
    const versions = ["a", "b", "c"].map((id) => ({
      ...source("/" + id + ".mp4"),
      version_id: id === "b" ? "b" : "a",
      source_id: id,
    }));
    let release!: (value: PlayerSource | null) => void;
    const refresh = vi.fn((item: PlayerSource, _signal: AbortSignal) =>
      item.source_id === "a"
        ? new Promise<PlayerSource | null>((resolve) => {
            release = resolve;
          })
        : Promise.resolve({ ...item, url: "/new-b.mp4" }),
    );
    await act(async () => root.render(<InAppPlayer sources={versions} onRefreshSource={refresh} />));
    const video = container.querySelector("video")!;
    await act(async () => video.dispatchEvent(new Event("error")));
    await act(async () =>
      container.querySelectorAll<HTMLButtonElement>(".in-app-player-sources button")[1]!.click(),
    );
    expect(refresh.mock.calls[0]?.[1].aborted).toBe(true);
    await act(async () => video.dispatchEvent(new Event("error")));
    expect(video.getAttribute("src")).toBe("/new-b.mp4");
    await act(async () => release(null));
    expect(video.getAttribute("src")).toBe("/new-b.mp4");
    expect(refresh).toHaveBeenCalledTimes(2);
  });
});
