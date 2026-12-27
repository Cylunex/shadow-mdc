import { useInfiniteQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { api, appUrl, type ChannelCard } from "../api";
import { Icon } from "../components/Icon";
import { CoverImage } from "../components/CoverImage";
import { queryCatalog, type CatalogPage } from "../lib/catalogQuery";
import { queryClient } from "../query/client";
import { Grid, StationDetail, TvBoxSwipe, useDirectory } from "./TvBoxChannels";

type Target = "library" | "online" | "both";
type Search = { query: string; target: Target; site: string };
type Results = Awaited<ReturnType<typeof api.swipeFeed>>;
type RetryState = { pages: Results[]; busy?: boolean; error?: boolean };
type Props = {
  onWork?: (id: string) => void;
  initial?: string;
  initialSite?: string;
  alternative?: string;
  onBrowse?: () => void;
  onRankings?: () => void;
};

export function PanelDialog({
  children,
  close,
  label,
}: {
  children: ReactNode;
  close: () => void;
  label: string;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = dialog.current;
    el?.showModal();
    return () => el?.close();
  }, []);
  return (
    <dialog
      className="find-dialog"
      ref={dialog}
      onCancel={(e) => {
        e.preventDefault();
        close();
      }}
      aria-label={label}
    >
      <div className="find-dialog-bar">
        <button className="ghost" onClick={close}>
          <Icon name="prev" />
          {label}
        </button>
      </div>
      {children}
    </dialog>
  );
}

export function StationPanel({ start, close }: { start: ChannelCard; close: () => void }) {
  const [stack, setStack] = useState([start]);
  const item = stack.at(-1)!;
  const directory = useDirectory();
  const [term, setTerm] = useState("");
  const searchable = directory.data?.sites.some(
    (s) => s.id === item.site && s.capabilities.includes("search"),
  );
  const back = () => (stack.length > 1 ? setStack((rows) => rows.slice(0, -1)) : close());
  const returnToItem = () => setTerm("");
  return (
    <PanelDialog
      close={term ? returnToItem : back}
      label={term ? "返回详情" : stack.length > 1 ? "返回上一部" : "返回原列表"}
    >
      {term ? (
        <FindView initial={term} initialSite={item.site} />
      ) : (
        <div className="tvbox-view station-panel">
          <StationDetail
            key={item.site + item.ticket}
            card={item}
            name={item.siteName || item.site}
            back={back}
            open={(card) => setStack((rows) => [...rows, card])}
            explore={searchable ? setTerm : undefined}
          />
        </div>
      )}
    </PanelDialog>
  );
}

