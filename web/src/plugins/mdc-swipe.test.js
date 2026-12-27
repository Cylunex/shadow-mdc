import { createHash, randomUUID } from "node:crypto";
import { expect, it, vi } from "vitest";
import create from "./mdc-swipe.js";

const base = "https://example.com/mdc";
const token = "REPLACE_MOBILE_TOKEN";
const limited = "x".repeat(43);
const routes = "/api/media/v1/swipe/";
const ctx = { signal: new AbortController().signal };
const scope = { Authorization: "Bearer " + limited };
const response = (data) => ({ ok: true, status: 200, data: JSON.stringify(data) });
const row = { id: "1", title: "A", ticket: "a", site: "tube:a", cover: routes + "poster/a" };
const data = {
  episodes: [
    { id: "1", title: "上" },
    { id: "2", playlistId: "m", title: "下" },
  ],
  qualities: [{ url: routes + "tube/item/resource", mime_type: "application/vnd.apple.mpegurl" }],
};

function host() {
  const fetch = vi.fn().mockResolvedValueOnce(response({ token: limited, ttlSec: 86400 }));
  const storage = new Map();
  const plugin = create({
    http: { fetch },
    storage,
    crypto: { randomUUID, digest: (name, input) => createHash(name).update(input).digest() },
    PluginError: class extends Error {
      constructor(code, message) {
        super(message);
        this.code = code;
      }
    },
  });
  const login = (url = base) => plugin.auth.submit({ values: { base: url, token } }, ctx);
  return { plugin, login, fetch, storage };
}

it("keeps the first episode stable across reorder and reserves start for default playback", async () => {
  const { plugin, login, fetch } = host();
  await login();
  const episodes = [
    { id: "one", title: "上", playlistId: "p" },
    { id: "two", title: "下", playlistId: "p" },
  ];
  fetch
    .mockResolvedValueOnce(response({ items: [row] }))
    .mockResolvedValueOnce(response({ episodes }))
    .mockResolvedValueOnce(response({ items: [{ ...row, ticket: "fresh" }] }))
    .mockResolvedValueOnce(response({ episodes: [...episodes].reverse() }))
    .mockResolvedValue(response(data));
  const [{ id }] = (await plugin.feed.list({}, ctx)).items;
  const [line] = (await plugin.media.getDetail({ id }, ctx)).playlists;
  const episodeId = line.episodes[0].id;
  expect(episodeId).not.toBe("start");
  await plugin.feed.list({}, ctx);
  const [reordered] = (await plugin.media.getDetail({ id }, ctx)).playlists;
  expect(reordered.episodes[1].id).toBe(episodeId);
  const pick = { mediaId: id, playlistId: line.id, episodeId };
  await plugin.media.resolvePlayback(pick, ctx);
  expect(fetch.mock.lastCall[0].body.json).toMatchObject({
    ticket: "fresh",
    selection: { id: "one", playlistId: "p" },
  });
  await expect(plugin.media.resolvePlayback({ ...pick, playlistId: "wrong" }, ctx)).rejects.toMatchObject({
    code: "NOT_FOUND",
  });
  await expect(plugin.media.resolvePlayback({ ...pick, episodeId: "start" }, ctx)).rejects.toMatchObject({
    code: "NOT_FOUND",
  });
  await plugin.media.resolvePlayback({ mediaId: id, episodeId: "start" }, ctx);
  expect(fetch.mock.lastCall[0].body.json.selection).toBeUndefined();
});

