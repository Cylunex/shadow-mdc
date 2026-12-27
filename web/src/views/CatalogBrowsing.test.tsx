import { notifyManager } from "@tanstack/react-query";
import { act, StrictMode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import * as media from "../lib/mediaUrl";
import { InAppPlayer } from "../components/InAppPlayer";
import { libraryPrefsSchema, workSchema } from "../model";
import { queryClient } from "../query/client";
import { memoryStorage } from "../test/storage";
import { EMPTY_CATALOG_FILTERS, invalidateWantedReturn, readCatalogFilters } from "../lib/catalogFilters";
import { CategoriesView } from "./CategoriesView";
import { CatalogFeedView } from "./CatalogFeedView";
import { type CatalogFeedStart, UnifiedCatalogView } from "./UnifiedCatalogView";

vi.mock("../api", () => ({
  appUrl: (path: string | null) => path,
  api: {
    categories: vi.fn(),
    classifications: vi.fn(),
    createClassification: vi.fn(),
    libraryPrefs: vi.fn(),
    setWantList: vi.fn(),
    workPlayResolve: vi.fn(),
  },
}));
vi.mock("../components/InAppPlayer", () => ({ InAppPlayer: vi.fn(() => null) }));
let root: Root;
let container: HTMLDivElement;
const categories = Array.from({ length: 60 }, (_, index) => ({
  slug: `tag-${index}`,
  label: `分类 ${index}`,
  aliases: [`alias-${index}`],
  image_url: null,
  work_count: index,
}));
const renderActors = () =>
  root.render(<UnifiedCatalogView mode="actors" onOpenWork={vi.fn()} onOpenActor={vi.fn()} />);
const button = (label: string) =>
  [...container.querySelectorAll<HTMLButtonElement>("button")].find(
    (item) => item.textContent === label || item.getAttribute("aria-label") === label,
  )!;
async function change(label: string, value: string) {
  const element = container.querySelector<HTMLInputElement | HTMLSelectElement>(`[aria-label="${label}"]`)!;
  await act(async () => {
    if (element instanceof HTMLInputElement) {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(element, value);
      element.dispatchEvent(new Event("input", { bubbles: true }));
    } else {
      element.value = value;
      element.dispatchEvent(new Event("change", { bubbles: true }));
    }
  });
}
beforeEach(() => {
  vi.clearAllMocks();
  queryClient.clear();
  notifyManager.setScheduler(queueMicrotask);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("sessionStorage", memoryStorage());
  vi.stubGlobal("localStorage", memoryStorage());
  sessionStorage.setItem(
    "mdc:category-browsing",
    JSON.stringify({
      dimension: "tags",
      query: "",
      onlyWithWorks: false,
      sort: "featured",
      page: 1,
      pageSize: 24,
    }),
  );
  vi.mocked(api.classifications).mockResolvedValue({ dimensions: [] });
  vi.mocked(api.categories).mockResolvedValue({ categories });
  vi.mocked(api.libraryPrefs).mockResolvedValue(libraryPrefsSchema.parse({}));
  vi.spyOn(window, "scrollTo").mockImplementation(() => undefined);
  window.history.replaceState({}, "", "/");
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  queryClient.clear();
  container.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("commits a Chinese actor search when composition ends in StrictMode", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify({ items: [], total: 0, next_offset: null }))),
  );
  await act(async () =>
    root.render(
      <StrictMode>
        <UnifiedCatalogView mode="actors" onOpenWork={vi.fn()} onOpenActor={vi.fn()} />
      </StrictMode>,
    ),
  );
  const input = container.querySelector<HTMLInputElement>('input[aria-label="搜索演员与别名"]')!;
  await act(async () => input.dispatchEvent(new CompositionEvent("compositionstart", { bubbles: true })));
  await change("搜索演员与别名", "演员");
  await act(async () =>
    input.dispatchEvent(new CompositionEvent("compositionend", { bubbles: true, data: "演员" })),
  );
  expect(input.value).toBe("演员");
  expect(JSON.parse(sessionStorage.getItem("mdc:actor-browsing")!).search).toBe("演员");
});

it("retries the actor profile before showing the actor's works", async () => {
  let attempts = 0;
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith("/people/fixture")) {
      if (++attempts === 1) return new Response(null, { status: 503 });
      return Response.json({
        id: "fixture",
        ref: "fixture",
        name: "演员示例",
        aliases: [],
        groups: [],
        work_ids: [],
        match_names: [],
      });
    }
    return Response.json(url.endsWith("/facets") ? {} : { items: [], total: 0, next_cursor: null });
  });
  vi.stubGlobal("fetch", fetch);
  await act(async () =>
    root.render(
      <UnifiedCatalogView
        mode="actors"
        initialPersonRef="fixture"
        onOpenActor={vi.fn()}
        onOpenWork={vi.fn()}
      />,
    ),
  );
  expect(container.querySelector(".work-grid")).toBeNull();
  expect(fetch.mock.calls.some(([url]) => url.endsWith("/works/query"))).toBe(false);
  await act(async () => button("重试演员资料").click());
  expect(container.querySelector("h1")?.textContent).toBe("演员示例");
  expect(container.querySelector(".work-grid")).not.toBeNull();
});

