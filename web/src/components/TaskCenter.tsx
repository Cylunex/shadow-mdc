import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { queryClient } from "../query/client";
import { resources } from "../query/resources";
import type { TaskRun } from "../model";
import { api } from "../api";
import { useTaskUpdates } from "../hooks/useTaskUpdates";
import { offlineDirectoryLabel, offlineTaskLabel } from "./OfflineDownloadDialog";

type Props = {
  tasks: TaskRun[];
  busy: string | null;
  onChanged: () => Promise<void>;
  report: (message: string) => void;
  onTasksSnapshot?: (tasks: TaskRun[]) => void;
};

const STATUS_LABELS: Record<string, string> = {
  queued: "排队中", running: "进行中", cancel_requested: "正在取消", succeeded: "已完成", partial: "部分完成",
  failed: "失败", cancelled: "已取消", interrupted: "已中断", paused: "已暂停",
};

const SUMMARY_LABELS: Record<string, string> = {
  scanned: "扫描",
  discovered: "新发现",
  updated: "已更新",
  sidecars_updated: "其中仅旁车变化",
  queued: "待识别",
  filtered: "已过滤",
  errors: "错误",
  provider_failures: "来源失败",
  remaining_identities: "剩余身份",
  attempted_assets: "已处理文件",
  catalog_reused: "复用片库",
  online_identified: "在线识别",
  local_optimized: "本地优化",
  unresolved: "待确认",
  queried_identities: "已查询身份",
  code_queries: "番号查询",
  title_queries: "标题查询",
  scope_skipped: "范围外跳过",
  unchanged: "未变化",
  identified: "已识别",
  candidates: "候选",
  failed: "失败",
  skipped: "跳过",
  translated: "已翻译",
  downloaded: "已下载",
  cached: "已缓存",
};

function formatSummaryPills(summary: Record<string, unknown>, libraryTask: boolean): Array<{ key: string; label: string }> {
  const pills: Array<{ key: string; label: string }> = [];
  for (const [key, value] of Object.entries(summary)) {
    if (key === "progress_current" || key === "progress_total" || value == null || value === "") continue;
    if (libraryTask && ["only_new", "background", "retried_from", "error_examples", "phase"].includes(key)) continue;
    if (key === "sidecars_updated" && value === 0) continue;
    if (typeof value === "number" || typeof value === "string" || typeof value === "boolean") {
      pills.push({ key, label: `${SUMMARY_LABELS[key] ?? key}: ${String(value)}` });
    }
  }
  return pills;
}

function taskName(kind: string, onlyNew?: unknown) {
  if (kind === "identify:library") return "媒体库识别";
  if (kind !== "scan") return kind;
  if (typeof onlyNew !== "boolean") return "媒体库扫描";
  return onlyNew ? "增量扫描" : "全量扫描";
}

function TaskErrors({ summary }: { summary: TaskRun["summary"] }) {
  const messages = Array.isArray(summary.error_examples)
    ? summary.error_examples.filter((message): message is string => typeof message === "string" && !!message)
    : [];
  if (!messages.length) return null;
  const truncated = Number(summary.errors) > messages.length;
  return (
    <details className="task-errors">
      <summary>查看{truncated ? "前" : ""} {messages.length} 条错误</summary>
      <ul>{messages.map((message, index) => <li key={index}>{message}</li>)}</ul>
    </details>
  );
}

