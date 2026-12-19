// Standalone HPP client. Import this file into HGhub, not into the MDC server.
export const meta = {
  id: "shadow.mdc.swipe", name: "MDC 刷流", version: "1.0.0", protocol: 1,
  kind: "source", mature: true, timeouts: { read: 25, playback: 35 },
  description: "在插件登录页填写自己的 MDC HTTPS 地址和移动端令牌。支持混刷、按站浏览和搜索。",
};

export default function (hg) {
  const prefix = "/api/media/v1/swipe/";
  const fail = (code, message) => { throw new hg.PluginError(code, message); };
  const invalid = () => fail("UPSTREAM_CHANGED", "MDC 刷流响应格式不匹配");
  const expired = () => fail("NOT_FOUND", "卡片已过期，请重新打开来源列表");
  const hash = (...parts) => Array.from(hg.crypto.digest("sha256", JSON.stringify(parts)),
    b => b.toString(16).padStart(2, "0")).join("");
  const profile = account => ({ id: hash(account.base), name: "MDC 刷流" });
  const headers = account => ({ Authorization: "Bearer " + account.token });

  async function current() {
    const account = await hg.storage.get("account");
    if (!account) fail("AUTH_REQUIRED", "请先连接 MDC");
    return account;
  }

  async function request(account, path, ctx, body, method = body ? "POST" : "GET") {
    const response = await hg.http.fetch({
      url: account.base + prefix + path, method, headers: headers(account),
      credentials: "omit", redirect: "manual", signal: ctx.signal, timeoutMs: 24000,
      responseType: "text", ...(body ? { body: { json: body } } : {}),
    });
    if ([401, 403].includes(response.status)) {
      if (path === "session") fail("AUTH_INVALID", "连接失败，请检查移动端令牌");
      fail("AUTH_EXPIRED", "连接已失效，请重新登录 MDC");
    }
    if (response.status === 404 && path !== "session") expired();
    if (!response.ok) fail("UPSTREAM_ERROR", "请检查 MDC 地址、版本和站点可用性");
    if (method === "DELETE") return;
    try { return JSON.parse(response.data); } catch { invalid(); }
  }

  const auth = {
    getMethods() {
      return { methods: [{ id: "connect", label: "连接 MDC", form: {
        description: "只连接你信任的服务器。移动端令牌仅用于换取 24 小时刷流会话。",
        fields: [
          { key: "base", label: "MDC 地址（含子目录）", type: "text", required: true, placeholder: "https://example.com/mdc" },
          { key: "token", label: "移动端令牌", type: "password", required: true },
        ],
      } }] };
    },
    async submit({ values }, ctx) {
      let root;
      try { root = new URL(values.base.trim()); } catch { fail("AUTH_INVALID", "请输入有效的 MDC 地址"); }
      const token = values.token?.trim();
      if (root.protocol !== "https:" || root.username || root.password || root.search || root.hash || !token || /\s/.test(token)) {
        fail("AUTH_INVALID", "请使用 HTTPS 根地址和移动端令牌");
      }
      const base = root.href.replace(/\/+$/, "");
      const session = await request({ base, token }, "session", ctx, {});
      if (!/^[a-zA-Z0-9_-]{43}$/.test(session?.token) || !Number.isInteger(session.ttlSec) || session.ttlSec < 1) invalid();
      const account = { base, token: session.token, scope: hg.crypto.randomUUID() };
      await hg.storage.set("account", account, { ttlSec: Math.min(86400, session.ttlSec) });
      return { status: "ok", user: profile(account) };
    },
    async getProfile() {
      const account = await hg.storage.get("account");
      return account ? profile(account) : null;
    },
    async logout(_, ctx) {
      const account = await hg.storage.get("account");
      await hg.storage.clear();
      if (account) await request(account, "session", ctx, undefined, "DELETE").catch(() => {});
    },
  };

  function resource(account, path) {
    // Never attach even the limited session to a URL supplied by a site.
    if (typeof path !== "string" || !path.startsWith(prefix) || !/^[/A-Za-z0-9_.-]+$/.test(path)
        || path.split("/").some(part => part === "." || part === "..")) invalid();
    return { url: account.base + path, headers: headers(account) };
  }

  async function list({ categoryId, cursor, limit, query }, ctx) {
    const account = await current();
    const page = await request(account, "feed", ctx, {
      sites: categoryId ? [categoryId] : [], query: query || "", cursor: cursor ?? null,
      limit: Math.max(1, Math.min(limit || 12, 48)),
    });
    if (!Array.isArray(page?.items)) invalid();
    const items = [];
    for (const row of page.items) {
      if (!row?.id || !row.title || !row.ticket || !row.site) continue;
      const id = hash(account.base, row.site, row.id);
      const title = row.title.slice(0, 200);
      const card = { site: row.site, ticket: row.ticket, title };
      await hg.storage.set(account.scope + ":" + id, card, { ttlSec: 3600 });
      items.push({
        id, title, entryEpisodeId: "start", tags: [row.siteName || row.site],
        ...(row.cover ? { cover: resource(account, row.cover) } : {}),
        ...(typeof row.duration === "number" ? { durationSec: row.duration } : {}),
      });
    }
    if (page.items.length && !items.length) invalid();
    return { items, next: page.nextCursor ?? null };
  }

  async function resolve(id, reason, episode, ctx) {
    const account = await current();
    const key = account.scope + ":" + id;
    const card = await hg.storage.get(key);
    if (!card) expired();
    const body = { site: card.site, ticket: card.ticket, reason };
    if (episode && episode !== "start") {
      const choices = await hg.storage.get(key + ":episodes");
      const choice = choices?.find(item => item.key === episode);
      if (!choice) expired();
      body.selection = choice.selection;
    }
    const data = await request(account, "resolve", ctx, body);
    if (!data?.qualities?.length || !data.episodes?.length) invalid();
    return { account, key, card, data };
  }

  return {
    auth, feed: { list }, search: { search: list },
    catalog: {
      async getCategories(_, ctx) {
        const directory = await request(await current(), "sites", ctx);
        if (!Array.isArray(directory?.sites)) invalid();
        return directory.sites.filter(site => site.capabilities?.some(c => c === "feed" || c === "home"))
          .map(site => ({ id: site.id, label: site.name }));
      },
      list,
    },
    media: {
      async getDetail({ id }, ctx) {
        const { key, card, data } = await resolve(id, "play", "start", ctx);
        const choices = [];
        const episodes = data.episodes.map((ep, index) => {
          const code = index ? hash(ep.playlistId, ep.id) : "start";
          if (index) choices.push({ key: code, selection: { playlistId: ep.playlistId ?? null, id: ep.id } });
          return { id: code, index: index + 1, title: [ep.line, ep.title].filter(Boolean).join(" · ") };
        });
        if (choices.length) await hg.storage.set(key + ":episodes", choices, { ttlSec: 3600 });
        return { id, title: card.title, playlists: [{ id: "main", episodes }] };
      },
      async resolvePlayback({ mediaId, episodeId, reason }, ctx) {
        const { account, data } = await resolve(mediaId, reason || "play", episodeId, ctx);
        return {
          streams: data.qualities.slice(0, 16).map(row => ({
            ...resource(account, row.url), label: row.label,
            format: /mpegurl/i.test(row.mime_type) ? "hls" : "progressive",
          })),
          ...(data.expiresAt ? { expiresAt: data.expiresAt } : {}),
        };
      },
    },
  };
}