it("does not save old cards or use their cursor with a new filter", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/facets")) return new Response("{}");
      const search = JSON.parse(String(init?.body)).q;
      const work = { id: search ? "new" : "old", title: search ? "新结果" : "旧结果", actors: [], tags: [] };
      return new Response(
        JSON.stringify({ items: [work], total: search ? 1 : 2, next_cursor: search ? null : "old-cursor" }),
      );
    }),
  );
  const open = vi.fn();
  const render = () =>
    root.render(
      <UnifiedCatalogView mode="works" onOpenWork={open} onOpenActor={vi.fn()} onStartFeed={vi.fn()} />,
    );
  await act(async () => render());
  await change("检索作品", "新条件");
  expect(button("按当前筛选刷片").disabled).toBe(true);
  expect(button("正在加载…").disabled).toBe(true);
  await act(async () => container.querySelector<HTMLElement>(".work-grid .work")!.click());
  expect(open).toHaveBeenCalledWith("old");
  expect(sessionStorage.getItem("mdc:catalog-return")).toBeNull();
  await act(async () => root.render(null));
  await act(async () => render());
  expect(container.querySelector(".work-grid")?.textContent).toContain("新结果");
});

it("paginates root categories, remembers the page, and resets it when changing page size", async () => {
  await act(async () => root.render(<CategoriesView onOpenTag={vi.fn()} />));
  expect(container.querySelectorAll(".category-works")).toHaveLength(24);
  await act(async () => button("下一页分类").click());
  expect(container.querySelector(".category-works strong")?.textContent).toBe("分类 24");
  await act(async () => root.render(null));
  await act(async () => root.render(<CategoriesView onOpenTag={vi.fn()} />));
  expect(container.querySelector(".category-works strong")?.textContent).toBe("分类 24");
  await change("分类每页数量", "96");
  expect(container.querySelectorAll(".category-works")).toHaveLength(60);
  expect(container.querySelector('[aria-current="page"]')?.textContent).toBe("1");
  expect(api.categories).toHaveBeenCalledTimes(1);
});

it("keeps all descendants on their root category's page", async () => {
  const child = { ...categories[0]!, slug: "child", label: "子类", parent_id: "tag-23" };
  vi.mocked(api.categories).mockResolvedValue({ categories: [child, ...categories.slice(0, 25)] });
  await act(async () => root.render(<CategoriesView onOpenTag={vi.fn()} />));
  expect(container.querySelectorAll(".category-tree > li")).toHaveLength(24);
  expect(container.querySelector(".category-tree > li:last-child ul strong")?.textContent).toBe("子类");
  await act(async () => button("下一页分类").click());
  expect(container.querySelectorAll(".category-works")).toHaveLength(1);
  expect(container.querySelector(".category-works strong")?.textContent).toBe("分类 24");
});

