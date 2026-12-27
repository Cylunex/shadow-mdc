import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../api";
import { Icon } from "../components/Icon";
import { IdentifyByUrlPanel } from "../components/IdentifyByUrlPanel";
import { queryCatalog } from "../lib/catalogQuery";
import type { CodeMatch } from "./PlaylistMembers";
import {
  OfflineDirectoryPicker,
  offlineDestinationReady,
  offlineDirectoryLabel,
  offlineTaskLabel,
} from "../components/OfflineDownloadDialog";
import type { PageView } from "../components/TopNav";
import { queryClient } from "../query/client";
import { resources } from "../query/resources";

type Actions = { onOpenWork: (id: string) => void; navigate: (page: PageView) => void };

export function IntakeView({
  onOpenWork,
  navigate,
  onChanged,
  work,
}: Actions & {
  onChanged: () => void;
  work?: { id: string; title: string };
}) {
  const [directory, setDirectory] = useState("");
  const status = useQuery(resources.panStatus(), queryClient);
  const pan = status.data;
  const ready = offlineDestinationReady(pan, directory);
  const [code, setCode] = useState("");
  const [link, setLink] = useState("");
  async function workId() {
    if (work) return work.id;
    const [match] = await queryCatalog<CodeMatch[]>("works/resolve-codes", { codes: [code.trim()] });
    if (match?.status === "ambiguous") throw new Error("此番号对应多部作品，请从具体作品详情提交离线任务。");
    if (match?.status !== "matched" || !match.work)
      throw new Error("片库中没有匹配此番号的作品，请先查找并建档。");
    return match.work.id;
  }
  const offline = useMutation(
    {
      mutationFn: async () =>
        api.panOfflineIntake({
          work_id: await workId(),
          url: link.trim(),
          directory_id: directory.trim() || undefined,
        }),
      onSuccess: () => setLink(""),
    },
    queryClient,
  );
  return (
    <section className="panel-section flow-page">
      <header>
        <h1>添加资源</h1>
      </header>
      <div className={work ? undefined : "flow-columns"}>
        {!work && (
          <IdentifyByUrlPanel
            onOpenWork={onOpenWork}
            onSearch={() => navigate("search")}
            onIdentified={(primary) => {
              onChanged();
              if (primary && !link && !offline.isPending) {
                setCode(primary);
                offline.reset();
              }
            }}
          />
        )}
        <form
          className="flow-panel"
          onSubmit={(e) => {
            e.preventDefault();
            if (ready && (work || code.trim()) && link.trim() && !offline.isPending) offline.mutate();
          }}
        >
          <h2>
            <Icon name="down" /> 网盘离线
          </h2>
          {work ? (
            <p>
              将资源添加到 <strong>{work.title}</strong>
            </p>
          ) : (
            <>
              <p>给已建档作品添加资源，提交前会核对番号是否唯一。</p>
              <label>
                已有作品番号
                <input
                  required
                  value={code}
                  disabled={offline.isPending}
                  onChange={(e) => {
                    setCode(e.target.value);
                    offline.reset();
                  }}
                />
              </label>
            </>
          )}
          <label>
            磁力或分享链接
            <input
              required
              pattern="(magnet:|https?://).+"
              value={link}
              autoComplete="off"
              disabled={offline.isPending}
              onChange={(e) => {
                setLink(e.target.value);
                offline.reset();
              }}
            />
          </label>
          {status.isPending ? (
            <p>正在读取网盘设置…</p>
          ) : pan?.connected ? (
            <OfflineDirectoryPicker
              key={pan.backend}
              pan={pan}
              value={directory}
              onChange={setDirectory}
              disabled={offline.isPending}
            />
          ) : (
            <p>
              {status.error?.message ?? "还没有连接网盘。"}{" "}
              <button type="button" className="ghost" onClick={() => navigate("settings")}>
                网盘设置
              </button>
            </p>
          )}
          <div className="flow-actions">
            <button disabled={!ready || offline.isPending || !link.trim() || (!work && !code.trim())}>
              {offline.isPending ? "提交中…" : "提交离线任务"}
            </button>
            <button type="button" className="ghost" onClick={() => navigate("downloads")}>
              查看进度
            </button>
          </div>
          {offline.error && <p role="alert">{offline.error.message}</p>}
          {offline.data && (
            <p role="status">
              已提交 · {offlineTaskLabel(offline.data)} · {offlineDirectoryLabel(offline.data)}
            </p>
          )}
        </form>
      </div>
      {!work && (
        <div className="flow-actions">
          <span className="muted">已有媒体文件？</span>
          <button className="ghost" onClick={() => navigate("libraries")}>
            扫描与整理
          </button>
          <button className="ghost" onClick={() => navigate("subscriptions")}>
            订阅演员新作
          </button>
          <button className="ghost" onClick={() => navigate("rankings")}>
            从榜单收集
          </button>
        </div>
      )}
    </section>
  );
}

