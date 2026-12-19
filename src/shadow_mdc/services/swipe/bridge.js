// Evaluated only inside the per-call QuickJS context. The parent validates both
// the request envelope and the result. No plugin-supplied function crosses IPC.
import create, { meta } from "<input>";

const { action, params, endpoint, id, mature, settings, cached } = JSON.parse(invocation);
const pending = [];
let active, output;
class PluginError extends Error {
  constructor(code, message) { super(message); this.code = code; }
}

globalThis.takePacket = () => {
  if (output) return JSON.stringify(output);
  active = pending.shift();
  if (active) return JSON.stringify({ fetch: active.request });
  throw new Error("unresolved promise");
};
globalThis.answerRequest = (text) => {
  const response = JSON.parse(text);
  if (response.error) active.reject(new PluginError("NETWORK", "请求失败"));
  else active.resolve(response);
};

// HOST_DATA
const defaults = Object.create(null);
if (Array.isArray(meta.settings)) {
  for (const field of meta.settings) if (field?.key && "default" in field) defaults[field.key] = field.default;
}
const options = { ...defaults, ...settings };
// A short-lived JSON cache, scoped by the parent to this module revision.
const cache = new Map(Object.entries(cached || {}));
const writes = new Map();
function cacheKey(key) {
  if (typeof key !== "string" || !key || codec.utf8Encode(key).length > 256) invalidData();
  return key;
}
function remove(key) {
  cache.delete(cacheKey(key));
  writes.set(key, { key });
}
const hg = {
  storage: {
    async get(key) {
      const value = cache.get(cacheKey(key));
      return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
    },
    async set(key, value, options = {}) {
      cacheKey(key);
      const ttl = Math.min(options.ttlSec ?? 3600, 86400);
      if (!(ttl > 0)) invalidData();
      const json = JSON.stringify(value);
      if (!json || codec.utf8Encode(json).length > 262144) throw new PluginError("STORAGE_FULL", "缓存已满");
      const copy = JSON.parse(json);
      cache.set(key, copy);
      writes.set(key, { key, value: copy, ttl });
    },
    async delete(key) { remove(key); },
    async keys(prefix = "") { return [...cache.keys()].filter(key => key.startsWith(prefix)); },
    async clear() { for (const key of cache.keys()) remove(key); },
  },
  codec,
  html: { parse: parseMarkup },
  env: { protocol: "1.0.0", app: { name: "MDC", version: "1.0.0" },
    plugin: { id, version: meta.version }, platform, locale: "zh-CN", features: [],
    media: { codecs: ["h264"], formats: ["hls", "progressive"] } },
  settings: {
    get: key => Object.prototype.hasOwnProperty.call(options, key) ? options[key] : undefined,
    getAll: () => JSON.parse(JSON.stringify(options)),
  },
  log: { debug() {}, info() {}, warn() {}, error() {} },
  endpoint: {
    current: endpoint ? { id: "default", url: endpoint } : null,
    url(path) {
      if (!endpoint) throw new PluginError("UNSUPPORTED", "未配置线路");
      if (typeof path !== "string" || !/^\/(?!\/)/.test(path)) invalidData();
      return new URL(path, endpoint).href;
    },
  },
  PluginError,
  http: {
    fetch(request) {
      if (action === "describe") throw new PluginError("UNAVAILABLE", "初始化不能访问网络");
      return new Promise((resolve, reject) => {
        const headers = { ...meta.defaultHeaders, ...request.headers };
        pending.push({ request: { ...request, headers }, resolve, reject });
      });
    },
  },
};