function Matches({ find, onWork }: { find: Search; onWork?: Props["onWork"] }) {
  const { query, site, target } = find;
  const [item, setItem] = useState<ChannelCard>();
  const [swipe, setSwipe] = useState(false);
  const [visibleSite, setVisibleSite] = useState("");
  const [retryState, setRetryState] = useState<Record<string, RetryState>>({});
  const [start] = useState(() => performance.now());
  const [firstHit, setFirstHit] = useState<number>();
  const [batchReady, setBatchReady] = useState<number>();
  const requests = useRef(new Map<string, AbortController>());
  useEffect(
    () => () => {
      for (const controller of requests.current.values()) controller.abort();
      requests.current.clear();
    },
    [],
  );
  const online = target !== "library";
  const directory = useDirectory(online);
  // Each submitted query has a separate Matches instance. Keep its original scope
  // even if the directory changes while a retry or a later page is in flight.
  const [scope, setScope] = useState(directory.data?.sites);
  useEffect(() => {
    if (!scope && directory.data) setScope(directory.data.sites);
  }, [directory.data, scope]);
  const searchable = (scope ?? []).filter((s) => s.capabilities.includes("search"));
  // [] means the legacy recommendation pool, so never use it for an explicit search.
  const sites = searchable.filter((s) => !site || s.id === site).map((s) => s.id);
  const local = useInfiniteQuery(
    {
      queryKey: ["find", "library", query],
      enabled: target !== "online",
      initialPageParam: null as string | null,
      getNextPageParam: (p: CatalogPage) => p.next_cursor,
      queryFn: ({ signal, pageParam }) =>
        queryCatalog<CatalogPage>("works/query", { q: query, cursor: pageParam, limit: 12 }, signal),
    },
    queryClient,
  );
  const remote = useInfiniteQuery(
    {
      queryKey: ["find", "online", query, sites],
      enabled: online && sites.length > 0 && sites.length <= 512,
      initialPageParam: null as string | null,
      getNextPageParam: (p: Awaited<ReturnType<typeof api.swipeFeed>>) => p.nextCursor,
      queryFn: ({ signal, pageParam }) =>
        api.swipeFeed(
          {
            query,
            sites,
            limit: 24,
            cursor: pageParam,
            progressive: true,
            retryPages: true,
          },
          signal,
        ),
      retry: false,
      refetchOnWindowFocus: false,
      gcTime: 0,
    },
    queryClient,
  );
  const works = local.data?.pages.flatMap((p) => p.items) ?? [];
  const pages = remote.data?.pages ?? [];
  const retries = pages.flatMap((page) => page.retries ?? []);
  const loaded = retries.flatMap((row) => retryState[row.cursor]?.pages ?? []);
  const cards = [
    ...new Map(
      [...pages, ...loaded]
        .flatMap((p) => p.items)
        .map((card) => [JSON.stringify([card.site, card.kind, card.id]), card]),
    ).values(),
  ];
  const failures = new Set(
    pages.flatMap(
      (page) => page.failures?.filter((name) => !page.retries?.some((row) => row.name === name)) ?? [],
    ),
  );
  const shown = visibleSite ? cards.filter((card) => card.site === visibleSite) : cards;
  const stationStates = new Map(
    [...pages, ...loaded].flatMap((page) => Object.entries(page.siteStates ?? {})),
  );
  const counts = new Map<string, number>();
  for (const card of cards) counts.set(card.site, (counts.get(card.site) ?? 0) + 1);
  for (const row of retries) {
    const state = retryState[row.cursor];
    if (state?.busy) stationStates.set(row.site, "waiting");
    else if (state?.error) stationStates.set(row.site, "failed");
  }
  const waiting = retries.some(
    (row) => retryState[row.cursor]?.busy || (row.stage === "waiting" && !retryState[row.cursor]),
  );
  useEffect(() => {
    const elapsed = Math.round(performance.now() - start);
    if (cards.length) setFirstHit((previous) => previous ?? elapsed);
    if (remote.isSuccess && !waiting) setBatchReady((previous) => previous ?? elapsed);
  }, [start, cards.length, remote.isSuccess, waiting]);
  async function retry(key: string, cursor: string) {
    if (requests.current.has(key)) return;
    const controller = new AbortController();
    requests.current.set(key, controller);
    const previous = retryState[key]?.pages ?? [];
    setRetryState((old) => ({ ...old, [key]: { pages: previous, busy: true } }));
    try {
      const result = await api.swipeFeed({ query, sites, cursor, limit: 24 }, controller.signal);
      if (!controller.signal.aborted) {
        setRetryState((old) => ({
          ...old,
          [key]: {
            pages: [...previous, result],
            error: Boolean(result.retries?.length),
          },
        }));
      }
    } catch {
      if (!controller.signal.aborted) {
        setRetryState((old) => ({ ...old, [key]: { pages: previous, error: true } }));
      }
    } finally {
      if (requests.current.get(key) === controller) requests.current.delete(key);
    }
  }
  useEffect(() => {
    for (const row of retries) {
      if (row.stage === "waiting" && !retryState[row.cursor]) void retry(row.cursor, row.cursor);
    }
  });
  return (
    <>
      {target !== "online" && (
        <section className="search-results">
          <h2>片库 {local.data && <span>{local.data.pages[0]?.total} 部</span>}</h2>
          {local.isLoading && <p role="status">正在查片库…</p>}
          {local.error && (
            <p role="alert">
              {local.error.message}{" "}
              <button className="ghost" onClick={() => void local.refetch()}>
                重试片库
              </button>
            </p>
          )}
          {local.isSuccess && !works.length && <p className="muted">片库里没有找到匹配作品。</p>}
          <ul className={target === "both" ? "tvbox-grid local-results" : "tvbox-grid"}>
            {works.map((w) => (
              <li key={w.id}>
                <button className="tvbox-film" onClick={() => onWork?.(w.id)}>
                  <div className="tvbox-poster">
                    {w.poster ? (
                      <CoverImage src={appUrl(w.poster)!} loading="lazy" />
                    ) : (
                      <Icon name="works" size={30} />
                    )}
                    <span className="tvbox-poster-note">{w.has_local_media ? "有文件" : "已建档"}</span>
                  </div>
                  <strong>{w.title || w.code}</strong>
                  <span className="muted">{[w.code, w.year].filter(Boolean).join(" · ")}</span>
                </button>
              </li>
            ))}
          </ul>
          {local.hasNextPage && (
            <button className="ghost" disabled={local.isFetching} onClick={() => void local.fetchNextPage()}>
              更多本库作品
            </button>
          )}
        </section>
      )}
      {online && (
        <section className="search-results">
          <div className="flow-actions">
            <h2>
              在线站点 <span>{sites.length} 站参与</span>
            </h2>
            {cards.length > 0 && (
              <button className="secondary" onClick={() => setSwipe(true)}>
                刷这组
              </button>
            )}
          </div>
          {directory.isLoading && <p role="status">正在读取站点…</p>}
          {directory.error && (
            <p role="alert">
              {directory.error.message}{" "}
              <button className="ghost" onClick={() => void directory.refetch()}>
                重新读取站点
              </button>
            </p>
          )}
          {scope && !sites.length && <p>没有可用的搜索站点，请更换范围或检查来源。</p>}
          {sites.length > 512 && <p>站点过多，请选择单站搜索。</p>}
          {remote.isLoading && <p role="status">正在跨站查找…</p>}
          {stationStates.size > 0 && (
            <details>
              <summary>站点进度 · {counts.size} 个站点返回影片</summary>
              <p className="muted">
                {firstHit != null && "首个有效结果 " + firstHit + " ms　"}
                {batchReady != null && "首批响应收齐 " + batchReady + " ms"}
              </p>
              {searchable.map((s) => {
                const state = stationStates.get(s.id);
                if (!state) return null;
                const label = {
                  queued: "等待下一批",
                  waiting: "查找中",
                  complete: "已完成",
                  more: "还有下一页",
                  failed: "请求失败",
                  stopped: "翻页停止",
                }[state];
                return (
                  <p className="muted" key={s.id}>
                    {s.name} · {label} · {counts.get(s.id) ?? 0} 部
                  </p>
                );
              })}
            </details>
          )}
          {remote.error && (
            <p role="alert">
              {remote.error.message}{" "}
              <button
                className="ghost"
                disabled={remote.isFetching}
                onClick={() =>
                  remote.isFetchNextPageError
                    ? void remote.fetchNextPage({ cancelRefetch: false })
                    : void remote.refetch()
                }
              >
                重试在线搜索
              </button>
            </p>
          )}
          {failures.size > 0 && <p className="muted">未返回结果的站点 · {[...failures].join("、")}</p>}
          {retries.map((row) => {
            const state = retryState[row.cursor];
            const last = state?.pages.at(-1);
            const cursor = last ? (last.retries?.[0]?.cursor ?? last.nextCursor) : row.cursor;
            return (
              <div key={row.cursor} className="flow-actions">
                <span>
                  {row.name} ·{" "}
                  {state?.busy
                    ? "查找中…"
                    : state?.error || !last
                      ? "暂时不可用"
                      : cursor
                        ? "已恢复"
                        : "已完成"}
                </span>
                {cursor && (
                  <button
                    className="ghost"
                    disabled={state?.busy}
                    onClick={() => void retry(row.cursor, cursor)}
                  >
                    {state?.error || !last ? "重试" : "继续查找"} {row.name}
                  </button>
                )}
              </div>
            );
          })}
          {[...pages, ...loaded]
            .flatMap((page) => page.stops ?? [])
            .map((stop) => (
              <p className="muted" key={stop.site}>
                {searchable.find((row) => row.id === stop.site)?.name ?? stop.site} ·{" "}
                {
                  {
                    cursor_cycle: "翻页游标重复",
                    no_new_items: "连续多页没有新结果",
                    page_limit: "达到翻页上限",
                    source_changed: "站点已变更",
                  }[stop.reason]
                }
                ，已停止翻页。
              </p>
            ))}
          {remote.isSuccess && !cards.length && !retries.length && !failures.size && (
            <p className="muted">本批站点没有找到影片。</p>
          )}
          {cards.length > 0 && sites.length > 1 && (
            <select
              aria-label="筛选已返回的结果"
              value={visibleSite}
              onChange={(event) => setVisibleSite(event.target.value)}
            >
              <option value="">全部结果（{cards.length}）</option>
              {searchable
                .filter((s) => cards.some((c) => c.site === s.id))
                .map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name}（{cards.filter((c) => c.site === s.id).length}）
                  </option>
                ))}
            </select>
          )}
          <Grid cards={shown} open={setItem} showSite />
          {remote.hasNextPage && (
            <button
              className="ghost"
              disabled={remote.isFetching}
              onClick={() => void remote.fetchNextPage({ cancelRefetch: false })}
            >
              {remote.isFetching ? "查找中…" : "继续查找"}
            </button>
          )}
          {item && <StationPanel start={item} close={() => setItem(undefined)} />}
          {swipe && <TvBoxSwipe filter={{ sites, query }} onExit={() => setSwipe(false)} />}
        </section>
      )}
    </>
  );
}