it("uses only a swipe session after login and maintains stable media identities across ticket changes", async () => {
  const { plugin, login, fetch, storage } = host();
  await login(base + "/");
  expect(fetch).toHaveBeenCalledWith(
    expect.objectContaining({
      url: base + routes + "session",
      method: "POST",
      redirect: "manual",
      timeoutMs: 24000,
      credentials: "omit",
      headers: { Authorization: "Bearer " + token },
    }),
  );
  expect(JSON.stringify([...storage])).not.toContain(token);
  fetch
    .mockResolvedValueOnce(response({ sites: [{ id: row.site, name: "站点", capabilities: ["feed"] }] }))
    .mockResolvedValueOnce(response({ items: [row, { ...row, site: "hpp:a" }], nextCursor: "more" }))
    .mockResolvedValueOnce(response({ items: [{ ...row, ticket: "b" }] }))
    .mockResolvedValue(response(data));
  expect((await plugin.catalog.getCategories({}, ctx))[0].id).toBe(row.site);
  const feed = await plugin.feed.list({}, ctx);
  const [a, b] = feed.items;
  expect(feed.next).toBe("more");
  expect(a.id).not.toBe(b.id);
  expect(a.cover).toEqual({ url: base + row.cover, headers: scope });
  expect((await plugin.search.search({ query: "A" }, ctx)).items[0].id).toBe(a.id);
  const detail = await plugin.media.getDetail({ id: a.id }, ctx);
  expect(detail.playlists).toHaveLength(2);
  const episodeId = detail.playlists[1].episodes[0].id;
  const play = await plugin.media.resolvePlayback({ mediaId: a.id, episodeId, reason: "refresh" }, ctx);
  expect(fetch.mock.calls.at(-1)[0].timeoutMs).toBe(34000);
  expect(fetch.mock.calls.at(-1)[0].body.json).toEqual({
    site: row.site,
    ticket: "b",
    selection: { playlistId: "m", id: "2" },
    reason: "refresh",
  });
  expect(play.streams[0]).toMatchObject({ format: "hls", headers: scope, url: base + data.qualities[0].url });
  await plugin.auth.logout({}, ctx);
  expect(fetch.mock.calls.at(-1)[0].method).toBe("DELETE");
  for (const [request] of fetch.mock.calls.slice(1)) expect(request.headers).toEqual(scope);
  expect(storage.size).toBe(0);
  await expect(plugin.feed.list({}, ctx)).rejects.toMatchObject({ code: "AUTH_REQUIRED" });
});

it("pages each playlist with its own opaque handle and resolves newly loaded episodes", async () => {
  const { login, plugin, fetch } = host();
  await login();
  const line = {
    id: "p",
    label: "高清",
    nextCursor: "opaque",
    loaded: 1,
    episodeCount: 2,
    totalEpisodes: 4,
    complete: false,
  };
  const first = { id: "one", playlistId: "p", title: "第一集", season: 0, episodeNumber: 1 };
  fetch
    .mockResolvedValueOnce(response({ items: [row] }))
    .mockResolvedValueOnce(
      response({ episodes: [first], playlists: [line], episodeCount: 2, totalEpisodes: 4 }),
    )
    .mockResolvedValueOnce(
      response({
        episodes: [{ ...first, id: "two", title: "第二集", episodeNumber: 2 }],
        playlist: { ...line, nextCursor: null, loaded: 2, complete: true },
      }),
    )
    .mockResolvedValue(response(data));
  const [{ id }] = (await plugin.feed.list({}, ctx)).items;
  const detail = await plugin.media.getDetail({ id }, ctx);
  const [playlist] = detail.playlists;
  expect(detail).toMatchObject({ episodeCount: 2, totalEpisodes: 4 });
  expect(playlist.episodes[0]).toMatchObject({ season: 0, episodeNumber: 1 });
  const params = { mediaId: id, playlistId: playlist.id, cursor: playlist.next };
  const page = await plugin.media.listEpisodes(params, ctx);
  expect(fetch.mock.lastCall[0].body.json).toMatchObject({ ticket: "a", cursor: "opaque", playlistId: "p" });
  expect(page.items[0]).toMatchObject({ title: "第二集", index: 2 });
  expect(page.next).toBeNull();
  await plugin.media.resolvePlayback({ ...params, episodeId: page.items[0].id }, ctx);
  expect(fetch.mock.lastCall[0].body.json.selection).toEqual({ id: "two", playlistId: "p" });
});