export function TaskCenter({ tasks, busy, onChanged, report, onTasksSnapshot }: Props) {
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [replay, setReplay] = useState<Awaited<ReturnType<typeof api.matchingReplay>>>();
  const [replayLoading, setReplayLoading] = useState(false);
  const live = useTaskUpdates({ enabled: autoRefresh, onChanged, onTasksSnapshot });
  const [kindFilter, setKindFilter] = useState("all");
  const [statusFilter, setStatusFilter] = useState("all");
  const [offlineFilter, setOfflineFilter] = useState("all");
  const [offlineAction, setOfflineAction] = useState<string | null>(null);
  const [taskAction, setTaskAction] = useState<string | null>(null);
  const offline = useQuery({ ...resources.offlineList(), refetchInterval: autoRefresh ? 5_000 : false }, queryClient);
  const offlineTasks = offline.data ?? [];
  const visibleOffline = offlineTasks.filter((task) => offlineFilter === "all" ||
    task.status === offlineFilter || (offlineFilter === "done" && task.status === "completed"));

  const kinds = useMemo(() => ["all", ...Array.from(new Set(tasks.map((task) => task.kind))).sort()], [tasks]);
  const visible = tasks.filter(task => (kindFilter === "all" || task.kind === kindFilter)
    && (statusFilter === "all" || task.status === statusFilter));

  async function controlOffline(id: string, action: "cancel" | "next") {
    setOfflineAction(id);
    try {
      const task = await (action === "cancel" ? api.panOfflineCancel(id) : api.panOfflineNext(id));
      report(`${offlineTaskLabel(task)} · ${offlineDirectoryLabel(task)}`);
    } catch (error) {
      report(error instanceof Error ? error.message : String(error));
    } finally {
      setOfflineAction(null);
    }
  }

  const offlinePanel = offlineTasks.length > 0 || offline.isError ? (
    <section className="offline-task-panel" aria-label="离线任务">
      <div className="work-related-head">
        <h2>离线下载</h2>
        <label>
          <select aria-label="筛选离线任务状态" value={offlineFilter} onChange={(event) => setOfflineFilter(event.target.value)}>
            <option value="all">最近全部</option>
            <option value="running">进行中</option>
            <option value="done">已完成</option>
            <option value="failed">失败</option>
            <option value="cancelled">已取消</option>
          </select>
        </label>
      </div>
      {offline.isError && <div className="offline-directory-actions">
        <small role="alert" className="danger-text">{offline.error.message}</small>
        <button type="button" className="ghost" onClick={() => void offline.refetch()}>刷新</button>
      </div>}
      {!visibleOffline.length && !offline.isError && <p className="muted">最近任务中没有该状态的记录。</p>}
      <div className="magnet-list">
        {visibleOffline.map((task) => (
          <article className="offline-task-row" key={task.id}>
            <strong>{task.remote_name || task.info_hash.slice(0, 16)}</strong>
            <small className="muted">
              {offlineTaskLabel(task)}
              {task.attempt_count && task.attempt_count > 1 ? ` · 第${task.attempt_count}次` : ""}
            </small>
            <small className="muted">{offlineDirectoryLabel(task)}</small>
            {task.error ? <small className="danger-text">{task.error}</small> : null}
            {(task.can_cancel || task.can_switch) && (
              <div className="offline-directory-actions">
                {task.can_switch && <button type="button" className="ghost" disabled={offlineAction !== null}
                  onClick={() => void controlOffline(task.id, "next")}>换磁力</button>}
                {task.can_cancel && !["cancelling", "switching", "submitting"].includes(task.download_state ?? "") && (
                  <button type="button" className="ghost" disabled={offlineAction !== null}
                    onClick={() => void controlOffline(task.id, "cancel")}>取消下载</button>
                )}
              </div>
            )}
          </article>
        ))}
      </div>
    </section>
  ) : null;

  const replayPanel = <>
    <button type="button" disabled={replayLoading} onClick={() => {
        setReplayLoading(true);
        api.matchingReplay().then(setReplay).catch(error => report(String(error)))
          .finally(() => setReplayLoading(false));
      }}>回放人工确认样本</button>
      {replay && <div aria-label="识别回放结果">
        {([["有番号", replay.code], ["无番号", replay.without_code]] as const).map(([label, counts]) =>
          <p key={label}>{label} {counts.samples} 个样本，需人工确认 {counts.manual_review} 个，
            自动匹配 {counts.automatic} 个，其中与人工选择不一致 {counts.disagreed} 个。</p>)}
      </div>}
  </>;

  if (tasks.length === 0) {
    return (
      <div className="task-center">
        {replayPanel}
      {offlinePanel}
        <p className="empty-detail">还没有运行记录。扫描、识别、翻译和整理会显示在这里，可取消。失败的扫描和批量识别可以重试。</p>
      </div>
    );
  }

  return (
    <div className="task-center">
      {offlinePanel}
      {replayPanel}
      <div className="task-center-toolbar">
        <label>
          类型
          <select value={kindFilter} onChange={(e) => setKindFilter(e.target.value)} aria-label="按任务类型筛选">
            {kinds.map((kind) => <option key={kind} value={kind}>{kind === "all" ? "全部类型" : taskName(kind)}</option>)}
          </select>
        </label>
        <label>状态
          <select aria-label="按任务状态筛选" value={statusFilter} onChange={event => setStatusFilter(event.target.value)}>
            <option value="all">全部状态</option>
            {Object.entries(STATUS_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </label>
        <label>
          <input type="checkbox" checked={autoRefresh} onChange={(e) => setAutoRefresh(e.target.checked)} />
          实时同步进行中的任务{live ? "（SSE）" : "（轮询回退）"}
        </label>
      </div>
      {visible.length === 0 && <p className="muted">没有符合当前筛选的运行记录。
        <button type="button" className="ghost" onClick={() => { setKindFilter("all"); setStatusFilter("all"); }}>清除筛选</button>
      </p>}
      <div className="task-list">
        {visible.map((task) => {
          const summary = task.summary || {};
          const current = Number(summary.progress_current ?? 0);
          const total = Number(summary.progress_total ?? 0);
          const pct = total > 0 ? Math.min(100, Math.round((current / total) * 100)) : null;
          const libraryTask = task.kind === "scan" || task.kind === "identify:library";
          const pills = formatSummaryPills(summary, libraryTask);
          const cancelKey = `cancel-${task.id}`;
          const retryKey = `retry-${task.id}`;
          return (
            <article key={task.id}>
              <div>
                <span className={`task-state ${task.status}`}>{STATUS_LABELS[task.status] ?? task.status}</span>
                <h2>{taskName(task.kind, summary.only_new)}</h2>
                <p>{task.scope}</p>
                {!task.finished_at && summary.phase === "discover" && <p>正在读取目录…</p>}
                {task.error && <p className="task-error-banner" role="alert">{task.error}</p>}
                {pct !== null && (
                  <div className="task-progress" aria-label="progress">
                    <div style={{ width: `${pct}%` }} />
                    <span>
                      {current}/{total} ({pct}%)
                    </span>
                  </div>
                )}
              </div>
              <div>
                {pills.length > 0 ? (
                  <div className="task-summary-pills">
                    {pills.map((pill) => <span key={pill.key}>{pill.label}</span>)}
                  </div>
                ) : !libraryTask && <code>{JSON.stringify(summary)}</code>}
                <TaskErrors summary={summary} />
              </div>
              <div className="task-actions">
                {!task.finished_at && (
                  <button
                    type="button"
                    disabled={busy === cancelKey || taskAction === cancelKey}
                    onClick={() => {
                      void (async () => {
                        setTaskAction(cancelKey);
                        try {
                          await api.cancelTask(task.id);
                          report(`已请求取消 ${task.kind}`);
                          await onChanged();
                        } catch (error) {
                          report(error instanceof Error ? error.message : String(error));
                        } finally {
                          setTaskAction((prev) => prev === cancelKey ? null : prev);
                        }
                      })();
                    }}
                  >
                    {taskAction === cancelKey ? "取消中…" : "取消"}
                  </button>
                )}
                {task.finished_at && libraryTask &&
                  ["failed", "partial", "cancelled", "interrupted"].includes(task.status) && (
                  <button
                    type="button"
                    disabled={busy === retryKey || taskAction === retryKey}
                    onClick={() => {
                      void (async () => {
                        setTaskAction(retryKey);
                        try {
                          await api.retryTask(task.id);
                          report(`已提交重试 ${task.kind}`);
                          await onChanged();
                        } catch (error) {
                          report(error instanceof Error ? error.message : String(error));
                        } finally {
                          setTaskAction((prev) => prev === retryKey ? null : prev);
                        }
                      })();
                    }}
                  >
                    {taskAction === retryKey ? "重试中…" : "重试"}
                  </button>
                )}
                <time>{task.created_at ? new Date(task.created_at).toLocaleString() : ""}</time>
              </div>
            </article>
          );
        })}
      </div>
    </div>
  );
}
