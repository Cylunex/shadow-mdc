import { useState } from "react";
import { queryCatalog, type CatalogCard, type CatalogPage } from "../lib/catalogQuery";
import { catalogRequest } from "./CatalogManagement";
import "./catalogRelations.css";

type Edge = { child_id: string; before: string | null; after: string | null; reason: string };
type Plan = {
  action: "link" | "unlink" | "repair" | "undo";
  child_id?: string;
  parent_id?: string;
  change_id?: string;
};
type VersionView = {
  works: { id: string; title: string; code: string | null }[];
  links: Edge[];
  repairs: Edge[];
  changes: Edge[];
  undo_id: string | null;
  token: string | null;
};

export function WorkVersions({ workId, onOpenWork }: { workId: string; onOpenWork: (id: string) => void }) {
  const url = "works/" + encodeURIComponent(workId) + "/versions";
  const [view, setView] = useState<VersionView | null>(null);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<CatalogCard[] | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);

  async function run(action: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setError("");
    setSaved(false);
    try {
      await action();
    } catch (e) {
      setError(e instanceof Error ? e.message : "暂时无法读取版本关系");
    } finally {
      setBusy(false);
    }
  }
  function load() {
    void run(async () => {
      setView(await catalogRequest<VersionView>(url));
      setPlan(null);
      setResults(null);
    });
  }
  function preview(next: Plan) {
    void run(async () => {
      const response = await catalogRequest<VersionView>(url, "POST", next);
      setView(response);
      setPlan(next);
    });
  }
  function confirm() {
    if (!plan || !view?.token) return;
    const payload = { ...plan, token: view.token };
    void run(async () => {
      setView(await catalogRequest<VersionView>(url, "POST", payload));
      setPlan(null);
      setQuery("");
      setResults(null);
      setSaved(true);
    });
  }
  function search() {
    if (!query.trim()) return;
    void run(async () => {
      const page = await queryCatalog<CatalogPage>("works/query", { q: query.trim() });
      setResults(page.items.filter((item) => item.id !== workId).slice(0, 12));
    });
  }
  const works = new Map(view?.works.map((item) => [item.id, item]));
  function label(id: string | null) {
    if (!id) return "独立作品";
    const item = works.get(id);
    return item ? [item.code, item.title].filter(Boolean).join(" · ") : "作品已缺失 (" + id.slice(-8) + ")";
  }
  return (
    <details
      className="work-page-section catalog-relations"
      onToggle={(event) => {
        if (event.currentTarget.open && !view) load();
      }}
    >
      <summary>作品版本与关联</summary>
      <p className="muted">关联只用于在不同版本之间跳转。文件、资料、进度和订阅各自保留。</p>
      {error && (
        <div role="alert">
          {error}{" "}
          <button type="button" className="ghost" disabled={busy} onClick={load}>
            重新载入
          </button>
        </div>
      )}
      {busy && <p role="status">正在核对作品关系…</p>}
      {saved && <p role="status">版本关系已更新</p>}
      {view && !plan && (
        <>
          {!view.links.length && <p>这部作品尚未关联其他版本。</p>}
          {view.links.map((edge) => (
            <div className="relation-line" key={edge.child_id}>
              <span>
                {[edge.child_id, edge.before].map((id, index) => (
                  <span key={index}>
                    {index === 1 && " → 主作品 "}
                    {id && id !== workId && works.has(id) ? (
                      <button type="button" className="ghost" onClick={() => onOpenWork(id)}>
                        {label(id)}
                      </button>
                    ) : (
                      label(id)
                    )}
                  </span>
                ))}
              </span>
              <button
                className="ghost"
                type="button"
                disabled={busy}
                onClick={() => preview({ action: "unlink", child_id: edge.child_id })}
              >
                解除此关联
              </button>
            </div>
          ))}
          {!!view.repairs.length && (
            <div className="relation-line">
              <span>发现 {view.repairs.length} 处异常。所有现存作品仍可单独访问。</span>
              <button type="button" disabled={busy} onClick={() => preview({ action: "repair" })}>
                预览修复
              </button>
            </div>
          )}
          {!view.links.length && (
            <>
              <form
                className="relation-line"
                onSubmit={(event) => {
                  event.preventDefault();
                  search();
                }}
              >
                <input
                  type="search"
                  value={query}
                  disabled={busy}
                  aria-label="查找主作品"
                  placeholder="输入主作品编号或标题"
                  onChange={(event) => {
                    setQuery(event.target.value);
                    setResults(null);
                  }}
                />
                <button type="submit" disabled={busy || !query.trim()} className="secondary">
                  查找主作品
                </button>
              </form>
              {results?.length === 0 && <p className="muted">没有找到其他作品</p>}
              {results?.map((item) => (
                <div className="relation-line" key={item.id}>
                  <span>
                    {[item.code, item.title, item.studio, item.release_date].filter(Boolean).join(" · ")}
                  </span>
                  <button
                    type="button"
                    className="ghost"
                    disabled={busy}
                    onClick={() => preview({ action: "link", parent_id: item.id })}
                  >
                    预览关联
                  </button>
                </div>
              ))}
            </>
          )}
          {view.undo_id && (
            <button
              className="ghost"
              type="button"
              disabled={busy}
              onClick={() => {
                if (view.undo_id) preview({ action: "undo", change_id: view.undo_id });
              }}
            >
              预览撤销上次变更
            </button>
          )}
        </>
      )}
      {view && plan && (
        <div className="relation-preview">
          <strong>即将变更 {view.changes.length} 条关系</strong>
          {view.changes.map((edge) => (
            <p key={edge.child_id}>
              {edge.reason} · {label(edge.child_id)}
              <br />
              {label(edge.before)} → {label(edge.after)}
            </p>
          ))}
          <div className="relation-line">
            <button type="button" disabled={busy || !view.token} onClick={confirm}>
              确认变更
            </button>
            <button type="button" className="ghost" disabled={busy} onClick={load}>
              取消
            </button>
          </div>
        </div>
      )}
    </details>
  );
}
