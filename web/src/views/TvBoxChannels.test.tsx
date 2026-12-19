import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";

import { api } from "../api";
import { TvBoxChannels } from "./TvBoxChannels";

vi.mock("../api", () => ({
  appUrl: (path: string) => path,
  api: {
    swipeSites: vi.fn(), swipeHome: vi.fn(), swipeCategories: vi.fn(), swipeFeed: vi.fn(),
    swipeDetail: vi.fn(), swipeArticles: vi.fn(), swipeResolve: vi.fn(),
  },
}));

it("keeps station sections, category filters, actor jumps and article reading inside the TV library", async () => {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const onSwipe = vi.fn();
  const site = "hpp:studio";
  const film = { site, id: "a", title: "海边", ticket: "movie", tags: ["自然"], people: [{ name: "林雪", role: "演员" }] };
  const note = { site, id: "n", title: "随笔", ticket: "note", kind: "article" as const };
  vi.mocked(api.swipeSites).mockResolvedValue({ unavailable: 0, sites: [{
    id: site, name: "示例", version: "1", kind: "hpp", capabilities: ["home", "sections", "catalog", "articles"],
  }] });
  vi.mocked(api.swipeHome).mockResolvedValue({ items: [{
    id: "chart", title: "本周榜单", layout: "row", imageAspect: "portrait", more: true, items: [film],
  }] });
  vi.mocked(api.swipeCategories).mockResolvedValue([{
    id: "cast", label: "演员", children: [{
      id: "lin", label: "林雪",
      filters: [{ id: "region", label: "地区", options: [{ id: "coast", label: "海岸" }] }],
      sorts: [{ id: "recent", label: "最近" }],
    }],
  }]);
  vi.mocked(api.swipeFeed).mockResolvedValue({ items: [film] });
  vi.mocked(api.swipeArticles).mockResolvedValue({ items: [note] });
  vi.mocked(api.swipeDetail).mockImplementation(async item => ({
    ...item, episodes: [], related: [], blocks: item.ticket === "note"
      ? [{ kind: "text", text: "图文内容" }, { kind: "image", image: "/example", text: "配图" }] : [],
  }));
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("scrollTo", vi.fn());
  async function waitFor(value: string) {
    for (let i = 0; i < 40 && !container.textContent?.includes(value); i++) {
      await act(async () => new Promise<void>(resolve => setTimeout(resolve, 8)));
    }
    expect(container.textContent).toContain(value);
  }
  async function click(label: string) {
    const button = [...container.querySelectorAll("button")].find(b => b.textContent?.includes(label));
    if (!button) throw Error(label);
    await act(async () => button.click());
  }
  try {
    await act(async () => root.render(<QueryClientProvider client={cache}>
      <TvBoxChannels onSwipe={onSwipe} />
    </QueryClientProvider>));
    await waitFor("本周榜单");
    expect(container.textContent).not.toContain("搜索本站");
    await click("查看更多");
    await waitFor("海边");
    expect(api.swipeFeed).toHaveBeenCalledWith(expect.objectContaining({ section: "chart" }), expect.anything());
    await click("海边");
    await waitFor("演员 · 林雪");
    await waitFor("自然");
    await click("演员 · 林雪");
    await waitFor("海岸");
    await click("海岸");
    await click("最近");
    await click("刷这组");
    expect(onSwipe).toHaveBeenCalledWith(expect.objectContaining({
      sites: [site], category: "lin", filters: { region: ["coast"] }, sort: "recent",
    }));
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
