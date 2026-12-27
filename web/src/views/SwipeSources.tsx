import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { Icon } from "../components/Icon";
import pluginUrl from "../plugins/mdc-swipe.js?url";
import { playbackMetrics } from "../lib/playbackMetrics";

export type SwipeFilter = {
  sites: string[];
  query: string;
  category?: string;
  section?: string;
  sort?: string;
  filters?: Record<string, string[]>;
};
type Directory = Awaited<ReturnType<typeof api.swipeSites>>;
function describeChecks(checks: Record<string, "passed" | "failed" | "untested">) {
  const titles: Record<string, string> = {
    home: "首页",
    search: "搜索",
    detail: "详情",
    episodes: "分集",
    resolve: "解析",
  };
  return Object.entries(checks)
    .map(
      ([stage, state]) =>
        (titles[stage] ?? stage) + " " + { passed: "通过", failed: "失败", untested: "未测" }[state],
    )
    .join(" · ");
}
const groups = [
  ["hpp", "HGhub 插件"],
  ["tube", "刷流站点"],
  ["tvbox", "影视仓"],
] as const;
const savedKey = "shadow-mdc:swipe:sources";

export function initialSwipeFilter(): SwipeFilter {
  try {
    const ids: unknown = JSON.parse(localStorage.getItem(savedKey) || "[]");
    if (Array.isArray(ids) && ids.every((id) => typeof id === "string" && /^(tube|hpp|tvbox):/.test(id))) {
      return { sites: ids, query: "" };
    }
  } catch {
    /* Local preferences are optional. */
  }
  return { sites: [], query: "" };
}

