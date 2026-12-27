import { useState } from "react";
import { Icon } from "../components/Icon";
import type { PageView } from "../components/TopNav";
import pluginUrl from "../plugins/mdc-swipe.js?url";
import type { SwipeFilter } from "./SwipeSources";
import { TvBoxChannels, TvBoxSwipe, useDirectory } from "./TvBoxChannels";

const kinds = { hpp: "HGhub 插件", tube: "刷流站点", tvbox: "传统影视仓" };
const features = new Map([
  ["home", "首页"],
  ["sections", "分区"],
  ["catalog", "分类"],
  ["filters", "筛选"],
  ["search", "搜索"],
  ["searchFilters", "搜索筛选"],
  ["suggest", "联想"],
  ["trending", "热搜"],
  ["articles", "图文"],
  ["feed", "推荐"],
]);

export function StationsView({
  siteId,
  onSelect,
  back,
}: {
  siteId?: string;
  onSelect: (id: string) => void;
  back?: () => void;
}) {
  const [swipe, setSwipe] = useState<SwipeFilter>();
  return (
    <section className="tvbox-view">
      {back && (
        <div>
          <button type="button" className="ghost" onClick={back}>
            ‹ 返回来源目录
          </button>
        </div>
      )}
      <TvBoxChannels initialId={siteId} onSelect={onSelect} onSwipe={setSwipe} />
      {swipe && <TvBoxSwipe filter={swipe} onExit={() => setSwipe(undefined)} />}
    </section>
  );
}

export function SourceCenter({
  navigate,
  open,
}: {
  navigate: (page: PageView) => void;
  open: (site: string) => void;
}) {
  const directory = useDirectory();
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState("");
  const [feature, setFeature] = useState("");
  const [swipe, setSwipe] = useState<SwipeFilter>();
  const sites = directory.data?.sites ?? [];
  const rows = sites.filter(
    (s) =>
      (!kind || kind === s.kind) &&
      (!feature || s.capabilities.includes(feature)) &&
      (s.name + " " + s.id).toLowerCase().includes(query.trim().toLowerCase()),
  );
  const playable = rows.filter((s) => s.capabilities.some((c) => c === "home" || c === "feed"));
  return (
    <section className="flow-page">
      <div className="flow-actions">
        <h1>来源目录</h1>
        <button
          type="button"
          className="ghost"
          disabled={directory.isFetching}
          onClick={() => void directory.refetch()}
        >
          <Icon name="refresh" size={15} /> 刷新
        </button>
        <button onClick={() => navigate("imports")}>导入影视仓</button>
        <a className="flow-link" download="mdc-swipe.js" href={pluginUrl}>
          下载 HGhub 插件
        </a>
      </div>
      <div className="flow-actions source-filters">
        <input
          type="search"
          aria-label="搜索来源"
          value={query}
          placeholder="搜索站名或标识"
          onChange={(e) => setQuery(e.target.value)}
        />
        <select aria-label="接入方式" value={kind} onChange={(e) => setKind(e.target.value)}>
          <option value="">全部接入方式</option>
          {Object.entries(kinds).map(([id, label]) => (
            <option key={id} value={id}>
              {label} · {sites.filter((s) => s.kind === id).length}
            </option>
          ))}
        </select>
        <select aria-label="站点能力" value={feature} onChange={(e) => setFeature(e.target.value)}>
          <option value="">全部能力</option>
          {[...features].map(([key, label]) => (
            <option key={key} value={key}>
              {label}
            </option>
          ))}
        </select>
        <span className="muted">
          {rows.length} / {sites.length} 站
        </span>
        {playable.length > 0 && playable.length <= 512 && (
          <button
            className="secondary"
            onClick={() => setSwipe({ sites: playable.map((s) => s.id), query: "" })}
          >
            混刷推荐 · {playable.length} 站
          </button>
        )}
      </div>
      <p className="muted">播放以选集后解析为准。停用或检测失败的影视仓站点可在「导入与检测」中维护。</p>
      {directory.isLoading && <p role="status">正在读取来源…</p>}
      {directory.error && <p role="alert">{directory.error.message}</p>}
      {!!directory.data?.unavailable && (
        <p role="status">{directory.data.unavailable} 个插件或来源目录暂不可用。</p>
      )}
      {directory.isSuccess && !rows.length && <p>没有符合条件的来源。</p>}
      <ul className="flow-list">
        {rows.map((s) => (
          <li key={s.id}>
            <div>
              <strong>{s.name}</strong> <span className="flow-label">{kinds[s.kind]}</span>
              <p>{s.capabilities.map((c) => features.get(c) ?? c).join(" · ")}</p>
            </div>
            <div className="flow-actions">
              <button type="button" className="ghost" onClick={() => open(s.id)}>
                浏览站点
              </button>
              {s.capabilities.some((c) => c === "home" || c === "feed") && (
                <button className="secondary" onClick={() => setSwipe({ sites: [s.id], query: "" })}>
                  刷推荐
                </button>
              )}
            </div>
          </li>
        ))}
      </ul>
      {swipe && <TvBoxSwipe filter={swipe} onExit={() => setSwipe(undefined)} />}
    </section>
  );
}