it("searches category aliases, sorts counts, and clears an empty filter locally", async () => {
  await act(async () => root.render(<CategoriesView onOpenTag={vi.fn()} />));
  await change("分类排序", "count");
  expect(container.querySelector(".category-works strong")?.textContent).toBe("分类 59");
  await change("搜索分类", "alias-0");
  expect(container.querySelectorAll(".category-works")).toHaveLength(1);
  await act(async () => container.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
  expect(container.textContent).toContain("没有匹配的分类");
  expect(container.textContent).not.toContain("scripts/");
  await act(async () => button("清除筛选").click());
  expect(container.querySelectorAll(".category-works")).toHaveLength(24);
  expect(api.categories).toHaveBeenCalledTimes(1);
});

it("retries a failed category load without claiming the catalog is empty", async () => {
  vi.mocked(api.categories).mockRejectedValueOnce(new Error("temporarily unavailable"));
  await act(async () => root.render(<CategoriesView onOpenTag={vi.fn()} />));
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("分类加载失败");
  expect(container.textContent).not.toContain("暂无分类");
  await act(async () => button("重试分类").click());
  expect(container.querySelectorAll(".category-works")).toHaveLength(24);
});

it("opens a group beyond the current page and preserves it during global search", async () => {
  await act(async () => root.render(<CategoriesView onOpenTag={vi.fn()} />));
  await change("定位主分类", "tag-59");
  expect(container.querySelectorAll(".category-works")).toHaveLength(1);
  expect(container.querySelector(".category-works strong")?.textContent).toBe("分类 59");
  await change("搜索分类", "alias-0");
  expect(container.querySelector(".category-works strong")?.textContent).toBe("分类 0");
  await change("搜索分类", "");
  expect(container.querySelector(".category-works strong")?.textContent).toBe("分类 59");
  await act(async () => button("全部分类").click());
  expect(container.querySelectorAll(".category-works")).toHaveLength(24);
});

it("opens a category by its stable ID while displaying its name", async () => {
  const open = vi.fn();
  vi.mocked(api.categories).mockResolvedValue({
    categories: [{ ...categories[0]!, id: "tag:amateur", label: "爱好者", aliases: ["素人", "Amateur"] }],
  });
  await act(async () => root.render(<CategoriesView onOpenTag={open} />));
  await act(async () => container.querySelector<HTMLButtonElement>(".category-works")!.click());
  expect(open).toHaveBeenCalledWith("tag:amateur", "爱好者");
});

it("expands branches in place, opens works at any level, and remembers the tree", async () => {
  const open = vi.fn();
  const nodes = [
    { id: "root", label: "年代", parent_id: null },
    { id: "period", label: "现代", parent_id: "root" },
    { id: "recent", label: "近年", parent_id: "period" },
    { id: "region", label: "地区", parent_id: null },
    { id: "asia", label: "亚洲", parent_id: "region" },
  ];
  vi.mocked(api.categories).mockResolvedValue({
    categories: nodes.map((node) => ({
      ...categories[0]!,
      ...node,
      aliases: [node.id + "-alias"],
      work_count: 3,
    })),
  });
  const labels = () => [...container.querySelectorAll(".category-works strong")].map((el) => el.textContent);
  const render = () => root.render(<CategoriesView onOpenTag={open} />);
  await act(async () => render());
  expect(labels()).toEqual(["年代", "现代", "地区", "亚洲"]);
  await act(async () => button("展开现代").click());
  await act(async () => button("收起地区").click());
  expect(labels()).toEqual(["年代", "现代", "近年", "地区"]);
  expect(open).not.toHaveBeenCalled();
  await act(async () => container.querySelector<HTMLButtonElement>('[title="查看「年代」的作品"]')!.click());
  expect(open).toHaveBeenLastCalledWith("root", "年代");
  await act(async () => container.querySelector<HTMLButtonElement>('[title="查看「近年」的作品"]')!.click());
  expect(open).toHaveBeenLastCalledWith("recent", "近年");
  await act(async () => root.render(null));
  await act(async () => render());
  expect(labels()).toEqual(["年代", "现代", "近年", "地区"]);
  await act(async () => button("全部收起").click());
  expect(labels()).toEqual(["年代", "地区"]);
  await change("搜索分类", "recent-alias");
  expect(labels()).toEqual(["年代", "现代", "近年"]);
  expect(container.querySelector(".category-tree > li > ul > li > ul strong")?.textContent).toBe("近年");
  await act(async () => button("清除筛选").click());
  expect(labels()).toEqual(["年代", "地区"]);
  await act(async () => button("全部展开").click());
  expect(labels()).toEqual(["年代", "现代", "近年", "地区", "亚洲"]);
  expect(api.categories).toHaveBeenCalledOnce();
});

it("keeps the category page as a tag tree with covers and stable tag navigation", async () => {
  sessionStorage.setItem(
    "mdc:category-browsing",
    JSON.stringify({
      dimension: "contents",
      query: "",
      onlyWithWorks: false,
      sort: "featured",
      page: 1,
      pageSize: 24,
    }),
  );
  const open = vi.fn();
  vi.mocked(api.categories).mockResolvedValue({
    categories: [
      { ...categories[0]!, id: "tag:amateur", label: "素人", image_url: "/api/category-covers/amateur.jpg" },
    ],
  });
  await act(async () => root.render(<CategoriesView onOpenTag={open} />));
  expect(api.categories).toHaveBeenCalledOnce();
  expect(api.classifications).not.toHaveBeenCalled();
  expect(container.querySelector('[aria-label="分类维度"]')).toBeNull();
  expect(container.querySelector(".category-works strong")?.textContent).toBe("素人");
  expect(container.querySelector(".category-works img")?.getAttribute("src")).toBe(
    "/api/category-covers/amateur.jpg",
  );
  await act(async () => container.querySelector<HTMLButtonElement>(".category-works")!.click());
  expect(open).toHaveBeenCalledWith("tag:amateur", "素人");
});

it("migrates local saved classifications once under StrictMode", async () => {
  localStorage.setItem(
    "mdc:saved-filters",
    JSON.stringify([
      {
        name: "Old",
        filters: {
          ...EMPTY_CATALOG_FILTERS,
          q: "keep",
          forms: ["自定义旧题材"],
        },
      },
    ]),
  );
  vi.mocked(api.createClassification).mockResolvedValue({
    id: "forms:custom",
    name: "自定义旧题材",
    aliases: [],
    count: 0,
    revision: 1,
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async (url: string) =>
        new Response(
          JSON.stringify(url.endsWith("/facets") ? {} : { items: [], next_cursor: null, total: 0 }),
        ),
    ),
  );
  await act(async () =>
    root.render(
      <StrictMode>
        <UnifiedCatalogView mode="works" onOpenWork={vi.fn()} onOpenActor={vi.fn()} />
      </StrictMode>,
    ),
  );
  expect(api.createClassification).toHaveBeenCalledOnce();
  expect(JSON.parse(localStorage.getItem("mdc:saved-filters")!)[0].filters).toMatchObject({
    q: "keep",
    forms: ["forms:custom"],
  });
  expect(localStorage.getItem("mdc:saved-classification-version")).toBe("1");
});

it("keeps a legacy tag selection readable and removes it when toggling the new ID", async () => {
  window.history.replaceState({}, "", "/?tag=Amateur");
  vi.mocked(api.categories).mockResolvedValue({
    categories: [{ ...categories[0]!, id: "tag:amateur", label: "爱好者", aliases: ["Amateur"] }],
  });
  const fetch = vi.fn(
    async (url: string, init?: RequestInit) =>
      new Response(
        JSON.stringify(
          url.endsWith("/facets")
            ? { tags: [{ id: "tag:amateur", name: "爱好者", aliases: ["素人", "Amateur"], count: 1 }] }
            : { items: [], next_cursor: null, total: 0, filters: JSON.parse(String(init?.body)) },
        ),
      ),
  );
  vi.stubGlobal("fetch", fetch);
  await act(async () =>
    root.render(<UnifiedCatalogView mode="works" onOpenWork={vi.fn()} onOpenActor={vi.fn()} />),
  );
  expect(container.querySelector(".active-filter-chips")?.textContent).toContain("爱好者 ×");
  expect(fetch.mock.calls.some(([url]) => url.endsWith("/facets"))).toBe(false);
  await act(async () => {
    const details = container.querySelector<HTMLDetailsElement>("details.catalog-tags")!;
    details.open = true;
    details.dispatchEvent(new Event("toggle"));
  });
  const tag = container.querySelector<HTMLButtonElement>('.catalog-tags [aria-pressed="true"]')!;
  await act(async () => tag.click());
  expect(new URLSearchParams(window.location.search).has("tag")).toBe(false);
  await act(async () =>
    container.querySelector<HTMLButtonElement>(".catalog-tags button[aria-pressed]")!.click(),
  );
  expect(new URLSearchParams(window.location.search).get("tag")).toBe("tag:amateur");
  expect(container.querySelector(".active-filter-chips")?.textContent).toContain("爱好者 ×");
});

it("shows a Chinese raw tag while the dictionary loads and queries by its unchanged ID", async () => {
  const id = "raw:" + encodeURIComponent("图书馆");
  window.history.replaceState({}, "", "/?" + new URLSearchParams({ tag: id, exclude: id }));
  vi.mocked(api.categories).mockReturnValue(new Promise(() => {}));
  const fetch = vi.fn(async (_url: string, _init?: RequestInit) =>
    Response.json({ items: [], total: 0, next_cursor: null }),
  );
  vi.stubGlobal("fetch", fetch);
  await act(async () =>
    root.render(<UnifiedCatalogView mode="works" onOpenWork={vi.fn()} onOpenActor={vi.fn()} />),
  );
  expect(container.querySelector(".active-filter-chips")?.textContent).toBe("图书馆 ×排除 图书馆 ×");
  const calls = fetch.mock.calls;
  expect(calls.some(([url]) => url.endsWith("/facets"))).toBe(false);
  const query = calls.find(([url]) => url.endsWith("/works/query"))!;
  expect(JSON.parse(String(query[1]?.body))).toMatchObject({ tags: [id], exclude_tags: [id] });
});

it("reads gap counts without refetching the tag dictionary and clears a selected gap", async () => {
  window.history.replaceState({}, "", "/?tag=tag-1");
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async (url: string) =>
        new Response(
          JSON.stringify(
            url.endsWith("/metadata-gaps")
              ? [{ id: "cover", name: "缺封面记录", count: 3 }]
              : url.endsWith("/facets")
                ? {}
                : { items: [], next_cursor: null, total: 0 },
          ),
        ),
    ),
  );
  await act(async () =>
    root.render(<UnifiedCatalogView mode="works" onOpenWork={vi.fn()} onOpenActor={vi.fn()} />),
  );
  await act(async () => button("分类与筛选").click());
  await act(async () => {
    await import("./MetadataGapFilter");
  });
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 210));
  });
  expect(container.querySelector('[aria-label="资料待补"]')?.textContent).toContain("缺封面记录 · 3");
  expect(api.categories).toHaveBeenCalledOnce();
  await change("资料待补", "cover");
  expect(readCatalogFilters(window.location.search).missing_metadata).toBe("cover");
  await act(async () => button("缺封面记录 ×").click());
  expect(readCatalogFilters(window.location.search).missing_metadata).toBeUndefined();
});

