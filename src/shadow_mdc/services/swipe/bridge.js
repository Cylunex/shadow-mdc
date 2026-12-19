// Evaluated only inside the per-call QuickJS context. The parent validates both
// the request envelope and the result. No plugin-supplied function crosses IPC.
import create, { meta } from "<input>";

const { action, params, endpoint, id, mature } = JSON.parse(invocation);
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

const hg = {
  endpoint: { current: endpoint ? { url: endpoint } : null },
  PluginError,
  http: {
    fetch(request) {
      if (action === "describe") throw new PluginError("UNAVAILABLE", "初始化不能访问网络");
      return new Promise((resolve, reject) => {
        pending.push({ request, resolve, reject });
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
  if (!has("media", "resolvePlayback") || !capabilities.length) throw new Error("capabilities");
  const ctx = { signal: { aborted: false } };
  if (action === "describe") return { id, name: meta.name, version: meta.version, capabilities };
  if (action === "categories") return { items: await plugin.catalog.getCategories({}, ctx) };
  if (action === "list") {
    const paging = { limit: 24 };
    if (params.cursor != null) paging.cursor = params.cursor;
    if (params.query) return plugin.search.search({ ...paging, query: params.query }, ctx);
    if (params.categoryId) return plugin.catalog.list({ ...paging, categoryId: params.categoryId }, ctx);
    if (capabilities.includes("feed")) return plugin.feed.list(paging, ctx);
    if (capabilities.includes("home")) {
      const sections = await plugin.home.getSections(paging, ctx);
      return { items: sections.items.flatMap(section => section?.items ?? []), next: sections.next };
    }
    throw new Error("missing selection");
  }
  if (action !== "resolve") throw new Error("method");
  const { mediaId, entryEpisodeId, reason, selection } = params;
  const episodes = [];
  if (entryEpisodeId) {
    episodes.push({ id: entryEpisodeId, title: "正片" });
  } else {
    const detail = await plugin.media.getDetail({ id: mediaId }, ctx);
    if (detail.id !== mediaId) throw new Error("detail");
    for (const line of detail.playlists) {
      if (line?.kind === "extra" || !line?.id || !Array.isArray(line.episodes)) continue;
      for (const ep of line.episodes) {
        if (!ep?.id || ep.locked) continue;
        episodes.push({ id: ep.id, playlistId: line.id, line: line.label,
          title: ep.title || ep.label || String(ep.index || episodes.length + 1) });
        if (episodes.length >= 500) break;
      }
      if (episodes.length >= 500) break;
    }
  }
  const chosen = selection ? episodes.find(ep =>
    ep.id === selection.id && (ep.playlistId ?? null) === selection.playlistId) : episodes[0];
  if (!chosen) throw new Error("no episode");
  const result = await plugin.media.resolvePlayback({
    mediaId, episodeId: chosen.id, playlistId: chosen.playlistId, reason, codecs: ["h264"],
  }, ctx);
  const streams = result.streams.filter(s => s?.url && (s.kind ?? "media") === "media"
    && !s.transforms && ["hls", "progressive"].includes(s.format))
    .map(s => ({ ...s, headers: { ...meta.defaultHeaders, ...s.headers } }));
  return { episodes, chosen, streams, expiresAt: result.expiresAt };
}

run().then(result => { output = { result }; }, () => { output = { failed: true }; });
