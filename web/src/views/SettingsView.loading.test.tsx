import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api } from "../api";
import { queryClient } from "../query/client";
import { panSettingsSchema, panStatusSchema } from "../model";
import { SettingsView } from "./SettingsView";

vi.mock("../api", () => ({
  api: {
    panLogin: vi.fn(),
    panLoginStatus: vi.fn(),
    panStatus: vi.fn(),
    panSettings: vi.fn(),
    panOfflineTasks: vi.fn(),
    panPipeline: vi.fn(),
    mediaServer: vi.fn(),
  },
}));
vi.mock("../panels", () => ({
  AliasEditor: () => null,
  CatalogImportEditor: () => null,
  FilterWordsEditor: () => null,
  Libraries: () => null,
  ProviderDiagnostics: () => null,
}));
vi.mock("../components/FieldPrioritySettings", () => ({ FieldPrioritySettings: () => null }));

let root: Root;
let container: HTMLDivElement;
beforeEach(() => {
  queryClient.clear();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.clearAllMocks();
  container = document.createElement("div");
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  queryClient.clear();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("shows status and local settings without requesting downloads or waiting for pipeline", async () => {
  vi.mocked(api.panStatus).mockResolvedValue(
    panStatusSchema.parse({
      provider: "fixture",
      configured: true,
      available: true,
      reason: "ready",
      account: { user_name: "fixture-user" },
    }),
  );
  vi.mocked(api.panSettings).mockResolvedValue(
    panSettingsSchema.parse({
      offline_directory_id: null,
      strm_enabled: false,
      strm_output_root: null,
      strm_url_prefix: "/media",
      use_proxy: false,
      client_id: "fixture-client",
      client_secret_set: false,
    }),
  );
  vi.mocked(api.panOfflineTasks).mockReturnValue(new Promise(() => undefined));
  vi.mocked(api.panPipeline).mockReturnValue(new Promise(() => undefined));
  vi.mocked(api.mediaServer).mockRejectedValue(new Error("not configured"));
  await act(async () =>
    root.render(
      <SettingsView navigate={vi.fn()} busy={null} run={async () => undefined} report={() => undefined} />,
    ),
  );
  expect(container.textContent).toContain("fixture-user");
  expect(api.panOfflineTasks).not.toHaveBeenCalled();
  expect(container.textContent).toContain("fixture · 可用");
  expect(container.textContent).toContain("正在读取管线状态");
  expect([...container.querySelectorAll("input")].some((input) => input.value === "fixture-client")).toBe(
    true,
  );
});

it("shows a failed pipeline read separately from the saved settings", async () => {
  vi.mocked(api.panStatus).mockResolvedValue(
    panStatusSchema.parse({
      provider: "fixture",
      configured: true,
      available: true,
      reason: "ready",
    }),
  );
  vi.mocked(api.panSettings).mockResolvedValue(
    panSettingsSchema.parse({
      offline_directory_id: null,
      strm_enabled: false,
      strm_output_root: null,
      strm_url_prefix: "/media",
      use_proxy: false,
      client_id: "preserved",
      client_secret_set: false,
    }),
  );
  vi.mocked(api.panPipeline).mockRejectedValue(new Error("timeout"));
  vi.mocked(api.mediaServer).mockRejectedValue(new Error("not configured"));
  await act(async () =>
    root.render(
      <SettingsView navigate={vi.fn()} busy={null} run={async () => undefined} report={() => undefined} />,
    ),
  );
  expect(container.textContent).toContain("管线状态读取失败");
  expect(container.textContent).not.toContain("正在读取管线状态");
  expect([...container.querySelectorAll("input")].some((input) => input.value === "preserved")).toBe(true);
});

it("polls one QR session at a time and ignores late success for the replaced code", async () => {
  vi.useFakeTimers();
  vi.mocked(api.panStatus).mockResolvedValue(
    panStatusSchema.parse({ provider: "fixture", configured: true, available: true, reason: "ready" }),
  );
  vi.mocked(api.panSettings).mockResolvedValue(
    panSettingsSchema.parse({
      offline_directory_id: null,
      strm_enabled: false,
      strm_output_root: null,
      strm_url_prefix: "/media",
      use_proxy: false,
      client_id: "fixture",
      client_secret_set: false,
    }),
  );
  vi.mocked(api.panPipeline).mockReturnValue(new Promise(() => undefined));
  vi.mocked(api.mediaServer).mockRejectedValue(new Error("not configured"));
  vi.mocked(api.panLogin)
    .mockResolvedValueOnce({ id: "first", qr_code: "QQ==" })
    .mockResolvedValueOnce({ id: "second", qr_code: "Qg==" });
  let finish!: (status: { state: string }) => void;
  vi.mocked(api.panLoginStatus)
    .mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    )
    .mockResolvedValueOnce({ state: "expired" });
  const report = vi.fn();
  await act(async () =>
    root.render(
      <SettingsView navigate={vi.fn()} busy={null} run={(_, action) => action()} report={report} />,
    ),
  );
  const login = [...container.querySelectorAll("button")].find(
    (button) => button.textContent === "二维码登录",
  )!;
  await act(async () => login.click());
  await act(async () => {
    await vi.advanceTimersByTimeAsync(6500);
  });
  expect(api.panLoginStatus).toHaveBeenCalledTimes(1);
  const signal = vi.mocked(api.panLoginStatus).mock.calls[0]![1]!;
  await act(async () => login.click());
  expect(signal.aborted).toBe(true);
  await act(async () => finish({ state: "ok" }));
  expect(report).not.toHaveBeenCalledWith("115 登录成功");
  await act(async () => {
    await vi.advanceTimersByTimeAsync(6000);
  });
  expect(api.panLoginStatus).toHaveBeenCalledTimes(2);
  expect(api.panLoginStatus).toHaveBeenLastCalledWith("second", expect.any(AbortSignal));
});