it("filters runtime and keeps work types under more filters", async () => {
  const fetch = vi.fn(
    async (url: string) =>
      new Response(
        JSON.stringify(
          url.endsWith("/facets")
            ? { durations: [{ id: "30to60", name: "30-60 分钟", count: 2 }] }
            : { items: [], next_cursor: null, total: 0 },
        ),
      ),
  );
  vi.stubGlobal("fetch", fetch);
  await act(async () =>
    root.render(<UnifiedCatalogView mode="works" onOpenWork={vi.fn()} onOpenActor={vi.fn()} />),
  );
  await act(async () => button("分类与筛选").click());
  expect(container.querySelector('[aria-label="筛选字幕语言"]')).toBeNull();
  expect(container.querySelector('[aria-label="筛选音轨语言"]')).toBeNull();
  expect(container.querySelector('[aria-label="筛选题材"]')).toBeNull();
  expect(container.querySelector('[aria-label="筛选语言"]')).not.toBeNull();
  expect(container.querySelector('[aria-label="筛选作品类型"]')).toBeNull();
  await change("筛选时长", "30to60");
  expect(readCatalogFilters(window.location.search)).toMatchObject({
    duration_min: 1800,
    duration_max: 3600,
  });
  await act(async () => button("更多筛选").click());
  expect(container.querySelector('[aria-label="筛选作品类型"]')).not.toBeNull();
  const requests = fetch.mock.calls.filter(([url]) => url.endsWith("/works/query"));
  expect(requests.length).toBeGreaterThan(0);
});

it("combines production, brand, channel and series without treating series as an organization", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async (url: string) =>
        new Response(
          JSON.stringify(
            url.endsWith("/facets")
              ? {
                  organizations: [{ id: "maker", name: "Company", role: "organization", count: 3 }],
                  labels: [{ id: "brand", name: "Brand", count: 2 }],
                  platforms: [{ id: "channel", name: "Channel", count: 1 }],
                  series: [{ id: "cycle", name: "Cycle", count: 2 }],
                }
              : { items: [], next_cursor: null, total: 0 },
          ),
        ),
    ),
  );
  await act(async () =>
    root.render(<UnifiedCatalogView mode="works" onOpenWork={vi.fn()} onOpenActor={vi.fn()} />),
  );
  await act(async () => button("分类与筛选").click());
  expect(container.querySelector('[aria-label="合集"]')).toBeNull();
  expect(container.querySelector('[aria-label="机构和系列"]')).toBeNull();
  await change("筛选制作机构", "maker");
  await change("筛选厂牌", "brand");
  await change("筛选发布平台", "channel");
  await change("筛选系列", "cycle");
  expect(readCatalogFilters(window.location.search)).toMatchObject({
    organizations: ["maker"],
    labels: ["brand"],
    platforms: ["channel"],
    series: ["cycle"],
  });
  expect(container.querySelector(".active-filter-chips")?.textContent).toContain("系列：Cycle");
});

it("combines wanted preference with media availability and clears either independently", async () => {
  window.history.replaceState({}, "", "/?status=want");
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async (url: string) =>
        new Response(
          JSON.stringify(url.endsWith("/facets") ? {} : { items: [], next_cursor: null, total: 0 }),
        ),
    ),
  );
  await act(async () =>
    root.render(<UnifiedCatalogView mode="works" onOpenWork={vi.fn()} onOpenActor={vi.fn()} />),
  );
  await act(async () => button("分类与筛选").click());
  expect(container.querySelector<HTMLSelectElement>('[aria-label="想看偏好"]')!.value).toBe("yes");
  await change("媒体可用性", "files");
  expect(readCatalogFilters(window.location.search)).toMatchObject({
    status: "all",
    wanted: true,
    availability: "files",
  });
  await change("想看偏好", "no");
  expect(readCatalogFilters(window.location.search)).toMatchObject({ wanted: false, availability: "files" });
  await act(async () => button("有关联文件 ×").click());
  expect(readCatalogFilters(window.location.search)).toMatchObject({ wanted: false, availability: "all" });
  await change("媒体可用性", "emby");
  await act(async () => button("未标记想看 ×").click());
  expect(readCatalogFilters(window.location.search)).toMatchObject({
    wanted: undefined,
    availability: "emby",
  });
});

