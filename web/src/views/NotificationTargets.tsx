import { useEffect, useState } from "react";
import { api } from "../api";

type Review = Awaited<ReturnType<typeof api.notificationTargets>>;
const changes: Record<string, string> = { Created: "新增", Modified: "更新", Deleted: "删除" };

export function NotificationTargets() {
  const [review, setReview] = useState<Review | null>(null);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [reload, setReload] = useState(0);
  useEffect(() => {
    let active = true;
    setReview(null);
    api
      .notificationTargets()
      .then((value) => {
        if (active) setReview(value);
      })
      .catch((error) => {
        if (active) setMessage(String(error));
      });
    return () => {
      active = false;
    };
  }, [reload]);

  async function confirm(group: Review["groups"][number]) {
    if (!review?.ready || busy || group.conflicts) return;
    const paths = group.changes.length;
    if (
      !window.confirm(
        "确认将这 " + paths + " 条路径变更发送到 " + review.destination + "？请先核实服务器归属和目录映射。",
      )
    )
      return;
    setBusy(true);
    setMessage("");
    try {
      setReview(await api.notificationTargets({ source: group.source, token: group.token, confirmed: true }));
      setMessage("已将 " + paths + " 条变更转入当前服务器的通知队列");
    } catch (error) {
      setMessage(String(error));
      setReload((value) => value + 1);
    } finally {
      setBusy(false);
    }
  }

  async function retry() {
    setBusy(true);
    try {
      const { pending } = await api.retryMediaNotifications();
      setMessage(pending ? "已请求重试 " + pending + " 条通知" : "当前服务器没有待发送的通知");
    } catch (error) {
      setMessage(String(error));
    } finally {
      setBusy(false);
    }
  }

  const held = review?.groups.reduce((sum, group) => sum + group.total, 0) ?? 0;
  return (
    <section aria-label="媒体库通知去向">
      <h3>媒体库通知{held ? " · 暂停 " + held + " 条" : ""}</h3>
      <p className="muted">已保存的目标 · {review?.destination || "未配置"}</p>
      <div className="offline-directory-actions">
        <button
          type="button"
          disabled={busy}
          className="ghost"
          onClick={() => {
            setMessage("");
            setReload((value) => value + 1);
          }}
        >
          重新核对
        </button>
        <button
          type="button"
          disabled={busy || !review?.ready}
          className="ghost"
          onClick={() => void retry()}
        >
          重试当前服务器
        </button>
      </div>
      {message && <p role="status">{message}</p>}
      {held > 0 && (
        <p className="muted">
          旧版未绑定或其他服务器的通知已暂停。可切回原服务器继续发送，或逐组核对后改发到当前服务器。仅更换密钥无需改发。
        </p>
      )}
      {review?.groups.map((group) => (
        <details key={group.token}>
          <summary>
            {group.label} · 共 {group.total} 条 · 本批 {group.changes.length} 条
          </summary>
          <ul style={{ maxHeight: "18rem", overflow: "auto", overflowWrap: "anywhere" }}>
            {group.changes.map((item) => (
              <li key={item.path}>
                {changes[item.operation] ?? item.operation} · {item.path}
              </li>
            ))}
          </ul>
          {!review.ready && <p>请先启用通知并保存服务器地址和密钥。</p>}
          {group.conflicts > 0 && <p>当前服务器已有 {group.conflicts} 条同路径通知。请先处理后重新核对。</p>}
          <button
            type="button"
            className="secondary"
            disabled={busy || !review.ready || group.conflicts > 0}
            onClick={() => void confirm(group)}
          >
            确认本批去向
          </button>
        </details>
      ))}
    </section>
  );
}