it("rejects insecure login, changed payloads and externally directed media URLs", async () => {
  const { plugin, login, fetch } = host();
  await expect(login("http://example.com")).rejects.toMatchObject({ code: "AUTH_INVALID" });
  expect(fetch).not.toHaveBeenCalled();
  await login();
  fetch
    .mockResolvedValueOnce(response({ entries: [] }))
    .mockResolvedValueOnce(response({ items: [row] }))
    .mockResolvedValueOnce(response({ ...data, qualities: [{ url: "https://other.example.com/stream" }] }))
    .mockResolvedValueOnce({ ok: false, status: 401 });
  await expect(plugin.feed.list({}, ctx)).rejects.toMatchObject({ code: "UPSTREAM_CHANGED" });
  const card = (await plugin.feed.list({}, ctx)).items[0];
  await expect(
    plugin.media.resolvePlayback(
      {
        mediaId: card.id,
        episodeId: card.entryEpisodeId,
        reason: "preload",
      },
      ctx,
    ),
  ).rejects.toMatchObject({ code: "UPSTREAM_CHANGED" });
  await expect(plugin.feed.list({}, ctx)).rejects.toMatchObject({ code: "AUTH_EXPIRED" });
});

it("exposes native sections, category filters, search hints and linked illustrated articles", async () => {
  const { login, plugin, fetch } = host();
  await login();
  const site = "hpp:a";
  const options = [{ id: "east", label: "东部" }];
  const filter = { id: "place", label: "地区", options };
  const rich = { ...row, site, people: [{ name: "林雪", role: "演员" }], tags: ["自然"] };
  const note = { ...row, site, kind: "article", title: "文章" };
  fetch.mockImplementation(async ({ url, body }) => {
    const path = new URL(url).pathname.split("/").at(-1);
    const params = body?.json;
    if (path === "sites")
      return response({
        sites: [
          {
            id: site,
            kind: "hpp",
            name: "测试",
            capabilities: [
              "feed",
              "home",
              "sections",
              "catalog",
              "filters",
              "articles",
              "suggest",
              "search",
              "searchFilters",
            ],
          },
        ],
      });
    if (path === "home")
      return response({ items: [{ id: "chart", title: "榜单", layout: "row", more: true, items: [rich] }] });
    if (path === "categories")
      return response([{ id: "cast", label: "演员", children: [{ id: "lin", label: "林雪" }] }]);
    if (path === "filters") return response({ filters: [filter] });
    if (path === "suggest") return response(["远山"]);
    if (path === "feed") return response({ items: [rich] });
    if (path === "articles") return response({ items: [note] });
    if (path === "detail")
      return response({
        ...data,
        ...rich,
        linked: rich,
        related: [rich],
        blocks: [{ text: "文章内容" }, { image: routes + "photo" }],
      });
    if (path === "resolve") return response(data);
    throw Error(params?.site || path);
  });
  const home = await plugin.home.getSections({}, ctx);
  const section = home.items[0];
  expect(section.title).toContain("榜单");
  await plugin.home.listSection({ sectionId: section.id }, ctx);
  expect(fetch.mock.calls.at(-1)[0].body.json.section).toBe("chart");
  const root = (await plugin.catalog.getCategories({}, ctx))[0];
  const categoryId = root.children.find((c) => c.label.includes("林雪")).id;
  expect((await plugin.catalog.getFilters({ categoryId }, ctx)).filters[0]).toEqual(filter);
  await plugin.catalog.list({ categoryId, filters: { place: ["east"] }, sort: "year" }, ctx);
  expect(fetch.mock.calls.at(-1)[0].body.json).toMatchObject({
    sites: [site],
    category: "lin",
    sort: "year",
    filters: { place: ["east"] },
  });
  expect(await plugin.search.suggest({ query: "远" }, ctx)).toEqual(["远山"]);
  const [, place] = await plugin.search.getFilters({}, ctx);
  await plugin.search.search({ query: "山", filters: { [place.id]: ["east"] } }, ctx);
  expect(fetch.mock.calls.at(-1)[0].body.json).toMatchObject({ sites: [site], filters: { place: ["east"] } });
  const detail = await plugin.media.getDetail({ id: section.items[0].id }, ctx);
  expect(detail.people).toEqual(rich.people);
  expect(detail.tags).toContain("自然");
  const article = (await plugin.articles.list({}, ctx)).items[0];
  const full = await plugin.articles.getDetail({ id: article.id }, ctx);
  expect(full.contentText).toBe("文章内容");
  expect(full.cover.headers).toEqual(scope);
  expect(full.mediaId).toBe(detail.id);
  expect(full.streams[0].format).toBe("hls");
});