it("jumps actor pages, resets offsets on sort and search, and requests only the chosen page size", async () => {
  const fetch = vi.fn(async (url: string) => {
    const params = new URL(url, "https://example.com").searchParams;
    return new Response(
      JSON.stringify({
        items: [{ id: "actor", name: "Actor", aliases: [], work_count: 2 }],
        total: 1000,
        next_offset: Number(params.get("offset")) + Number(params.get("limit")),
        labels: {},
      }),
    );
  });
  vi.stubGlobal("fetch", fetch);
  await act(async () => renderActors());
  await change("演员跳转页码（顶部）", "8");
  await act(async () => button("跳转").click());
  expect(fetch.mock.calls.at(-1)?.[0]).toContain("offset=336");
  await change("演员排序", "name");
  expect(fetch.mock.calls.at(-1)?.[0]).toContain("offset=0");
  await change("演员每页数量", "24");
  expect(fetch.mock.calls.at(-1)?.[0]).toContain("limit=24");
  await change("搜索演员与别名", "Alias");
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 210));
  });
  expect(fetch.mock.calls.at(-1)?.[0]).toContain("q=Alias");
  expect(fetch.mock.calls.at(-1)?.[0]).toContain("offset=0");
});

it("recovers an actor page that disappeared after the list shrank", async () => {
  sessionStorage.setItem(
    "mdc:actor-browsing",
    JSON.stringify({ search: "", sort: "works", followed: false, page: 9, pageSize: 48 }),
  );
  const fetch = vi.fn(
    async (url: string) =>
      new Response(
        JSON.stringify({
          items: url.includes("offset=0")
            ? [{ id: "actor", name: "Remaining", aliases: [], work_count: 0 }]
            : [],
          total: 1,
          next_offset: null,
          labels: {},
        }),
      ),
  );
  vi.stubGlobal("fetch", fetch);
  await act(async () => renderActors());
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch.mock.calls[0]?.[0]).toContain("offset=384");
  expect(fetch.mock.calls[1]?.[0]).toContain("offset=0");
  expect(container.querySelector(".actor-grid")?.textContent).toContain("Remaining");
});

it("retains works on a failed next page, retries the same cursor, and removes duplicate cards", async () => {
  let attempt = 0;
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/facets")) return new Response("{}");
    const body = JSON.parse(String(init?.body));
    if (body.cursor && ++attempt === 1) return new Response(null, { status: 502 });
    const card = (id: string) => ({ id, title: id, actors: [], tags: [], poster: "" });
    return new Response(
      JSON.stringify(
        body.cursor
          ? { items: [card("First"), card("Second")], next_cursor: null, total: 2 }
          : { items: [card("First")], next_cursor: "next", total: 2 },
      ),
    );
  });
  vi.stubGlobal("fetch", fetch);
  await act(async () =>
    root.render(<UnifiedCatalogView mode="works" onOpenWork={vi.fn()} onOpenActor={vi.fn()} />),
  );
  await act(async () => button("加载下一页").click());
  expect(container.querySelectorAll(".work-grid .work")).toHaveLength(1);
  await act(async () => button("重试作品").click());
  expect(attempt).toBe(2);
  expect(container.querySelectorAll(".work-grid .work")).toHaveLength(2);
  expect(container.textContent).toContain("已显示全部作品");
});

function mockTwoPages() {
  const fetch = vi.fn(async (_path: string, init?: RequestInit) => {
    const second = Boolean(JSON.parse(String(init?.body)).cursor);
    const id = second ? "b" : "a";
    return Response.json({
      items: [
        {
          id,
          title: "Title " + id,
          actors: [],
          tags: [],
          poster: "",
          code: "TEST-" + id,
          duration_ms: 3731000,
        },
      ],
      total: 2,
      next_cursor: second ? null : "next",
    });
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

const renderLibrary = () =>
  root.render(<UnifiedCatalogView mode="works" onOpenWork={vi.fn()} onOpenActor={vi.fn()} />);

it("discards an expired return snapshot and restarts ranked works with the same filters", async () => {
  window.history.replaceState({}, "", "/?sort=ranked&q=Fixture");
  const fetch = mockTwoPages();
  await act(async () => renderLibrary());
  await act(async () => button("Title a").click());
  await act(async () => root.render(null));
  await act(async () => renderLibrary());
  expect(fetch).toHaveBeenCalledOnce();
  expect(sessionStorage.getItem("mdc:catalog-return")).toBeTruthy();
  fetch.mockResolvedValueOnce(Response.json({ detail: "invalid catalog cursor" }, { status: 400 }));
  await act(async () => button("加载下一页").click());
  expect(container.querySelector(".catalog-load-more [role=alert]")?.textContent).toContain("分页已失效");
  expect(button("加载下一页")).toBeUndefined();
  expect(sessionStorage.getItem("mdc:catalog-return")).toBeNull();
  await act(async () => button("Title a").click());
  expect(sessionStorage.getItem("mdc:catalog-return")).toBeNull();
  fetch.mockResolvedValueOnce(
    Response.json({ items: [{ id: "fresh", title: "New ranking" }], total: 1, next_cursor: null }),
  );
  await act(async () => button("从第一页重新加载").click());
  const requests = fetch.mock.calls.map(([, init]) => JSON.parse(String(init?.body)));
  expect(requests[0]).toMatchObject({ sort: "ranked", q: "Fixture" });
  expect(requests).toEqual([requests[0], { ...requests[0], cursor: "next" }, requests[0]]);
  expect(container.querySelector(".work-grid")?.textContent).toContain("New ranking");
  expect(container.querySelectorAll(".work-tile")).toHaveLength(1);
  expect(container.querySelector("[role=alert]")).toBeNull();
});

it("ignores an expired cursor response from a previous filter", async () => {
  const fetch = mockTwoPages();
  await act(async () => renderLibrary());
  let expire!: () => void;
  fetch.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        expire = () => resolve(Response.json({ detail: "invalid catalog cursor" }, { status: 400 }));
      }),
  );
  await act(async () => button("加载下一页").click());
  await change("检索作品", "New");
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 210));
  });
  await act(async () => button("加载下一页").click());
  expect(container.querySelectorAll(".work-tile")).toHaveLength(2);
  await act(async () => button("Title a").click());
  const snapshot = sessionStorage.getItem("mdc:catalog-return");
  expect(snapshot).toBeTruthy();
  await act(async () => expire());
  expect(sessionStorage.getItem("mdc:catalog-return")).toBe(snapshot);
  expect(container.querySelector("[role=alert]")).toBeNull();
  expect(container.querySelectorAll(".work-tile")).toHaveLength(2);
});

