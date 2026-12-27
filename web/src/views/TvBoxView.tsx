import { StationLibrary } from "./StationLibrary";
import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { appUrl } from "../api";
import type { PlayerSource } from "../components/InAppPlayer";
import { TvBoxPlayer } from "./TvBoxPlayer";
import { TvBoxSwipe } from "./TvBoxChannels";
import type { SwipeFilter } from "./SwipeSources";
import { TvBoxManage } from "./TvBoxManage";
import {
  mergeSearchPage,
  tvboxCardKey,
  tvboxItemPath,
  tvboxRequest,
  tvboxSearch,
  type TvBoxCard,
  type TvBoxDetail,
  type TvBoxEpisode,
  type TvBoxGroup,
  type TvBoxJob,
  type TvBoxPage,
  type TvBoxPlayback,
  type TvBoxPolicy,
  type TvBoxRetry,
  type TvBoxSite,
} from "./tvboxApi";

type History = { card: TvBoxCard; episode: TvBoxEpisode; at: number };
type Shelf = "browse" | "history" | "favorites";

function historyKey(card: TvBoxCard, episode: TvBoxEpisode) {
  return JSON.stringify([tvboxCardKey(card), episode.playlist_id || null, episode.id]);
}

function localList<T>(name: string): T[] {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(`shadow-mdc:tvbox:${name}`) || "[]");
    return Array.isArray(value) ? value.slice(0, 100) : [];
  } catch {
    return [];
  }
}

function saveList<T>(name: string, value: T[]) {
  try {
    localStorage.setItem(`shadow-mdc:tvbox:${name}`, JSON.stringify(value.slice(0, 100)));
  } catch {
    /* Playback remains available if storage is disabled. */
  }
}

function Poster({ card, priority = false }: { card: TvBoxCard; priority?: boolean }) {
  const [failed, setFailed] = useState(false);
  return (
    <div className="tvbox-poster">
      {card.image && !failed ? (
        <img
          src={appUrl(`/api/tvbox${tvboxItemPath(card)}/image`)!}
          alt=""
          loading={priority ? "eager" : "lazy"}
          fetchPriority={priority ? "high" : undefined}
          decoding="async"
          onError={() => setFailed(true)}
        />
      ) : (
        <span aria-hidden="true">▷</span>
      )}
      {card.remarks && <span className="tvbox-poster-note">{card.remarks}</span>}
    </div>
  );
}

function FilmGrid({
  cards,
  onSelect,
  subtitle,
}: {
  cards: TvBoxCard[];
  onSelect: (card: TvBoxCard) => void;
  subtitle: (card: TvBoxCard) => string | undefined;
}) {
  return (
    <ul className="tvbox-grid">
      {[...new Map(cards.map((card) => [tvboxCardKey(card), card])).values()].map((card, index) => (
        <li key={tvboxCardKey(card)}>
          <button className="tvbox-film" onClick={() => onSelect(card)}>
            <Poster key={tvboxCardKey(card)} card={card} priority={index < 3} />
            <strong>{card.title}</strong>
            <span className="muted">{[card.year, subtitle(card)].filter(Boolean).join(" · ")}</span>
          </button>
        </li>
      ))}
    </ul>
  );
}

function RetrySite({
  failure,
  group,
  queryKey,
  busy,
}: {
  failure: TvBoxRetry;
  group?: string;
  queryKey: readonly unknown[];
  busy: boolean;
}) {
  const cache = useQueryClient();
  const running = useRef(false);
  const retry = useMutation({
    mutationFn: () =>
      tvboxRequest<TvBoxPage>("/search/retry", "POST", { token: failure.token, group_id: group }),
    onSettled: () => {
      running.current = false;
    },
    onSuccess: (result) => {
      cache.setQueryData<TvBoxPage>(queryKey, (previous) => {
        if (!previous?.retries?.some((row) => row.token === failure.token)) return previous;
        if (result.sources?.length) return mergeSearchPage(previous, result);
        const retries = previous.retries
          .filter((row) => row.token !== failure.token)
          .concat(result.retries ?? []);
        return {
          items: previous.items.concat(result.items),
          next_page: previous.next_page ?? result.next_page,
          failures: retries.map((row) => row.name),
          retries,
        };
      });
    },
  });
  return (
    <span>
      <button
        className="ghost"
        disabled={busy || retry.isPending}
        onClick={() => {
          if (running.current) return;
          running.current = true;
          retry.mutate();
        }}
      >
        {retry.isPending ? "正在重试" : "重试"} {failure.name}
      </button>
      {retry.error && <span role="alert">{retry.error.message}</span>}
    </span>
  );
}

