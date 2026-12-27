// Standalone HPP client. Import this file into HGhub, not into the MDC server.
export const meta = {
  id: "shadow.mdc.swipe",
  name: "MDC 刷流",
  version: "1.5.0",
  protocol: 1,
  kind: "source",
  mature: true,
  timeouts: { read: 25, playback: 35 },
  description:
    "在插件登录页填写自己的 MDC HTTPS 地址和移动端令牌。支持首页、分类筛选、搜索、详情、图文和混刷。",
};

export default function (hg) {
  const prefix = "/api/media/v1/swipe/";
  const fail = (code, message) => {
    throw new hg.PluginError(code, message);
  };
  const invalid = () => fail("UPSTREAM_CHANGED", "MDC 刷流响应格式不匹配");
  const expired = () => fail("NOT_FOUND", "卡片已过期，请重新打开来源列表");
  const hash = (...parts) =>
    Array.from(hg.crypto.digest("sha256", JSON.stringify(parts)), (b) =>
      b.toString(16).padStart(2, "0"),
    ).join("");
  const profile = (account) => ({ id: hash(account.base), name: "MDC 刷流" });
  const headers = (account) => ({ Authorization: "Bearer " + account.token });
  let siteCache = null;
  let loginGeneration = 0;
  const routeCache = new Map();

  async function current() {
    const account = await hg.storage.get("account");
    if (!account) fail("AUTH_REQUIRED", "请先连接 MDC");
    return account;
  }

  async function request(account, path, ctx, body, method = body ? "POST" : "GET") {
    const response = await hg.http.fetch({
      url: account.base + prefix + path,
      method,
      headers: headers(account),
      credentials: "omit",
      redirect: "manual",
      signal: ctx.signal,
      timeoutMs: path === "resolve" || path === "queue/resolve" ? 34000 : 24000,
      responseType: "text",
      ...(body ? { body: { json: JSON.parse(JSON.stringify(body)) } } : {}),
    });
    if (account.scope && method !== "DELETE" && (await hg.storage.get("account"))?.scope !== account.scope) {
      fail("AUTH_EXPIRED", "连接已切换，请重新打开来源列表");
    }
    if ([401, 403].includes(response.status)) {
      if (path.startsWith("session")) fail("AUTH_INVALID", "连接失败，请检查移动端令牌");
      fail("AUTH_EXPIRED", "连接已失效，请重新登录 MDC");
    }
    if (response.status === 404 && !path.startsWith("session")) expired();
    if (!response.ok) fail("UPSTREAM_ERROR", "请检查 MDC 地址、版本和站点可用性");
    if (method === "DELETE") return;
    try {
      return JSON.parse(response.data);
    } catch {
      invalid();
    }
  }

  const auth = {
    getMethods() {
      return {
        methods: [
          {
            id: "connect",
            label: "连接 MDC",
            form: {
              description: "只连接你信任的服务器。移动端令牌仅用于换取 24 小时刷流会话。",
              fields: [
                {
                  key: "base",
                  label: "MDC 地址（含子目录）",
                  type: "text",
                  required: true,
                  placeholder: "https://example.com/mdc",
                },
                { key: "token", label: "移动端令牌", type: "password", required: true },
                {
                  key: "library",
                  label: "私人片库（选填）",
                  type: "text",
                  placeholder: "输入 MIX 允许播放本地和网盘资源",
                },
              ],
            },
          },
        ],
      };
    },
    async submit({ values }, ctx) {
      const generation = ++loginGeneration;
      let root;
      try {
        root = new URL(values.base.trim());
      } catch {
        fail("AUTH_INVALID", "请输入有效的 MDC 地址");
      }
      const token = values.token?.trim();
      if (
        root.protocol !== "https:" ||
        root.username ||
        root.password ||
        root.search ||
        root.hash ||
        !token ||
        /\s/.test(token)
      ) {
        fail("AUTH_INVALID", "请使用 HTTPS 根地址和移动端令牌");
      }
      const base = root.href.replace(/\/+$/, "");
      const library = values.library?.trim().toUpperCase() === "MIX";
      const session = await request({ base, token }, library ? "session?library=true" : "session", ctx, {});
      if (generation !== loginGeneration || ctx.signal?.aborted) fail("AUTH_EXPIRED", "连接请求已取消");
      if (library && !session?.library) fail("UNAVAILABLE", "请升级 MDC 后再开启片库混刷");
      if (
        !/^[a-zA-Z0-9_-]{43}$/.test(session?.token) ||
        !Number.isInteger(session.ttlSec) ||
        session.ttlSec < 1
      )
        invalid();
      const account = {
        base,
        library,
        seed: Math.floor(Math.random() * 1000000),
        token: session.token,
        scope: hg.crypto.randomUUID(),
      };
      siteCache = null;
      routeCache.clear();
      await hg.storage.set("account", account, { ttlSec: Math.min(86400, session.ttlSec) });
      return { status: "ok", user: profile(account) };
    },
    async getProfile() {
      const account = await hg.storage.get("account");
      return account ? profile(account) : null;
    },
    async logout(_, ctx) {
      ++loginGeneration;
      const account = await hg.storage.get("account");
      siteCache = null;
      routeCache.clear();
      await hg.storage.clear();
      if (account) await request(account, "session", ctx, undefined, "DELETE").catch(() => {});
    },
  };

  function resource(account, path) {
    // Never attach even the limited session to a URL supplied by a site.
    if (
      typeof path !== "string" ||
      !path.startsWith(prefix) ||
      !/^[/A-Za-z0-9_.-]+$/.test(path) ||
      path.split("/").some((part) => part === "." || part === "..")
    )
      invalid();
    return { url: account.base + path, headers: headers(account) };
  }

  function info(account, row) {
    const tags = Array.from(new Set([...(row.tags || []), row.siteName || row.site].filter(Boolean)));
    return {
      title: (row.title || row.id).slice(0, 200),
      tags: tags.slice(0, 20),
      ...(row.cover ? { cover: resource(account, row.cover) } : {}),
      ...(row.description ? { description: row.description } : {}),
      ...(row.type ? { type: row.type } : {}),
      ...(Number.isInteger(row.season) ? { season: row.season } : {}),
      ...(row.author ? { author: row.author } : {}),
      ...(row.publishedAt ? { publishedAt: row.publishedAt } : {}),
      ...(row.year ? { year: row.year } : {}),
      ...(row.score != null ? { score: row.score } : {}),
      ...(row.badge ? { badge: row.badge.slice(0, 8) } : {}),
      ...(typeof row.duration === "number" ? { durationSec: row.duration } : {}),
    };
  }

  async function items(account, rows, article = false) {
    if (!Array.isArray(rows)) invalid();
    const result = [];
    const writes = [];
    for (const row of rows) {
      if (!row?.id || !row.title || !row.ticket || !row.site) continue;
      const id = article
        ? hash(account.base, "article", row.site, row.id)
        : hash(account.base, row.site, row.id);
      const item = info(account, row);
      const key = account.scope + ":" + id;
      const locator = {
        site: row.site,
        title: item.title,
        ...(row.site === "queue" ? { workId: row.id } : {}),
        ...(row.recovery ? { recovery: row.recovery, itemId: row.id } : {}),
        ...(row.site.startsWith("tvbox:") ? { itemId: row.id } : {}),
      };
      if (locator.workId || locator.itemId) {
        writes.push(hg.storage.set(key + ":locator", locator, { ttlSec: 86400 }));
      }
      writes.push(hg.storage.set(key, { ...locator, ticket: row.ticket }, { ttlSec: 3600 }));
      if (article) {
        result.push({
          id,
          title: item.title,
          tags: item.tags,
          summary: item.description || "",
          ...(item.cover ? { cover: item.cover } : {}),
          ...(item.author ? { author: item.author } : {}),
          ...(item.publishedAt ? { publishedAt: item.publishedAt } : {}),
        });
      } else result.push({ id, ...item, entryEpisodeId: "start" });
    }
    if (writes.length) await Promise.all(writes);
    if (rows.length && !result.length) invalid();
    return result;
  }

  async function sites(account, ctx) {
    if (siteCache && siteCache.scope === account.scope && siteCache.expires > Date.now()) {
      return siteCache.items;
    }
    const data = await request(account, "sites", ctx);
    if (!Array.isArray(data?.sites)) invalid();
    siteCache = { scope: account.scope, items: data.sites, expires: Date.now() + 30000 };
    return data.sites;
  }

  async function route(account, params, key) {
    const id = hash(account.base, key, params.site, params.category || params.section);
    const cacheKey = account.scope + ":route:" + id;
    if (!routeCache.has(cacheKey)) {
      if (routeCache.size >= 512) routeCache.clear();
      routeCache.set(cacheKey, params);
      await hg.storage.set(cacheKey, params, { ttlSec: 86400 });
    }
    return id;
  }

  async function target(account, id) {
    if (/^(tube|tvbox|hpp):/.test(id)) return { site: id };
    const cacheKey = account.scope + ":route:" + id;
    return routeCache.get(cacheKey) || (await hg.storage.get(cacheKey)) || expired();
  }

  async function list({ categoryId, sectionId, cursor, limit, query, filters = {}, sort }, ctx) {
    const account = await current();
    const selected = categoryId || sectionId ? await target(account, categoryId || sectionId) : {};
    let site = query ? filters.mdc_site?.[0] : selected.site;
    let category = selected.category;
    const active = {};
    for (const [key, values] of Object.entries(filters)) {
      if (!values?.length) continue;
      if (key === "mdc_category" && !category) category = values[0];
      else if (key === "mdc_site" && query) continue;
      else if (query) {
        const field = await target(account, key);
        if (site && field.site !== site) fail("INVALID_ARGUMENT", "请使用同一站点的筛选项");
        site = field.site;
        active[field.filter] = values;
      } else active[key] = values;
    }
    const queue = account.library && !site && !category && !selected.section && !sort;
    const page = await request(account, queue ? "queue/page" : "feed", ctx, {
      ...(queue ? { mode: selected.mode || "mixed", seed: account.seed } : {}),
      sites: site ? [site] : [],
      query: query || "",
      cursor: cursor ?? null,
      category,
      section: selected.section,
      sort,
      filters: active,
      limit: Math.max(1, Math.min(limit || 12, 48)),
    });
    return { items: await items(account, page?.items), next: page.nextCursor ?? null };
  }

  async function categories(account, site, ctx) {
    const rows = await request(account, "categories?site=" + encodeURIComponent(site), ctx);
    return rows.flatMap((root) =>
      root.children?.length
        ? root.children.map((c) => ({ ...c, label: root.label + " · " + c.label }))
        : [root],
    );
  }

  const catalog = {
    async getCategories(_, ctx) {
      const account = await current();
      const directory = await sites(account, ctx);
      const result = [];
      if (account.library) {
        result.push({ id: await route(account, { mode: "mixed" }, "mixed"), label: "全部混刷" });
        result.push({ id: await route(account, { mode: "library" }, "library"), label: "私人片库" });
      }
      // Only local HPP sources have a second level with per-category filters.
      // Never probe each sidecar or TVBox site while opening the directory.
      const visible = directory.filter((site) =>
        (site.capabilities || []).some((c) => ["home", "feed", "catalog"].includes(c)),
      );
      const fetched = await Promise.all(
        visible.map((site) => {
          const caps = site.capabilities || [];
          if (site.kind !== "hpp" || !caps.includes("catalog")) return Promise.resolve([]);
          return categories(account, site.id, ctx).catch((err) => {
            if (ctx.signal?.aborted || err.code === "AUTH_EXPIRED") throw err;
            return [];
          });
        }),
      );
      for (const [index, site] of visible.entries()) {
        const caps = site.capabilities || [];
        const group = { id: site.id, label: site.name };
        if (site.kind === "hpp" && caps.includes("catalog")) {
          const children = [];
          const rows = fetched[index];
          if (caps.includes("feed") || caps.includes("home")) {
            children.push({ id: await route(account, { site: site.id }, "all"), label: "推荐" });
          }
          for (const row of rows) {
            const id = await route(
              account,
              {
                site: site.id,
                category: row.id,
                dynamic: caps.includes("filters"),
              },
              "category",
            );
            children.push({ id, label: row.label, filters: row.filters || [], sorts: row.sorts || [] });
          }
          if (children.length) group.children = children;
        }
        result.push(group);
      }
      return result;
    },
    async getFilters({ categoryId }, ctx) {
      const account = await current();
      const { site, category, dynamic } = await target(account, categoryId);
      if (!site) return {};
      if (dynamic && category) return request(account, "filters", ctx, { site, category });
      if (category) {
        const row = (await categories(account, site, ctx)).find((c) => c.id === category);
        return { filters: row?.filters || [], sorts: row?.sorts || [] };
      }
      if (site.startsWith("hpp:")) return {};
      const options = (await categories(account, site, ctx)).map(({ id, label }) => ({ id, label }));
      return options.length ? { filters: [{ id: "mdc_category", label: "分类", options }] } : {};
    },
    list,
  };

  async function hints(query, ctx) {
    const account = await current();
    const found = (await sites(account, ctx))
      .filter((site) => site.capabilities.includes(query ? "suggest" : "trending"))
      .slice(0, 4);
    const replies = await Promise.allSettled(
      found.map(({ id }) => request(account, "suggest", ctx, { site: id, query })),
    );
    return [...new Set(replies.flatMap((r) => (r.status === "fulfilled" ? r.value : [])))].slice(0, 16);
  }

  const search = {
    search: list,
    trending: (_, ctx) => hints("", ctx),
    suggest: ({ query }, ctx) => hints(query, ctx),
    async getFilters(_, ctx) {
      const account = await current();
      const sources = (await sites(account, ctx)).filter((s) => s.capabilities.includes("search"));
      if (!sources.length) return [];
      const filters = [
        { id: "mdc_site", label: "站点", options: sources.map((s) => ({ id: s.id, label: s.name })) },
      ];
      const filterSources = sources.filter((s) => s.capabilities.includes("searchFilters"));
      const payloads = await Promise.all(
        filterSources.map((source) =>
          request(account, "filters", ctx, { site: source.id }).catch((err) => {
            if (ctx.signal?.aborted || err.code === "AUTH_EXPIRED") throw err;
            return { filters: [] };
          }),
        ),
      );
      for (const [index, source] of filterSources.entries()) {
        for (const field of payloads[index]?.filters || []) {
          const id = await route(account, { site: source.id, filter: field.id }, "filter:" + field.id);
          filters.push({ ...field, id, label: source.name + " · " + field.label });
        }
      }
      return filters;
    },
  };

  // A host cursor carries both the source position and MDC's opaque page handle.
  async function browse(kind, params, ctx) {
    const account = await current();
    const directory = await sites(account, ctx);
    const sources = directory.filter((s) => s.capabilities.includes(kind));
    if (account.library && kind === "home" && !params.cursor) {
      const id = await route(account, { mode: "mixed" }, "mixed");
      const page = await list({ sectionId: id, limit: 12 }, ctx);
      return {
        items: [{ id, title: "全部混刷", layout: "row", items: page.items, more: !!page.next }],
        next: sources.length ? JSON.stringify([sources[0].id, null]) : null,
      };
    }
    if (!sources.length && kind === "home") {
      const station = directory.find((s) => s.capabilities.includes("feed"));
      if (!station) return { items: [], next: null };
      const mix = directory.some((s) => s.kind !== "tvbox" && s.capabilities.includes("feed"));
      const id = await route(account, mix ? {} : { site: station.id }, "recommended");
      const page = await list({ sectionId: id, limit: 12 }, ctx);
      return {
        items: [
          {
            id,
            title: mix ? "混刷推荐" : station.name,
            layout: "row",
            items: page.items,
            more: Boolean(page.next),
          },
        ],
        next: null,
      };
    }
    let parsedCursor;
    if (params.cursor) {
      try {
        parsedCursor = JSON.parse(params.cursor);
      } catch {
        expired();
      }
      if (!Array.isArray(parsedCursor)) expired();
    }
    const [site, cursor] = parsedCursor ?? [sources[0]?.id, null];
    if (!site) return { items: [], next: null };
    const index = sources.findIndex((s) => s.id === site);
    if (index < 0) expired();
    const page = await request(account, kind, ctx, { site, cursor });
    if (!Array.isArray(page?.items)) invalid();
    const nextSite = sources[index + 1]?.id;
    const next = page.nextCursor
      ? JSON.stringify([site, page.nextCursor])
      : nextSite
        ? JSON.stringify([nextSite, null])
        : null;
    if (kind === "articles") return { items: await items(account, page.items, true), next };
    const sections = [];
    for (const row of page.items) {
      const id = await route(account, { site, section: row.id }, "section");
      sections.push({
        id,
        title: [sources[index].name, row.title].filter(Boolean).join(" · "),
        layout: row.layout,
        imageAspect: row.imageAspect,
        items: await items(account, row.items),
        more: !!row.more && sources[index].capabilities.includes("sections"),
      });
    }
    return { items: sections, next };
  }

  async function freshCard(account, card, ctx) {
    if (card.site === "queue" && account.library && card.workId) {
      const page = await request(account, "queue/page", ctx, {
        workId: card.workId,
        mode: "mixed",
        seed: account.seed,
        limit: 1,
      });
      return page?.items?.find((row) => row.site === "queue" && row.id === card.workId) || expired();
    }
    if (card.site.startsWith("tvbox:") && card.itemId) return { ticket: card.itemId };
    if (card.site.startsWith("hpp:") && card.recovery) {
      const row = await request(account, "recover", ctx, { site: card.site, ticket: card.recovery });
      if (row.site === card.site && row.id === card.itemId && row.ticket) return row;
    }
    expired();
  }

  async function savedCard(account, key, ctx) {
    const live = await hg.storage.get(key);
    if (live) return live;
    const locator = await hg.storage.get(key + ":locator");
    if (!locator) expired();
    const fresh = await freshCard(account, locator, ctx);
    const card = { ...locator, ticket: fresh.ticket };
    const newer = await hg.storage.get(key);
    if (newer) return newer;
    await hg.storage.set(key, card, { ttlSec: 3600 });
    return card;
  }

  async function cardRequest(account, key, card, path, ctx, body) {
    const queue = card.site === "queue";
    const call = (ticket) =>
      request(account, queue ? "queue/" + path : path, ctx, {
        ...body,
        site: card.site,
        ticket,
      });
    try {
      return await call(card.ticket);
    } catch (error) {
      // A restart may have dropped an in-memory ticket. Only ask for this exact
      // work, and replay an explicit selection with its original stable IDs.
      if (
        (!queue && !card.recovery) ||
        error?.code !== "NOT_FOUND" ||
        ctx.signal?.aborted ||
        body?.reason === "preload"
      )
        throw error;
      const fresh = await freshCard(account, card, ctx);
      if (!fresh?.ticket) expired();
      const result = await call(fresh.ticket);
      if ((await hg.storage.get(key))?.ticket !== card.ticket) expired();
      card.ticket = fresh.ticket;
      await hg.storage.set(key, card, { ttlSec: 3600 });
      return result;
    }
  }

  async function lookup(id, ctx) {
    const account = await current();
    const key = account.scope + ":" + id;
    const card = await savedCard(account, key, ctx);
    const data = await cardRequest(account, key, card, "detail", ctx, {});
    if (!Array.isArray(data?.episodes)) invalid();
    return { account, key, card, data };
  }

  function playback(account, data) {
    if (!data?.qualities?.length) invalid();
    return {
      streams: data.qualities.slice(0, 16).map((row) => ({
        ...resource(account, row.url),
        label: row.label,
        format: /mpegurl/i.test(row.mime_type) ? "hls" : "progressive",
      })),
      ...(data.subtitles?.length
        ? {
            subtitles: data.subtitles.slice(0, 24).map((row) => ({
              ...resource(account, row.url),
              label: row.label,
              format: "vtt",
              language: row.language || "und",
              ...(row.track_id ? { id: row.track_id } : {}),
              default: !!row.default,
              forced: !!row.forced,
              hearingImpaired: !!row.hearing_impaired,
            })),
          }
        : {}),
      ...(data.expiresAt ? { expiresAt: data.expiresAt } : {}),
    };
  }

  function counts(row) {
    return {
      ...(Number.isInteger(row.season) ? { season: row.season } : {}),
      ...(Number.isInteger(row.episodeCount) ? { episodeCount: row.episodeCount } : {}),
      ...(Number.isInteger(row.totalEpisodes) ? { totalEpisodes: row.totalEpisodes } : {}),
      ...(typeof row.complete === "boolean" ? { complete: row.complete } : {}),
    };
  }

  function episode(ep, line, choices, index) {
    const code = hash(ep.playlistId, ep.id);
    choices.push({ key: code, line, selection: { playlistId: ep.playlistId ?? null, id: ep.id } });
    return {
      id: code,
      index: ep.index ?? index,
      title: ep.title,
      ...(ep.season != null ? { season: ep.season } : {}),
      ...(ep.episodeNumber != null ? { episodeNumber: ep.episodeNumber } : {}),
    };
  }

  async function rememberPage(key, card, row) {
    if (row.nextCursor) {
      await hg.storage.set(
        key + ":more:" + hash(row.nextCursor),
        {
          ticket: card.ticket,
          id: row.id,
          loaded: row.loaded,
        },
        { ttlSec: 3600 },
      );
    }
  }

  return {
    auth,
    feed: { list },
    search,
    catalog,
    home: { getSections: (params, ctx) => browse("home", params, ctx), listSection: list },
    articles: {
      list: (params, ctx) => browse("articles", params, ctx),
      async getDetail({ id }, ctx) {
        const { account, card, data } = await lookup(id, ctx);
        const blocks = data.blocks || [];
        const cover = blocks.find((b) => b.image)?.image || data.cover;
        const article = {
          id,
          title: data.title,
          summary: data.description,
          tags: data.tags,
          contentText: blocks
            .filter((b) => !b.image)
            .map((b) => b.text)
            .join("\n\n"),
          ...(data.author ? { author: data.author } : {}),
          ...(data.publishedAt ? { publishedAt: data.publishedAt } : {}),
          ...(cover ? { cover: resource(account, cover) } : {}),
        };
        if (data.linked) article.mediaId = (await items(account, [data.linked]))[0].id;
        if (data.episodes.length) {
          const result = await request(account, "resolve", ctx, { site: card.site, ticket: card.ticket });
          article.streams = playback(account, result).streams;
        }
        return article;
      },
    },
    media: {
      async getDetail({ id }, ctx) {
        const { account, key, card, data } = await lookup(id, ctx);
        if (!data.episodes.length && !data.playlists?.some((row) => row.nextCursor)) expired();
        const choices = [];
        const lines = new Map();
        const playlists = new Map((data.playlists || []).map((row) => [row.id, row]));
        function playlist(id, label) {
          const group = JSON.stringify([id ?? null, id ? null : label]);
          if (!lines.has(group)) {
            const row = playlists.get(id);
            const code = !id && playlists.has(label) ? hash("entry", label) : hash(id || label);
            lines.set(group, {
              id: code,
              label: row?.label || label,
              episodes: [],
              ...(row ? { next: row.nextCursor ?? null, ...counts(row) } : {}),
            });
          }
          return lines.get(group);
        }
        for (const ep of data.episodes) {
          const line = playlist(ep.playlistId, ep.line || ep.playlistId || "main");
          line.episodes.push(episode(ep, line.id, choices, line.episodes.length + 1));
        }
        for (const row of data.playlists || []) {
          playlist(row.id, row.id);
          await rememberPage(key, card, row);
        }
        await hg.storage.set(key + ":episodes", choices, { ttlSec: 86400 });
        return {
          id,
          ...info(account, { ...card, ...data }),
          ...counts(data),
          people: data.people || [],
          related: await items(account, data.related || []),
          playlists: Array.from(lines.values()),
        };
      },
      async listEpisodes({ mediaId, playlistId, cursor }, ctx) {
        const account = await current();
        const key = account.scope + ":" + mediaId;
        const card = await hg.storage.get(key);
        const pos = await hg.storage.get(key + ":more:" + hash(cursor));
        if (!card || !pos || pos.ticket !== card.ticket || hash(pos.id) !== playlistId) expired();
        const page = await request(account, card.site === "queue" ? "queue/episodes" : "episodes", ctx, {
          site: card.site,
          ticket: card.ticket,
          playlistId: pos.id,
          cursor,
        });
        if (
          page?.playlist?.id !== pos.id ||
          !Array.isArray(page.episodes) ||
          page.episodes.some((ep) => ep.playlistId !== pos.id)
        )
          invalid();
        const choices = [];
        const rows = page.episodes.map((ep, i) => episode(ep, playlistId, choices, pos.loaded + i + 1));
        // Independent pages can complete concurrently. Do not overwrite the first page or another list.
        await Promise.all(
          choices.map((item) =>
            hg.storage.set(key + ":pick:" + item.key, { ...item, ticket: card.ticket }, { ttlSec: 86400 }),
          ),
        );
        await rememberPage(key, card, page.playlist);
        return { items: rows, next: page.playlist.nextCursor ?? null, ...counts(page.playlist) };
      },
      async resolvePlayback({ mediaId, episodeId, playlistId, reason }, ctx) {
        const account = await current();
        const key = account.scope + ":" + mediaId;
        const card = await savedCard(account, key, ctx);
        const body = { site: card.site, ticket: card.ticket, reason: reason || "play" };
        if (playlistId && (!episodeId || episodeId === "start")) {
          fail("NOT_FOUND", "旧记录无法确认具体分集，请重新选集");
        }
        if (episodeId && episodeId !== "start") {
          const choices = await hg.storage.get(key + ":episodes");
          const matches = choices?.filter((item) => item.key === episodeId) ?? [];
          if (matches.length > 1) expired();
          const match = matches[0] || (await hg.storage.get(key + ":pick:" + episodeId));
          if (!match || (playlistId && match.line !== playlistId)) expired();
          body.selection = match.selection;
          if (match.ticket && card.site.startsWith("hpp:")) body.relocate = true;
        }
        const data = await cardRequest(account, key, card, "resolve", ctx, body);
        if (
          data.chosen &&
          body.selection &&
          (data.chosen.id !== body.selection.id ||
            (data.chosen.playlistId ?? null) !== body.selection.playlistId)
        )
          expired();
        return playback(account, data);
      },
    },
  };
}