it("opts into the work queue explicitly and resolves a selected cloud version", async () => {
  const { plugin, fetch } = host();
  fetch.mockReset().mockImplementation(async (req) => {
    const path = req.url.slice((base + routes).length);
    if (path === "session?library=true") return response({ token: limited, ttlSec: 86400, library: true });
    expect(req.headers).toEqual(scope);
    if (path === "sites") return response({ sites: [] });
    if (path === "queue/page") return response({ items: [{ ...row, site: "queue" }] });
    if (path === "queue/detail")
      return response({
        episodes: [
          { id: "asset", title: "A", line: "本库" },
          { id: "cloud", title: "B", line: "网盘" },
        ],
      });
    if (path === "queue/resolve") {
      expect(req.body.json.selection.id).toBe("cloud");
      return response({ qualities: [{ url: routes + "queue/file/t/cloud", mime_type: "video/mp4" }] });
    }
    throw new Error(path);
  });
  await plugin.auth.submit({ values: { base, token, library: "mix" } }, ctx);
  const categories = await plugin.catalog.getCategories({}, ctx);
  expect(categories.map((c) => c.label)).toEqual(["全部混刷", "私人片库"]);
  const {
    items: [card],
  } = await plugin.catalog.list({ categoryId: categories[1].id }, ctx);
  expect(fetch.mock.lastCall[0].body.json.mode).toBe("library");
  const detail = await plugin.media.getDetail({ id: card.id }, ctx);
  const episodeId = detail.playlists[1].episodes[0].id;
  const result = await plugin.media.resolvePlayback({ mediaId: card.id, episodeId }, ctx);
  expect(result.streams[0]).toMatchObject({ url: base + routes + "queue/file/t/cloud", headers: scope });
});

it("keeps distinct sources when a mixed search result returns with a new queue ticket", async () => {
  const { plugin, fetch } = host();
  const episodes = [
    { id: "asset", title: "File", line: "本库" },
    { id: "cloud", title: "File", line: "网盘" },
    { id: "site-a", title: "A", line: "在线" },
    { id: "site-b", title: "B", line: "在线" },
  ];
  const selected = [];
  fetch.mockReset().mockImplementation(async (req) => {
    const path = req.url.slice((base + routes).length);
    if (path === "session?library=true") return response({ token: limited, ttlSec: 86400, library: true });
    expect(req.headers).toEqual(scope);
    const args = req.body.json;
    if (path === "queue/page") {
      expect(args.mode).toBe("mixed");
      return response({ items: [{ ...row, site: "queue", ticket: args.query ? "old" : "new" }] });
    }
    if (path === "queue/detail") return response({ episodes });
    expect(path).toBe("queue/resolve");
    expect(args.ticket).toBe("new");
    const id = args.selection.id;
    selected.push(id);
    return response({
      qualities: [
        {
          url: routes + (id.startsWith("site-") ? "plugins/stream/r/k/" : "queue/file/new/") + id,
          mime_type: "video/mp4",
        },
      ],
    });
  });
  await plugin.auth.submit({ values: { base, token, library: "MIX" } }, ctx);
  const [card] = (await plugin.search.search({ query: "ABC-123" }, ctx)).items;
  const details = await plugin.media.getDetail({ id: card.id }, ctx);
  expect(details.playlists.map((line) => line.episodes.length)).toEqual([1, 1, 2]);
  expect((await plugin.feed.list({}, ctx)).items[0].id).toBe(card.id);
  const picks = details.playlists.flatMap((line) =>
    line.episodes.map((ep) => ({ episodeId: ep.id, playlistId: line.id, mediaId: card.id })),
  );
  for (const pick of [...picks, picks[0]]) {
    const play = await plugin.media.resolvePlayback(pick, ctx);
    expect(play.streams[0].headers).toEqual(scope);
  }
  expect(selected).toEqual(["asset", "cloud", "site-a", "site-b", "asset"]);
});

