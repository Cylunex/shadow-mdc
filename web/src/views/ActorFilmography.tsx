import { useEffect, useState } from "react";
import { catalogRequest } from "./CatalogManagement";
import "./catalogRelations.css";

const shelves = {
  all: "全部",
  catalog: "本库",
  verified: "站外已核实",
  actor: "参演",
  director: "执导",
  files: "已有文件",
  metadata: "仅有资料",
  missing: "尚未入库",
  undated: "未定日期",
} as const;
type Shelf = keyof typeof shelves;
type Source = {
  provider: string;
  native_person_id: string;
  revision: number;
  count: number;
  synced_at: string;
  complete: boolean;
  last_complete_at: string | null;
  can_undo: boolean;
  monitored: number;
};
type SourceWork = {
  native_work_id: string;
  title: string;
  code: string | null;
  credited_as: string | null;
  roles: ("actor" | "director")[];
  release_date: string | null;
  monitor: boolean;
};
type SyncPlan = {
  token: string;
  added: number;
  updated: number;
  removed: number;
  changes: { before: SourceWork | null; after: SourceWork | null }[];
};
type Selection = {
  provider: string;
  native_person_id: string;
  revision: number;
  person_revision: number;
};
type Review = { plan: SyncPlan; undo: boolean; payload: Selection; mode: string };
function describe(item: SourceWork | null) {
  if (!item) return "无记录";
  return [
    item.code,
    item.title,
    item.credited_as,
    item.roles.map((role) => shelves[role]).join("/"),
    item.release_date ?? "未定日期",
    item.monitor ? "参与追新" : "仅补档",
  ]
    .filter(Boolean)
    .join(" · ");
}
type Credit = {
  key: string;
  work_id: string | null;
  title: string;
  code: string | null;
  release_date: string | null;
  roles: ("actor" | "director")[];
  has_file: boolean;
  evidence: {
    provider: string;
    native_person_id: string;
    native_work_id: string;
    credited_as: string | null;
    monitored: boolean;
  }[];
};
type Filmography = {
  person_id: string;
  revision: number;
  counts: Partial<Record<Shelf, number>>;
  last_sync: string | null;
  sources: Source[];
  items: Credit[];
};
const pageSize = 12;
function when(value: string | null) {
  return value ? new Date(value).toLocaleString() : "暂无记录";
}

