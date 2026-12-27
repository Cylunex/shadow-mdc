import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { queryClient, queryKeys } from "../query/client";
import { memoryStorage } from "../test/storage";
import {
  CatalogPeopleEditor,
  CatalogOrganizations,
  CatalogSeriesEditor,
  CatalogPlaylists,
  type ManagedPerson,
} from "./CatalogManagement";

vi.mock("../api", () => ({ appUrl: (path: string) => path }));
let container: HTMLDivElement;
let root: Root;
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("localStorage", memoryStorage());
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
const person = (id: string): ManagedPerson => ({
  id,
  ref: "person:" + id,
  refs: ["person:" + id],
  name: id,
  aliases: [],
  biography: null,
  image_url: null,
  notes: "",
  groups: [],
  match_names: [],
  work_ids: [],
  revision: 1,
  favorite: false,
  blacklist: false,
});

it("loads organization tools only when opened and cancels a closed read", async () => {
  let signal: AbortSignal | undefined;
  const fetch = vi.fn((_url: string, init: RequestInit) => {
    signal = init.signal ?? undefined;
    return new Promise<Response>(() => undefined);
  });
  vi.stubGlobal("fetch", fetch);
  await act(async () => root.render(<CatalogOrganizations works={[]} onFilter={vi.fn()} />));
  expect(fetch).not.toHaveBeenCalled();
  const details = container.querySelector("details")!;
  await act(async () => {
    details.open = true;
    details.dispatchEvent(new Event("toggle"));
  });
  expect(fetch).toHaveBeenCalledOnce();
  await act(async () => {
    details.open = false;
    details.dispatchEvent(new Event("toggle"));
  });
  expect(signal?.aborted).toBe(true);
});

it("keeps series out of organization types and maintains series through its own endpoint", async () => {
  const fetch = vi.fn(
    async (_url: string, init: RequestInit) =>
      new Response(
        JSON.stringify(
          init.method === "POST" ? { id: "cycle", name: "Cycle", aliases: [], revision: 1 } : [],
        ),
      ),
  );
  vi.stubGlobal("fetch", fetch);
  await act(async () => root.render(<CatalogOrganizations works={[]} onFilter={vi.fn()} />));
  await act(async () =>
    [...container.querySelectorAll("button")]
      .find((item) => item.textContent === "新增片商或所属机构")!
      .click(),
  );
  expect(container.querySelector('option[value="series"]')).toBeNull();
  expect(container.textContent).not.toContain("系列作品");
  await act(async () => root.render(<CatalogSeriesEditor works={[]} onFilter={vi.fn()} />));
  await act(async () =>
    [...container.querySelectorAll("button")].find((item) => item.textContent === "新增系列")!.click(),
  );
  const input = container.querySelector<HTMLInputElement>("article input")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "Cycle");
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () =>
    [...container.querySelectorAll<HTMLButtonElement>("button")]
      .find((item) => item.textContent === "保存系列资料")!
      .click(),
  );
  const created = fetch.mock.calls.find(([, init]) => init.method === "POST")!;
  expect(created[0]).toBe("/api/catalog/series");
  expect(JSON.parse(String(created[1].body))).toMatchObject({ name: "Cycle", organization_id: null });
  expect(JSON.parse(String(created[1].body))).not.toHaveProperty("kind");
});

it("keeps work details fresh on actor credit search and invalidates them once on a real edit", async () => {
  const key = queryKeys.detail("work");
  queryClient.setQueryData(key, { title: "Fixture" });
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      Response.json(url.endsWith("/works/query") ? { items: [{ id: "work", title: "Fixture" }] } : {}),
    ),
  );
  await act(async () => root.render(<CatalogPeopleEditor person={person("source")} onSaved={vi.fn()} />));
  await press("查找作品");
  expect(container.querySelector('option[value="work"]')).not.toBeNull();
  expect(queryClient.getQueryState(key)?.isInvalidated).toBe(false);
  await press("关注");
  expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
  expect(invalidate).toHaveBeenCalledOnce();
});

it("merges only after inline confirmation and sends both revisions", async () => {
  const calls: { url: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      if (url.includes("/people-cards?"))
        return new Response(
          JSON.stringify({
            items: [{ id: "target", name: "target", work_count: 0, revision: 1 }],
            next_offset: null,
          }),
        );
      if (init.method === "POST") calls.push({ url, body: JSON.parse(String(init.body)) });
      return new Response(JSON.stringify(init.method === "POST" ? { merge_id: "merge" } : []), {
        status: 200,
      });
    }),
  );
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  const saved = vi.fn();
  await act(async () => root.render(<CatalogPeopleEditor person={person("source")} onSaved={saved} />));
  await act(async () => {
    const details = [...container.querySelectorAll("details")].find(
      (item) => item.querySelector("summary")?.textContent === "合并到",
    )!;
    details.open = true;
    details.dispatchEvent(new Event("toggle"));
  });
  await vi.waitFor(() => expect(container.querySelector('option[value="target"]')).not.toBeNull());
  const select = [...container.querySelectorAll<HTMLSelectElement>("select")].find((item) =>
    [...item.options].some((option) => option.value === "target"),
  )!;
  await act(async () => {
    select.value = "target";
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  const button = [...container.querySelectorAll("button")].find((item) => item.textContent === "合并档案")!;
  await act(async () => button.click());
  expect(calls).toHaveLength(0);
  expect(saved).not.toHaveBeenCalled();
  confirm.mockReturnValue(true);
  await act(async () => button.click());
  expect(calls[0]?.body).toEqual({
    target_id: "target",
    source_id: "source",
    target_revision: 1,
    source_revision: 1,
  });
  expect(saved).toHaveBeenCalledOnce();
});

