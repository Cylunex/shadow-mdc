import { notifyManager, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api";
import { pageViews, sections, TopNav } from "../components/TopNav";
import { panStatusSchema } from "../model";
import { queryClient } from "../query/client";
import { IntakeView } from "./CollectionViews";
import { FindView } from "./FindView";
import { SourceCenter, StationsView } from "./SourceCenter";

vi.mock("../api", () => ({
  appUrl: (path: string) => path,
  api: { swipeSites: vi.fn(), swipeFeed: vi.fn(), panStatus: vi.fn(), panOfflineIntake: vi.fn() },
}));
const directory = [
  { id: "hpp:a", kind: "hpp" as const, name: "站甲", capabilities: ["home", "search"], version: "1" },
  { id: "tvbox:b", kind: "tvbox" as const, name: "站乙", capabilities: ["feed", "search"], version: "1" },
  { id: "tube:c", kind: "tube" as const, name: "站丙", capabilities: ["feed"], version: "1" },
];
let root: Root;
let el: HTMLDivElement;
const request = vi.fn();
beforeEach(() => {
  vi.resetAllMocks();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", request);
  notifyManager.setScheduler(queueMicrotask);
  vi.mocked(api.swipeSites).mockResolvedValue({ sites: directory, unavailable: 0 });
  vi.mocked(api.swipeFeed).mockResolvedValue({
    items: [
      { site: "hpp:a", id: 1, title: "同名", ticket: "a" },
      { site: "tvbox:b", id: 1, title: "同名", ticket: "b" },
    ],
  });
  el = document.createElement("div");
  root = createRoot(el);
});
afterEach(async () => {
  await act(async () => root.unmount());
  queryClient.clear();
  vi.unstubAllGlobals();
});

async function setField(selector: string, value: string) {
  const field = el.querySelector<HTMLInputElement | HTMLSelectElement>(selector)!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), "value")!.set!.call(field, value);
    field.dispatchEvent(new Event(field.tagName === "SELECT" ? "change" : "input", { bubbles: true }));
  });
}
async function submit(index = 0) {
  await act(async () => {
    el.querySelectorAll("form")[index]!.dispatchEvent(
      new Event("submit", { bubbles: true, cancelable: true }),
    );
  });
}

it("maps each address to one section and surfaces pending counts at both levels", async () => {
  expect(pageViews.size).toBe(sections.reduce((n, row) => n + row.pages.length, 0));
  await act(async () =>
    root.render(
      <TopNav
        view="inbox"
        badges={{ inbox: 2 }}
        status=""
        error={false}
        onRefresh={vi.fn()}
        onChange={vi.fn()}
      />,
    ),
  );
  expect(el.querySelector(".top-nav-items [aria-current]")?.textContent).toBe("整理2");
  expect(el.querySelector(".section-nav [aria-current]")?.textContent).toBe("待确认2");
});

it("searches only on submit, retains both online identities and excludes unsupported sites", async () => {
  const open = vi.fn();
  request.mockImplementation(async () =>
    Response.json({ items: [{ id: "local", title: "同名" }], total: 1 }),
  );
  await act(async () =>
    root.render(
      <QueryClientProvider client={queryClient}>
        <FindView onWork={open} />
      </QueryClientProvider>,
    ),
  );
  await setField('[aria-label="查找影片"]', "同名");
  expect(api.swipeFeed).not.toHaveBeenCalled();
  await submit();
  expect(api.swipeFeed).toHaveBeenCalledWith(
    expect.objectContaining({
      query: "同名",
      sites: ["hpp:a", "tvbox:b"],
    }),
    expect.anything(),
  );
  expect(el.querySelectorAll(".tvbox-film")).toHaveLength(3);
  await act(async () => el.querySelector<HTMLButtonElement>(".local-results button")!.click());
  expect(open).toHaveBeenCalledWith("local");
  await setField('[aria-label="查找范围"]', "library");
  await setField('[aria-label="查找影片"]', "私有词");
  await submit();
  expect(api.swipeFeed).toHaveBeenCalledTimes(1);
  expect(el.querySelector(".station-grid")).toBeNull();
  expect(request).toHaveBeenCalledTimes(2);
});

it("filters the directory by capability and never substitutes a different site for a stale link", async () => {
  const open = vi.fn();
  await act(async () =>
    root.render(
      <QueryClientProvider client={queryClient}>
        <SourceCenter navigate={vi.fn()} open={open} />
      </QueryClientProvider>,
    ),
  );
  await setField('[aria-label="接入方式"]', "tvbox");
  await setField('[aria-label="站点能力"]', "search");
  expect(el.querySelectorAll(".flow-list li")).toHaveLength(1);
  await act(async () => el.querySelector<HTMLButtonElement>(".flow-list button")!.click());
  expect(open).toHaveBeenCalledWith("tvbox:b");
  await act(async () =>
    root.render(
      <QueryClientProvider client={queryClient}>
        <StationsView siteId="missing" onSelect={vi.fn()} />
      </QueryClientProvider>,
    ),
  );
  expect(el.textContent).toContain("所选站点已不可用");
  expect(api.swipeFeed).not.toHaveBeenCalled();
});

it("submits only a uniquely matched work ID and keeps ambiguous numbers out of the offline queue", async () => {
  vi.mocked(api.panStatus).mockResolvedValue(
    panStatusSchema.parse({
      provider: "fixture",
      configured: true,
      available: true,
      connected: true,
      offline_directory_id: "0",
      reason: "ok",
    }),
  );
  request
    .mockImplementationOnce(async () => Response.json([{ status: "ambiguous" }]))
    .mockImplementationOnce(async () => Response.json([{ status: "matched", work: { id: "work-id" } }]));
  vi.mocked(api.panOfflineIntake).mockRejectedValue(new Error("fixture"));
  await act(async () =>
    root.render(<IntakeView onOpenWork={vi.fn()} navigate={vi.fn()} onChanged={vi.fn()} />),
  );
  await setField("form:nth-of-type(2) input", "TEST-1");
  await setField("input[pattern]", "https://example.com/file");
  await submit(1);
  expect(el.textContent).toContain("对应多部作品");
  expect(api.panOfflineIntake).not.toHaveBeenCalled();
  await setField("form:nth-of-type(2) input", "TEST-2");
  await submit(1);
  expect(api.panOfflineIntake).toHaveBeenCalledWith({ work_id: "work-id", url: "https://example.com/file" });
});

it("adds a resource to the open work without a number lookup", async () => {
  vi.mocked(api.panStatus).mockResolvedValue(
    panStatusSchema.parse({
      provider: "fixture",
      configured: true,
      available: true,
      connected: true,
      offline_directory_id: "0",
      reason: "ok",
    }),
  );
  vi.mocked(api.panOfflineIntake).mockRejectedValue(new Error("fixture"));
  await act(async () =>
    root.render(
      <IntakeView
        work={{ id: "direct", title: "没有番号" }}
        onOpenWork={vi.fn()}
        navigate={vi.fn()}
        onChanged={vi.fn()}
      />,
    ),
  );
  expect(el.textContent).toContain("没有番号");
  await setField("input[pattern]", "https://example.com/link");
  await submit();
  expect(request).not.toHaveBeenCalled();
  expect(api.panOfflineIntake).toHaveBeenCalledWith({ work_id: "direct", url: "https://example.com/link" });
});
