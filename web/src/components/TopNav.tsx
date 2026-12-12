import { memo, useEffect, useRef } from "react";

import { ActionMenu } from "./ActionMenu";
import { Icon, type IconName } from "./Icon";

export type AppView = "actors" | "actor-detail" | "works" | "work-detail" | "categories" | "rankings" | "swipe" | "tvbox" | "subscriptions" | "tasks" | "settings";

const ITEMS = [
  { id: "works", label: "影片" }, { id: "actors", label: "演员" }, { id: "categories", label: "分类" },
  { id: "rankings", label: "榜单" }, { id: "swipe", label: "刷流" }, { id: "tvbox", label: "TVBox" },
  { id: "subscriptions", label: "订阅" }, { id: "tasks", label: "任务" }, { id: "settings", label: "设置" },
] satisfies { id: AppView & IconName; label: string }[];

type Props = {
  view: AppView;
  onRefresh: () => void;
  status: string;
  error: boolean;
  onChange: (view: AppView) => void;
  badges?: Partial<Record<AppView, number>>;
};

export const TopNav = memo(function TopNav({ view, onChange, badges, status, error, onRefresh }: Props) {
  const current = view === "work-detail" ? "works" : view === "actor-detail" ? "actors" : view;
  const moreItems = ITEMS.slice(5);
  const activeExtra = moreItems.find(item => item.id === current);
  const nav = useRef<HTMLElement>(null);
  useEffect(() => {
    const bar = nav.current;
    const item = bar?.querySelector<HTMLElement>('[aria-current="page"]');
    if (!bar || !item || bar.scrollWidth <= bar.clientWidth) return;
    const bounds = bar.getBoundingClientRect();
    const active = item.getBoundingClientRect();
    if (active.left < bounds.left) bar.scrollLeft += active.left - bounds.left;
    else if (active.right > bounds.right) bar.scrollLeft += active.right - bounds.right;
  }, [current]);
  return (
    <header className="top-nav">
      <div className="top-nav-brand">
        <svg className="mdc-logo" width="34" height="34" viewBox="0 0 36 36" aria-hidden="true">
          <path fill="currentColor" d="M4 12 12 3h21l-6 8H15l-2 3h10l7 8-8 11H2l6-8h11l2-3H11Z" />
          <path fill="#78aaf9" d="M29 14h5l-3 4zM2 21h5l-3-4z" />
        </svg>
        <strong>Shadow <span>MDC</span></strong>
      </div>
      <nav ref={nav} className="top-nav-items" aria-label="主导航">
        {ITEMS.map((item) => {
          const count = badges?.[item.id];
          return (
            <button
              key={item.id}
              type="button"
              aria-current={current === item.id ? "page" : undefined}
              className={current === item.id ? "top-nav-item active" : "top-nav-item"}
              onClick={() => onChange(item.id)}
            >
              <Icon name={item.id} />
              <b>{item.label}</b>
              {typeof count === "number" && count > 0 && <em className="nav-badge">{count}</em>}
            </button>
          );
        })}
      </nav>
      <div className="nav-compact" data-active={!!activeExtra}>
        <ActionMenu label="更多导航" text={activeExtra?.label ?? "更多"}>
          {moreItems.map(item => <button key={item.id} type="button" onClick={() => onChange(item.id)}
            aria-current={current === item.id ? "page" : undefined}>
            <Icon name={item.id} />{item.label}
            {!!badges?.[item.id] && <em className="nav-badge">{badges[item.id]}</em>}
          </button>)}
          <button type="button" onClick={onRefresh}><Icon name="refresh" />刷新数据</button>
        </ActionMenu>
      </div>
      <div className="nav-sync" data-error={error}>
        <span role="status" className="nav-sync-status" title={status}>{status}</span>
        <button type="button" className="ghost" onClick={onRefresh} title="刷新当前数据">
          <Icon name="refresh" /><span className="visually-hidden">刷新</span>
        </button>
      </div>
    </header>
  );
});