it("saves the user chosen playlist order within a stable preference namespace", async () => {
  const list = { id: "list", name: "Selected", work_ids: ["b", "a"], revision: 1 };
  const puts: { body: unknown; owner: string | undefined }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      if (init.method === "PUT") {
        puts.push({
          body: JSON.parse(String(init.body)),
          owner: (init.headers as Record<string, string>)["X-Catalog-Owner"],
        });
        return Response.json({ ...JSON.parse(String(init.body)), id: list.id, revision: 2 });
      }
      return new Response(
        JSON.stringify(
          url.endsWith("/works")
            ? [
                { id: "b", title: "B" },
                { id: "a", title: "A" },
              ]
            : [list],
        ),
        { status: 200 },
      );
    }),
  );
  await act(async () =>
    root.render(
      <CatalogPlaylists
        works={[
          { id: "a", title: "A" },
          { id: "b", title: "B" },
        ]}
        onOpenWork={() => undefined}
      />,
    ),
  );
  await act(async () => {
    const details = container.querySelector("details")!;
    details.open = true;
    details.dispatchEvent(new Event("toggle"));
  });
  const select = container.querySelector<HTMLSelectElement>("select")!;
  await act(async () => {
    select.value = "list";
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  const up = container.querySelectorAll<HTMLButtonElement>('button[aria-label="上移"]')[1]!;
  await act(async () => up.click());
  const save = [...container.querySelectorAll("button")].find(
    (button) => button.textContent === "保存片单及顺序",
  )!;
  await act(async () => save.click());
  expect(puts[0]?.body).toMatchObject({ work_ids: ["a", "b"], revision: 1 });
  expect(puts[0]?.owner).toBeTruthy();
});

async function choosePlaylist(id: string) {
  const select = container.querySelector<HTMLSelectElement>('select[aria-label="选择片单"]')!;
  await act(async () => {
    select.value = id;
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
}

async function openPlaylists(id: string) {
  await act(async () => root.render(<CatalogPlaylists works={[]} onOpenWork={vi.fn()} />));
  const details = container.querySelector("details")!;
  await act(async () => {
    details.open = true;
    details.dispatchEvent(new Event("toggle"));
  });
  await choosePlaylist(id);
}

async function editInput(node: HTMLInputElement | HTMLTextAreaElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(node), "value")!.set!.call(node, value);
    node.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function press(label: string) {
  const button = [...container.querySelectorAll("button")].find((item) => item.textContent === label)!;
  await act(async () => button.click());
}

it("adds only unique library matches to the draft in paste order and saves once", async () => {
  const list = { id: "list", name: "Selected", work_ids: ["b"], revision: 4 };
  const puts: unknown[] = [];
  const urls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      urls.push(url);
      if (url.endsWith("/resolve-codes")) {
        const { codes } = JSON.parse(String(init.body));
        expect(codes).toEqual(["ABC-1", "ABC-2", "ABC-3", "ABC1", "XYZ-5", "XYZ-6", "bad"]);
        return Response.json(
          ["a", "b", "c", "a", null, null, null].map((id, index) => ({
            code: codes[index],
            status: id ? "matched" : ["ambiguous", "missing", "invalid"][index - 4],
            work: id ? { id, title: "Film " + id } : null,
          })),
        );
      }
      if (init.method === "PUT") {
        const body = JSON.parse(String(init.body));
        puts.push(body);
        return Response.json({ ...body, id: list.id, revision: 5 });
      }
      return Response.json(url.endsWith("/works") ? [{ id: "b", title: "Film b" }] : [list]);
    }),
  );
  await openPlaylists("list");
  const input = container.querySelector("textarea")!;
  await editInput(input, "ABC-1，ABC-2\nABC-3, ABC1\tXYZ-5；XYZ-6、bad");
  await press("匹配并加入片单");
  expect(puts).toHaveLength(0);
  expect(container.textContent).toContain("加入 2 部，跳过重复 2 条，未匹配 3 条");
  expect(container.textContent).toContain("XYZ-5 · 对应多部作品");
  expect(container.textContent).toContain("XYZ-6 · 库内缺失");
  expect(input.value).toBe("XYZ-5\nXYZ-6\nbad");
  expect([...container.querySelectorAll("ol li button:first-child")].map((el) => el.textContent)).toEqual([
    "Film b",
    "Film a",
    "Film c",
  ]);
  await press("保存片单及顺序");
  expect(puts).toEqual([{ name: list.name, revision: 4, work_ids: ["b", "a", "c"] }]);
  expect(urls.filter((url) => url.endsWith("/playlists?compact=true"))).toHaveLength(1);
});