function TvBoxWatch({
  card,
  history,
  revision,
  explicitHistory,
  favorite,
  onFavorite,
  onBack,
  onPlay,
  onTerm,
}: {
  card: TvBoxCard;
  history?: History;
  favorite: boolean;
  revision: string;
  explicitHistory: boolean;
  onTerm: (term: string) => void;
  onFavorite: () => void;
  onBack: () => void;
  onPlay: (episode: TvBoxEpisode) => void;
}) {
  const path = tvboxItemPath(card);
  const detail = useQuery({
    queryKey: ["tvbox", "detail", path, revision],
    queryFn: ({ signal }) => tvboxRequest<TvBoxDetail>(path, "GET", undefined, signal),
  });
  async function resolve(
    episode: TvBoxEpisode,
    signal: AbortSignal,
    refresh?: boolean,
    policy?: TvBoxPolicy,
  ) {
    const stream = await tvboxRequest<TvBoxPlayback>(
      path + "/watch",
      "POST",
      {
        episode_id: episode.id,
        playlist_id: episode.playlist_id,
        policy: refresh ? "locked" : policy,
      },
      signal,
    );
    const chosen = detail.data?.episodes.find((row) => row.id === stream.chosen?.id);
    if (
      stream.chosen &&
      (!chosen || (stream.chosen.playlist_id && chosen.playlist_id !== stream.chosen.playlist_id))
    ) {
      throw new Error("播放列表已变化，请重新读取分集");
    }
    if (
      (stream.requested_episode_id && stream.requested_episode_id !== episode.id) ||
      (stream.actual_source_id && chosen && stream.actual_source_id !== chosen.id)
    ) {
      throw new Error("播放信息与所选分集不一致，请重新读取");
    }
    const source: PlayerSource = {
      url: appUrl(stream.url)!,
      mime_type: stream.mime_type,
      label: chosen ? chosen.line || chosen.title : "实际线路未确认",
      source_id: chosen?.id,
      version_id: chosen?.id,
      kind: "vod",
      playable_in_app: true,
      skip_proxy: true,
    };
    return { sources: [source], chosen };
  }

  return (
    <TvBoxPlayer
      title={detail.data?.title || card.title}
      subtitle={[card.year, card.remarks].filter(Boolean).join(" · ")}
      poster={<Poster card={card} />}
      playbackKey={`tvbox:${tvboxCardKey(card)}`}
      episodes={detail.data?.episodes ?? []}
      savedId={history?.episode.id}
      savedPlaylist={history?.episode.playlist_id}
      savedAt={history?.at}
      explicitHistory={explicitHistory}
      loading={detail.isFetching}
      problem={detail.error}
      retry={() => void detail.refetch()}
      resolve={resolve}
      favorite={favorite}
      onFavorite={onFavorite}
      onBack={onBack}
      onPlay={onPlay}
    >
      {detail.data?.truncated && <p role="status">已达到目录读取上限，部分线路或分集未列出。</p>}
      <StationLibrary
        card={{ site: "tvbox:" + card.site_id, ticket: card.id }}
        title={detail.data?.title || card.title}
      />
      {(
        [
          ["演员", detail.data?.actors],
          ["导演", detail.data?.director],
          ["标签", detail.data?.tags],
        ] as const
      ).map(
        ([label, value]) =>
          value && (
            <div className="tvbox-categories station-terms" key={label}>
              <strong>{label}</strong>
              {[
                ...new Set(
                  value
                    .split(/[,，、/|;；]/)
                    .map((word) => word.trim())
                    .filter(Boolean),
                ),
              ]
                .slice(0, 32)
                .map((term) => (
                  <button className="ghost" key={term} onClick={() => onTerm(term)}>
                    {term}
                  </button>
                ))}
            </div>
          ),
      )}
      {detail.data?.overview && <p className="tvbox-overview">{detail.data.overview}</p>}
    </TvBoxPlayer>
  );
}

