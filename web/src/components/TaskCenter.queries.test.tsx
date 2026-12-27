import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { notifyManager } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api } from "../api";
import { queryClient } from "../query/client";
import { TaskCenter } from "./TaskCenter";

vi.mock("../api", () => ({ api: { panOfflineTasks: vi.fn(), cancelTask: vi.fn(), retryTask: vi.fn() } }));
vi.mock("../hooks/useTaskUpdates", () => ({ useTaskUpdates: () => true }));
let root: Root;
let container: HTMLDivElement;
beforeEach(() => {
  queryClient.clear();
  notifyManager.setScheduler(queueMicrotask);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.mocked(api.panOfflineTasks).mockClear().mockResolvedValue([]);
  container = document.createElement("div");
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  queryClient.clear();
  vi.unstubAllGlobals();
});

it("leaves offline tasks to the downloads page while receiving task snapshots", async () => {
  for (let progress = 0; progress < 5; progress++) {
    await act(async () =>
      root.render(
        <TaskCenter
          tasks={[
            {
              id: "task",
              kind: "scan",
              scope: "fixture",
              status: "running",
              summary: { progress },
              error: null,
              created_at: "",
              finished_at: null,
            },
          ]}
          busy={null}
          onChanged={async () => undefined}
          report={() => undefined}
        />,
      ),
    );
  }
  expect(api.panOfflineTasks).not.toHaveBeenCalled();
});

it("combines task type and status filters and clears empty results", async () => {
  const tasks = (
    [
      ["scan", "failed"],
      ["scan", "succeeded"],
      ["translate", "running"],
    ] as const
  ).map(([kind, status], i) => ({
    id: String(i),
    kind,
    status,
    scope: "fixture",
    summary: {},
    error: null,
    created_at: "",
    finished_at: null,
  }));
  await act(async () =>
    root.render(<TaskCenter tasks={tasks} busy={null} onChanged={vi.fn()} report={vi.fn()} />),
  );
  async function choose(label: string, value: string) {
    const field = container.querySelector<HTMLSelectElement>(`[aria-label="${label}"]`)!;
    await act(async () => {
      field.value = value;
      field.dispatchEvent(new Event("change", { bubbles: true }));
    });
  }
  await choose("按任务状态筛选", "failed");
  expect(container.querySelectorAll(".task-list article")).toHaveLength(1);
  expect(container.querySelector(".task-state")?.textContent).toBe("失败");
  await choose("按任务类型筛选", "translate");
  expect(container.querySelectorAll(".task-list article")).toHaveLength(0);
  await act(async () =>
    [...container.querySelectorAll("button")].find((node) => node.textContent === "清除筛选")!.click(),
  );
  expect(container.querySelectorAll(".task-list article")).toHaveLength(3);
});

it("keeps each pending task action disabled until its own request settles", async () => {
  const running = {
    id: "a",
    kind: "scan",
    scope: "one",
    status: "running",
    summary: {},
    error: null,
    created_at: "",
    finished_at: null,
  };
  const failed = { ...running, id: "b", status: "failed", finished_at: "done" };
  let cancel!: () => void;
  let retry!: () => void;
  vi.mocked(api.cancelTask).mockImplementation(
    () =>
      new Promise((resolve) => {
        cancel = () => resolve(running);
      }),
  );
  vi.mocked(api.retryTask).mockImplementation(
    () =>
      new Promise((resolve) => {
        retry = () => resolve(failed);
      }),
  );
  await act(async () =>
    root.render(
      <TaskCenter
        tasks={[running, failed, { ...running, id: "c", status: "cancel_requested" }]}
        busy={null}
        onChanged={vi.fn()}
        report={vi.fn()}
      />,
    ),
  );
  const rows = container.querySelectorAll(".task-list article");
  const cancelButton = rows[0]!.querySelector("button")!;
  const retryButton = rows[1]!.querySelector("button")!;
  await act(async () => cancelButton.click());
  await act(async () => retryButton.click());
  expect(retryButton.disabled).toBe(true);
  expect(cancelButton.disabled).toBe(true);
  await act(async () => retry());
  expect(retryButton.disabled).toBe(false);
  expect(cancelButton.disabled).toBe(true);
  await act(async () => cancelButton.click());
  expect(api.cancelTask).toHaveBeenCalledOnce();
  await act(async () => cancel());
  expect(cancelButton.disabled).toBe(false);
  expect(rows[2]!.querySelector("button:not(:disabled)")).toBeNull();
});

it("shows the scan mode, completed progress and readable failure examples", async () => {
  const summary = {
    only_new: true,
    background: true,
    progress_current: 10,
    progress_total: 10,
    updated: 3,
    sidecars_updated: 2,
    errors: 3,
    error_examples: ["Film.nfo: invalid NFO", "Other.nfo: NFO code conflict"],
  };
  await act(async () =>
    root.render(
      <TaskCenter
        tasks={[
          {
            id: "task",
            kind: "scan",
            scope: "fixture",
            status: "partial",
            summary,
            error: null,
            created_at: "",
            finished_at: "done",
          },
        ]}
        busy={null}
        onChanged={vi.fn()}
        report={vi.fn()}
      />,
    ),
  );
  const row = container.querySelector(".task-list article")!;
  expect(row.querySelector("h2")?.textContent).toBe("增量扫描");
  expect(row.textContent).toContain("10/10 (100%)");
  expect(row.textContent).toContain("其中仅旁车变化: 2");
  expect(row.textContent).not.toContain("background");
  expect(row.querySelector("summary")?.textContent).toBe("查看前 2 条错误");
  expect([...row.querySelectorAll("li")].map((li) => li.textContent)).toEqual(summary.error_examples);
  expect(row.textContent).toContain("重试");
});
