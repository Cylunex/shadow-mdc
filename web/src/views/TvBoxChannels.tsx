import { StationLibrary } from "./StationLibrary";
import { useStableCallback } from "../hooks/useStableCallback";
import { lazy, memo, Suspense, useCallback, useMemo, useEffect, useRef, useState } from "react";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, appUrl, type ChannelCard } from "../api";
import { channelPlaybackKey, channelVersionId } from "../lib/playbackSources";
import type { SwipeFilter } from "./SwipeSources";
import { TvBoxPlayer } from "./TvBoxPlayer";
import pluginUrl from "../plugins/mdc-swipe.js?url";
import "./tvboxChannels.css";

const Swipe = lazy(() => import("./SwipeFeedView").then((m) => ({ default: m.SwipeFeedView })));
type Site = Awaited<ReturnType<typeof api.swipeSites>>["sites"][number];
type Mode = "首页" | "推荐" | "分类" | "搜索" | "图文" | "分区";
type Section = Awaited<ReturnType<typeof api.swipeHome>>["items"][number];
type Result = { cards: ChannelCard[]; sections: Section[]; next?: string | null };
const sources = [
  ["hpp", "HGhub 插件"],
  ["tube", "刷流站点"],
  ["tvbox", "影视仓"],
] as const;
const identity = (card: ChannelCard) => JSON.stringify([card.site, card.kind, card.id]);

