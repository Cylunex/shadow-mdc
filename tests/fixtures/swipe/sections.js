// Offline contract fixture. All media requests are intercepted by the test.
export const meta = { id: "studio", name: "山间放映室", protocol: 1, version: "1.0.0" };
export default function () {
  const card = (id, title) => ({
    id, title, year: 2025, score: 8.4, type: "movie", tags: ["旅行", "自然"],
    cover: "https://example.com/poster/" + id, people: [{ name: "林雪", role: "演员" }],
    entryEpisodeId: "one", description: "穿过山谷，记录一段沿海旅程。",
  });
  const films = [card("a", "群山之间"), card("b", "沿海公路"), card("c", "夏日来信")];
  const region = { id: "place", label: "地区", multiple: true, options: [
    { id: "coast", label: "海岸" }, { id: "hill", label: "山地" },
  ] };
  const note = { id: "n", title: "海岸手记", author: { id: "writer", name: "小溪" }, tags: ["旅行"],
    summary: "关于这次拍摄的故事", cover: "https://example.com/poster/b", mediaId: "b" };
  const streams = [{ url: "https://example.com/film.mp4", format: "progressive" }];
  return {
    home: {
      getSections({ cursor }) {
        if (cursor === "second") return { items: [{ id: "archive", title: "往期", layout: "grid", items: films }] };
        return { items: [
          { id: "pick", title: "本周精选", layout: "banner", imageAspect: "landscape", items: films.slice(0, 1) },
          { id: "chart", title: "热门榜单", layout: "row", more: true, items: films },
        ], next: "second" };
      },
      listSection: ({ sectionId }) => ({ items: sectionId === "chart" ? films.slice().reverse() : [] }),
    },
    feed: { list: () => ({ items: films }) },
    catalog: {
      getCategories: () => [
        { id: "film", label: "电影", children: [{ id: "short", label: "短片" }] },
        { id: "cast", label: "演员", children: [{ id: "lin", label: "林雪" }] },
        { id: "tag", label: "标签", children: [{ id: "trip", label: "旅行" }] },
      ],
      getFilters: () => ({ filters: [region], sorts: [{ id: "year", label: "年份" }] }),
      list: ({ categoryId, filters, sort }) => ({
        items: [card("pick", [categoryId, filters?.place?.join("+"), sort].filter(Boolean).join("/"))],
      }),
    },
    search: {
      getFilters: () => [region], trending: () => ["沿海", "沿海", "群山"],
      suggest: ({ query }) => [query + "公路"],
      search: ({ query, filters }) => ({ items: [card("result", query + (filters?.place || ""))] }),
    },
    media: {
      getDetail({ id }) {
        return { ...films.find(film => film.id === id), related: films.filter(film => film.id !== id),
          playlists: [{ id: "main", label: "高清", episodes: [
            { id: "one", title: "上集" }, { id: "two", title: "下集" }, { id: "hidden", locked: true },
          ] }] };
      },
      resolvePlayback: ({ episodeId }) => ({ streams: [{ ...streams[0], label: episodeId }] }),
    },
    articles: {
      list: () => ({ items: [note] }),
      getDetail: () => ({ ...note, streams,
        contentHtml: '<h2>取景地</h2><script>bad()</script><p onclick="bad()">遇见<b>大海</b></p>'
          + '<img src="https://example.com/photo" alt="海边"><img src="https://other.example.com/a">'
          + '<blockquote>穿过松林</blockquote><iframe>bad()</iframe>',
      }),
    },
  };
}
