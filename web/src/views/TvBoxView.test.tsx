import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { TvBoxView } from "./TvBoxView";
import { memoryStorage } from "../test/storage";

vi.mock("../api", () => ({ appUrl: (path: string) => path }));

it("shows a tested site in the directory after one import", async () => {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  let available = false;
  const site = { id: "demo", name: "示例站点", enabled: true, active_revision: "revision", failure: null };
  const fetch = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === "/api/tvbox/imports" && init?.method === "POST") {
      return Response.json({ id: "test", result: null }, { status: 202 });
    }
    if (path === "/api/tvbox/imports/test") {
      available = true;
      return Response.json({ id: "test", result: { sites: [site], warnings: [], skipped: 0 } });
    }
    if (path === "/api/tvbox/packs") return Response.json([]);
    if (path === "/api/tvbox/groups") return Response.json({ items: [] });
    if (path === "/api/tvbox/sites") return Response.json({ items: available ? [site] : [] });
    if (path.endsWith("/categories")) return Response.json({ items: [] });
    if (path.endsWith("/items?page=1")) {
      return Response.json({ items: [{ site_id: "demo", id: "item", title: "示例影片" }], failures: [] });
    }
    throw new Error("Unexpected endpoint");
  });
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("localStorage", memoryStorage());
  try {
    await act(async () =>
      root.render(
        <QueryClientProvider client={cache}>
          <TvBoxView section="imports" />
        </QueryClientProvider>,
      ),
    );
    for (let tick = 0; tick < 20 && !container.querySelector('input[type="url"]'); tick++) {
      await act(async () => new Promise<void>((resolve) => setTimeout(resolve, 8)));
    }
    await act(async () => {
      const input = container.querySelector<HTMLInputElement>('input[type="url"]')!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(
        input,
        "https://example.com/cms",
      );
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () =>
      container.querySelector("form")!.dispatchEvent(
        new Event("submit", {
          bubbles: true,
          cancelable: true,
        }),
      ),
    );
    for (let tick = 0; tick < 30 && !container.textContent?.includes("1 个站点通过测试"); tick++) {
      await act(async () => new Promise<void>((resolve) => setTimeout(resolve, 8)));
    }
    expect(container.textContent).toContain("1 个站点通过测试");
    expect(container.textContent).not.toContain("示例影片");
    expect(
      fetch.mock.calls.some(([path]) => path.includes("/items") || path.includes("/subscriptions")),
    ).toBe(false);
    await act(async () =>
      root.render(
        <QueryClientProvider client={cache}>
          <TvBoxView key="browse" manage={vi.fn()} />
        </QueryClientProvider>,
      ),
    );
    for (let attempt = 0; attempt < 25 && !container.textContent?.includes("示例影片"); attempt++) {
      await act(async () => new Promise<void>((resolve) => setTimeout(resolve, 8)));
    }
    expect(container.textContent).toContain("示例影片");
    expect(container.textContent).not.toContain("导入并测试");
    expect(fetch.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(1);
  } finally {
    await act(async () => root.unmount());
    cache.clear();
    container.remove();
    vi.unstubAllGlobals();
  }
});

it("retries only the failed site on the submitted page after editing the search input", async () => {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const container = document.createElement("div");
  const root = createRoot(container);
  const fetch = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.endsWith("/sites"))
      return Response.json({
        items: [
          { id: "A", name: "甲", enabled: true, active_revision: "r1" },
          { id: "B", name: "乙", enabled: true, active_revision: "r2" },
        ],
      });
    if (path.endsWith("/groups") || path.endsWith("/categories")) return Response.json({ items: [] });
    if (path.endsWith("/items?page=1")) return Response.json({ items: [], failures: [] });
    if (path.includes("/search?"))
      return Response.json({
        items: [{ id: "1", site_id: "A", title: "甲命中" }],
        failures: ["乙"],
        retries: [{ site_id: "B", name: "乙", token: "test-retry" }],
      });
    if (path.endsWith("/search/retry") && init?.body === JSON.stringify({ token: "test-retry" })) {
      return Response.json({ items: [{ id: "2", site_id: "B", title: "乙命中" }], failures: [] });
    }
    throw new Error("Unexpected endpoint");
  });
  const waitFor = async (label: string) => {
    for (let tick = 0; tick < 40 && !container.textContent?.includes(label); tick++) {
      await act(async () => new Promise<void>((resolve) => setTimeout(resolve, 10)));
    }
    expect(container.textContent).toContain(label);
  };
  const change = async (value: string) =>
    act(async () => {
      const input = container.querySelector<HTMLInputElement>('input[aria-label="搜索影视"]')!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("localStorage", memoryStorage());
  try {
    await act(async () =>
      root.render(
        <QueryClientProvider client={cache}>
          <TvBoxView />
        </QueryClientProvider>,
      ),
    );
    await waitFor("搜索");
    await change("已提交");
    await act(async () =>
      container.querySelector("form")!.dispatchEvent(
        new Event("submit", {
          bubbles: true,
          cancelable: true,
        }),
      ),
    );
    await waitFor("重试 乙");
    await change("未提交");
    const retry = [...container.querySelectorAll("button")].find(
      (button) => button.textContent === "重试 乙",
    );
    await act(async () => retry!.click());
    await waitFor("乙命中");
    expect(container.textContent).toContain("甲命中");
    expect(container.textContent).not.toContain("重试 乙");
    expect(fetch.mock.calls.filter(([path]) => path.includes("/search?"))).toHaveLength(1);
    expect(fetch.mock.calls.filter(([path]) => path.endsWith("/search/retry"))).toHaveLength(1);
  } finally {
    await act(async () => root.unmount());
    cache.clear();
    vi.unstubAllGlobals();
  }
});