it("loads catalog tools on demand and preserves a draft across collapse", async () => {
  mockTwoPages();
  await act(async () => renderLibrary());
  const panel = container.querySelector<HTMLDetailsElement>(
    ".catalog-controls > details.catalog-management",
  )!;
  const field = () => panel.querySelector<HTMLInputElement>('input[aria-label="番号或来源地址"]');
  const toggle = (open: boolean) =>
    act(async () => {
      panel.open = open;
      panel.dispatchEvent(new Event("toggle"));
    });
  expect(field()).toBeNull();
  await toggle(true);
  await act(async () => {
    await import("./CatalogTools");
  });
  await change("番号或来源地址", "TEST-123");
  await toggle(false);
  await toggle(true);
  expect(field()?.value).toBe("TEST-123");
  expect(button("工具").getAttribute("aria-expanded")).toBe("true");
  await act(async () => button("工具").click());
  expect(panel.open).toBe(false);
  expect(button("工具").getAttribute("aria-expanded")).toBe("false");
  await act(async () => button("工具").click());
  await toggle(true);
  expect(field()?.value).toBe("TEST-123");
});

it("remembers the layout and shows the last position without fetching again", async () => {
  const fetch = mockTwoPages();
  localStorage.setItem(
    "shadow-mdc:playback:v1",
    JSON.stringify([{ key: "work:a:version:cut", seconds: 735, duration: 1470, updatedAt: Date.now() }]),
  );
  await act(async () => renderLibrary());
  const card = container.querySelector(".work-tile");
  expect(card?.textContent).toContain("已看 12:15");
  expect(card?.querySelector<HTMLElement>(".watched-track > div")?.style.width).toBe("50%");
  await act(async () => button("列表视图").click());
  expect(container.querySelector(".work-tile")).toBe(card);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(window.location.search).toBe("");
  await act(async () => root.render(null));
  await act(async () => renderLibrary());
  expect(button("列表视图").getAttribute("aria-pressed")).toBe("true");
  expect(container.querySelector(".work-grid")?.getAttribute("data-layout")).toBe("list");
});

it("does not parse existing cards again when appending another page", async () => {
  mockTwoPages();
  const parse = vi.spyOn(workSchema, "parse");
  await act(async () => renderLibrary());
  parse.mockClear();
  await act(async () => button("加载下一页").click());
  expect(parse.mock.calls.map(([input]) => (input as { id: string }).id)).toEqual(["b"]);
  expect(container.querySelectorAll(".work-tile")).toHaveLength(2);
});

it("starts a feed at the selected card without opening details, including via the action menu", async () => {
  mockTwoPages();
  const feed = vi.fn(),
    open = vi.fn();
  await act(async () =>
    root.render(
      <UnifiedCatalogView mode="works" onStartFeed={feed} onOpenWork={open} onOpenActor={vi.fn()} />,
    ),
  );
  await act(async () => button("加载下一页").click());
  expect(container.querySelectorAll(".work-tile")[1]?.textContent).toContain("01:02:11");
  await act(async () => button("从《Title b》开始刷片").click());
  expect(feed).toHaveBeenCalledWith(expect.objectContaining({ index: 1, nextCursor: null }));
  await act(async () => button("管理 TEST-a").click());
  await act(async () => button("从这部开始刷片").click());
  expect(feed).toHaveBeenLastCalledWith(expect.objectContaining({ index: 0 }));
  expect(button("管理 TEST-a").getAttribute("aria-expanded")).toBe("false");
  expect(open).not.toHaveBeenCalled();
});

async function openFeed() {
  const fetch = mockTwoPages();
  const start = vi.fn<(state: CatalogFeedStart) => void>();
  const update = vi.fn();
  await act(async () =>
    root.render(
      <UnifiedCatalogView mode="works" onStartFeed={start} onOpenWork={vi.fn()} onOpenActor={vi.fn()} />,
    ),
  );
  await act(async () => button("按当前筛选刷片").click());
  await act(async () =>
    root.render(
      <CatalogFeedView
        initial={start.mock.calls[0]![0]}
        onState={update}
        onOpenWork={vi.fn()}
        onClose={renderLibrary}
      />,
    ),
  );
  return { fetch, update };
}