function SourceEditor({
  url,
  data,
  onSaved,
}: {
  url: string;
  data: Filmography;
  onSaved: (value: Filmography) => void;
}) {
  const [provider, setProvider] = useState("");
  const [nativeId, setNativeId] = useState("");
  const [title, setTitle] = useState("");
  const [work, setWork] = useState("");
  const [code, setCode] = useState("");
  const [date, setDate] = useState("");
  const [name, setName] = useState("");
  const [role, setRole] = useState("actor");
  const [batch, setBatch] = useState(false);
  const [entries, setEntries] = useState("");
  const [complete, setComplete] = useState(false);
  const [stream, setStream] = useState("history");
  const [review, setReview] = useState<Review | null>(null);
  const [limit, setLimit] = useState(20);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const source = data.sources.find(
    (s) => s.provider === provider.trim() && s.native_person_id === nativeId.trim(),
  );

  async function submit() {
    if (busy) return;
    setMessage("");
    let rows: unknown;
    try {
      rows = batch
        ? JSON.parse(entries)
        : [
            {
              native_work_id: work.trim(),
              title: title.trim(),
              release_date: date || null,
              code: code.trim() || null,
              credited_as: name.trim() || null,
              roles: role === "both" ? ["actor", "director"] : [role],
            },
          ];
    } catch {
      setMessage("请检查 JSON 格式");
      return;
    }
    if (!Array.isArray(rows) || !rows.length) {
      setMessage("请至少提供一条作品记录");
      return;
    }
    const replace = batch && complete;
    setBusy(true);
    try {
      const payload = {
        provider: provider.trim(),
        native_person_id: nativeId.trim(),
        revision: source?.revision ?? 0,
        person_revision: data.revision,
        confirmed: true,
        complete: replace,
        entries: rows,
        stream,
      };
      const plan = await catalogRequest<SyncPlan>(url + "/preview", "POST", payload);
      setReview({
        plan,
        payload,
        undo: false,
        mode: replace ? "完整替换" : stream === "new" ? "追新增补" : "历史补齐",
      });
      setLimit(20);
    } catch (error) {
      const detail = String(error);
      setMessage(detail.includes("[object Object]") ? "请核对作品 ID、标题、署名角色和日期格式" : detail);
    } finally {
      setBusy(false);
    }
  }

  async function undo(item: Source) {
    const payload = {
      provider: item.provider,
      native_person_id: item.native_person_id,
      revision: item.revision,
      person_revision: data.revision,
    };
    setBusy(true);
    setMessage("");
    try {
      const plan = await catalogRequest<SyncPlan>(url + "/undo", "POST", payload);
      setReview({ plan, payload, undo: true, mode: "撤销上次同步" });
      setLimit(20);
    } catch (error) {
      setMessage(String(error));
    } finally {
      setBusy(false);
    }
  }

  async function save() {
    if (!review || busy) return;
    setBusy(true);
    setMessage("");
    try {
      const payload = { ...review.payload, token: review.plan.token };
      if (review.undo) {
        await catalogRequest<SyncPlan>(url + "/undo", "POST", payload);
        onSaved(data);
      } else {
        onSaved(await catalogRequest<Filmography>(url, "PUT", payload));
        setTitle("");
        setWork("");
        setDate("");
        setCode("");
        setName("");
        setEntries("");
        setComplete(false);
      }
      setReview(null);
      setMessage(review.undo ? "已恢复上次同步前的片单" : "已保存并更新片单");
    } catch (error) {
      setMessage(String(error));
    } finally {
      setBusy(false);
    }
  }

  return (
    <details className="relation-editor">
      <summary>来源身份与片单维护</summary>
      <p className="muted">只录入已核实的来源人物和作品 ID。同名或编号相近的作品不会自动合并。</p>
      {data.sources.map((item) => (
        <div className="relation-line" key={JSON.stringify([item.provider, item.native_person_id])}>
          <span>
            {item.provider} / {item.native_person_id} · {item.count} 部 · 追新 {item.monitored} 部 ·{" "}
            {item.complete ? "完整" : "部分"}同步
            <br />
            <small>
              最近更新 {when(item.synced_at)} · 上次完整同步 {when(item.last_complete_at)}
            </small>
          </span>
          {item.can_undo && (
            <button
              type="button"
              className="ghost"
              disabled={busy || !!review}
              onClick={() => void undo(item)}
            >
              预览撤销
            </button>
          )}
          <button
            type="button"
            className="ghost"
            disabled={busy || !!review}
            onClick={() => {
              setProvider(item.provider);
              setNativeId(item.native_person_id);
              setComplete(false);
              setMessage("");
            }}
          >
            选择此来源
          </button>
        </div>
      ))}
      {review ? (
        <div className="relation-preview">
          <strong>
            {review.mode} · {review.payload.provider} / {review.payload.native_person_id}
          </strong>
          <p>
            新增 {review.plan.added} · 更新 {review.plan.updated} · 移除 {review.plan.removed}
          </p>
          {review.plan.changes.slice(0, limit).map((change) => {
            const id = change.after?.native_work_id ?? change.before?.native_work_id;
            return (
              <p key={id}>
                <strong>{id}</strong> · {describe(change.before)} → {describe(change.after)}
              </p>
            );
          })}
          {review.plan.changes.length > limit && (
            <button className="ghost" type="button" onClick={() => setLimit((value) => value + 20)}>
              再看 20 条
            </button>
          )}
          <p className="muted">只变更此来源的片单和追新范围。已有订阅决定、想看和下载任务均保留。</p>
          <div className="relation-line">
            <button type="button" disabled={busy} onClick={() => void save()}>
              {review.undo ? "确认撤销" : "已核实身份和署名，确认同步"}
            </button>
            <button type="button" disabled={busy} className="ghost" onClick={() => setReview(null)}>
              取消
            </button>
          </div>
        </div>
      ) : (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void submit();
          }}
        >
          <fieldset disabled={busy} className="relation-fields">
            <label>
              来源标识
              <input
                required
                maxLength={100}
                placeholder="来源提供的标识"
                value={provider}
                onChange={(event) => {
                  setProvider(event.target.value);
                  setComplete(false);
                }}
              />
            </label>
            <label>
              来源人物 ID
              <input
                required
                maxLength={300}
                value={nativeId}
                onChange={(event) => {
                  setNativeId(event.target.value);
                  setComplete(false);
                }}
              />
            </label>
            <label>
              录入方式
              <select
                value={batch ? "batch" : "single"}
                onChange={(event) => {
                  setBatch(event.target.value === "batch");
                  setComplete(false);
                  setMessage("");
                }}
              >
                <option value="single">单部补录</option>
                <option value="batch">批量同步</option>
              </select>
            </label>
            <label>
              用途
              <select
                value={stream}
                onChange={(event) => {
                  setStream(event.target.value);
                  setComplete(false);
                }}
              >
                <option value="history">历史补齐</option>
                <option value="new">追新增补</option>
              </select>
            </label>
            <small className="relation-full">
              {stream === "new"
                ? "已匹配本库来源 ID 的参演作品会参与订阅筛选。已开启自动离线时，可能触发下载。"
                : "补齐历史资料不会新增追新目标，已在追新的作品继续保留。"}
            </small>
            {batch ? (
              <>
                <label className="relation-full">
                  已核实作品的 JSON 数组
                  <textarea
                    rows={4}
                    required
                    value={entries}
                    onChange={(event) => setEntries(event.target.value)}
                    placeholder={'[{"native_work_id":"…","title":"…","roles":["actor"],"release_date":null}]'}
                  />
                </label>
                <small className="relation-full">
                  roles 可含 actor（参演）和 director（执导）。可选字段为 code、credited_as 及
                  release_date（年-月-日）。
                </small>
                {stream === "history" && (
                  <label className="relation-full">
                    <span>
                      <input
                        type="checkbox"
                        checked={complete}
                        onChange={(event) => setComplete(event.target.checked)}
                      />{" "}
                      已获得完整片单，替换此来源全部记录
                    </span>
                  </label>
                )}
              </>
            ) : (
              <>
                <label>
                  来源作品 ID
                  <input
                    required
                    maxLength={500}
                    value={work}
                    onChange={(event) => setWork(event.target.value)}
                  />
                </label>
                <label>
                  标题
                  <input
                    required
                    maxLength={1000}
                    value={title}
                    onChange={(event) => setTitle(event.target.value)}
                  />
                </label>
                <label>
                  角色
                  <select value={role} onChange={(event) => setRole(event.target.value)}>
                    <option value="actor">参演</option>
                    <option value="director">执导</option>
                    <option value="both">参演及执导</option>
                  </select>
                </label>
                <label>
                  原始署名（选填）
                  <input value={name} onChange={(event) => setName(event.target.value)} />
                </label>
                <label>
                  编号（选填）
                  <input value={code} onChange={(event) => setCode(event.target.value)} />
                </label>
                <label>
                  发行日期（选填）
                  <input type="date" value={date} onChange={(event) => setDate(event.target.value)} />
                </label>
              </>
            )}
          </fieldset>
          <button type="submit" disabled={busy}>
            {busy ? "正在核对…" : "预览片单变化"}
          </button>
        </form>
      )}
      {message && <p role="status">{message}</p>}
    </details>
  );
}