export function FindView({ onWork, initial, initialSite, alternative, onBrowse, onRankings }: Props) {
  const [input, setInput] = useState(initial?.slice(0, 160) ?? "");
  const [target, setTarget] = useState<Target>(initial ? "online" : "both");
  const [site, setSite] = useState(initialSite ?? "");
  const [find, setFind] = useState<Search | null>(() => (initial ? { query: input, target, site } : null));
  const [revision, setRevision] = useState(0);
  const directory = useDirectory(target !== "library");
  function submit(value: string) {
    const query = value.trim().slice(0, 160);
    if (!query) return;
    setInput(query);
    setFind({ query, target, site });
    setRevision((v) => v + 1);
  }
  return (
    <section className="flow-page tvbox-view">
      <header>
        <h1>{initial ? "在线找片" : "综合找片"}</h1>
      </header>
      <form
        className="flow-panel"
        onSubmit={(e) => {
          e.preventDefault();
          submit(input);
        }}
      >
        <div className="flow-actions find-controls">
          <input
            type="search"
            maxLength={160}
            value={input}
            aria-label="查找影片"
            placeholder="番号、片名或演员"
            onChange={(e) => setInput(e.target.value)}
          />
          {onWork && (
            <select
              aria-label="查找范围"
              value={target}
              onChange={(e) => setTarget(e.target.value as Target)}
            >
              <option value="both">片库与在线</option>
              <option value="library">仅片库</option>
              <option value="online">仅在线</option>
            </select>
          )}
          {target !== "library" && (
            <select aria-label="指定站点" value={site} onChange={(e) => setSite(e.target.value)}>
              <option value="">全部可搜索站点</option>
              {directory.data?.sites
                .filter((s) => s.capabilities.includes("search"))
                .map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name}
                  </option>
                ))}
            </select>
          )}
          <button disabled={!input.trim()}>
            <Icon name="search" size={16} /> 查找
          </button>
        </div>
        <div className="flow-actions">
          {initial &&
            alternative &&
            initial !== alternative &&
            [initial, alternative].map((q, i) => (
              <button type="button" key={i} className="ghost" onClick={() => submit(q)}>
                {i ? "按片名找" : "按番号找"}
              </button>
            ))}
          {target !== "library" && (
            <p>{initial ? "在线查找会使用所选站点搜索关键词。" : "提交后会将关键词发送到所选在线站点。"}</p>
          )}
        </div>
      </form>
      {find ? (
        <>
          <p className="muted">“{find.query}” 的查找结果</p>
          <Matches key={revision} find={find} onWork={onWork} />
        </>
      ) : (
        <div className="flow-columns discover-shortcuts">
          <button className="flow-panel" onClick={onBrowse}>
            <Icon name="tvbox" size={24} />
            <strong>按站点浏览</strong>
            <span>查看首页推荐、分类、筛选和图文</span>
          </button>
          <button className="flow-panel" onClick={onRankings}>
            <Icon name="rankings" size={24} />
            <strong>逛榜单</strong>
            <span>发现新作、加入想看或补入片库</span>
          </button>
        </div>
      )}
    </section>
  );
}