export function TvBoxView({
  section,
  manage,
  browse,
}: {
  browse?: () => void;
  section?: "imports" | "publish";
  manage?: () => void;
}) {
  const [swipe, setSwipe] = useState<SwipeFilter>();
  const cache = useQueryClient();
  const [url, setUrl] = useState("");
  const [file, setFile] = useState<File>();
  const [allowHttp, setAllowHttp] = useState(false);
  const [jobId, setJobId] = useState("");
  const [group, setGroup] = useState("");
  const [siteId, setSiteId] = useState("");
  const [category, setCategory] = useState("");
  const [input, setInput] = useState("");
  const [query, setQuery] = useState("");
  const [searchRun, setSearchRun] = useState(0);
  const [resultSite, setResultSite] = useState("");
  const [page, setPage] = useState(1);
  const [card, setCard] = useState<TvBoxCard>();
  const [shelf, setShelf] = useState<Shelf>("browse");
  const management = Boolean(section);
  const [history, setHistory] = useState<History[]>(() => localList("history"));
  const [selectedHistory, setSelectedHistory] = useState<History>();
  const [favorites, setFavorites] = useState<TvBoxCard[]>(() => localList("favorites"));
  const job = useQuery({
    queryKey: ["tvbox", "import", jobId],
    queryFn: ({ signal }) => tvboxRequest<TvBoxJob>(`/imports/${jobId}`, "GET", undefined, signal),
    enabled: Boolean(jobId),
    retry: false,
    refetchInterval: (state) => (state.state.data?.result || state.state.error ? false : 900),
  });
  const importing = Boolean(jobId && !job.data?.result && !job.error);
  const completed = job.data?.result;
  useEffect(() => {
    if (completed) void cache.invalidateQueries({ queryKey: ["tvbox"] });
  }, [cache, completed]);
  const sites = useQuery({
    queryKey: ["tvbox", "sites"],
    queryFn: async ({ signal }) =>
      (await tvboxRequest<{ items: TvBoxSite[] }>("/sites", "GET", undefined, signal)).items,
    refetchInterval: importing ? 1000 : false,
  });
  const groups = useQuery({
    queryKey: ["tvbox", "groups"],
    enabled: section !== "imports",
    queryFn: async ({ signal }) =>
      (await tvboxRequest<{ items: TvBoxGroup[] }>("/groups", "GET", undefined, signal)).items,
  });
  const active = (sites.data ?? []).filter((site) => site.enabled && !site.hidden && site.active_revision);
  const visible = new Set(active.map((site) => site.id));
  const visibleHistory = history.filter((entry) => visible.has(entry.card.site_id));
  const visibleFavorites = favorites.filter((entry) => visible.has(entry.site_id));
  const groupRow = groups.data?.find((row) => row.id === group);
  const available = groupRow
    ? groupRow.site_ids.flatMap((id) => active.filter((site) => site.id === id))
    : group
      ? []
      : active;
  const searchable = available.filter((site) => site.searchable !== false);
  const effectiveSite = available.some((site) => site.id === siteId) ? siteId : (available[0]?.id ?? "");
  const activeRevision = available.find((site) => site.id === effectiveSite)?.active_revision;
  const categories = useQuery({
    queryKey: ["tvbox", "categories", effectiveSite, activeRevision],
    queryFn: async ({ signal }) =>
      (
        await tvboxRequest<{ items: { id: string; name: string }[] }>(
          `/sites/${effectiveSite}/categories`,
          "GET",
          undefined,
          signal,
        )
      ).items,
    enabled: !management && Boolean(effectiveSite) && !query && shelf === "browse" && !card,
  });
  const itemsKey = query
    ? [
        "tvbox",
        "search",
        group,
        query,
        searchRun,
        page,
        searchable.map((site) => [site.id, site.active_revision]),
      ]
    : ["tvbox", "items", effectiveSite, activeRevision, category, group, page];
  const items = useQuery({
    queryKey: itemsKey,
    enabled:
      !management &&
      Boolean(effectiveSite) &&
      (!query || searchable.length > 0) &&
      shelf === "browse" &&
      !card,
    staleTime: query ? 60_000 : 0,
    retry: false,
    refetchOnWindowFocus: false,
    queryFn: ({ signal }) => {
      const params = new URLSearchParams({ page: String(page) });
      if (query) {
        params.set("q", query);
        if (groupRow) params.set("group_id", groupRow.id);
        return tvboxSearch(params, signal, (update) => {
          if (!signal.aborted) cache.setQueryData<TvBoxPage>(itemsKey, update);
        });
      }
      if (category) params.set("category", category);
      return tvboxRequest<TvBoxPage>(`/sites/${effectiveSite}/items?${params}`, "GET", undefined, signal);
    },
  });
  const sources = items.data?.sources ?? [];
  const filterSite = resultSite && sources.some((row) => row.site_id === resultSite) ? resultSite : "";
  const displayed = (items.data?.items ?? []).filter((row) => !filterSite || row.site_id === filterSite);
  function submit(term: string) {
    setQuery(term.trim());
    setSearchRun((previous) => previous + 1);
    setResultSite("");
    setPage(1);
    setShelf("browse");
  }
  const upload = useMutation({
    mutationFn: async () => {
      if (file && (/\.(tgz|tar\.gz)$/i.test(file.name) || file.size > 2 * 1024 * 1024)) {
        const body = new FormData();
        body.append("file", file);
        body.append("allow_http", String(allowHttp));
        return tvboxRequest<TvBoxJob>("/imports/relay", "POST", body);
      }
      const source = file ? { content: await file.text() } : { url: url.trim() };
      return tvboxRequest<TvBoxJob>("/imports", "POST", { ...source, allow_http: allowHttp });
    },
    onSuccess: async (value) => {
      setJobId(value.id);
      await cache.invalidateQueries({ queryKey: ["tvbox", "import", value.id] });
    },
  });
  const retry = useMutation({
    mutationFn: (site: TvBoxSite) => tvboxRequest(`/sites/${site.id}/refresh`, "POST"),
    onSuccess: () => cache.invalidateQueries({ queryKey: ["tvbox"] }),
  });
  function record(film: TvBoxCard, episode: TvBoxEpisode) {
    setHistory((rows) => {
      const next = [
        { card: film, episode, at: Date.now() },
        ...rows.filter((entry) => historyKey(entry.card, entry.episode) !== historyKey(film, episode)),
      ].slice(0, 100);
      saveList("history", next);
      return next;
    });
  }
  function toggleFavorite(film: TvBoxCard) {
    setFavorites((rows) => {
      const key = tvboxCardKey(film);
      const next = rows.some((row) => tvboxCardKey(row) === key)
        ? rows.filter((row) => tvboxCardKey(row) !== key)
        : [film, ...rows].slice(0, 100);
      saveList("favorites", next);
      return next;
    });
  }
  function closeCard() {
    setCard(undefined);
    setSelectedHistory(undefined);
  }
  const revision = active.find((site) => site.id === card?.site_id)?.active_revision;
  if (card && !revision)
    return (
      <div className="tvbox-view">
        <p role="alert">该站点已不可用，请重新选择。</p>
        <button type="button" className="ghost" onClick={closeCard}>
          ‹ 返回目录
        </button>
      </div>
    );
  if (card && revision)
    return (
      <div className="tvbox-view">
        <TvBoxWatch
          key={tvboxCardKey(card) + revision}
          card={card}
          revision={revision}
          explicitHistory={!!selectedHistory}
          favorite={favorites.some((entry) => tvboxCardKey(entry) === tvboxCardKey(card))}
          history={
            selectedHistory ?? history.find((entry) => tvboxCardKey(entry.card) === tvboxCardKey(card))
          }
          onTerm={(term) => {
            closeCard();
            setInput(term);
            submit(term);
          }}
          onFavorite={() => toggleFavorite(card)}
          onPlay={(episode) => {
            setSelectedHistory(undefined);
            record(card, episode);
          }}
          onBack={closeCard}
        />
      </div>
    );

  return (
    <section className="tvbox-view">
      <header className="tvbox-header">
        <h1>{section === "imports" ? "导入与检测" : section === "publish" ? "分组与发布" : "影视仓"}</h1>
        {browse && (
          <button type="button" className="ghost" onClick={browse}>
            浏览影视仓
          </button>
        )}
        {manage && (
          <button type="button" className="ghost" onClick={manage}>
            管理来源
          </button>
        )}
      </header>
      {section === "imports" && (
        <div className="tvbox-surface">
          <h2>导入传统影视仓</h2>
          <form
            className="tvbox-form"
            onSubmit={(event) => {
              event.preventDefault();
              upload.mutate();
            }}
          >
            <label>
              配置地址
              <input
                type="url"
                value={url}
                onChange={(event) => setUrl(event.target.value)}
                disabled={Boolean(file)}
              />
            </label>
            <label>
              或选择配置 / Relay 导出包
              <input
                type="file"
                accept=".json,.jsonc,.txt,.tar.gz,.tgz"
                onChange={(event) => setFile(event.target.files?.[0])}
              />
            </label>
            <label>
              <input
                type="checkbox"
                checked={allowHttp}
                onChange={(event) => setAllowHttp(event.target.checked)}
              />
              允许 HTTP
            </label>
            <button disabled={importing || upload.isPending || (!file && !url.trim())}>导入并测试</button>
          </form>
          <details>
            <summary>接入 HGhub 插件和原刷流站点</summary>
            <p>
              HGhub 站点使用本地适配模块，需在服务端配置并启用。此处的文件导入仅支持影视仓配置和 Relay
              导出包。
            </p>
            <p>原刷流站点沿用刷流服务的启用列表。配置更新后，在「来源目录」刷新即可检查各站点能力。</p>
          </details>
        </div>
      )}
      {(importing || upload.isPending) && <p role="status">正在测试，完成后更新站点目录</p>}
      {completed && (
        <p role="status">
          {completed.discovered != null && `发现 ${completed.discovered} 个站点 · `}
          {completed.sites.filter((site) => !site.failure).length} 个站点通过测试
          {completed.skipped > 0 && ` · 跳过 ${completed.skipped} 项`}
          {!!completed.withdrawn?.length && ` · 撤回 ${completed.withdrawn.length} 站`}
          {!!completed.retained_shared?.length && ` · 保留 ${completed.retained_shared.length} 个共享站点`}
          {completed.status === "empty" && " · 清单明确为空，已撤回此仓独占站点"}
        </p>
      )}
      {completed?.migrated?.sources ? (
        <p role="status">
          已迁移 {completed.migrated.sources} 个 Relay 源包，保留 {completed.migrated.revisions ?? 0} 个修订
        </p>
      ) : null}
      {completed?.warnings.map((warning, index) => (
        <p key={index}>{warning}</p>
      ))}
      {completed && (
        <ul className="tvbox-manage-list">
          {completed.sites
            .map((result) => sites.data?.find((site) => site.id === result.id) ?? result)
            .filter((site) => site.failure && !site.withdrawn)
            .map((site) => (
              <li key={site.id}>
                <span>
                  {site.name} · {site.failure}
                </span>
                <button
                  type="button"
                  className="ghost"
                  disabled={retry.isPending}
                  onClick={() => retry.mutate(site)}
                >
                  重试
                </button>
              </li>
            ))}
        </ul>
      )}
      {(
        [
          [sites, "站点"],
          [groups, "仓库"],
          [categories, "分类"],
          [items, "影片"],
        ] as const
      ).map(
        ([resource, label]) =>
          resource.isError &&
          resource.isEnabled && (
            <p role="alert" className="tvbox-error" key={label}>
              {resource.error.message}{" "}
              <button
                type="button"
                className="ghost"
                disabled={resource.isFetching}
                onClick={() => void resource.refetch()}
              >
                重试{label}
              </button>
            </p>
          ),
      )}
      {[upload.error, job.error, retry.error].filter(Boolean).map((problem, index) => (
        <p role="alert" className="tvbox-error" key={index}>
          {problem?.message}
        </p>
      ))}
      {manage && sites.isSuccess && !active.length && (
        <div className="flow-panel">
          <h2>暂无可用的传统仓库</h2>
          <p>导入单仓、多仓或 CMS 地址，在这里按仓库浏览、搜索和继续观看。</p>
          <div>
            <button onClick={manage}>导入仓库</button>
          </div>
        </div>
      )}
      {section && (
        <TvBoxManage
          section={section}
          sites={sites.data ?? []}
          groups={groups.data ?? []}
          onImport={setJobId}
          allowHttp={allowHttp}
        />
      )}
      {sites.isPending && <p role="status">正在读取影视站点…</p>}
      {swipe && <TvBoxSwipe filter={swipe} onExit={() => setSwipe(undefined)} />}
      {active.length > 0 && !management && (
        <>
          <div className="tvbox-toolbar">
            <div className="tvbox-actions" aria-label="影视目录">
              {(["browse", "history", "favorites"] as const).map((value) => (
                <button
                  type="button"
                  className="ghost"
                  aria-pressed={value === shelf}
                  key={value}
                  onClick={() => setShelf(value)}
                >
                  {{ browse: "浏览", history: "继续观看", favorites: "收藏" }[value]}
                </button>
              ))}
            </div>
            <form
              className="tvbox-search"
              onSubmit={(event) => {
                event.preventDefault();
                submit(input);
              }}
            >
              <input
                value={input}
                maxLength={200}
                placeholder="搜电影、电视剧"
                aria-label="搜索影视"
                onChange={(event) => setInput(event.target.value)}
              />
              <button>搜索</button>
              {query && (
                <button
                  type="button"
                  className="ghost"
                  onClick={() => {
                    setInput("");
                    submit("");
                  }}
                >
                  清除
                </button>
              )}
            </form>
          </div>
          {shelf === "browse" ? (
            <>
              <div className="tvbox-filters">
                {(groups.data?.length ?? 0) > 0 && (
                  <label>
                    仓库{" "}
                    <select
                      value={group}
                      onChange={(event) => {
                        setGroup(event.target.value);
                        setSiteId("");
                        setCategory("");
                        setPage(1);
                        setResultSite("");
                      }}
                    >
                      <option value="">全部仓库</option>
                      {groups.data?.map((row) => (
                        <option key={row.id} value={row.id}>
                          {row.name}
                        </option>
                      ))}
                    </select>
                  </label>
                )}
                {!query && available.length > 0 && (
                  <label>
                    站点{" "}
                    <select
                      value={effectiveSite}
                      onChange={(event) => {
                        setSiteId(event.target.value);
                        setCategory("");
                        setPage(1);
                      }}
                    >
                      {available.map((site) => (
                        <option key={site.id} value={site.id}>
                          {site.name}
                        </option>
                      ))}
                    </select>
                  </label>
                )}
                {effectiveSite &&
                  (!query || (query.length <= 160 && searchable.length > 0 && searchable.length <= 512)) && (
                    <button
                      type="button"
                      className="ghost"
                      onClick={() =>
                        setSwipe({
                          sites: query
                            ? searchable.map((site) => "tvbox:" + site.id)
                            : ["tvbox:" + effectiveSite],
                          query,
                          category: (!query && category) || undefined,
                        })
                      }
                    >
                      刷这组
                    </button>
                  )}
              </div>
              {!query && categories.data && (
                <div className="tvbox-categories" aria-label="影视分类">
                  {[{ id: "", name: "最近更新" }, ...categories.data].map((row) => (
                    <button
                      className="ghost"
                      key={row.id}
                      aria-pressed={category === row.id}
                      onClick={() => {
                        setCategory(row.id);
                        setPage(1);
                      }}
                    >
                      {row.name}
                    </button>
                  ))}
                </div>
              )}
              {items.isFetching && (
                <p role="status">
                  {sources.length
                    ? `已返回 ${sources.filter((row) => row.state !== "pending").length} / ${sources.length} 站`
                    : "正在读取影片…"}
                </p>
              )}
              {available.length === 0 && <p>这个仓库暂无可用站点。</p>}
              {query && available.length > 0 && !searchable.length && <p>所选站点仅支持浏览。</p>}
              {query && !!sources.length && (
                <div className="tvbox-categories" aria-label="筛选已返回的站点">
                  <button className="ghost" aria-pressed={!filterSite} onClick={() => setResultSite("")}>
                    全部 · {items.data?.items.length ?? 0}
                  </button>
                  {sources.map((source) => (
                    <button
                      key={source.site_id}
                      className="ghost"
                      title={source.reason}
                      aria-pressed={filterSite === source.site_id}
                      onClick={() => setResultSite(source.site_id)}
                    >
                      {source.name} ·{" "}
                      {source.state === "pending"
                        ? "查询中"
                        : source.state === "failed"
                          ? "失败"
                          : source.count}
                    </button>
                  ))}
                </div>
              )}
              {!!items.data?.failures.length && (
                <div className="tvbox-actions">
                  <span className="muted">
                    {sources.length > 0 && sources.every((row) => row.state === "failed")
                      ? "全部站点查询失败"
                      : "未能获取结果"}{" "}
                    · {items.data.failures.join("、")}
                  </span>
                  {items.data.retries?.map((failure) => (
                    <RetrySite
                      key={failure.token}
                      busy={
                        items.isFetching || (!items.isError && sources.some((row) => row.state === "pending"))
                      }
                      group={groupRow?.id}
                      queryKey={itemsKey}
                      failure={failure}
                    />
                  ))}
                </div>
              )}
              {filterSite && sources.find((row) => row.site_id === filterSite)?.reason && (
                <p role="alert">{sources.find((row) => row.site_id === filterSite)?.reason}</p>
              )}
              {items.data &&
                !items.isFetching &&
                !items.isError &&
                !displayed.length &&
                (!items.data.failures.length ||
                  sources.some((row) => row.site_id === filterSite && row.state === "complete")) && (
                  <p>{items.data.next_page ? "本页暂无新增影片，可继续翻页" : "没有找到影片"}</p>
                )}
              <FilmGrid
                cards={displayed}
                onSelect={setCard}
                subtitle={(film) =>
                  query ? active.find((site) => site.id === film.site_id)?.name : undefined
                }
              />
              {items.data && (
                <div className="tvbox-actions tvbox-pages">
                  <button
                    className="ghost"
                    disabled={items.isFetching || page <= 1}
                    onClick={() => setPage(page - 1)}
                  >
                    上一页
                  </button>
                  <span>第 {page} 页</span>
                  <button
                    className="ghost"
                    disabled={items.isFetching || !items.data.next_page}
                    onClick={() => {
                      if (items.data.next_page) setPage(items.data.next_page);
                    }}
                  >
                    下一页
                  </button>
                </div>
              )}
            </>
          ) : (
            <>
              {shelf === "history" ? (
                <ul className="tvbox-grid">
                  {visibleHistory.map((entry) => (
                    <li key={historyKey(entry.card, entry.episode)}>
                      <button
                        className="tvbox-film"
                        onClick={() => {
                          setSelectedHistory(entry);
                          setCard(entry.card);
                        }}
                      >
                        <Poster card={entry.card} />
                        <strong>{entry.card.title}</strong>
                        <span className="muted">
                          {[entry.episode.line, entry.episode.title].filter(Boolean).join(" · ")}
                        </span>
                      </button>
                    </li>
                  ))}
                </ul>
              ) : (
                <FilmGrid cards={visibleFavorites} onSelect={setCard} subtitle={() => undefined} />
              )}
              {(shelf === "history" ? visibleHistory : visibleFavorites).length === 0 && (
                <p>{shelf === "history" ? "暂无观看记录" : "暂无收藏"}</p>
              )}
            </>
          )}
        </>
      )}
    </section>
  );
}
