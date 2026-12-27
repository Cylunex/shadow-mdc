import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "../api";
import { ExternalPlaybackError, responseError } from "../lib/httpError";
import type { PlayerSource } from "../components/InAppPlayer";
import { memoryStorage } from "../test/storage";
import { workSchema } from "../model";
import { SwipeFeedView } from "./SwipeFeedView";

vi.mock("../api", () => ({
  appUrl: (path: string) => path,
  api: {
    swipeFeed: vi.fn(),
    swipeResolve: vi.fn(),
    swipeSites: vi.fn(),
    swipeCategories: vi.fn(),
    workPlayResolve: vi.fn(),
  },
}));
vi.mock("../components/CoverImage", () => ({
  CoverImage: ({ src, fetchPriority }: { src: string; fetchPriority?: string }) => (
    <img alt="" src={src} data-priority={fetchPriority} />
  ),
}));
vi.mock("../components/InAppPlayer", () => ({
  prepareSwipePlayer: vi.fn(),
  InAppPlayer: ({
    sources,
    playbackKey,
    onEnded,
    onPlaybackStarted,
  }: {
    sources: PlayerSource[];
    playbackKey?: string;
    onEnded?: () => void;
    onPlaybackStarted?: () => void;
  }) => (
    <div
      data-player-source={sources[0]?.url}
      data-progress={playbackKey}
      data-version={sources[0]?.version_id}
    >
      <button onClick={onPlaybackStarted}>模拟起播</button>
      <button onClick={onEnded}>模拟播完</button>
    </div>
  ),
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

const chosen = { id: "episode-1", title: "第一集" };
const play = (id = "a") => ({
  episodes: [chosen],
  chosen,
  expiresAt: null,
  qualities: [
    { url: `https://example.com/${id}.mp4`, source_id: "line", label: "默认", mime_type: "video/mp4" },
  ],
});
const items = ["a", "b", "c", "d"].map((id) => ({ site: "fixture", id, ticket: id, title: id }));
const works = ["first", "second"].map((id) =>
  workSchema.parse({
    id,
    title: id,
    family: "fixture",
    category: "Other",
    has_local_media: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  }),
);

class CardObserver {
  static instances: CardObserver[] = [];
  targets = new Set<Element>();
  constructor(private callback: IntersectionObserverCallback) {
    CardObserver.instances.push(this);
  }
  observe(target: Element) {
    this.targets.add(target);
  }
  disconnect() {
    this.targets.clear();
  }
  show(target: Element) {
    if (!this.targets.has(target)) return;
    this.callback(
      [{ target, isIntersecting: true, intersectionRatio: 1 } as IntersectionObserverEntry],
      this as unknown as IntersectionObserver,
    );
  }
}

describe("SwipeFeedView request lifecycle", () => {
  let container: HTMLDivElement;
  let root: Root;
  const report = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal("localStorage", memoryStorage());
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal("IntersectionObserver", CardObserver);
    CardObserver.instances = [];
    vi.mocked(api.swipeFeed).mockResolvedValue({ items, hasMore: false });
    vi.mocked(api.swipeResolve).mockResolvedValue(play());
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  async function render() {
    await act(async () =>
      root.render(<SwipeFeedView works={works} loading={false} onOpenDetail={vi.fn()} report={report} />),
    );
  }

  async function show(key: string) {
    const card = container.querySelector(`[data-swipe-key="${key}"]`);
    if (!card) throw new Error(`Missing card: ${key}`);
    await act(async () => {
      [...CardObserver.instances].forEach((observer) => observer.show(card));
    });
  }

  async function click(label: string, parent: ParentNode = container) {
    const button = [...parent.querySelectorAll("button")].find((node) => node.textContent === label);
    if (!button) throw new Error(`Missing button: ${label}`);
    await act(async () => button.click());
  }

  function playerUrl() {
    return container.querySelector("[data-player-source]")?.getAttribute("data-player-source");
  }

  it("restarts an expired library cursor with the same filter and seed", async () => {
    const read = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        Response.json({
          items: [{ id: "old", title: "old", actors: [], tags: [] }],
          next_cursor: "expired",
          total: 2,
        }),
      )
      .mockResolvedValueOnce(Response.json({ detail: "invalid catalog cursor" }, { status: 400 }))
      .mockResolvedValueOnce(
        Response.json({
          items: [{ id: "fresh", title: "fresh", actors: [], tags: [] }],
          next_cursor: null,
          total: 1,
        }),
      );
    vi.stubGlobal("fetch", read);
    await act(async () => root.render(<SwipeFeedView pagedLibrary onOpenDetail={vi.fn()} report={report} />));
    await click("本库");
    await show("old");
    await click("分页已失效，重新加载");
    const requests = read.mock.calls.map(([, init]) => JSON.parse(String(init?.body)));
    expect(requests.map((request) => request.cursor)).toEqual([null, "expired", null]);
    expect(requests[2]).toEqual(requests[0]);
    expect(container.querySelector('[data-swipe-key="fresh"]')).not.toBeNull();
    expect(container.querySelector('[data-swipe-key="old"]')).toBeNull();
  });

  it("uses one queue cursor and resolves work versions via the queue", async () => {
    await act(async () => root.render(<SwipeFeedView pagedLibrary onOpenDetail={vi.fn()} report={report} />));
    const work = { ...items[0]!, site: "queue", siteName: "本库 · 网盘" };
    vi.mocked(api.swipeFeed)
      .mockResolvedValueOnce({ items: [work, ...items], nextCursor: "mixed", hasMore: true })
      .mockResolvedValueOnce({ items: [work, { ...items[0]!, id: "extra" }], nextCursor: null });
    await click("混刷");
    expect(api.swipeFeed).toHaveBeenLastCalledWith(
      expect.objectContaining({ mode: "mixed", seed: expect.any(Number) }),
      expect.anything(),
    );
    await show("queue::a");
    expect(api.swipeResolve).toHaveBeenCalledWith(
      expect.objectContaining({ site: "queue", ticket: "a" }),
      expect.anything(),
    );
    expect(api.workPlayResolve).not.toHaveBeenCalled();
    expect(container.textContent).toContain("全部来源");
    expect(container.querySelector("[data-progress]")?.getAttribute("data-progress")).toBe("work:a");
    expect(container.querySelector("[data-version]")?.getAttribute("data-version")).toBe(chosen.id);
    await show("fixture::d");
    expect(api.swipeFeed).toHaveBeenLastCalledWith(
      expect.objectContaining({ cursor: "mixed" }),
      expect.anything(),
    );
    expect(container.querySelectorAll('[data-swipe-key="queue::a"]')).toHaveLength(1);
    expect(container.querySelector('[data-swipe-key="fixture::extra"]')).toBeTruthy();
  });

  it("keeps the library usable when the online directory fails", async () => {
    await act(async () => root.render(<SwipeFeedView pagedLibrary onOpenDetail={vi.fn()} report={report} />));
    vi.mocked(api.swipeFeed).mockResolvedValueOnce({
      items: [{ ...items[0]!, site: "queue" }],
      failures: ["在线站点"],
      hasMore: false,
    });
    await click("混刷");
    expect(container.querySelector('[data-swipe-key="queue::a"]')).toBeTruthy();
    expect(container.textContent).toContain("1 个来源暂不可用");
  });

  it("mixes sources beyond the first 24, keeping search terms out of saved preferences", async () => {
    HTMLDialogElement.prototype.showModal = vi.fn();
    HTMLDialogElement.prototype.close = vi.fn();
    const sources = Array.from({ length: 51 }, (_, id) => ({
      id: `tube:${id}`,
      name: `站点${id}`,
      version: "tube",
      kind: "tube" as const,
      capabilities: ["feed", "search", "catalog"],
    }));
    vi.mocked(api.swipeSites).mockResolvedValue({
      sites: [...sources, { ...sources[0]!, id: "hpp:0", name: "测试插件", kind: "hpp" }],
      unavailable: 0,
    });
    vi.mocked(api.swipeCategories).mockResolvedValue([{ id: "key", label: "今日" }]);
    await render();
    expect(api.swipeSites).not.toHaveBeenCalled();
    await click("选源");
    await click("站点50");
    expect(api.swipeCategories).toHaveBeenCalledWith("tube:50", expect.any(AbortSignal));
    await click("测试插件");
    expect(vi.mocked(api.swipeCategories).mock.calls[0]?.[1]?.aborted).toBe(true);
    const input = container.querySelector<HTMLInputElement>('[aria-label="搜索影片"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "  关键词  ");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await click("搜索并刷");
    expect(api.swipeFeed).toHaveBeenLastCalledWith(
      expect.objectContaining({ sites: ["tube:50", "hpp:0"], query: "关键词", cursor: null }),
      expect.any(AbortSignal),
    );
    expect(localStorage.getItem("shadow-mdc:swipe:sources")).toEqual('["tube:50","hpp:0"]');
  });

  it("uses the actual TVBox version and keeps it if an explicit switch fails", async () => {
    const backup = { id: "b", title: "第一集", line: "备用" };
    const card = { ...items[0]!, site: "tvbox:a" };
    vi.mocked(api.swipeFeed).mockResolvedValueOnce({ items: [card], hasMore: false });
    vi.mocked(api.swipeResolve)
      .mockResolvedValueOnce({
        ...play(),
        chosen: backup,
        episodes: [chosen, backup],
        actual_source_id: "b",
        fallback_reason: "probe_failed",
      })
      .mockRejectedValueOnce(Error("不可用"));
    await render();
    await show("tvbox:a::a");
    expect(container.textContent).toContain("已自动切换到 备用");
    expect(container.querySelector("[data-version]")?.getAttribute("data-version")).toBe("b");
    const select = container.querySelector<HTMLSelectElement>('[aria-label="线路与分集"]')!;
    await act(async () => {
      select.selectedIndex = 0;
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(api.swipeResolve).toHaveBeenLastCalledWith(
      expect.objectContaining({
        policy: "locked",
        selection: { id: chosen.id, playlistId: null },
      }),
      expect.anything(),
    );
    expect(container.querySelector("[data-version]")?.getAttribute("data-version")).toBe("b");
  });

  it("starts a new episode without crossing cards, and advances only when continuous play is enabled", async () => {
    const scroll = vi.fn();
    const second = { id: "episode-2", playlistId: "p", title: "第二集" };
    vi.mocked(api.swipeResolve)
      .mockResolvedValueOnce({ ...play(), episodes: [chosen, second] })
      .mockResolvedValueOnce({ ...play("second"), episodes: [chosen, second], chosen: second });
    await render();
    container.querySelector<HTMLElement>(".swipe-feed-scroller")!.scrollBy = scroll;
    await show("fixture::a");
    const select = container.querySelector<HTMLSelectElement>('[aria-label="线路与分集"]')!;
    await act(async () => {
      select.selectedIndex = 1;
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(api.swipeResolve).toHaveBeenLastCalledWith(
      {
        site: "fixture",
        ticket: "a",
        reason: "play",
        selection: { id: second.id, playlistId: "p" },
      },
      expect.any(AbortSignal),
    );
    expect(playerUrl()).toContain("second.mp4");
    expect(container.querySelector("[data-progress]")?.getAttribute("data-progress")).toBe("fixture:a");
    expect(container.querySelector("[data-version]")?.getAttribute("data-version")).toBe('["p","episode-2"]');
    await click("模拟播完");
    expect(scroll).toHaveBeenCalledTimes(1);
    await click("连播");
    await show("fixture::b");
    expect(vi.mocked(api.swipeResolve).mock.calls.at(-1)?.[0].selection).toBeUndefined();
    await click("模拟播完");
    expect(scroll).toHaveBeenCalledTimes(1);
  });

  it("loads only the current poster until playback starts and then warms one neighbor", async () => {
    vi.mocked(api.swipeFeed).mockResolvedValue({
      items: items.map((item) => ({ ...item, cover: "/" + item.id })),
      hasMore: false,
    });
    const posters = () =>
      Array.from(container.querySelectorAll("img"), (img) => [img.getAttribute("src"), img.dataset.priority]);
    await render();
    expect(posters()).toEqual([["/a", "high"]]);
    await show("fixture::a");
    expect(posters()).toEqual([]);
    await click("模拟起播");
    expect(posters()).toEqual([["/b", "low"]]);
    await show("fixture::b");
    expect(posters()).toEqual([]);
    await click("模拟起播");
    expect(posters()).toEqual([["/c", "low"]]);
  });

  it("prepares one card after playback, reuses the request and cancels when continuous play stops", async () => {
    vi.useFakeTimers();
    vi.spyOn(document, "hidden", "get").mockReturnValue(false);
    try {
      const ready = deferred<Awaited<ReturnType<typeof api.swipeResolve>>>();
      const pending = deferred<Awaited<ReturnType<typeof api.swipeResolve>>>();
      const resolve = vi.mocked(api.swipeResolve);
      resolve
        .mockResolvedValueOnce(play())
        .mockReturnValueOnce(ready.promise)
        .mockReturnValueOnce(pending.promise);
      await render();
      await show("fixture::a");
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(resolve).toHaveBeenCalledTimes(1);
      await click("模拟起播");
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(resolve.mock.calls[1]?.[0]).toMatchObject({ ticket: "b", reason: "preload" });
      await show("fixture::b");
      expect(resolve).toHaveBeenCalledTimes(2);
      expect(resolve.mock.calls[1]?.[1]?.aborted).toBe(false);
      await act(async () => ready.resolve(play("b")));
      expect(playerUrl()).toContain("b.mp4");
      await click("模拟起播");
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(resolve.mock.calls[2]?.[0]).toMatchObject({ ticket: "c", reason: "preload" });
      await click("连播");
      expect(resolve.mock.calls[2]?.[1]?.aborted).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("lets a failed card retry with a fresh playback URL", async () => {
    vi.mocked(api.swipeResolve).mockRejectedValueOnce(new Error("failed"));
    await render();
    await show("fixture::a");
    await click("重新解析");
    expect(vi.mocked(api.swipeResolve).mock.calls.at(-1)?.[0].reason).toBe("refresh");
    expect(playerUrl()).toContain("a.mp4");
  });

  it("keeps the current resolve alive when the next page arrives", async () => {
    const page = deferred<Awaited<ReturnType<typeof api.swipeFeed>>>();
    const resolve = deferred<Awaited<ReturnType<typeof api.swipeResolve>>>();
    vi.mocked(api.swipeFeed)
      .mockResolvedValueOnce({ items, hasMore: true, nextCursor: "next" })
      .mockReturnValueOnce(page.promise);
    vi.mocked(api.swipeResolve).mockReturnValue(resolve.promise);
    await render();
    await show("fixture::b");
    const signal = vi.mocked(api.swipeResolve).mock.calls[0]?.[1];
    await act(async () =>
      page.resolve({ items: [{ site: "fixture", ticket: "e", id: "e" }], hasMore: false }),
    );
    expect(api.swipeResolve).toHaveBeenCalledTimes(1);
    expect(signal?.aborted).toBe(false);
    await act(async () => resolve.resolve(play("b")));
    expect(playerUrl()).toBe("https://example.com/b.mp4");
  });

  it("pauses failed pagination until the user retries", async () => {
    vi.mocked(api.swipeFeed)
      .mockResolvedValueOnce({ items, hasMore: true, nextCursor: "next" })
      .mockRejectedValueOnce(new Error("temporarily unavailable"))
      .mockResolvedValueOnce({ items: [{ site: "fixture", ticket: "e", id: "e" }], hasMore: false });
    await render();
    await show("fixture::b");
    await show("fixture::c");
    expect(api.swipeFeed).toHaveBeenCalledTimes(2);
    await click("重试加载");
    expect(api.swipeFeed).toHaveBeenCalledTimes(3);
    expect(container.querySelector('[data-swipe-key="fixture::e"]')).not.toBeNull();
    expect(api.swipeResolve).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["a", "a"],
    ["fixture-title-xhAb123", "xhAb123"],
  ])("loads the published player for %s only on demand and unmounts it on swipe", async (slug, token) => {
    vi.mocked(api.swipeResolve).mockResolvedValueOnce({
      ...play(),
      qualities: [],
      official_page: "https://example.com/videos/" + slug,
    });
    await render();
    await show("fixture::a");
    expect(container.querySelector("iframe")).toBeNull();
    await click("在此播放");
    const frame = container.querySelector("iframe");
    expect(frame?.src).toBe("https://example.com/embed/" + token);
    expect(frame?.getAttribute("referrerpolicy")).toBe("no-referrer");
    expect(frame?.getAttribute("sandbox")).not.toContain("allow-popups");
    await show("fixture::b");
    expect(container.querySelector("iframe")).toBeNull();
  });

  it("aborts old requests and clears the resolving indicator on a cache hit", async () => {
    const pending = deferred<Awaited<ReturnType<typeof api.swipeResolve>>>();
    vi.mocked(api.swipeResolve).mockResolvedValueOnce(play()).mockReturnValueOnce(pending.promise);
    await render();
    await show("fixture::a");
    await show("fixture::b");
    expect(playerUrl()).toBeUndefined();
    const signal = vi.mocked(api.swipeResolve).mock.calls[1]?.[1];
    await show("fixture::a");
    expect(signal?.aborted).toBe(true);
    expect(playerUrl()).toBe("https://example.com/a.mp4");
    expect(container.textContent).not.toContain("解析中");
    await act(async () => pending.resolve(play("b")));
    expect(playerUrl()).toBe("https://example.com/a.mp4");
    expect(api.swipeResolve).toHaveBeenCalledTimes(2);
  });

  it("retries empty results when revisiting a card", async () => {
    vi.mocked(api.swipeResolve).mockResolvedValueOnce({ ...play(), qualities: [] });
    await render();
    await show("fixture::a");
    await show("fixture::b");
    await show("fixture::a");
    expect(api.swipeResolve).toHaveBeenCalledTimes(3);
    expect(playerUrl()).toBe("https://example.com/a.mp4");
  });

  it("refreshes expired media links", async () => {
    let now = 1000;
    vi.spyOn(Date, "now").mockImplementation(() => now);
    await render();
    await show("fixture::a");
    await show("fixture::b");
    now += 5 * 60 * 1000 + 1;
    await show("fixture::a");
    expect(api.swipeResolve).toHaveBeenCalledTimes(3);
  });

  it("bounds cached media links during a long session", async () => {
    vi.mocked(api.swipeFeed).mockResolvedValue({
      items: Array.from({ length: 49 }, (_, id) => ({ site: "fixture", id, ticket: String(id) })),
      hasMore: false,
    });
    await render();
    for (let id = 0; id < 49; id += 1) await show(`fixture::${id}`);
    await show("fixture::0");
    expect(api.swipeResolve).toHaveBeenCalledTimes(50);
  });

  it("aborts a pending tube resolve on unmount", async () => {
    const pending = deferred<Awaited<ReturnType<typeof api.swipeResolve>>>();
    vi.mocked(api.swipeResolve).mockReturnValue(pending.promise);
    await render();
    await show("fixture::a");
    const signal = vi.mocked(api.swipeResolve).mock.calls[0]?.[1];
    await act(async () => root.render(null));
    expect(signal?.aborted).toBe(true);
    await act(async () => pending.resolve({ ...play(), qualities: [] }));
    expect(report).not.toHaveBeenCalled();
  });

  it("normalizes identifiers and removes duplicate cards within a page", async () => {
    vi.mocked(api.swipeFeed).mockResolvedValue({
      items: [
        { site: "fixture", id: 1, ticket: "x" },
        { site: "fixture", id: "1", ticket: "y" },
      ],
      hasMore: false,
    });
    await render();
    expect(container.querySelectorAll("[data-swipe-key]")).toHaveLength(1);
    await show("fixture::1");
    expect(api.swipeResolve).toHaveBeenCalledWith(
      { site: "fixture", ticket: "x", selection: undefined, reason: "play" },
      expect.any(AbortSignal),
    );
  });

  it("keeps the latest library selection when responses arrive out of order", async () => {
    const first = deferred<Awaited<ReturnType<typeof api.workPlayResolve>>>();
    const second = deferred<Awaited<ReturnType<typeof api.workPlayResolve>>>();
    vi.mocked(api.workPlayResolve).mockImplementation((id) =>
      id === "first" ? first.promise : second.promise,
    );
    await render();
    await click("本库");
    await click("在线播放", container.querySelector('[data-swipe-key="first"]')!);
    await click("在线播放", container.querySelector('[data-swipe-key="second"]')!);
    const source = (id: string) => ({
      work_id: id,
      emby_in_library: false,
      sources: [{ kind: "vod", label: id, url: `https://example.com/${id}.mp4`, playable_in_app: true }],
    });
    await act(async () => second.resolve(source("second")));
    await act(async () => first.resolve(source("first")));
    expect(playerUrl()).toBe("https://example.com/second.mp4");
    expect(vi.mocked(api.workPlayResolve).mock.calls[0]?.[1]?.aborted).toBe(true);
    await show("first");
    expect(playerUrl()).toBeUndefined();
  });

  it("cancels pending library playback when switching modes", async () => {
    const pending = deferred<Awaited<ReturnType<typeof api.workPlayResolve>>>();
    vi.mocked(api.workPlayResolve).mockReturnValue(pending.promise);
    await render();
    await click("本库");
    await click("在线播放", container.querySelector('[data-swipe-key="first"]')!);
    await click("外站");
    expect(vi.mocked(api.workPlayResolve).mock.calls[0]?.[1]?.aborted).toBe(true);
    await act(async () => pending.resolve({ work_id: "first", sources: [], emby_in_library: false }));
    expect(report).not.toHaveBeenCalled();
    await click("本库");
    expect(container.textContent).not.toContain("解析中");
  });
});

it("offers an original watch page only for an explicit secure playback response", async () => {
  const parse = (page: string, status = 422) =>
    responseError(new Response(JSON.stringify({ detail: { code: "external_playback", page } }), { status }));
  const safe = "https://example.com/videos/1";
  expect(await parse(safe)).toBeInstanceOf(ExternalPlaybackError);
  expect(await parse(safe, 502)).not.toBeInstanceOf(ExternalPlaybackError);
  for (const url of ["javascript:bad", "https://user@example.com", safe + "?token=1", safe + "#fragment"]) {
    expect(await parse(url)).not.toBeInstanceOf(ExternalPlaybackError);
  }
});
