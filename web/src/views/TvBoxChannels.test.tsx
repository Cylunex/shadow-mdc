import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { beforeEach, expect, it, vi } from "vitest";

import { api } from "../api";
import { StationDetail, TvBoxChannels } from "./TvBoxChannels";
import { FindView } from "./FindView";
import { queryClient } from "../query/client";

vi.mock("../api", () => ({
  appUrl: (path: string) => path,
  api: {
    swipeSites: vi.fn(),
    swipeHome: vi.fn(),
    swipeCategories: vi.fn(),
    swipeFeed: vi.fn(),
    swipeDetail: vi.fn(),
    swipeArticles: vi.fn(),
    swipeResolve: vi.fn(),
    swipeEpisodes: vi.fn(),
  },
}));

beforeEach(() => {
  queryClient.clear();
  vi.resetAllMocks();
});

it.each(["ticket", "renewed"])(
  "retries a page with the current ticket (%s) and plays by native ID",
  async (ticket) => {
    const element = document.createElement("div");
    const root = createRoot(element);
    const card = { site: "hpp:a", ticket: "ticket", id: "series", title: "Series" };
    const line = {
      id: "p",
      loaded: 1,
      label: "线路一",
      nextCursor: "opaque",
      episodeCount: 2,
      totalEpisodes: 4,
    };
    const first = { id: "e1", title: "上集", playlistId: "p", line: line.label };
    const second = { ...first, id: "e2", title: "下集" };
    vi.mocked(api.swipeDetail).mockResolvedValue({
      ...card,
      ticket,
      related: [],
      blocks: [],
      episodes: [first],
      playlists: [line],
    });
    vi.mocked(api.swipeEpisodes)
      .mockRejectedValueOnce(Error("offline"))
      .mockResolvedValue({
        playlist: { ...line, loaded: 2, nextCursor: null },
        episodes: [first, second, second],
      });
    vi.mocked(api.swipeResolve).mockRejectedValue(Error("模拟播放器停止"));
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    const button = (text: string) =>
      [...element.querySelectorAll("button")].find((node) => node.textContent === text)!;
    try {
      await act(async () =>
        root.render(
          <QueryClientProvider client={queryClient}>
            <StationDetail card={card} name="示例" back={vi.fn()} open={vi.fn()} />
          </QueryClientProvider>,
        ),
      );
      await act(async () => new Promise((resolve) => setTimeout(resolve, 25)));
      await act(async () => button("加载更多分集").click());
      await act(async () => button("重试加载分集").click());
      await act(async () => new Promise((resolve) => setTimeout(resolve, 25)));
      expect(api.swipeEpisodes).toHaveBeenLastCalledWith(
        { ...card, ticket },
        "p",
        "opaque",
        expect.anything(),
      );
      expect(element.querySelectorAll(".tvbox-episode-list button")).toHaveLength(2);
      await act(async () => button("下集").click());
      expect(api.swipeResolve).toHaveBeenCalledWith(
        expect.objectContaining({
          ticket,
          selection: { id: "e2", playlistId: "p" },
          policy: "locked",
        }),
        expect.anything(),
      );
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  },
);

it("retries one original search page, filters locally and ignores an old response after resubmission", async () => {
  const element = document.createElement("div");
  const root = createRoot(element);
  const sites = ["a", "b", "c"].map((name) => ({
    id: "hpp:" + name,
    name,
    version: "1",
    kind: "hpp" as const,
    capabilities: ["search"],
  }));
  vi.mocked(api.swipeSites).mockResolvedValue({ unavailable: 0, sites });
  const row = (name: string) => ({ site: "hpp:" + name, ticket: name, id: name, title: "片名-" + name });
  type Page = { items: ReturnType<typeof row>[] };
  let finish!: (page: Page) => void;
  const delayed = new Promise<Page>((resolve) => {
    finish = resolve;
  });
  vi.mocked(api.swipeFeed)
    .mockResolvedValueOnce({
      items: [row("a"), row("c")],
      failures: ["b"],
      retries: [{ site: "hpp:b", name: "b", cursor: "token" }],
    })
    .mockRejectedValueOnce(Error("offline"))
    .mockReturnValueOnce(delayed)
    .mockResolvedValueOnce({ items: [row("fresh")] });
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const retry = () => [...element.querySelectorAll("button")].find((node) => node.textContent === "重试 b")!;
  const tick = async () => act(async () => new Promise((resolve) => setTimeout(resolve, 20)));
  try {
    await act(async () =>
      root.render(
        <QueryClientProvider client={queryClient}>
          <FindView initial="old" />
        </QueryClientProvider>,
      ),
    );
    for (let i = 0; i < 15 && !retry(); ++i) await tick();
    const filter = element.querySelector<HTMLSelectElement>('select[aria-label="筛选已返回的结果"]')!;
    await act(async () => {
      filter.value = "hpp:a";
      filter.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(element.textContent).not.toContain("片名-c");
    expect(api.swipeFeed).toHaveBeenCalledTimes(1);
    await act(async () => {
      const input = element.querySelector("input")!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "new");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => retry().click());
    await act(async () => {
      retry().click();
      retry().click();
    });
    expect(
      vi
        .mocked(api.swipeFeed)
        .mock.calls.slice(1)
        .map(([params]) => params),
    ).toEqual(
      Array(2).fill({ query: "old", cursor: "token", sites: sites.map((site) => site.id), limit: 24 }),
    );
    await act(async () => {
      element.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await act(async () => finish({ items: [row("late")] }));
    await tick();
    expect(element.textContent).toContain("片名-fresh");
    expect(element.textContent).not.toContain("片名-late");
    expect(vi.mocked(api.swipeFeed).mock.calls[2]?.[1]?.aborted).toBe(true);
  } finally {
    await act(async () => root.unmount());
    vi.unstubAllGlobals();
  }
});

it("keeps station sections, category filters, actor jumps and article reading inside the TV library", async () => {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const onSwipe = vi.fn();
  const site = "hpp:studio";
  const film = {
    site,
    id: "a",
    title: "海边",
    ticket: "movie",
    tags: ["自然"],
    people: [{ name: "林雪", role: "演员" }],
  };
  const note = { site, id: "n", title: "随笔", ticket: "note", kind: "article" as const };
  vi.mocked(api.swipeSites).mockResolvedValue({
    unavailable: 0,
    sites: [
      {
        id: site,
        name: "示例",
        version: "1",
        kind: "hpp",
        capabilities: ["home", "sections", "catalog", "articles"],
      },
    ],
  });
  vi.mocked(api.swipeHome).mockResolvedValue({
    items: [
      {
        id: "chart",
        title: "本周榜单",
        layout: "row",
        imageAspect: "portrait",
        more: true,
        items: [film],
      },
    ],
  });
  vi.mocked(api.swipeCategories).mockResolvedValue([
    {
      id: "cast",
      label: "演员",
      children: [
        {
          id: "lin",
          label: "林雪",
          filters: [{ id: "region", label: "地区", options: [{ id: "coast", label: "海岸" }] }],
          sorts: [{ id: "recent", label: "最近" }],
        },
      ],
    },
  ]);
  vi.mocked(api.swipeFeed).mockResolvedValue({ items: [film] });
  vi.mocked(api.swipeArticles).mockResolvedValue({ items: [note] });
  vi.mocked(api.swipeDetail).mockImplementation(async (item) => ({
    ...item,
    episodes: [],
    related: [],
    blocks:
      item.ticket === "note"
        ? [
            { kind: "text", text: "图文内容" },
            { kind: "image", image: "/example", text: "配图" },
          ]
        : [],
  }));
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("scrollTo", vi.fn());
  async function waitFor(value: string) {
    for (let i = 0; i < 40 && !container.textContent?.includes(value); i++) {
      await act(async () => new Promise<void>((resolve) => setTimeout(resolve, 8)));
    }
    expect(container.textContent).toContain(value);
  }
  async function click(label: string) {
    const button = [...container.querySelectorAll("button")].find((b) => b.textContent?.includes(label));
    if (!button) throw Error(label);
    await act(async () => button.click());
  }
  try {
    await act(async () =>
      root.render(
        <QueryClientProvider client={cache}>
          <TvBoxChannels onSwipe={onSwipe} />
        </QueryClientProvider>,
      ),
    );
    await waitFor("本周榜单");
    expect(container.textContent).not.toContain("搜索本站");
    await click("查看更多");
    await waitFor("海边");
    expect(api.swipeFeed).toHaveBeenCalledWith(
      expect.objectContaining({ section: "chart" }),
      expect.anything(),
    );
    await click("海边");
    await waitFor("演员 · 林雪");
    await waitFor("自然");
    await click("演员 · 林雪");
    await waitFor("海岸");
    await click("海岸");
    await click("最近");
    await click("刷这组");
    expect(onSwipe).toHaveBeenCalledWith(
      expect.objectContaining({
        sites: [site],
        category: "lin",
        filters: { region: ["coast"] },
        sort: "recent",
      }),
    );
    await click("图文");
    await waitFor("随笔");
    await click("随笔");
    await waitFor("图文内容");
    expect(container.querySelector(".station-body img")?.getAttribute("src")).toBe("/example");
    expect(api.swipeResolve).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
    cache.clear();
    container.remove();
    vi.unstubAllGlobals();
  }
});