it("never mounts the previous feed source under another work's playback key", async () => {
  const source = (id: string) => ({
    work_id: id,
    emby_in_library: false,
    sources: [{ kind: "local", label: id, url: "/" + id + ".mp4" }],
  });
  let finish!: () => void;
  vi.mocked(api.workPlayResolve)
    .mockResolvedValueOnce(source("a"))
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = () => resolve(source("b"));
        }),
    );
  await openFeed();
  await act(async () => button("继续加载同一筛选").click());
  expect(api.workPlayResolve).toHaveBeenCalledOnce();
  vi.mocked(InAppPlayer).mockClear();
  await act(async () => button("下一部").click());
  expect(InAppPlayer).not.toHaveBeenCalled();
  await act(async () => finish());
  expect(vi.mocked(InAppPlayer).mock.calls.at(-1)?.[0]).toMatchObject({
    playbackKey: "work:b",
    sources: source("b").sources,
  });
});

it("retries transient feed errors but discards expired pagination before returning to the list", async () => {
  vi.mocked(api.workPlayResolve).mockResolvedValueOnce({ work_id: "a", emby_in_library: false, sources: [] });
  const { fetch, update } = await openFeed();
  fetch
    .mockResolvedValueOnce(new Response(null, { status: 502 }))
    .mockResolvedValueOnce(Response.json({ detail: "invalid catalog cursor" }, { status: 400 }));
  await act(async () => button("继续加载同一筛选").click());
  expect(sessionStorage.getItem("mdc:catalog-return")).toBeTruthy();
  await act(async () => button("继续加载同一筛选").click());
  expect(container.querySelector("[role=alert]")?.textContent).toContain("分页已失效");
  expect(button("继续加载同一筛选")).toBeUndefined();
  expect(update).toHaveBeenLastCalledWith(expect.objectContaining({ nextCursor: null }));
  expect(sessionStorage.getItem("mdc:catalog-return")).toBeNull();
  await act(async () => button("← 返回筛选结果").click());
  const requests = fetch.mock.calls.map(([, init]) => JSON.parse(String(init?.body)));
  const next = { ...requests[0], cursor: "next" };
  expect(requests).toEqual([requests[0], next, next, requests[0]]);
});

it("shares one pending feed page and ignores late expiry after leaving the feed", async () => {
  vi.mocked(api.workPlayResolve).mockResolvedValueOnce({ work_id: "a", emby_in_library: false, sources: [] });
  const { fetch, update } = await openFeed();
  let expire!: () => void;
  fetch.mockImplementation(
    () =>
      new Promise((resolve) => {
        expire = () => resolve(Response.json({ detail: "invalid catalog cursor" }, { status: 400 }));
      }),
  );
  const more = button("继续加载同一筛选");
  await act(async () => {
    more.click();
    more.click();
  });
  expect(fetch).toHaveBeenCalledTimes(2); // first page, then one append
  await act(async () => root.render(null));
  expect(fetch.mock.calls[1]![1]?.signal?.aborted).toBe(true);
  await act(async () => expire());
  expect(update).not.toHaveBeenCalled();
  expect(sessionStorage.getItem("mdc:catalog-return")).toBeTruthy();
});

it("updates only the preference after loading another page in an unfiltered list", async () => {
  const fetch = mockTwoPages();
  vi.mocked(api.setWantList).mockResolvedValue(libraryPrefsSchema.parse({ want_list: ["b"] }));
  await act(async () => renderLibrary());
  await act(async () => button("加载下一页").click());
  await act(async () => container.querySelectorAll<HTMLButtonElement>(".poster-want")[1]!.click());
  expect(api.setWantList).toHaveBeenCalledWith("b", true);
  expect(container.querySelectorAll(".work-tile")).toHaveLength(2);
  expect(container.querySelectorAll(".poster-want")[1]?.getAttribute("aria-pressed")).toBe("true");
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("combines shortcuts with the search and clears only the search on Escape", async () => {
  window.history.replaceState({}, "", "/?q=keyword&status=want");
  mockTwoPages();
  await act(async () => renderLibrary());
  await act(async () => button("有文件").click());
  expect(readCatalogFilters(window.location.search)).toMatchObject({
    q: "keyword",
    wanted: true,
    availability: "files",
  });
  const field = container.querySelector("input[aria-label=检索作品]")!;
  await act(async () => field.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
  expect(readCatalogFilters(window.location.search)).toMatchObject({
    q: "",
    wanted: true,
    availability: "files",
  });
  await act(async () => button("清空筛选").click());
  expect(window.location.search).toBe("");
});

it("restores the appended sequence after clearing a cast filter and changing the random seed", async () => {
  window.history.replaceState({}, "", "/?cast=Example");
  const fetch = mockTwoPages();
  await act(async () => renderLibrary());
  await act(async () => button("Example ×").click());
  await change("排序", "random");
  const first = readCatalogFilters(window.location.search).seed;
  await act(async () => button("换一批").click());
  const seed = readCatalogFilters(window.location.search).seed;
  expect(seed).not.toEqual(first);
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 220));
  });
  await act(async () => button("加载下一页").click());
  expect(JSON.parse(String(fetch.mock.calls.at(-1)?.[1]?.body))).toMatchObject({ seed, cursor: "next" });
  await act(async () => button("Title b").click());
  const count = fetch.mock.calls.length;
  await act(async () => root.render(null));
  await act(async () => renderLibrary());
  expect(container.querySelectorAll(".work-tile")).toHaveLength(2);
  expect(fetch).toHaveBeenCalledTimes(count);
});