async function run() {
  if (meta.protocol !== 1 || meta.id !== id || (meta.kind ?? "source") !== "source"
      || (meta.mature && !mature) || typeof create !== "function") throw new Error("meta");
  const plugin = await create(hg);
  const has = (group, method) => typeof plugin[group]?.[method] === "function";
  const capabilities = [];
  if (has("feed", "list")) capabilities.push("feed");
  if (has("home", "getSections")) capabilities.push("home");
  if (has("catalog", "getCategories") && has("catalog", "list")) capabilities.push("catalog");
  if (has("search", "search")) capabilities.push("search");
  if (has("articles", "list") && has("articles", "getDetail")) capabilities.push("articles");
  if (!capabilities.length || (!has("media", "resolvePlayback") && capabilities.some(c => c !== "articles"))) {
    throw new Error("capabilities");
  }
  if (has("home", "listSection")) capabilities.push("sections");
  if (has("catalog", "getFilters")) capabilities.push("filters");
  if (has("search", "getFilters")) capabilities.push("searchFilters");
  if (has("search", "suggest")) capabilities.push("suggest");
  if (has("search", "trending")) capabilities.push("trending");
  const ctx = { signal: { aborted: false } };
  if (action === "describe") return { id, name: meta.name, version: meta.version, capabilities };
  if (action === "categories") return { items: await plugin.catalog.getCategories({}, ctx) };
  if (action === "filters") {
    if (!params.categoryId) return { filters: await plugin.search.getFilters({}, ctx) };
    return plugin.catalog.getFilters({ categoryId: params.categoryId }, ctx);
  }
  if (action === "suggest") {
    const items = params.query ? await plugin.search.suggest({ query: params.query }, ctx)
      : await plugin.search.trending({}, ctx);
    return { items };
  }
  const paging = { limit: 24 };
  if (params.cursor != null) paging.cursor = params.cursor;
  if (action === "home") return plugin.home.getSections(paging, ctx);
  if (action === "articles") return plugin.articles.list(paging, ctx);
  if (action === "list") {
    if (Object.keys(params.filters).length) paging.filters = params.filters;
    if (params.sort) paging.sort = params.sort;
    if (params.sectionId) return plugin.home.listSection({ ...paging, sectionId: params.sectionId }, ctx);
    if (params.query) return plugin.search.search({ ...paging, query: params.query }, ctx);
    if (params.categoryId) return plugin.catalog.list({ ...paging, categoryId: params.categoryId }, ctx);
    if (capabilities.includes("feed")) return plugin.feed.list(paging, ctx);
    if (capabilities.includes("home")) {
      const sections = await plugin.home.getSections(paging, ctx);
      return { items: sections.items.flatMap(section => section?.items ?? []), next: sections.next };
    }
    throw new Error("missing selection");
  }
  const { mediaId, entryEpisodeId, reason, selection, article } = params;
  function streamsOf(result) {
    return (result.streams || []).filter(s => s?.url && (s.kind ?? "media") === "media"
      && !s.transforms && ["hls", "progressive"].includes(s.format))
      .map(s => ({ ...s, headers: { ...meta.defaultHeaders, ...s.headers } }));
  }
  const episodes = [];
  let detail;
  if (article) {
    detail = await plugin.articles.getDetail({ id: mediaId }, ctx);
    if (detail.id !== mediaId) throw new Error("article");
    const streams = streamsOf(detail);
    if (streams.length) episodes.push({ id: "inline", title: "文内视频" });
    if (action === "detail") return { ...detail, episodes, streams: undefined };
    return { episodes, chosen: episodes[0], streams };
  }
  if (entryEpisodeId && (!has("media", "getDetail") ||
      (action === "resolve" && (!selection || (selection.id === entryEpisodeId && !selection.playlistId))))) {
    episodes.push({ id: entryEpisodeId, title: "正片" });
  } else {
    detail = await plugin.media.getDetail({ id: mediaId }, ctx);
    if (detail.id !== mediaId) throw new Error("detail");
    for (const line of detail.playlists || []) {
      if (line?.kind === "extra" || !line?.id || !Array.isArray(line.episodes)) continue;
      for (const ep of line.episodes) {
        if (!ep?.id || ep.locked) continue;
        episodes.push({ id: ep.id, playlistId: line.id, line: line.label,
          title: ep.title || ep.label || String(ep.index || episodes.length + 1) });
        if (episodes.length >= 500) break;
      }
      if (episodes.length >= 500) break;
    }
    if (entryEpisodeId && !episodes.some(ep => ep.id === entryEpisodeId)) {
      episodes.unshift({ id: entryEpisodeId, title: "正片" });
    }
  }
  if (action === "detail") return { ...detail, id: mediaId, playlists: undefined, episodes };
  if (action !== "resolve") throw new Error("method");
  const chosen = selection ? episodes.find(ep =>
    ep.id === selection.id && (ep.playlistId ?? null) === selection.playlistId) : episodes[0];
  if (!chosen) throw new Error("no episode");
  const result = await plugin.media.resolvePlayback({
    mediaId, episodeId: chosen.id, playlistId: chosen.playlistId, reason, codecs: ["h264"],
  }, ctx);
  const streams = streamsOf(result);
  return { episodes, chosen, streams, expiresAt: result.expiresAt };
}

run().then(result => { output = { result, writes: [...writes.values()] }; }, () => { output = { failed: true }; });