export function TvBoxSwipe({ filter, onExit }: { filter: SwipeFilter; onExit: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [notice, report] = useState("");
  useEffect(() => {
    const el = dialog.current;
    el?.showModal();
    return () => el?.close();
  }, []);
  return (
    <dialog className="tvbox-swipe" ref={dialog} onCancel={onExit} aria-label="站点刷流">
      <Suspense fallback={<button onClick={onExit}>返回列表</button>}>
        <Swipe initialSources={filter} onExit={onExit} onOpenDetail={() => {}} report={report} />
      </Suspense>
      {notice && (
        <button className="tvbox-notice" onClick={() => report("")}>
          {notice} ×
        </button>
      )}
    </dialog>
  );
}

function Poster({ card }: { card: ChannelCard }) {
  const [failed, setFailed] = useState(false);
  return (
    <div className="tvbox-poster">
      {card.cover && !failed ? (
        <img loading="lazy" src={appUrl(card.cover)!} alt="" onError={() => setFailed(true)} />
      ) : (
        <span aria-hidden="true">{card.kind === "article" ? "文" : "▷"}</span>
      )}
      {card.badge || card.score ? (
        <span className="tvbox-poster-note">{card.badge || `${card.score} 分`}</span>
      ) : null}
    </div>
  );
}

export const Grid = memo(function Grid({
  cards,
  open,
  layout = "grid",
  wide,
  showSite,
}: {
  showSite?: boolean;
  cards: ChannelCard[];
  open: (card: ChannelCard) => void;
  layout?: Section["layout"];
  wide?: boolean;
}) {
  const unique = new Map(cards.map((card) => [identity(card), card]));
  return (
    <ul className="tvbox-grid station-grid" data-layout={layout} data-wide={wide || undefined}>
      {[...unique].map(([key, item]) => (
        <li key={key}>
          <button type="button" className="tvbox-film" onClick={() => open(item)}>
            <Poster card={item} />
            <strong>
              {item.title || item.id}
              {item.season != null && " · 第 " + item.season + " 季"}
            </strong>
            <span className="muted">
              {[
                showSite && (item.siteName || item.site),
                item.year,
                item.author?.name,
                item.tags?.slice(0, 3).join(" · "),
              ]
                .filter(Boolean)
                .join(" · ")}
            </span>
            {(layout === "list" || layout === "banner") && item.description && (
              <span>{item.description}</span>
            )}
          </button>
        </li>
      ))}
    </ul>
  );
});

type Detail = Awaited<ReturnType<typeof api.swipeDetail>>;
const detailKey = (card: ChannelCard) => ["tvbox", "station-detail", card.site, card.ticket];

function MoreEpisodes({ card, line }: { card: ChannelCard; line: NonNullable<Detail["playlists"]>[number] }) {
  const client = useQueryClient();
  const controller = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState(false);
  useEffect(() => () => controller.current?.abort(), []);
  async function more() {
    if (!line.nextCursor || controller.current) return;
    const request = (controller.current = new AbortController());
    setBusy(true);
    setProblem(false);
    try {
      // Detail recovery can issue a new ticket while the original card remains the cache key.
      const { site, ticket } = client.getQueryData<Detail>(detailKey(card)) ?? card;
      const page = await api.swipeEpisodes(
        { ...card, site, ticket },
        line.id,
        line.nextCursor,
        request.signal,
      );
      if (request.signal.aborted || page.playlist.id !== line.id) return;
      client.setQueryData<Detail>(detailKey(card), (current) => {
        if (
          current?.site !== site ||
          current.ticket !== ticket ||
          !current.playlists?.some((p) => p.id === line.id && p.nextCursor === line.nextCursor)
        )
          return current;
        const seen = new Set(current.episodes.map((ep) => channelVersionId(card.site, ep)));
        const additions = page.episodes.filter((ep) => {
          const id = channelVersionId(card.site, ep);
          if (seen.has(id)) return false;
          seen.add(id);
          return true;
        });
        return {
          ...current,
          episodes: [...current.episodes, ...additions],
          playlists: current.playlists.map((p) => (p.id === line.id ? page.playlist : p)),
        };
      });
    } catch {
      if (!request.signal.aborted) setProblem(true);
    } finally {
      controller.current = null;
      if (!request.signal.aborted) setBusy(false);
    }
  }
  return (
    <div className="flow-actions">
      <span>
        {line.label || line.id}
        {line.season != null && " · 第 " + line.season + " 季"} · 已载 {line.loaded} 集
        {line.episodeCount != null && ` · 可看 ${line.episodeCount} 集`}
        {line.totalEpisodes != null && ` · 预计 ${line.totalEpisodes} 集`}
        {!line.nextCursor && line.complete === false && " · 列表可能不完整"}
      </span>
      {line.nextCursor && (
        <button type="button" className="ghost" disabled={busy} onClick={more}>
          {busy ? "加载中…" : problem ? "重试加载分集" : "加载更多分集"}
        </button>
      )}
    </div>
  );
}

export function StationDetail({
  card,
  back,
  open,
  explore,
  name,
}: {
  card: ChannelCard;
  back: () => void;
  open: (item: ChannelCard) => void;
  explore?: (term: string) => void;
  name: string;
}) {
  const detail = useQuery({
    queryKey: detailKey(card),
    refetchOnWindowFocus: false,
    queryFn: ({ signal }) => api.swipeDetail(card, signal),
  });
  const data = detail.data;
  const item = data ?? card;
  const article = item.kind === "article";
  const names = new Map<string, string>();
  const labels = new Set<string>();
  for (const line of data?.playlists ?? []) {
    const name = line.label || line.id;
    let label = name;
    for (let i = 2; labels.has(label); ++i) label = name + " · " + i;
    labels.add(label);
    names.set(line.id, label);
  }
  const episodes = (data?.episodes ?? []).map((ep) => ({
    id: channelVersionId(card.site, ep),
    title: ep.title,
    line: names.get(ep.playlistId ?? "") || ep.line || ep.playlistId || "",
    season: ep.season,
    number: ep.episodeNumber,
    playlist_id: ep.playlistId,
    ambiguous_line: ep.ambiguous_line,
    truncated_line: ep.truncated_line,
    selection: { id: ep.id, playlistId: ep.playlistId },
  }));
  const chip = (term: string, text: string) =>
    explore ? (
      <button key={text} className="ghost" onClick={() => explore(term)}>
        {text}
      </button>
    ) : (
      <span key={text}>{text}</span>
    );
  return (
    <TvBoxPlayer
      onBack={back}
      title={item.title || String(item.id)}
      poster={<Poster card={item} />}
      subtitle={[
        name,
        item.season != null && "第 " + item.season + " 季",
        item.year,
        item.badge,
        item.score ? `${item.score} 分` : "",
        item.author?.name,
        item.publishedAt ? new Date(item.publishedAt).toLocaleDateString() : "",
      ]
        .filter(Boolean)
        .join(" · ")}
      playbackKey={channelPlaybackKey(card)}
      allowLineMatch={card.site.startsWith("tvbox:")}
      loading={detail.isFetching}
      problem={detail.error}
      retry={() => void detail.refetch()}
      episodes={episodes}
      article={article}
      resolve={async (episode, signal, refresh, policy) => {
        const selection = episodes.find((e) => e.id === episode.id)?.selection;
        if (!selection) throw new Error("列表已变化，请重新选集");
        const result = await api.swipeResolve(
          {
            site: item.site,
            ticket: item.ticket,
            selection,
            reason: refresh ? "refresh" : "play",
            policy,
            ...(item.recovery ? { recovery: item.recovery } : {}),
          },
          signal,
        );
        const version = channelVersionId(item.site, result.chosen);
        const chosen = episodes.find((ep) => ep.id === version);
        if (!chosen) throw new Error("播放线路已变化，请重新读取");
        const verified = !item.site.startsWith("tvbox:") || result.actual_source_id === result.chosen.id;
        return {
          chosen: verified ? chosen : undefined,
          officialPage: result.official_page,
          sources: result.qualities.map((line) => ({
            ...line,
            url: appUrl(line.url)!,
            subtitles: result.subtitles,
            kind: item.site === "queue" && result.chosen.line === "本库" ? "local" : "vod",
            skip_proxy: true,
            playable_in_app: true,
            version_id: version,
          })),
        };
      }}
    >
      {data?.playlists?.map((line) => (
        <MoreEpisodes key={JSON.stringify([card.ticket, line.id, line.nextCursor])} card={card} line={line} />
      ))}
      {!article && card.site !== "queue" && (
        <StationLibrary card={card} title={item.title || String(item.id)} />
      )}
      {!!item.people?.length && (
        <div className="tvbox-categories station-terms" aria-label="演职员">
          {item.people.map((p) => chip(p.name, [p.role, p.name].filter(Boolean).join(" · ")))}
        </div>
      )}
      {!!item.tags?.length && (
        <div className="tvbox-categories station-terms" aria-label="标签">
          {[...new Set(item.tags)].map((tag) => chip(tag, "#" + tag))}
        </div>
      )}
      {item.description && <p className="tvbox-overview">{item.description}</p>}
      {article && (
        <article className="station-body">
          {data?.blocks.map((block, index) =>
            block.kind === "image" && block.image ? (
              <img key={index} alt={block.text} src={appUrl(block.image)!} loading="lazy" />
            ) : block.kind === "heading" ? (
              <h2 key={index}>{block.text}</h2>
            ) : block.kind === "quote" ? (
              <blockquote key={index}>{block.text}</blockquote>
            ) : (
              <p key={index}>{block.text}</p>
            ),
          )}
          {data?.linked && <button onClick={() => open(data.linked!)}>查看关联影片</button>}
        </article>
      )}
      {!!data?.related.length && (
        <>
          <h2>{card.site === "queue" ? "原站详情与分集" : "相关推荐"}</h2>
          <Grid showSite={card.site === "queue"} cards={data.related} open={open} />
        </>
      )}
    </TvBoxPlayer>
  );
}

function Channel({
  onChoose,
  site,
  onSwipe,
  revision,
}: {
  site: Site;
  onChoose: () => void;
  onSwipe: (filter: SwipeFilter) => void;
  revision: number;
}) {
  const has = (cap: string) => site.capabilities.includes(cap);
  const tabs: Mode[] = [];
  if (has("home")) tabs.push("首页");
  if (has("feed")) tabs.push("推荐");
  if (has("catalog")) tabs.push("分类");
  if (has("search")) tabs.push("搜索");
  if (has("articles")) tabs.push("图文");
  const [mode, setMode] = useState<Mode>(tabs[0] || "推荐");
  const [stack, setStack] = useState<ChannelCard[]>([]);
  const card = stack.at(-1);
  const [category, setCategory] = useState("");
  const [section, setSection] = useState<Section>();
  const [filters, setFilters] = useState<Record<string, string[]>>({});
  const [sort, setSort] = useState("");
  const [draft, setDraft] = useState("");
  const [term, setTerm] = useState("");
  const [hint, setHint] = useState("");
  const [localTerm, setLocalTerm] = useState("");
  const [pendingTerm, explore] = useState("");
  const searching = mode === "搜索";
  const catalog = mode === "分类";
  const namespace = ["tvbox", "channels", site.id, site.version, revision];
  const categories = useQuery({
    queryKey: [...namespace, "categories"],
    enabled: (catalog || !!pendingTerm) && has("catalog"),
    queryFn: ({ signal }) => api.swipeCategories(site.id, signal),
  });
  const roots = useMemo(() => categories.data ?? [], [categories.data]);
  const flat = useMemo(() => roots.flatMap((row) => [row, ...(row.children ?? [])]), [roots]);
  const selected = flat.find((row) => row.id === category) ?? roots[0]?.children?.[0] ?? roots[0];
  const parent = roots.find(
    (row) => row.id === selected?.id || row.children?.some((child) => child.id === selected?.id),
  );
  const categoryId = catalog ? selected?.id : undefined;
  const dynamic = (catalog && !!categoryId && has("filters")) || (searching && has("searchFilters"));
  const facets = useQuery({
    queryKey: [...namespace, "filters", categoryId],
    enabled: dynamic && !card,
    queryFn: ({ signal }) => api.swipeFilters(site.id, categoryId, signal),
  });
  const options = dynamic ? facets.data : catalog ? selected : undefined;
  useEffect(() => {
    const timer = setTimeout(() => setHint(draft.trim()), 320);
    return () => clearTimeout(timer);
  }, [draft]);
  const suggestions = useQuery({
    queryKey: [...namespace, "hints", hint],
    enabled: searching && !card && has(hint ? "suggest" : "trending"),
    queryFn: ({ signal }) => api.swipeSuggest(site.id, hint, signal),
  });
  const request: SwipeFilter = {
    sites: [site.id],
    query: searching ? term : "",
    category: categoryId,
    section: mode === "分区" ? section?.id : undefined,
    filters: Object.keys(filters).length ? filters : undefined,
    sort: sort || undefined,
  };
  const ready = (!catalog || !!categoryId) && (!searching || !!term);
  const pages = useInfiniteQuery({
    queryKey: [...namespace, mode, request],
    retry: false,
    enabled: ready && !card,
    initialPageParam: null as string | null,
    queryFn: async ({ pageParam, signal }): Promise<Result> => {
      if (mode === "首页") {
        const page = await api.swipeHome(site.id, pageParam, signal);
        return { cards: [], sections: page.items, next: page.nextCursor };
      }
      const page =
        mode === "图文"
          ? await api.swipeArticles(site.id, pageParam, signal)
          : await api.swipeFeed({ ...request, cursor: pageParam, limit: 24 }, signal);
      return { cards: page.items, sections: [], next: page.nextCursor };
    },
    getNextPageParam: (page, _pages, _cursor, used) =>
      page.next && !used.includes(page.next) ? page.next : undefined,
  });
  const { cards, sections, loaded, actors, tags } = useMemo(() => {
    const cards = pages.data?.pages.flatMap((page) => page.cards) ?? [];
    const sections = pages.data?.pages.flatMap((page) => page.sections) ?? [];
    const loaded = sections.length ? sections.flatMap((row) => row.items) : cards;
    const actors = new Set<string>();
    const tags = new Set<string>();
    for (const item of loaded) {
      item.people?.forEach((person) => actors.add(person.name));
      item.tags?.forEach((tag) => tags.add(tag));
    }
    return { cards, sections, loaded, actors: [...actors], tags: [...tags] };
  }, [pages.data]);
  const local = useMemo(
    () =>
      localTerm
        ? loaded.filter(
            (item) => item.tags?.includes(localTerm) || item.people?.some((p) => p.name === localTerm),
          )
        : [],
    [loaded, localTerm],
  );
  function change(next: Mode, id = "") {
    explore("");
    setLocalTerm("");
    setMode(next);
    setCategory(id);
    setFilters({});
    setSort("");
    setStack([]);
  }
  function search(value: string) {
    if (!searching) change("搜索");
    explore("");
    setLocalTerm("");
    setStack([]);
    setTerm(value.trim());
    setDraft(value);
  }
  const open = useCallback((value: ChannelCard) => {
    setStack((prev) => [...prev, value]);
    window.scrollTo?.({ top: 0 });
  }, []);
  const canBrowse = has("catalog");
  const exploreTerm = useStableCallback((value: string) => {
    const match = flat.find((c) => c.label === value);
    if (match) change("分类", match.id);
    else if (has("search")) search(value);
    else {
      setStack([]);
      setLocalTerm(value);
      explore("");
    }
  });
  useEffect(() => {
    if (!pendingTerm || categories.isFetching || (canBrowse && categories.isPending)) return;
    exploreTerm(pendingTerm);
  }, [pendingTerm, categories.isFetching, categories.isPending, canBrowse, exploreTerm]);

  if (pendingTerm)
    return (
      <div className="tvbox-actions">
        <p role="status">正在查找「{pendingTerm}」…</p>
        <button className="ghost" onClick={() => explore("")}>
          取消
        </button>
      </div>
    );
  if (card)
    return (
      <StationDetail
        key={card.ticket}
        card={card}
        name={site.name}
        back={() => setStack((prev) => prev.slice(0, -1))}
        open={open}
        explore={has("search") || flat.length || loaded.length ? explore : undefined}
      />
    );
  return (
    <>
      <div className="tvbox-toolbar">
        <div className="tvbox-categories" aria-label="站点功能">
          {tabs.map((tab) => (
            <button className="ghost" key={tab} aria-pressed={mode === tab} onClick={() => change(tab)}>
              {tab}
            </button>
          ))}
          {mode === "分区" && <strong>{section?.title}</strong>}
        </div>
        {!localTerm && ready && mode !== "图文" && (mode !== "首页" || has("feed")) && (
          <button onClick={() => onSwipe(request)}>{mode === "首页" ? "刷推荐" : "刷这组"}</button>
        )}
      </div>
      {searching && (
        <>
          <form
            className="tvbox-search"
            onSubmit={(event) => {
              event.preventDefault();
              search(draft);
            }}
          >
            <input
              placeholder={`搜索 ${site.name}`}
              aria-label="站内搜索"
              maxLength={160}
              type="search"
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
            />
            <button disabled={!draft.trim()}>搜索本站</button>
          </form>
          {!!suggestions.data?.length && (
            <div className="tvbox-categories station-terms">
              <span className="muted">{hint ? "联想" : "热搜"}</span>
              {suggestions.data.map((term) => (
                <button className="ghost" key={term} onClick={() => search(term)}>
                  {term}
                </button>
              ))}
            </div>
          )}
        </>
      )}
      {catalog && (
        <div className="station-facets">
          <div className="tvbox-categories" aria-label="分组">
            {roots.map((row) => (
              <button
                className="ghost"
                key={row.id}
                aria-pressed={row === parent}
                onClick={() => change("分类", row.children?.[0]?.id || row.id)}
              >
                {row.label}
              </button>
            ))}
          </div>
          {!!parent?.children?.length && (
            <div className="tvbox-categories" aria-label="子分类">
              {parent.children.map((row) => (
                <button
                  className="ghost"
                  key={row.id}
                  aria-pressed={row.id === categoryId}
                  onClick={() => change("分类", row.id)}
                >
                  {row.label}
                </button>
              ))}
            </div>
          )}
          {categories.isLoading && <p role="status">正在读取分类…</p>}
          {categories.data && !roots.length && <p>该站点暂未提供分类</p>}
        </div>
      )}
      {options && (
        <div className="station-facets">
          {options.filters?.map((field) => {
            const chosen = Object.hasOwn(filters, field.id) ? filters[field.id]! : [];
            return (
              <div key={field.id} className="tvbox-categories" aria-label={field.label}>
                <strong>{field.label}</strong>
                <button
                  className="ghost"
                  aria-pressed={!chosen.length}
                  onClick={() => {
                    const next = { ...filters };
                    delete next[field.id];
                    setLocalTerm("");
                    setFilters(next);
                  }}
                >
                  全部
                </button>
                {field.options.map((opt) => (
                  <button
                    className="ghost"
                    key={opt.id}
                    aria-pressed={chosen.includes(opt.id)}
                    onClick={() => {
                      const values = field.multiple
                        ? chosen.includes(opt.id)
                          ? chosen.filter((k) => k !== opt.id)
                          : [...chosen, opt.id]
                        : [opt.id];
                      const next = { ...filters, [field.id]: values };
                      if (!values.length) delete next[field.id];
                      setLocalTerm("");
                      setFilters(next);
                    }}
                  >
                    {opt.label}
                  </button>
                ))}
              </div>
            );
          })}
          {!!options.sorts?.length && (
            <div className="tvbox-categories" aria-label="排序">
              <strong>排序</strong>
              {[{ id: "", label: "默认" }, ...options.sorts].map((opt) => (
                <button
                  className="ghost"
                  key={opt.id}
                  aria-pressed={sort === opt.id}
                  onClick={() => {
                    setLocalTerm("");
                    setSort(opt.id);
                  }}
                >
                  {opt.label}
                </button>
              ))}
            </div>
          )}
        </div>
      )}
      {!!(actors.length || tags.length) && !localTerm && (
        <details className="station-people">
          <summary>演员 · 标签</summary>
          {(
            [
              ["演职员", actors],
              ["标签", tags],
            ] as const
          ).map(
            ([name, terms]) =>
              terms.length > 0 && (
                <div className="tvbox-categories station-terms" key={name}>
                  <strong>{name}</strong>
                  {terms.slice(0, 60).map((value) => (
                    <button className="ghost" key={value} onClick={() => explore(value)}>
                      {value}
                    </button>
                  ))}
                </div>
              ),
          )}
        </details>
      )}
      {localTerm && (
        <div className="tvbox-categories station-terms">
          <span>
            当前列表含「{localTerm}」的内容 · {local.length} 条
          </span>
          <button className="ghost" onClick={() => setLocalTerm("")}>
            清除
          </button>
        </div>
      )}
      {localTerm && <Grid cards={local} open={open} />}
      {!localTerm &&
        sections.map((row, index) => (
          <section className="station-section" key={row.id + index}>
            <header className="tvbox-toolbar">
              <h2>{row.title || site.name}</h2>
              {row.more && has("sections") && (
                <button
                  className="ghost"
                  onClick={() => {
                    setSection(row);
                    change("分区");
                  }}
                >
                  查看更多
                </button>
              )}
            </header>
            <Grid cards={row.items} layout={row.layout} wide={row.imageAspect === "landscape"} open={open} />
          </section>
        ))}
      {!localTerm && cards.length > 0 && (
        <Grid cards={cards} layout={mode === "图文" ? "list" : "grid"} open={open} />
      )}
      {pages.isLoading && <p role="status">正在读取{mode}…</p>}
      {pages.isSuccess && !sections.length && !cards.length && <p>暂时没有内容</p>}
      {[categories, facets, pages].map(
        (result, i) =>
          result.isEnabled &&
          result.isError && (
            <p key={i} role="alert" className="tvbox-error">
              <span>{result.error.message}</span>
              <button className="ghost" disabled={result.isFetching} onClick={() => void result.refetch()}>
                {result.isFetching ? "正在重试…" : "重试"}
              </button>
              <button className="ghost" onClick={onChoose}>
                更换站点
              </button>
            </p>
          ),
      )}
      {pages.hasNextPage && (
        <button className="ghost" disabled={pages.isFetching} onClick={() => void pages.fetchNextPage()}>
          加载更多
        </button>
      )}
    </>
  );
}

export function useDirectory(enabled = true) {
  return useQuery({
    queryKey: ["tvbox", "channels", "sites"],
    enabled,
    queryFn: ({ signal }) => api.swipeSites(signal),
    staleTime: 30_000,
  });
}

export function TvBoxChannels({
  onSwipe,
  initialId,
  onSelect,
}: {
  initialId?: string;
  onSwipe: (filter: SwipeFilter) => void;
  onSelect?: (id: string) => void;
}) {
  const [id, setId] = useState(initialId);
  const [keyword, setKeyword] = useState("");
  const [revision, refresh] = useState(0);
  function choose(value: string) {
    setKeyword("");
    if (value !== id) onSelect?.(value);
    setId(value);
  }
  const sitePicker = useRef<HTMLSelectElement>(null);
  const directory = useDirectory();
  const all = directory.data?.sites ?? [];
  const visible = all.filter((s) =>
    (s.name + " " + s.id).toLowerCase().includes(keyword.trim().toLowerCase()),
  );
  const selected = id ? all.find((site) => site.id === id) : all[0];
  return (
    <div className="tvbox-channels">
      <div className="tvbox-toolbar station-directory">
        <input
          type="search"
          value={keyword}
          aria-label="查找站点"
          placeholder={`查找站点 · ${all.length}`}
          onChange={(event) => setKeyword(event.target.value)}
        />
        <select
          value={selected?.id || ""}
          ref={sitePicker}
          aria-label="选择浏览站点"
          onChange={(event) => {
            choose(event.target.value);
          }}
        >
          {!selected && <option value="">选择站点</option>}
          {selected && !visible.includes(selected) && (
            <option value={selected.id}>{selected.name}（当前）</option>
          )}
          {sources.map(([kind, label]) => {
            const rows = visible.filter((s) => s.kind === kind);
            return (
              rows.length > 0 && (
                <optgroup key={kind} label={label + " · " + rows.length}>
                  {rows.map((s) => (
                    <option value={s.id} key={s.id}>
                      {s.name}
                    </option>
                  ))}
                </optgroup>
              )
            );
          })}
        </select>
        <button
          className="ghost"
          disabled={directory.isFetching}
          onClick={() => {
            void directory.refetch();
            refresh(Date.now());
          }}
        >
          刷新站点
        </button>
        <a download="mdc-swipe.js" href={pluginUrl}>
          下载 HGhub 插件
        </a>
      </div>
      {keyword && (
        <div className="tvbox-categories station-terms">
          {visible.length
            ? visible.slice(0, 16).map((s) => (
                <button
                  key={s.id}
                  className="ghost"
                  onClick={() => {
                    choose(s.id);
                  }}
                >
                  {s.name}
                </button>
              ))
            : "没有匹配的站点"}
        </div>
      )}
      {directory.isLoading && <p role="status">正在读取站点…</p>}
      {directory.error && <p role="alert">{directory.error.message}</p>}
      {directory.data?.unavailable ? (
        <p className="muted">{directory.data.unavailable} 个站点或目录暂不可用</p>
      ) : null}
      {Object.entries(directory.data?.unsupported ?? {}).map(([site, names]) => (
        <p className="muted" key={site}>
          {site} 缺少必需能力 · {names.join("、")}
        </p>
      ))}
      {selected && directory.data?.stale?.includes(selected.id) && (
        <p role="status">新修订未通过检查，暂用上次可用的本地插件。</p>
      )}
      {selected && directory.data?.checks?.[selected.id] && (
        <details className="muted">
          <summary>查看插件调用记录</summary>
          <p>
            {Object.entries(directory.data.checks[selected.id]!)
              .map(([action, state]) =>
                [
                  { home: "首页", search: "搜索", detail: "详情", episodes: "续集", resolve: "解析" }[
                    action
                  ] ?? action,
                  { passed: "通过", failed: "失败", untested: "未测" }[state],
                ].join(" "),
              )
              .join(" · ")}
          </p>
        </details>
      )}
      {directory.data && !all.length && <p>暂无来源。请到「源管理」导入影视仓，或配置本地插件。</p>}
      {directory.data && id && !selected && <p role="status">所选站点已不可用，请重新选站。</p>}
      {selected && (
        <Channel
          onChoose={() => {
            const picker = sitePicker.current;
            picker?.scrollIntoView({ block: "center" });
            picker?.focus();
            try {
              picker?.showPicker?.();
            } catch {
              /* Focus remains available for keyboard selection. */
            }
          }}
          key={selected.id + revision}
          site={selected}
          onSwipe={onSwipe}
          revision={revision}
        />
      )}
    </div>
  );
}