it("keeps local and cloud choices separate alongside paginated online lists", async () => {
  const { plugin, login, fetch } = host();
  await login();
  const episodes = [
    { id: "asset", title: "movie", line: "本库" },
    { id: "cloud", title: "movie", line: "网盘" },
    { id: "site-p", playlistId: "p", title: "上", line: "在线" },
    { id: "site-q", playlistId: "q", title: "下", line: "在线" },
  ];
  fetch.mockResolvedValueOnce(response({ items: [{ ...row, site: "queue" }] })).mockResolvedValueOnce(
    response({
      episodes,
      playlists: [
        { id: "p", label: "高清" },
        { id: "q", label: "标清" },
      ],
    }),
  );
  const [{ id }] = (await plugin.feed.list({}, ctx)).items;
  const { playlists } = await plugin.media.getDetail({ id }, ctx);
  expect(playlists.map((p) => p.label)).toEqual(["本库", "网盘", "高清", "标清"]);
  expect(new Set(playlists.map((p) => p.id)).size).toBe(4);
});

it("isolates failing search filter sources and rejects corrupt browse cursors", async () => {
  const { login, plugin, fetch } = host();
  await login();
  fetch.mockImplementation(async ({ url, body }) => {
    const path = new URL(url).pathname.split("/").at(-1);
    if (path === "sites")
      return response({
        sites: [
          { id: "hpp:bad", kind: "hpp", name: "故障站", capabilities: ["search", "searchFilters", "home"] },
          { id: "hpp:ok", kind: "hpp", name: "正常站", capabilities: ["search", "searchFilters", "home"] },
        ],
      });
    if (path === "filters" && body?.json?.site === "hpp:bad") return response({ detail: "down" }, 502);
    if (path === "filters" && body?.json?.site === "hpp:ok") {
      return response({ filters: [{ id: "year", label: "年份", options: [{ id: "2026", label: "2026" }] }] });
    }
    throw new Error(path);
  });
  const filters = await plugin.search.getFilters({}, ctx);
  expect(filters.map((f) => f.label)).toEqual(["站点", "正常站 · 年份"]);
  await expect(plugin.home.getSections({ cursor: "{not-json" }, ctx)).rejects.toMatchObject({
    code: "NOT_FOUND",
  });
});

it("caches site directory briefly and clears caches on logout", async () => {
  const { login, plugin, fetch } = host();
  await login();
  let siteCalls = 0;
  fetch.mockImplementation(async ({ url }) => {
    const path = new URL(url).pathname.split("/").at(-1);
    if (path === "sites") {
      siteCalls += 1;
      return response({ sites: [{ id: "hpp:a", kind: "hpp", name: "A", capabilities: ["feed", "search"] }] });
    }
    if (path === "session") return response({ token: limited, ttlSec: 86400 });
    throw new Error(path);
  });
  await plugin.catalog.getCategories({}, ctx);
  await plugin.search.getFilters({}, ctx);
  expect(siteCalls).toBe(1);
  await plugin.auth.logout({}, ctx);
  await login();
  await plugin.catalog.getCategories({}, ctx);
  expect(siteCalls).toBe(2);
});
