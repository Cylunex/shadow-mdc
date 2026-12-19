// Standalone example for a JSON CMS. Set the public endpoint and the allowed
// CDN hosts in playback-sites.local.json, then select the site's category IDs.
export const meta = {
  id: "sample.cms", name: "示例影厅", protocol: 1, kind: "source", version: "1.0.0",
};

const categories = [{ id: "1", label: "电影" }, { id: "2", label: "剧集" }];

export default function (hg) {
  async function request(query) {
    const response = await hg.http.fetch({
      url: hg.endpoint.current.url, query: { ac: "detail", ...query }, responseType: "json",
    });
    if (!response.ok || !Array.isArray(response.data?.list)) throw new hg.PluginError("UPSTREAM_CHANGED");
    return response.data;
  }

  function allowed(row) {
    return row?.vod_id != null && categories.some(c => c.id === String(row.type_id));
  }

  function describe(row) {
    const split = value => String(value || "").split(/[,，、/|]/).map(s => s.trim()).filter(Boolean);
    const year = Number(row.vod_year);
    return {
      id: String(row.vod_id), title: row.vod_name, cover: row.vod_pic,
      tags: [...new Set([row.type_name, ...split(row.vod_class), ...split(row.vod_tag)].filter(Boolean))].slice(0, 20),
      people: [
        ...split(row.vod_actor).map(name => ({ name, role: "演员" })),
        ...split(row.vod_director).map(name => ({ name, role: "导演" })),
      ].slice(0, 50),
      ...(Number.isInteger(year) && year > 0 && year < 10000 ? { year } : {}),
      description: String(row.vod_content || "").replace(/<[^>]*>/g, "").trim().slice(0, 5000),
    };
  }

  async function list({ cursor, categoryId, query }) {
    const page = Number(cursor || 1);
    if (!Number.isInteger(page) || page < 1 || page > 500) throw new hg.PluginError("INVALID_INPUT");
    if (categoryId && !categories.some(c => c.id === categoryId)) throw new hg.PluginError("INVALID_INPUT");
    const payload = await request({ pg: page, t: categoryId, wd: query });
    return {
      items: payload.list.filter(allowed).map(describe),
      next: page < Math.min(Number(payload.pagecount), 500) ? String(page + 1) : null,
    };
  }

  // Within one resolve call the detail and the selected episode share one GET.
  let loaded;
  async function tracks(id) {
    if (loaded?.id === id) return loaded.playlists;
    const row = (await request({ ids: id })).list.find(r => allowed(r) && String(r.vod_id) === id);
    if (!row) throw new hg.PluginError("NOT_FOUND");
    const names = String(row.vod_play_from || "").split("$$$");
    const playlists = String(row.vod_play_url || "").split("$$$").map((group, i) => ({
      id: String(i + 1), label: names[i] || "默认",
      episodes: group.split("#").flatMap((entry, j) => {
        const separator = entry.indexOf("$");
        const url = entry.slice(separator + 1);
        if (!/^https:\/\/.+\.(m3u8|mp4)(?:[?#]|$)/i.test(url)) return [];
        const title = separator > 0 ? entry.slice(0, separator) : "正片";
        return [{ id: String(j + 1), title, index: j + 1, url }];
      }),
    }));
    loaded = { id, playlists, card: describe(row) };
    return playlists;
  }
  return {
    home: {
      async getSections() {
        const page = await list({});
        return { items: [{ id: "new", title: "最近更新", layout: "row", more: true, items: page.items }] };
      },
      listSection: list,
    },
    feed: { list },
    catalog: { getCategories: () => categories, list },
    search: { search: list },
    media: {
      async getDetail({ id }) {
        const playlists = await tracks(id);
        return { ...loaded.card, playlists };
      },
      async resolvePlayback({ mediaId, playlistId, episodeId }) {
        const group = (await tracks(mediaId)).find(line => line.id === playlistId);
        const episode = group?.episodes.find(ep => ep.id === episodeId);
        if (!episode) throw new hg.PluginError("NOT_FOUND");
        const format = /\.m3u8(?:[?#]|$)/i.test(episode.url) ? "hls" : "progressive";
        return { streams: [{ url: episode.url, label: group.label, format }] };
      },
    },
  };
}
