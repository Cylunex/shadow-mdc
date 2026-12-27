import { memo, useEffect, useRef, useState } from "react";

import { ActionMenu } from "./ActionMenu";
import { Icon, type IconName } from "./Icon";

// A page has a stable URL key. Moving it between sections must not break bookmarks.
type Section = { label: string; icon: IconName; pages: readonly (readonly [string, string])[] };
export const sections = [
  {
    label: "片库",
    icon: "works",
    pages: [
      ["works", "影片"],
      ["actors", "演员"],
      ["categories", "分类"],
      ["playlists", "片单"],
    ],
  },
  {
    label: "发现",
    icon: "search",
    pages: [
      ["search", "综合找片"],
      ["stations", "全部站点"],
      ["tvbox", "影视仓"],
      ["rankings", "榜单"],
    ],
  },
  { label: "刷流", icon: "swipe", pages: [["swipe", "刷流"]] },
  {
    label: "收集",
    icon: "book",
    pages: [
      ["intake", "添加资源"],
      ["subscriptions", "订阅追踪"],
      ["downloads", "离线进度"],
    ],
  },
  {
    label: "整理",
    icon: "folder",
    pages: [
      ["libraries", "扫描与整理"],
      ["inbox", "待确认"],
      ["maintenance", "资料维护"],
      ["tasks", "运行记录"],
    ],
  },
  {
    label: "源管理",
    icon: "list",
    pages: [
      ["sources", "来源目录"],
      ["imports", "导入与检测"],
      ["publish", "分组与发布"],
    ],
  },
  { label: "设置", icon: "settings", pages: [["settings", "设置"]] },
] as const satisfies readonly Section[];
export type PageView = (typeof sections)[number]["pages"][number][0];
export type AppView = PageView | "actor-detail" | "work-detail";
export const pageViews: ReadonlySet<string> = new Set(
  sections.flatMap((group) => group.pages.map(([id]) => id)),
);
const ITEMS = sections.map((group) => ({ ...group, id: group.pages[0][0] }));
const parentPage = (view: AppView) =>
  view === "work-detail" ? "works" : view === "actor-detail" ? "actors" : view;

type Props = {
  view: AppView;
  onRefresh: () => void;
  status: string;
  error: boolean;
  onChange: (view: PageView) => void;
  onPrepare?: (view: PageView) => void;
  badges?: Partial<Record<AppView, number>>;
};

function PageDirectory({ page, onChange }: { page: PageView; onChange: Props["onChange"] }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const [term, setTerm] = useState("");
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (!open) return;
    dialog.current?.showModal();
    input.current?.focus();
  }, [open]);
  const needle = term.trim().toLowerCase();
  const groups = ITEMS.map((group) => ({
    ...group,
    matches: group.pages.filter(([id, label]) =>
      [group.label, label, id].some((name) => name.toLowerCase().includes(needle)),
    ),
  })).filter((group) => group.matches.length);
  function go(id: PageView) {
    dialog.current?.close();
    onChange(id);
  }
  return (
    <>
      <button
        type="button"
        className="ghost directory-trigger"
        aria-label="页面速览"
        title="页面速览"
        onClick={() => setOpen(true)}
      >
        <Icon name="categories" size={18} />
      </button>
      {open && (
        <dialog
          ref={dialog}
          className="page-directory"
          aria-label="页面速览"
          onClose={() => {
            setOpen(false);
            setTerm("");
          }}
        >
          <div className="page-directory-head">
            <h2>页面速览</h2>
            <button
              className="ghost"
              aria-label="关闭速览"
              type="button"
              onClick={() => dialog.current?.close()}
            >
              <Icon name="close" size={18} />
            </button>
          </div>
          <label className="directory-field">
            <Icon name="search" size={17} />
            <input
              ref={input}
              type="search"
              aria-label="查找页面"
              placeholder="输入页面名称"
              value={term}
              onChange={(e) => setTerm(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.nativeEvent.isComposing && needle && groups[0]?.matches[0])
                  go(groups[0].matches[0][0]);
              }}
            />
          </label>
          <div className="directory-grid">
            {groups.map((group) => (
              <div key={group.id}>
                <h3>
                  <Icon name={group.icon} size={16} />
                  {group.label}
                </h3>
                {group.matches.map(([id, label]) => (
                  <button
                    key={id}
                    type="button"
                    className="ghost"
                    aria-current={page === id ? "page" : undefined}
                    onClick={() => go(id)}
                  >
                    {label}
                    <Icon name="next" size={15} />
                  </button>
                ))}
              </div>
            ))}
          </div>
          {!groups.length && (
            <p role="status" className="muted">
              没有匹配的页面，试试其他名称。
            </p>
          )}
        </dialog>
      )}
    </>
  );
}