it("keeps the cursor scope after removing the last AND tag and returning from details", async () => {
  window.history.replaceState({}, "", "/?tag=tag-1");
  const fetch = mockTwoPages();
  await act(async () => renderLibrary());
  await act(async () => button("分类 1 ×").click());
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 210));
  });
  expect(window.location.search).toBe("");
  const cleared = JSON.parse(String(fetch.mock.calls.at(-1)?.[1]?.body));
  await act(async () => button("Title a").click());
  await act(async () => root.render(null));
  await act(async () => renderLibrary());
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => button("加载下一页").click());
  expect(JSON.parse(String(fetch.mock.calls.at(-1)?.[1]?.body))).toEqual({ ...cleared, cursor: "next" });
  expect(container.querySelectorAll(".work-tile")).toHaveLength(2);
});

it("expires a saved watchlist result when preference changes in another view", async () => {
  mockTwoPages();
  window.history.replaceState({}, "", "/?wanted=1");
  await act(async () => renderLibrary());
  await act(async () => button("Title a").click());
  expect(sessionStorage.getItem("mdc:catalog-return")).toBeTruthy();
  invalidateWantedReturn();
  expect(sessionStorage.getItem("mdc:catalog-return")).toBeNull();
});

it("clears the shared search field without resetting the category order or moving focus away", async () => {
  await act(async () => root.render(<CategoriesView onOpenTag={vi.fn()} />));
  await change("分类排序", "count");
  await change("搜索分类", "alias-21");
  expect(container.querySelectorAll(".category-works")).toHaveLength(1);
  await act(async () => button("清空搜索").click());
  expect(document.activeElement).toBe(container.querySelector('[aria-label="搜索分类"]'));
  expect(container.querySelector(".category-works strong")?.textContent).toBe("分类 59");
});

it("keeps favorite and subscription actions accessible outside actor management", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      Response.json(
        url.endsWith("/people/fixture")
          ? {
              id: "fixture",
              ref: "fixture",
              name: "演员示例",
              aliases: [],
              groups: [],
              work_ids: [],
              match_names: [],
            }
          : { items: [], total: 0, next_cursor: null },
      ),
    ),
  );
  await act(async () =>
    root.render(
      <UnifiedCatalogView
        mode="actors"
        initialPersonRef="fixture"
        onOpenActor={vi.fn()}
        onOpenWork={vi.fn()}
      />,
    ),
  );
  const tools = container.querySelector<HTMLDetailsElement>(".actor-tools")!;
  expect(tools.open).toBe(false);
  expect(button("关注").closest("details")).toBeNull();
  expect(button("订阅演员").closest("details")).toBeNull();
  expect(tools.contains(button("编辑 演员示例 的资料"))).toBe(true);
});

it("keeps unchanged tiles memoized while naming a filter", async () => {
  mockTwoPages();
  const mediaUrl = vi.spyOn(media, "mediaUrl");
  await act(async () => renderLibrary());
  await act(async () => button("加载下一页").click());
  expect(mediaUrl).toHaveBeenCalled();
  mediaUrl.mockClear();
  await change("筛选名称", "my saved search");
  expect(mediaUrl).not.toHaveBeenCalled();
  expect(button("保存到本机").disabled).toBe(false);
});

it("tracks saves on two different cards until each request finishes", async () => {
  const fetch = mockTwoPages();
  const done: ((value: ReturnType<typeof libraryPrefsSchema.parse>) => void)[] = [];
  vi.mocked(api.setWantList)
    .mockImplementationOnce(() => new Promise((resolve) => done.push(resolve)))
    .mockImplementationOnce(() => new Promise((resolve) => done.push(resolve)));
  await act(async () => renderLibrary());
  await act(async () => button("加载下一页").click());
  const [first, second] = container.querySelectorAll<HTMLButtonElement>('button[title="想看"]');
  await act(async () => {
    first!.click();
    first!.click();
    second!.click();
  });
  expect(api.setWantList).toHaveBeenCalledTimes(2);
  expect(first!.disabled).toBe(true);
  expect(second!.disabled).toBe(true);
  await act(async () => done[0]!(libraryPrefsSchema.parse({ want_list: ["a"] })));
  expect(first!.disabled).toBe(false);
  expect(second!.disabled).toBe(true);
  await act(async () => done[1]!(libraryPrefsSchema.parse({ want_list: ["a", "b"] })));
  expect(second!.disabled).toBe(false);
  expect(container.querySelectorAll('button[title="取消想看"]')).toHaveLength(2);
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("shares the prefetched next page without advancing the cursor until clicked", async () => {
  const fetch = mockTwoPages();
  await act(async () => renderLibrary());
  const next = button("加载下一页");
  await act(async () => next.focus());
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(container.querySelectorAll(".work-tile")).toHaveLength(1);
  await act(async () => next.click());
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(container.querySelectorAll(".work-tile")).toHaveLength(2);
});

it("keeps counts across a sort change and prioritizes the first covers", async () => {
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith("/facets")) return Response.json({});
    if (url.endsWith("/metadata-gaps")) return Response.json([]);
    const items = Array.from({ length: 6 }, (_, i) => ({
      id: String(i),
      title: "Item " + i,
      actors: [],
      tags: [],
      poster: "/api/works/" + i + "/artwork/thumb",
    }));
    return Response.json({ items, total: 6, next_cursor: null });
  });
  vi.stubGlobal("fetch", fetch);
  await act(async () => renderLibrary());
  const covers = container.querySelectorAll(".cover-main");
  expect(covers.item(0).getAttribute("fetchpriority")).toBe("high");
  expect(covers.item(0).getAttribute("loading")).toBe("eager");
  expect(covers.item(5).getAttribute("loading")).toBe("lazy");
  await act(async () => button("分类与筛选").click());
  await change("排序", "title");
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 240));
  });
  expect(fetch.mock.calls.filter(([url]) => url.endsWith("/facets"))).toHaveLength(1);
  expect(fetch.mock.calls.filter(([url]) => url.endsWith("/works/query"))).toHaveLength(2);
});