export function DownloadsView({
  onOpenWork,
  navigate,
  report,
}: Actions & { report: (message: string) => void }) {
  const [offlineFilter, setOfflineFilter] = useState("all");
  const [offlineAction, setOfflineAction] = useState<string | null>(null);
  const offline = useQuery(
    {
      ...resources.offlineList(),
      refetchInterval: (q) => (q.state.data?.some((task) => task.status === "running") ? 5_000 : false),
    },
    queryClient,
  );
  const offlineTasks = offline.data ?? [];
  const visibleOffline = offlineTasks.filter(
    (task) =>
      offlineFilter === "all" ||
      task.status === offlineFilter ||
      (offlineFilter === "done" && task.status === "completed"),
  );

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

  return (
    <section className="flow-page offline-task-panel" aria-label="离线任务">
      <div className="flow-actions">
        <h1>离线进度</h1>
        <select
          aria-label="筛选离线任务状态"
          value={offlineFilter}
          onChange={(event) => setOfflineFilter(event.target.value)}
        >
          <option value="all">最近全部</option>
          <option value="running">进行中</option>
          <option value="done">已完成</option>
          <option value="failed">失败</option>
          <option value="cancelled">已取消</option>
        </select>
        <button className="ghost" disabled={offline.isFetching} onClick={() => void offline.refetch()}>
          刷新进度
        </button>
        <button onClick={() => navigate("intake")}>添加资源</button>
      </div>
      {offline.isPending && <p role="status">正在读取离线任务…</p>}
      {offline.isError && <p role="alert">{offline.error.message}</p>}
      {offline.isSuccess && !visibleOffline.length && <p className="muted">最近任务中没有该状态的记录。</p>}
      <div className="magnet-list">
        {visibleOffline.map((task) => (
          <article className="offline-task-row" key={task.id}>
            <strong>{task.remote_name || task.info_hash.slice(0, 16)}</strong>
            <small className="muted">
              {offlineTaskLabel(task)}
              {task.attempt_count && task.attempt_count > 1 ? ` · 第${task.attempt_count}次` : ""}
            </small>
            <small className="muted">
              {offlineDirectoryLabel(task)} · {new Date(task.created_at).toLocaleString()}
            </small>
            {task.error ? <small className="danger-text">{task.error}</small> : null}
            <div className="offline-directory-actions">
              <button type="button" className="ghost" onClick={() => onOpenWork(task.work_id)}>
                作品详情
              </button>
              {task.can_switch && (
                <button
                  type="button"
                  className="ghost"
                  disabled={offlineAction !== null}
                  onClick={() => void controlOffline(task.id, "next")}
                >
                  换磁力
                </button>
              )}
              {task.can_cancel &&
                task.status === "running" &&
                !["cancelling", "switching", "submitting"].includes(task.download_state ?? "") && (
                  <button
                    type="button"
                    className="ghost"
                    disabled={offlineAction !== null}
                    onClick={() => void controlOffline(task.id, "cancel")}
                  >
                    取消下载
                  </button>
                )}
            </div>
          </article>
        ))}
      </div>
    </section>
  );
}
