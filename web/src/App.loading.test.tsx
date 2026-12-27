import { notifyManager } from "@tanstack/react-query";
import { queryClient } from "./query/client";
import { act, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "./App";
import { api } from "./api";
import { libraryPrefsSchema, workSchema } from "./model";
import { memoryStorage } from "./test/storage";

vi.mock("./api", () => ({
  appUrl: (path: string) => path,
  api: {
    libraries: vi.fn(),
    libraryPrefs: vi.fn(),
    tasks: vi.fn(),
    works: vi.fn(),
    actors: vi.fn(),
    nonJavActors: vi.fn(),
    assets: vi.fn(),
    setWantList: vi.fn(),
    categories: vi.fn(),
    classifications: vi.fn(),
    swipeFeed: vi.fn(async () => ({ items: [], hasMore: false })),
    swipeSites: vi.fn(async () => []),
  },
}));
vi.mock("./panels", () => ({ Inbox: () => null }));
vi.mock("./components/TaskCenter", () => ({ TaskCenter: () => null }));
vi.mock("./views/WorkDetailView", () => ({
  WorkDetailView: ({
    workId,
    onOpenWork,
    onOpenActor,
    onBack,
  }: {
    workId: string;
    onOpenWork: (id: string) => void;
    onOpenActor: (id: string) => void;
    onBack: () => void;
  }) => {
    const [draft] = useState(workId);
    return (
      <div>
        detail-ready <input aria-label="draft" value={draft} readOnly />
        <button onClick={onBack}>close-detail</button>
        <button onClick={() => onOpenActor("person")}>open-actor</button>
        <button onClick={() => onOpenWork("another-work")}>related-work</button>
      </div>
    );
  },
}));
vi.mock("./components/DiscoverPanel", () => ({
  DiscoverPanel: ({ onToggleWant }: { onToggleWant: (id: string, wanted: boolean) => void }) => (
    <button onClick={() => onToggleWant("fixture", true)}>want-from-ranking</button>
  ),
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}
const work = workSchema.parse({
  id: "fixture",
  title: "Fixture",
  family: "jav",
  category: "Japan",
  created_at: "",
  updated_at: "",
});

describe("page load request budget", () => {
  let root: Root;
  let container: HTMLDivElement;
  beforeEach(() => {
    queryClient.clear();
    notifyManager.setScheduler(queueMicrotask);
    vi.clearAllMocks();
    vi.stubGlobal("sessionStorage", memoryStorage());
    vi.stubGlobal("localStorage", memoryStorage());
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async (url: string, _init?: RequestInit) =>
          new Response(
            JSON.stringify(
              url.endsWith("/works/query")
                ? { items: [{ ...work, poster: "", year: 2024 }], next_cursor: null, total: 1 }
                : url.includes("/people-cards")
                  ? { items: [], next_offset: null, labels: {} }
                  : url.endsWith("/facets")
                    ? {}
                    : [],
            ),
          ),
      ),
    );
    vi.spyOn(window, "scrollTo").mockImplementation(() => undefined);
    window.history.replaceState({}, "", "/");
    vi.mocked(api.libraries).mockResolvedValue([]);
    vi.mocked(api.libraryPrefs).mockResolvedValue(libraryPrefsSchema.parse({}));
    vi.mocked(api.tasks).mockResolvedValue([]);
    vi.mocked(api.works).mockResolvedValue([work]);
    vi.mocked(api.actors).mockResolvedValue([]);
    vi.mocked(api.nonJavActors).mockResolvedValue([]);
    vi.mocked(api.classifications).mockResolvedValue({ dimensions: [] });
    vi.mocked(api.categories).mockResolvedValue({
      categories: [
        { slug: "fixture-tag", label: "Fixture tag", aliases: [], image_url: null, work_count: 1 },
      ],
    });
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

  async function nav(label: string) {
    const button = [...container.querySelectorAll("nav button")].find((item) =>
      item.textContent?.includes(label),
    );
    if (!button) throw new Error(`Missing nav: ${label}`);
    await act(async () => (button as HTMLElement).click());
  }

  it("mounts the page directory only on demand and returns to the regular navigation", async () => {
    const show = vi.fn(function (this: HTMLDialogElement) {
      this.setAttribute("open", "");
    });
    const close = vi.fn(function (this: HTMLDialogElement) {
      this.removeAttribute("open");
      this.dispatchEvent(new Event("close"));
    });
    const methods = {
      showModal: HTMLDialogElement.prototype.showModal,
      close: HTMLDialogElement.prototype.close,
    };
    try {
      Object.assign(HTMLDialogElement.prototype, { showModal: show, close });
      await act(async () => root.render(<App />));
      expect(container.querySelector("dialog.page-directory")).toBeNull();
      await act(async () => container.querySelector<HTMLButtonElement>(".directory-trigger")!.click());
      expect(show).toHaveBeenCalledOnce();
      expect(document.activeElement?.getAttribute("aria-label")).toBe("查找页面");
      const pages = [...container.querySelectorAll<HTMLButtonElement>(".directory-grid button")];
      expect(pages.length).toBe(20);
      await act(async () => pages.find((item) => item.textContent === "影片")!.click());
      expect(close).toHaveBeenCalledOnce();
      expect(container.querySelector("dialog.page-directory")).toBeNull();
    } finally {
      Object.assign(HTMLDialogElement.prototype, methods);
    }
  });

  it("renders the first visit over LAN HTTP without the secure-context UUID API", async () => {
    vi.stubGlobal("localStorage", memoryStorage());
    vi.stubGlobal("crypto", { getRandomValues: crypto.getRandomValues.bind(crypto) });
    await act(async () => root.render(<App />));
    expect(container.textContent).toContain("作品库");
    const tools = container.querySelector<HTMLDetailsElement>(
      ".catalog-controls > details.catalog-management",
    )!;
    expect(localStorage.getItem("mdc:catalog-owner")).toBeNull();
    await act(async () => {
      tools.open = true;
      tools.dispatchEvent(new Event("toggle"));
    });
    await act(async () => {
      await import("./views/CatalogTools");
    });
    expect(container.querySelector('input[aria-label="片单标识"]')).not.toBeNull();
    expect(localStorage.getItem("mdc:catalog-owner")).toBeTruthy();
  });

  it("shortens old default links even when session storage is blocked", async () => {
    window.history.replaceState(
      {},
      "",
      "/?catalog=" + encodeURIComponent(JSON.stringify({ q: "", actors: [], sort: "added", status: "all" })),
    );
    vi.stubGlobal("sessionStorage", {
      getItem: () => {
        throw new Error("blocked");
      },
      setItem: () => {
        throw new Error("blocked");
      },
    });
    await act(async () => root.render(<App />));
    expect(window.location.search).toBe("");
    expect(container.textContent).toContain("作品库");
  });

  it("does not resurrect a cached filter when opening the clean library URL", async () => {
    const storage = memoryStorage();
    storage.setItem("mdc:catalog-filter", JSON.stringify({ q: "old search" }));
    vi.stubGlobal("sessionStorage", storage);
    await act(async () => root.render(<App />));
    expect(container.querySelector<HTMLInputElement>('input[aria-label="检索作品"]')?.value).toBe("");
    expect(window.location.search).toBe("");
  });

  it("restores filters from browser history without adding default JSON parameters", async () => {
    await act(async () => root.render(<App />));
    await act(async () => {
      window.history.pushState({}, "", "/?q=restored&year=2024");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(container.querySelector<HTMLInputElement>('input[aria-label="检索作品"]')?.value).toBe("restored");
    expect(window.location.search).toBe("?q=restored&year=2024");
  });

  it("overlays late preferences without fetching the whole library", async () => {
    const prefs = deferred<Awaited<ReturnType<typeof api.libraryPrefs>>>();
    vi.mocked(api.libraryPrefs).mockReturnValue(prefs.promise);
    await act(async () => root.render(<App />));
    expect(container.querySelectorAll(".work-grid .work")).toHaveLength(1);
    await act(async () => prefs.resolve(libraryPrefsSchema.parse({ want_list: [work.id] })));
    expect(container.querySelector(".work-grid")?.textContent).toContain("取消想看");
    expect(api.works).not.toHaveBeenCalled();
    expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith("/works/query"))).toHaveLength(
      1,
    );
  });

  it("does not load the whole library for a work detail deep link", async () => {
    window.history.replaceState({}, "", "/?work=fixture");
    await act(async () => root.render(<App />));
    expect(container.textContent).toContain("detail-ready");
    expect(api.works).not.toHaveBeenCalled();
  });

  it("returns to the source tab after reloading a detail link or navigating through history", async () => {
    window.history.replaceState({}, "", "/?view=rankings&work=fixture");
    await act(async () => root.render(<App />));
    await act(async () => {
      await import("./views/WorkDetailView");
    });
    const close = async () =>
      act(async () =>
        [...container.querySelectorAll("button")]
          .find((button) => button.textContent === "close-detail")!
          .click(),
      );
    await close();
    expect(window.location.search).toBe("?view=rankings");
    expect(container.textContent).toContain("want-from-ranking");
    await act(async () => {
      window.history.pushState({}, "", "/?work=fixture");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await close();
    expect(window.location.search).toBe("");
    expect(container.querySelector(".work-grid")).not.toBeNull();
  });

  it("mounts a fresh detail editor when opening a related work", async () => {
    window.history.replaceState({}, "", "/?work=fixture");
    await act(async () => root.render(<App />));
    const draft = () => container.querySelector<HTMLInputElement>('input[aria-label="draft"]')?.value;
    expect(draft()).toBe("fixture");
    const related = [...container.querySelectorAll("button")].find(
      (button) => button.textContent === "related-work",
    )!;
    await act(async () => related.click());
    expect(draft()).toBe("another-work");
  });

  it("shows paginated works without waiting for facets or downloading the legacy library", async () => {
    const facets = deferred<Response>();
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/facets")) return facets.promise;
      if (url.endsWith("/works/query"))
        return new Response(
          JSON.stringify({
            items: [{ id: "page", title: "Paged work", actors: [], tags: [], poster: "" }],
            next_cursor: "more",
            total: 2,
          }),
        );
      return new Response("[]");
    });
    vi.stubGlobal("fetch", fetch);
    await act(async () => root.render(<App />));
    expect(container.querySelector(".work-grid")?.textContent).toContain("Paged work");
    expect(api.works).not.toHaveBeenCalled();
    expect(api.actors).not.toHaveBeenCalled();
    expect(api.nonJavActors).not.toHaveBeenCalled();
    expect(fetch.mock.calls.some(([url]) => url.includes("/people"))).toBe(false);
    expect(api.libraryPrefs).toHaveBeenCalledTimes(1);
    expect(api.tasks).not.toHaveBeenCalled();
    expect(fetch.mock.calls.some(([url]) => url.endsWith("/facets"))).toBe(false);
    await act(async () =>
      [...container.querySelectorAll("button")].find((b) => b.textContent === "分类与筛选")!.click(),
    );
    await act(async () => facets.resolve(new Response(null, { status: 502 })));
    expect(container.querySelector(".work-grid")?.textContent).toContain("Paged work");
    expect(container.textContent).toContain("分类统计读取失败");
  });

  it("loads actor cards one page at a time and fetches the selected profile on demand", async () => {
    window.history.replaceState({}, "", "/?view=actors");
    const fetch = vi.fn(async (url: string) => {
      if (url.includes("/people-cards?") && !url.includes("?id=")) {
        const second = url.includes("offset=48");
        const name = second ? "Second" : "First";
        return new Response(
          JSON.stringify({
            items: [{ id: name, name, aliases: [], work_count: 1 }],
            next_offset: second ? null : 48,
            total: 49,
          }),
        );
      }
      if (url.endsWith("/people/Second"))
        return new Response(
          JSON.stringify({
            id: "Second",
            name: "Second",
            ref: "person:Second",
            biography: "Full biography",
          }),
        );
      if (url.endsWith("/works/query")) return new Response('{"items":[],"next_cursor":null,"total":0}');
      return new Response(url.includes("/people-cards?") ? '{"labels":{"Second":"Second"}}' : "[]");
    });
    vi.stubGlobal("fetch", fetch);
    await act(async () => root.render(<App />));
    expect(container.querySelector(".actor-grid")?.textContent).toContain("First");
    expect(api.actors).not.toHaveBeenCalled();
    expect(api.nonJavActors).not.toHaveBeenCalled();
    expect(fetch.mock.calls.some(([url]) => url.endsWith("/people/First"))).toBe(false);
    await act(async () =>
      [...container.querySelectorAll("button")]
        .find((button) => button.getAttribute("aria-label") === "下一页演员")!
        .click(),
    );
    expect(container.querySelector(".actor-grid")?.textContent).toContain("Second");
    await act(async () => container.querySelector<HTMLButtonElement>(".actor-card")!.click());
    expect(container.textContent).toContain("Full biography");
    expect(fetch.mock.calls.some(([url]) => url.includes("/people-cards?id="))).toBe(false);
    expect(window.location.search).toBe("?view=actors&actor=Second");
    await act(async () =>
      [...container.querySelectorAll("button")]
        .find((button) => button.textContent === "返回演员库")!
        .click(),
    );
    expect(window.location.search).toBe("?view=actors");
    expect(container.querySelector(".actor-grid")?.textContent).toContain("Second");
    expect(container.querySelector('.catalog-pagination [aria-current="page"]')?.textContent).toBe("2");
  });

  it("only loads the actor directory used by inbox suggestions", async () => {
    window.history.replaceState({}, "", "/?view=tasks");
    vi.mocked(api.assets).mockResolvedValue([]);
    await act(async () => root.render(<App />));
    expect(api.nonJavActors).not.toHaveBeenCalled();
    await act(async () =>
      [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === "待确认")!.click(),
    );
    expect(api.nonJavActors).toHaveBeenCalledOnce();
    expect(api.actors).not.toHaveBeenCalled();
  });

  it("separates the actor's search and pagination from the original library on a nested return", async () => {
    window.history.replaceState({}, "", "/?q=original");
    const queries: { q: string; cursor?: string }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (url.endsWith("/people/person")) {
          return Response.json({
            id: "person",
            name: "Example",
            ref: "person:person",
            aliases: [],
            work_ids: [],
          });
        }
        if (!url.endsWith("/works/query")) return Response.json([]);
        const query = JSON.parse(String(init?.body));
        queries.push(query);
        const id = query.cursor ? "second" : "first";
        return Response.json({
          items: [{ ...work, id, title: id, poster: "" }],
          total: 2,
          next_cursor: query.cursor ? null : "next",
        });
      }),
    );
    async function press(label: string) {
      const button = [...container.querySelectorAll("button")].find((item) => item.textContent === label)!;
      await act(async () => button.click());
    }
    const search = () => container.querySelector<HTMLInputElement>('[aria-label="检索作品"]')!;
    await act(async () => root.render(<App />));
    await press("加载下一页");
    await press("second");
    await press("open-actor");
    expect(search().value).toBe("");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(
        search(),
        "actor query",
      );
      search().dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 220));
    });
    await press("加载下一页");
    expect(queries.at(-1)).toMatchObject({ q: "actor query", actors: ["person"], cursor: "next" });
    await press("second");
    const count = queries.length;
    await press("close-detail");
    expect(search().value).toBe("actor query");
    expect(container.querySelectorAll(".work-tile")).toHaveLength(2);
    expect(queries).toHaveLength(count);
    await press("返回作品库");
    expect(search().value).toBe("original");
    expect(window.location.search).toBe("?q=original");
    expect(container.querySelectorAll(".work-tile")).toHaveLength(2);
    expect(queries).toHaveLength(count);
  });

  it("opens categories as a separate list and applies the chosen tag to works", async () => {
    window.history.replaceState({}, "", "/?view=categories&q=old&genre=old");
    await act(async () => root.render(<App />));
    await act(async () => {
      await import("./views/CategoriesView");
    });
    expect(container.querySelector(".category-tree")?.textContent).toContain("Fixture tag");
    expect(container.querySelector(".work-grid")).toBeNull();
    expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).endsWith("/works/query"))).toBe(false);
    await act(async () => container.querySelector<HTMLButtonElement>(".category-works")!.click());
    expect(container.querySelector(".work-grid")).not.toBeNull();
    const params = new URLSearchParams(window.location.search);
    expect(params.get("tag")).toBe("Fixture tag");
    expect(params.has("view")).toBe(false);
    expect(params.has("genre")).toBe(false);
    expect(params.has("q")).toBe(false);
    const back = container.querySelector<HTMLAnchorElement>(".category-return a")!;
    expect(back.getAttribute("href")).toBe("/?view=categories&q=old&genre=old");
    await act(async () => {
      const popped = new Promise((resolve) => window.addEventListener("popstate", resolve, { once: true }));
      back.click();
      await popped;
    });
    expect(window.history.state.categoryFocus).toBe("fixture-tag");
    expect(container.querySelector(".category-tree")).not.toBeNull();
  });

  it("does not download the library until the local swipe feed is selected", async () => {
    vi.stubGlobal(
      "IntersectionObserver",
      class {
        observe() {}
        disconnect() {}
      },
    );
    window.history.replaceState({}, "", "/?view=swipe");
    await act(async () => root.render(<App />));
    await act(async () => {
      await import("./views/SwipeFeedView");
    });
    expect(container.textContent).toContain("改用本库");
    const pages = () => vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith("/works/query"));
    expect(pages()).toHaveLength(0);
    await act(async () =>
      [...container.querySelectorAll("button")].find((button) => button.textContent === "改用本库")!.click(),
    );
    expect(api.works).not.toHaveBeenCalled();
    expect(pages()).toHaveLength(1);
    expect(JSON.parse(String(pages()[0]?.[1]?.body))).toMatchObject({ sort: "swipe", limit: 18 });
    expect(container.textContent).toContain("Fixture");
  });

  it("does not turn an unloaded library into a cached empty list when a ranking item is marked wanted", async () => {
    window.history.replaceState({}, "", "/?view=rankings");
    vi.mocked(api.setWantList).mockResolvedValue(libraryPrefsSchema.parse({ want_list: ["fixture"] }));
    await act(async () => root.render(<App />));
    await act(async () =>
      [...container.querySelectorAll("button")]
        .find((button) => button.textContent === "want-from-ranking")!
        .click(),
    );
    expect(api.works).not.toHaveBeenCalled();
    await nav("片库");
    expect(api.works).not.toHaveBeenCalled();
    expect(container.querySelector(".work-grid")?.textContent).toContain("取消想看");
  });

  it("shares preferences across app remounts", async () => {
    await act(async () => root.render(<App />));
    await act(async () => root.render(null));
    await act(async () => root.render(<App />));
    expect(container.querySelector(".work-grid")?.textContent).toContain("Fixture");
    expect(api.works).not.toHaveBeenCalled();
    expect(api.libraryPrefs).toHaveBeenCalledTimes(1);
  });

  it("refreshes the visible catalog without blanking its cards", async () => {
    await act(async () => root.render(<App />));
    const rows = deferred<Response>();
    vi.mocked(fetch).mockImplementation(async () => rows.promise);
    await act(async () =>
      [...container.querySelectorAll("button")].find((button) => button.textContent === "刷新")!.click(),
    );
    expect(container.querySelector(".work-grid")?.textContent).toContain("Fixture");
    expect(api.works).not.toHaveBeenCalled();
    expect(api.tasks).not.toHaveBeenCalled();
    await act(async () =>
      rows.resolve(new Response(JSON.stringify({ items: [], next_cursor: null, total: 0 }))),
    );
  });

  it("updates want state on the only work list", async () => {
    vi.mocked(api.setWantList).mockResolvedValue(libraryPrefsSchema.parse({ want_list: [work.id] }));
    await act(async () => root.render(<App />));
    await act(async () =>
      [...container.querySelectorAll<HTMLButtonElement>(".work-grid button")]
        .find((button) => button.textContent === "想看")!
        .click(),
    );
    expect(container.querySelector(".work-grid")?.textContent).toContain("取消想看");
    expect(api.setWantList).toHaveBeenCalledWith("fixture", true);
    expect(api.works).not.toHaveBeenCalled();
  });

  it("keeps failed covers inside their own frame and leaves titles and actions mounted", async () => {
    vi.mocked(fetch).mockImplementation(
      async (url) =>
        new Response(
          JSON.stringify(
            String(url).endsWith("/works/query")
              ? { items: [{ ...work, poster: "/broken.jpg" }], next_cursor: null, total: 1 }
              : String(url).endsWith("/facets")
                ? {}
                : [],
          ),
        ),
    );
    await act(async () => root.render(<App />));
    await act(async () => container.querySelector(".cover-main")!.dispatchEvent(new Event("error")));
    expect(container.querySelector(".poster > .cover-frame > .poster-fallback")).not.toBeNull();
    expect(container.querySelector(".work-grid")?.textContent).toContain("Fixture");
    await act(async () => container.querySelector<HTMLElement>(".work")!.click());
    expect(container.textContent).toContain("detail-ready");
  });
});