it("discards title responses from the previous playlist and pages long lists without losing order", async () => {
  const ids = Array.from({ length: 101 }, (_, i) => String(i));
  const lists = ["old", "new"].map((id) => ({ id, name: id, work_ids: ids, revision: 1 }));
  let oldSignal: AbortSignal | null | undefined;
  let release!: (response: Response) => void;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      if (url.endsWith("/old/works")) {
        oldSignal = init.signal;
        return new Promise<Response>((resolve) => {
          release = resolve;
        });
      }
      return Response.json(url.endsWith("/works") ? ids.map((id) => ({ id, title: "New " + id })) : lists);
    }),
  );
  await openPlaylists("old");
  await choosePlaylist("new");
  expect(oldSignal?.aborted).toBe(true);
  await act(async () => release(Response.json([{ id: "0", title: "Old title" }])));
  expect(container.querySelectorAll("ol li")).toHaveLength(50);
  expect(container.querySelector("ol li button")?.textContent).toBe("New 0");
  await press("下一页");
  const up = container.querySelector<HTMLButtonElement>('button[aria-label="上移"]')!;
  await act(async () => up.click());
  expect(container.querySelector("ol li:last-child button")?.textContent).toBe("New 50");
  const search = container.querySelector<HTMLInputElement>('input[type="search"]')!;
  await editInput(search, "new 100");
  expect(container.querySelectorAll("ol li")).toHaveLength(1);
  expect(container.querySelector<HTMLLIElement>("ol li")?.value).toBe(101);
  await press("移出片单");
  await editInput(search, "");
  expect(container.textContent).toContain("共 100 部");
});

it("uses compact dynamic counts and keeps the editor when another client changes the playlist", async () => {
  const list = {
    id: "auto",
    name: "Dynamic",
    filters: { q: "abc" },
    work_count: 10000,
    work_ids: [],
    revision: 9,
  };
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  const urls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      urls.push(url);
      if (init.method === "DELETE") return Response.json({ detail: "changed" }, { status: 409 });
      return Response.json([list]);
    }),
  );
  await openPlaylists("auto");
  expect(container.querySelector("textarea")).toBeNull();
  expect(container.textContent).toContain("动态 · 10000 部");
  await press("删除片单");
  expect(confirm.mock.calls[0]?.[0]).toContain("10000 个条目");
  expect(urls).toEqual(["/api/catalog/playlists?compact=true", "/api/catalog/playlists/auto?revision=9"]);
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("片单已在其他客户端修改");
  expect(container.querySelector<HTMLInputElement>('[aria-label="片单名称"]')?.value).toBe("Dynamic");
});

it("keeps separate unsaved edits across playlist switches without invalidating work details", async () => {
  const playlists = ["one", "two"].map((id) => ({ id, name: id, revision: 1, work_ids: ["a", "b"] }));
  const detail = queryKeys.detail("a");
  queryClient.setQueryData(detail, { title: "A" });
  const saves: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      if (init.method === "PUT") {
        const body = JSON.parse(String(init.body));
        saves.push(body);
        return Response.json({ ...body, id: "one", revision: 2 });
      }
      return Response.json(
        url.endsWith("/works")
          ? [
              { id: "a", title: "A" },
              { id: "b", title: "B" },
            ]
          : playlists,
      );
    }),
  );
  const name = () => container.querySelector<HTMLInputElement>('[aria-label="片单名称"]')!;
  await openPlaylists("one");
  await editInput(name(), "First draft");
  await act(async () => container.querySelector<HTMLButtonElement>('button[aria-label="下移"]')!.click());
  await choosePlaylist("two");
  await editInput(container.querySelector("textarea")!, "CAT-003");
  await choosePlaylist("one");
  expect(name().value).toBe("First draft");
  expect(container.querySelector("textarea")!.value).toBe("");
  expect(container.querySelector("ol li button")?.textContent).toBe("B");
  expect(saves).toEqual([]);
  await press("保存片单及顺序");
  expect(saves).toEqual([{ name: "First draft", revision: 1, work_ids: ["b", "a"] }]);
  expect(queryClient.getQueryState(detail)?.isInvalidated).toBe(false);
  await choosePlaylist("two");
  expect(container.querySelector("textarea")!.value).toBe("CAT-003");
  await choosePlaylist("one");
  expect(container.textContent).not.toContain("有未保存的编辑");
});
