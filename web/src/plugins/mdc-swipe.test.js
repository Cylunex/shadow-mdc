import { createHash, randomUUID } from "node:crypto";
import { expect, it, vi } from "vitest";
import create from "./mdc-swipe.js";

const base = "https://example.com/mdc";
const token = "REPLACE_MOBILE_TOKEN";
const limited = "x".repeat(43);
const routes = "/api/media/v1/swipe/";
const ctx = { signal: new AbortController().signal };
const scope = { Authorization: "Bearer " + limited };
const response = data => ({ ok: true, status: 200, data: JSON.stringify(data) });
const row = { id: "1", title: "A", ticket: "a", site: "tube:a", cover: routes + "poster/a" };
const data = {
  episodes: [{ id: "1", title: "上" }, { id: "2", playlistId: "m", title: "下" }],
  qualities: [{ url: routes + "tube/item/resource", mime_type: "application/vnd.apple.mpegurl" }],
};

function host() {
  const fetch = vi.fn().mockResolvedValueOnce(response({ token: limited, ttlSec: 86400 }));
  const storage = new Map();
  const plugin = create({
    http: { fetch }, storage,
    crypto: { randomUUID, digest: (name, input) => createHash(name).update(input).digest() },
    PluginError: class extends Error {
      constructor(code, message) { super(message); this.code = code; }
    },
  });
  const login = (url = base) => plugin.auth.submit({ values: { base: url, token } }, ctx);
  return { plugin, login, fetch, storage };
}

it("uses only a swipe session after login and maintains stable media identities across ticket changes", async () => {
  const { plugin, login, fetch, storage } = host();
  await login(base + "/");
  expect(fetch).toHaveBeenCalledWith(expect.objectContaining({
    url: base + routes + "session", method: "POST", redirect: "manual",
    credentials: "omit", headers: { Authorization: "Bearer " + token },
  }));
  expect(JSON.stringify([...storage])).not.toContain(token);
  fetch.mockResolvedValueOnce(response({ sites: [{ id: row.site, name: "站点", capabilities: ["feed"] }] }))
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
  const episodeId = detail.playlists[0].episodes[1].id;
  const play = await plugin.media.resolvePlayback({ mediaId: a.id, episodeId, reason: "refresh" }, ctx);
  expect(fetch.mock.calls.at(-1)[0].body.json).toEqual({
    site: row.site, ticket: "b", selection: { playlistId: "m", id: "2" }, reason: "refresh",
  });
  expect(play.streams[0]).toMatchObject({ format: "hls", headers: scope, url: base + data.qualities[0].url });
  await plugin.auth.logout({}, ctx);
  expect(fetch.mock.calls.at(-1)[0].method).toBe("DELETE");
  for (const [request] of fetch.mock.calls.slice(1)) expect(request.headers).toEqual(scope);
  expect(storage.size).toBe(0);
  await expect(plugin.feed.list({}, ctx)).rejects.toMatchObject({ code: "AUTH_REQUIRED" });
});

it("rejects insecure login, changed payloads and externally directed media URLs", async () => {
  const { plugin, login, fetch } = host();
  await expect(login("http://example.com")).rejects.toMatchObject({ code: "AUTH_INVALID" });
  expect(fetch).not.toHaveBeenCalled();
  await login();
  fetch.mockResolvedValueOnce(response({ entries: [] }))
    .mockResolvedValueOnce(response({ items: [row] }))
    .mockResolvedValueOnce(response({ ...data, qualities: [{ url: "https://other.example.com/stream" }] }))
    .mockResolvedValueOnce({ ok: false, status: 401 });
  await expect(plugin.feed.list({}, ctx)).rejects.toMatchObject({ code: "UPSTREAM_CHANGED" });
  const card = (await plugin.feed.list({}, ctx)).items[0];
  await expect(plugin.media.resolvePlayback({
    mediaId: card.id, episodeId: card.entryEpisodeId, reason: "preload",
  }, ctx)).rejects.toMatchObject({ code: "UPSTREAM_CHANGED" });
  await expect(plugin.feed.list({}, ctx)).rejects.toMatchObject({ code: "AUTH_EXPIRED" });
});
