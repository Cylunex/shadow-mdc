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
  active = pending.splice(0, 4);
  if (active.length) return JSON.stringify({ requests: active.map(entry => entry.request) });
  throw new Error("unresolved promise");
};
globalThis.answerRequest = (text) => {
  const replies = JSON.parse(text);
  active.forEach((entry, index) => {
    const response = replies[index];
    if (response.error) entry.reject(new PluginError("NETWORK", "请求失败"));
    else {
      if (entry.request.responseType === "bytes") response.data = codec.base64Decode(response.data);
      entry.resolve(response);
    }
  });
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
const digest = globalThis.hostDigest, uuid = globalThis.hostUUID;
delete globalThis.hostDigest;
delete globalThis.hostUUID;
const hg = {
  crypto: {
    digest(algorithm, data) {
      if (!digest) throw new PluginError("UNSUPPORTED", "当前平台缺少摘要支持");
      if (!["md5", "sha1", "sha256", "sha512"].includes(algorithm)) invalidData();
      const input = bytes(data);
      if (input.length > 262144) invalidData();
      return codec.hexDecode(digest(algorithm, codec.hexEncode(input)));
    },
    randomUUID() {
      if (!uuid) throw new PluginError("UNSUPPORTED", "当前平台缺少 UUID 支持");
      return uuid();
    },
  },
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
  const missing = [];
  for (const requirement of meta.requires ?? []) {
    if (requirement?.optional === true) continue;
    const name = requirement?.name;
    if (typeof name !== "string" || !/^[a-zA-Z][a-zA-Z0-9_.-]{0,95}$/.test(name)) throw new Error("requires");
    let value = hg;
    for (const part of name.split(".")) {
      value = value != null && Object.prototype.hasOwnProperty.call(value, part) ? value[part] : undefined;
    }
    if (requirement.type !== "api" || value == null || (name === "crypto.digest" && !digest)
        || (name === "crypto.randomUUID" && !uuid)) missing.push(name);
  }
  if (missing.length) {
    if (action === "describe") return { missing: [...new Set(missing)].slice(0, 32) };
    throw new PluginError("UNSUPPORTED", "缺少必需能力");
  }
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
  if (has("media", "listEpisodes")) capabilities.push("episodes");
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
  const context = params.season == null ? {} : { season: params.season };
  async function readDetail() {
    const result = await plugin.media.getDetail({ id: mediaId, ...context }, ctx);
    if (result.id !== mediaId || (result.season != null && params.season != null
        && result.season !== params.season)) throw new Error("wrong detail");
    return result;
  }
  function streamsOf(result) {
    return (result.streams || []).filter(s => s?.url && (s.kind ?? "media") === "media"
      && !s.transforms && ["hls", "progressive"].includes(s.format))
      .map(s => ({ ...s, headers: { ...meta.defaultHeaders, ...s.headers } }));
  }
  const episodes = [];
  const playlists = [];
  function append(line, offset = 0) {
    if (!line?.id || line.kind === "extra" || !Array.isArray(line.episodes)) return;
    if (params.season != null && line.season != null && params.season !== line.season) return;
    if (playlists.some(p => p.id === line.id)) throw new Error("duplicate playlist");
    const ids = new Set();
    let i = offset;
    for (; i < line.episodes.length && episodes.length < 500; ++i) {
      const ep = line.episodes[i];
      const season = line.season ?? params.season;
      if (!ep?.id || ep.locked || ids.has(ep.id) || (season != null && ep.season != null
          && season !== ep.season)) continue;
      ids.add(ep.id);
      episodes.push({ id: ep.id, playlistId: line.id, line: line.label,
        season: ep.season ?? line.season ?? params.season,
        episodeNumber: ep.episodeNumber ?? ep.episode_number ?? ep.number, index: ep.index,
        title: ep.title || ep.label || String(ep.index ?? i + 1) });
    }
    playlists.push({ id: line.id, label: line.label, season: line.season ?? params.season,
      episodeCount: line.episodeCount,
      totalEpisodes: line.totalEpisodes, offset: i < line.episodes.length ? i : null,
      next: has("media", "listEpisodes") ? line.next : null,
      complete: line.complete,
      incomplete: line.complete === false || Boolean(line.next && !has("media", "listEpisodes")) });
  }
  if (action === "episodes") {
    const { playlistId, cursor, offset, label } = params;
    if (cursor != null) {
      const page = await plugin.media.listEpisodes({ mediaId, playlistId, cursor, limit: 50, ...context }, ctx);
      if ((page.mediaId != null && page.mediaId !== mediaId) ||
          (page.playlistId != null && page.playlistId !== playlistId)) throw new Error("wrong page");
      if (params.season != null && page.season != null && params.season !== page.season) {
        throw new Error("wrong season");
      }
      append({ ...page, id: playlistId, label, season: page.season ?? params.season,
        episodes: page.items ?? page.episodes }, offset);
    } else {
      const result = await readDetail();
      append(result.playlists?.find(line => line.id === playlistId), offset);
    }
    if (!playlists.length) throw new Error("missing playlist");
    return { episodes, playlist: playlists[0] };
  }
  let detail;
  if (article) {
    detail = await plugin.articles.getDetail({ id: mediaId }, ctx);
    if (detail.id !== mediaId) throw new Error("article");
    const streams = streamsOf(detail);
    if (streams.length) episodes.push({ id: "inline", title: "文内视频" });
    if (action === "detail") return { ...detail, episodes, streams: undefined };
    return { episodes, chosen: episodes[0], streams };
  }
  if (action === "resolve" && params.issued) {
    episodes.push(params.issued);
  } else if (entryEpisodeId && (!has("media", "getDetail") ||
      (action === "resolve" && (!selection || (selection.id === entryEpisodeId && !selection.playlistId))))) {
    episodes.push({ id: entryEpisodeId, title: "正片", ...context });
  } else {
    detail = await readDetail();
    for (const line of detail.playlists || []) append(line);
    if (entryEpisodeId && !episodes.some(ep => ep.id === entryEpisodeId)) {
      episodes.unshift({ id: entryEpisodeId, title: "正片", ...context });
    }
  }
  if (action === "detail") return { ...detail, id: mediaId, playlists, episodes };
  if (action !== "resolve") throw new Error("method");
  const chosen = selection ? episodes.find(ep =>
    ep.id === selection.id && (ep.playlistId ?? null) === selection.playlistId) : episodes[0];
  if (!chosen) throw new Error("no episode");
  const result = await plugin.media.resolvePlayback({
    mediaId, episodeId: chosen.id, playlistId: chosen.playlistId, reason, codecs: ["h264"],
    ...(chosen.season != null ? { season: chosen.season } : {}),
  }, ctx);
  if ((result.mediaId != null && result.mediaId !== mediaId)
      || (result.playlistId != null && result.playlistId !== chosen.playlistId)
      || (result.episodeId != null && result.episodeId !== chosen.id)
      || (result.season != null && chosen.season != null && result.season !== chosen.season)) {
    throw new Error("wrong playback selection");
  }
  const streams = streamsOf(result);
  const subtitles = (Array.isArray(result.subtitles) ? result.subtitles : []).slice(0, 24)
    .filter(s => s?.url && !s.transforms && !s.transform
      && (s.mediaId == null || s.mediaId === mediaId)
      && (s.episodeId == null || s.episodeId === chosen.id)
      && (s.playlistId == null || s.playlistId === chosen.playlistId)
      && (s.season == null || s.season === chosen.season)
      && (s.episodeNumber == null || s.episodeNumber === chosen.episodeNumber))
    .map(s => ({ ...s, language: s.language ?? s.lang, hearing_impaired: s.hearingImpaired ?? s.hearing_impaired,
      headers: { ...meta.defaultHeaders, ...s.headers } }));
  return { episodes, chosen, streams, subtitles, expiresAt: result.expiresAt };
}

run().then(result => { output = { result, writes: [...writes.values()] }; }, error => {
  output = { failure: typeof error?.code === "string" ? error.code : "PLUGIN" };
});