export function ActorFilmography({
  personId,
  onOpenWork,
}: {
  personId: string;
  onOpenWork: (id: string) => void;
}) {
  const url = "people/" + encodeURIComponent(personId) + "/filmography";
  const [shelf, setShelf] = useState<Shelf>("all");
  const [offset, setOffset] = useState(0);
  const [data, setData] = useState<Filmography | null>(null);
  const [retry, setRetry] = useState(0);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    const params = new URLSearchParams({ shelf, offset: String(offset), limit: String(pageSize) });
    catalogRequest<Filmography>(url + "?" + params, "GET", undefined, controller.signal)
      .then((result) => {
        if (controller.signal.aborted) return;
        if (result.person_id !== personId) throw new Error("请重新打开当前演员档案");
        setData(result);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(String(e));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [url, personId, shelf, offset, retry]);
  const total = data?.counts[shelf] ?? 0;
  return (
    <section className="catalog-relations actor-filmography" aria-label="演员作品表" aria-busy={loading}>
      <div className="relation-line">
        <strong>演员作品表</strong>
        {data && (
          <small>
            本库 {data.counts.catalog ?? 0} 部 · 站外已核实 {data.counts.verified ?? 0} 部 · 上次同步{" "}
            {when(data.last_sync)}
          </small>
        )}
      </div>
      {error && (
        <div role="alert">
          {error}{" "}
          <button type="button" className="ghost" onClick={() => setRetry((value) => value + 1)}>
            重新载入片单
          </button>
        </div>
      )}
      {loading && <p role="status">正在读取演员片单…</p>}
      {data && (
        <>
          <div className="catalog-actor-rel-group" aria-label="片单筛选">
            {(Object.keys(shelves) as Shelf[]).map((key) => (
              <button
                type="button"
                className="display-tag-chip"
                key={key}
                aria-pressed={shelf === key}
                onClick={() => {
                  setShelf(key);
                  setOffset(0);
                }}
              >
                {shelves[key]} · {data.counts[key] ?? 0}
              </button>
            ))}
          </div>
          {!loading && !error && (
            <>
              {!data.items.length && <p className="muted">此分类暂无已确认的作品</p>}
              {data.items.map((item) => (
                <div className="relation-line" key={item.key}>
                  <div>
                    <strong>{[item.code, item.title].filter(Boolean).join(" · ")}</strong>
                    <br />
                    <small>
                      {item.roles.map((role) => shelves[role]).join(" / ")} ·{" "}
                      {item.release_date || "未定日期"} ·{" "}
                      {!item.work_id ? "尚未入库" : item.has_file ? "已有文件" : "仅有资料"}
                    </small>
                    {item.evidence.map((source) => (
                      <small
                        className="relation-evidence"
                        key={JSON.stringify([
                          source.provider,
                          source.native_person_id,
                          source.native_work_id,
                        ])}
                      >
                        {source.provider} · 人物 {source.native_person_id} · 作品 {source.native_work_id}
                        {source.credited_as && " · 署名 " + source.credited_as}
                        {source.monitored ? " · 参与追新" : " · 仅补档"}
                      </small>
                    ))}
                  </div>
                  {item.work_id && (
                    <button
                      className="ghost"
                      type="button"
                      onClick={() => {
                        if (item.work_id) onOpenWork(item.work_id);
                      }}
                    >
                      查看作品
                    </button>
                  )}
                </div>
              ))}
              {(offset > 0 || total > pageSize) && (
                <div className="relation-line">
                  <button
                    className="ghost"
                    type="button"
                    disabled={!offset}
                    onClick={() => setOffset(offset - pageSize)}
                  >
                    上一页
                  </button>
                  <small>
                    {Math.min(offset + 1, total)}–{Math.min(offset + pageSize, total)} / {total}
                  </small>
                  <button
                    className="ghost"
                    type="button"
                    disabled={offset + pageSize >= total}
                    onClick={() => setOffset(offset + pageSize)}
                  >
                    下一页
                  </button>
                </div>
              )}
            </>
          )}
          <SourceEditor
            url={url}
            data={data}
            onSaved={(next) => {
              setShelf("all");
              setOffset(0);
              setData(next);
              setRetry((value) => value + 1);
            }}
          />
        </>
      )}
    </section>
  );
}