export function SwipeSources({
  value,
  onApply,
  onClose,
  mixed,
}: {
  mixed?: boolean;
  value: SwipeFilter;
  onApply: (next: SwipeFilter) => void;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [selected, select] = useState(value.sites);
  const [query, setQuery] = useState(value.query);
  const [filter, setFilter] = useState("");
  const [directory, setDirectory] = useState<Directory>();
  const [error, setError] = useState("");
  const [category, setCategory] = useState(value.category);
  const [categories, setCategories] = useState<{ id: string; label: string }[]>();
  const [categoryError, setCategoryError] = useState(false);
  const [reload, setReload] = useState(0);
  const sites = directory?.sites ?? [];
  const metrics = playbackMetrics();
  const chosen = sites.filter((site) => selected.includes(site.id));
  const single = selected.length === 1 ? chosen[0] : undefined;
  const categorySite = !query.trim() && single?.capabilities.includes("catalog") ? single.id : undefined;
  const unknown = selected.length - chosen.length;
  const unsupported = chosen.some((site) =>
    query.trim()
      ? !site.capabilities.includes("search")
      : !category && !site.capabilities.some((cap) => cap === "feed" || cap === "home"),
  );
  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => element?.close();
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    setError("");
    void api
      .swipeSites(controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setDirectory(data);
      })
      .catch(() => {
        if (!controller.signal.aborted) setError("暂时无法获取站点");
      });
    return () => controller.abort();
  }, [reload]);
  useEffect(() => {
    setCategories(undefined);
    setCategoryError(false);
    if (!categorySite) return;
    const controller = new AbortController();
    void api
      .swipeCategories(categorySite, controller.signal)
      .then((rows) => {
        if (controller.signal.aborted) return;
        setCategories(
          rows.flatMap((row) => [
            row,
            ...(row.children ?? []).map((child) => ({
              id: child.id,
              label: `${row.label} / ${child.label}`,
            })),
          ]),
        );
        setCategory((prev) =>
          rows.some((row) => row.id === prev || row.children?.some((c) => c.id === prev)) ? prev : undefined,
        );
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setCategoryError(true);
        setCategory(undefined);
      });
    return () => controller.abort();
  }, [categorySite, reload]);
  function changeSelection(next: string[]) {
    select(next);
    setCategory(undefined);
  }
  const blocked = selected.length > 512 || unsupported || !!unknown || Boolean(category && !categories);
  return (
    <dialog
      ref={dialog}
      aria-label="刷流来源"
      className="swipe-source-sheet"
      onCancel={onClose}
      onClick={(event) => {
        if (event.target === dialog.current) onClose();
      }}
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (blocked) return;
          try {
            const reusable = selected.filter((id) =>
              chosen
                .find((site) => site.id === id)
                ?.capabilities.some((cap) => cap === "feed" || cap === "home"),
            );
            localStorage.setItem(savedKey, JSON.stringify(reusable));
          } catch {
            /* Still apply for this visit. */
          }
          onApply({ sites: selected, category, query: query.trim() });
        }}
      >
        <header>
          <h2>刷流来源</h2>
          <button
            type="button"
            className="ghost"
            onClick={() => setReload((n) => n + 1)}
            aria-label="重新读取站点"
          >
            <Icon name="refresh" />
          </button>
          <button type="button" className="ghost" aria-label="关闭选源" onClick={onClose}>
            <Icon name="close" />
          </button>
        </header>
        <label className="swipe-source-input">
          <Icon name="search" />
          <input
            aria-label="搜索影片"
            placeholder="搜索影片，留空浏览推荐"
            type="search"
            maxLength={160}
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setCategory(undefined);
            }}
          />
        </label>
        <div className="swipe-source-tools">
          <button
            type="button"
            className="ghost"
            aria-pressed={!selected.length}
            onClick={() => changeSelection([])}
          >
            {mixed ? "全部可用站点" : "默认混刷"}
          </button>
          <input
            type="search"
            aria-label="筛选站点"
            placeholder={`查找站点 · ${sites.length}`}
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          />
        </div>
        {categorySite && (
          <label className="swipe-source-category">
            分类
            <select
              aria-label="站点分类"
              value={category ?? ""}
              onChange={(e) => setCategory(e.target.value || undefined)}
            >
              <option value="">
                {categoryError ? "分类不可用" : categories ? "全部分类" : "读取分类中…"}
              </option>
              {categories?.map((row) => (
                <option value={row.id} key={row.id}>
                  {row.label}
                </option>
              ))}
            </select>
          </label>
        )}
        <div className="swipe-source-groups">
          {metrics.attempts > 0 && (
            <details>
              <summary>本页已结束的自动播放 · 最近 {metrics.attempts} 次</summary>
              {metrics.frames > 0 && (
                <p>
                  加载至首帧 · {metrics.frames} 次可测 · P50 {metrics.p50} ms · P95 {metrics.p95} ms
                </p>
              )}
              <p>
                播放中卡顿 {metrics.stalls} 次 · 媒体错误 {metrics.failed} 次 · 出画前离开 {metrics.left} 次
              </p>
            </details>
          )}
          {error ? <p role="alert">{error}</p> : !directory && <p role="status">正在读取站点…</p>}
          {directory?.unavailable ? <p role="status">{directory.unavailable} 个来源或目录暂不可用</p> : null}
          {directory?.reads && Object.keys(directory.reads).length > 0 && (
            <details>
              <summary>本次服务启动后的刷流与搜索统计</summary>
              {Object.entries(directory.reads).map(([site, row]) => (
                <p key={site}>
                  {sites.find((s) => s.id === site)?.name ?? site} · {row.pages} 页 · {row.empty} 空页 ·{" "}
                  {row.failed} 失败
                  {row.cancelled != null && " · " + row.cancelled + " 取消"}
                  {" · 平均 "}
                  {Math.round(row.elapsedMs / Math.max(1, row.pages))} ms
                </p>
              ))}
            </details>
          )}
          {Object.entries(directory?.unsupported ?? {}).map(([site, missing]) => (
            <p key={site} role="status">
              {site} 缺少必需能力 · {missing.join("、")}
            </p>
          ))}
          {directory?.checks && Object.keys(directory.checks).length > 0 && (
            <details>
              <summary>插件各阶段状态</summary>
              {Object.entries(directory.checks).map(([site, checks]) => (
                <p key={site}>
                  <strong>{sites.find((s) => s.id === site)?.name ?? site}</strong>
                  {" · 来源 "}
                  {sites.find((s) => s.id === site)?.sourceId ?? "本地"}
                  {" · "}
                  {site}
                  {directory.stale?.includes(site) && " · 新修订不可用，沿用上一版"}
                  <br />
                  {describeChecks(checks)}
                  {directory.rejectedChecks?.[site] && (
                    <>
                      <br />
                      未启用修订 · {describeChecks(directory.rejectedChecks[site])}
                    </>
                  )}
                </p>
              ))}
            </details>
          )}
          {groups.map(([kind, title]) => {
            const matches = sites.filter(
              (s) =>
                s.kind === kind && (s.name + " " + s.id).toLowerCase().includes(filter.trim().toLowerCase()),
            );
            if (!matches.length && (kind !== "hpp" || filter)) return null;
            const all = matches.every((s) => selected.includes(s.id));
            return (
              <section key={kind}>
                <h3>
                  {title} <span>{matches.length}</span>
                  {matches.length > 0 && (
                    <button
                      type="button"
                      className="ghost"
                      onClick={() =>
                        changeSelection(
                          all
                            ? selected.filter((id) => !matches.some((s) => s.id === id))
                            : [...new Set([...selected, ...matches.map((s) => s.id)])],
                        )
                      }
                    >
                      {all ? "取消全选" : "全选"}
                    </button>
                  )}
                </h3>
                {kind === "hpp" && (
                  <p>
                    <a href={pluginUrl} download="mdc-swipe.js">
                      下载 HGhub 客户端插件
                    </a>
                    <span> · 在 HGhub 里刷 MDC</span>
                  </p>
                )}
                {directory && !matches.length && <p>配置本地插件后，点右上角刷新即可选用。</p>}
                <div className="swipe-source-grid">
                  {matches.map((s) => {
                    const checked = selected.includes(s.id);
                    return (
                      <button
                        type="button"
                        key={s.id}
                        className="ghost"
                        aria-pressed={checked}
                        title={s.kind === "hpp" ? `${s.name} · v${s.version}` : s.name}
                        onClick={() =>
                          changeSelection(
                            checked ? selected.filter((id) => id !== s.id) : [...selected, s.id],
                          )
                        }
                      >
                        {s.name}
                      </button>
                    );
                  })}
                </div>
              </section>
            );
          })}
        </div>
        <footer>
          <span>
            {selected.length > 512
              ? "一次最多选择 512 个站点"
              : unknown && directory
                ? `${unknown} 个已选站点已失效，请重选`
                : unsupported
                  ? query.trim()
                    ? "所选站点中有不支持搜索的来源"
                    : "请单选分类或输入搜索词"
                  : selected.length
                    ? `已选 ${selected.length} 站${mixed ? " · 分类只作用于在线站点" : ""}`
                    : mixed
                      ? "本地、网盘和支持当前条件的在线站点"
                      : "默认混刷已启用的外站与插件"}
          </span>
          <button type="submit" disabled={blocked}>
            {query.trim() ? "搜索并刷" : "开始刷流"}
          </button>
        </footer>
      </form>
    </dialog>
  );
}