export const TopNav = memo(function TopNav({
  view,
  onChange,
  onPrepare,
  badges,
  status,
  error,
  onRefresh,
}: Props) {
  const page = parentPage(view);
  const section = ITEMS.find((group) => group.pages.some(([id]) => id === page))!;
  const current = section.id;
  const moreItems = ITEMS.slice(5);
  const activeExtra = moreItems.find((item) => item.id === current);
  const nav = useRef<HTMLElement>(null);
  const secondary = useRef<HTMLElement>(null);
  useEffect(() => {
    for (const bar of [nav.current, secondary.current]) {
      const item = bar?.querySelector<HTMLElement>('[aria-current="page"]');
      if (!bar || !item || !item.offsetWidth || bar.scrollWidth <= bar.clientWidth) continue;
      const bounds = bar.getBoundingClientRect();
      const active = item.getBoundingClientRect();
      if (active.left < bounds.left) bar.scrollLeft += active.left - bounds.left;
      else if (active.right > bounds.right) bar.scrollLeft += active.right - bounds.right;
    }
  }, [page]);
  return (
    <>
      <header className="top-nav">
        <div className="top-nav-brand">
          <svg className="mdc-logo" width="34" height="34" viewBox="0 0 36 36" aria-hidden="true">
            <path fill="currentColor" d="M4 12 12 3h21l-6 8H15l-2 3h10l7 8-8 11H2l6-8h11l2-3H11Z" />
            <path fill="#78aaf9" d="M29 14h5l-3 4zM2 21h5l-3-4z" />
          </svg>
          <strong>
            Shadow <span>MDC</span>
          </strong>
        </div>
        <nav ref={nav} className="top-nav-items" aria-label="主导航">
          {ITEMS.map((item) => {
            const count =
              item.pages.map(([id]) => badges?.[id] ?? 0).reduce((n, count) => n + count, 0) || undefined;
            return (
              <button
                key={item.id}
                type="button"
                aria-current={current === item.id ? "page" : undefined}
                className={current === item.id ? "top-nav-item active" : "top-nav-item"}
                onPointerEnter={() => onPrepare?.(item.id)}
                onFocus={() => onPrepare?.(item.id)}
                onClick={() => onChange(item.id)}
              >
                <Icon name={item.icon} />
                <b>{item.label}</b>
                {typeof count === "number" && count > 0 && <em className="nav-badge">{count}</em>}
              </button>
            );
          })}
        </nav>
        <div className="nav-compact" data-active={!!activeExtra}>
          <ActionMenu label="更多导航" text={activeExtra?.label ?? "更多"}>
            {moreItems.map((item) => (
              <button
                key={item.id}
                type="button"
                onPointerEnter={() => onPrepare?.(item.id)}
                onFocus={() => onPrepare?.(item.id)}
                onClick={() => onChange(item.id)}
                aria-current={current === item.id ? "page" : undefined}
              >
                <Icon name={item.icon} />
                {item.label}
                {!!badges?.[item.id] && <em className="nav-badge">{badges[item.id]}</em>}
              </button>
            ))}
            <button type="button" onClick={onRefresh}>
              <Icon name="refresh" />
              刷新数据
            </button>
          </ActionMenu>
        </div>
        <PageDirectory page={page} onChange={onChange} />
        <div className="nav-sync" data-error={error}>
          <span role="status" className="nav-sync-status" title={status}>
            {status}
          </span>
          <button type="button" className="ghost" onClick={onRefresh} title="刷新当前数据">
            <Icon name="refresh" />
            <span className="visually-hidden">刷新</span>
          </button>
        </div>
      </header>
      {section.pages.length > 1 && (
        <nav ref={secondary} className="section-nav" aria-label={section.label + "导航"}>
          {section.pages.map(([id, label]) => (
            <button
              type="button"
              key={id}
              className="ghost"
              aria-current={page === id ? "page" : undefined}
              onPointerEnter={() => onPrepare?.(id)}
              onFocus={() => onPrepare?.(id)}
              onClick={() => onChange(id)}
            >
              {label}
              {!!badges?.[id] && <em className="nav-badge">{badges[id]}</em>}
            </button>
          ))}
        </nav>
      )}
    </>
  );
});
