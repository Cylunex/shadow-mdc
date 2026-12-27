import { useEffect, useRef, useState } from "react";
import { z } from "zod";
import { useStableCallback } from "../hooks/useStableCallback";
import { useSessionState } from "../hooks/useSessionState";
import { api } from "../api";
import { queryClient } from "../query/client";
import { resources } from "../query/resources";
import { FieldPrioritySettings } from "../components/FieldPrioritySettings";
import { NotificationTargets } from "./NotificationTargets";
import type { PageView } from "../components/TopNav";
import type { MediaServerSettings, OpenListTest, PanPipeline, PanSettings, PanStatus } from "../model";
import { AliasEditor, CatalogImportEditor, FilterWordsEditor, ProviderDiagnostics } from "../panels";

type RefreshMode = "none" | "works" | "actors" | "inbox" | "tasks" | "core" | "all";

type Props = {
  navigate: (page: PageView) => void;
  busy: string | null;
  run: (key: string, action: () => Promise<void>, refresh?: RefreshMode) => Promise<void>;
  report: (message: string) => void;
};

const sectionSchema = z.enum(["all", "pan", "library", "scraping"]);

export function SettingsView({ navigate, busy, run, report }: Props) {
  const [section, setSection] = useSessionState("mdc:settings-section", sectionSchema, "all");
  const [pan, setPan] = useState<PanStatus | null>(null);
  const [panError, setPanError] = useState<string | null>(null);
  const [panSettings, setPanSettings] = useState<PanSettings | null>(null);
  const [media, setMedia] = useState<MediaServerSettings | null>(null);
  const [notificationRevision, setNotificationRevision] = useState(0);
  const [mediaError, setMediaError] = useState<string | null>(null);
  const [qr, setQr] = useState<{ id: string; qr_code: string } | null>(null);
  const [loginState, setLoginState] = useState<string | null>(null);
  const [dirDraft, setDirDraft] = useState("");
  const [clientIdDraft, setClientIdDraft] = useState("");
  const [clientSecretDraft, setClientSecretDraft] = useState("");
  // null = keep the stored STRM token; "" = clear; other = new token.
  const [strmTokenDraft, setStrmTokenDraft] = useState<string | null>(null);
  const [accessTokenDraft, setAccessTokenDraft] = useState("");
  const [refreshTokenDraft, setRefreshTokenDraft] = useState("");
  const [browseId, setBrowseId] = useState("0");
  // OpenList backend drafts. Secrets are write-only: "" in a draft means "keep".
  const [olTokenDraft, setOlTokenDraft] = useState("");
  const [olUserDraft, setOlUserDraft] = useState("");
  const [olPasswordDraft, setOlPasswordDraft] = useState("");
  const [olTest, setOlTest] = useState<OpenListTest | null>(null);
  const [olBrowsePath, setOlBrowsePath] = useState("/");
  const [olBrowseItems, setOlBrowseItems] = useState<Array<{ name: string; path: string }>>([]);
  const [browseItems, setBrowseItems] = useState<Array<{ id: string; name: string; is_directory: boolean }>>(
    [],
  );
  const [pipeline, setPipeline] = useState<PanPipeline | null>(null);
  const [pipelineError, setPipelineError] = useState(false);
  const pipelineRead = useRef(0);
  const panRead = useRef(0);

  const reloadPipeline = useStableCallback(async () => {
    const generation = ++pipelineRead.current;
    setPipelineError(false);
    try {
      const value = await queryClient.fetchQuery(resources.pipeline());
      if (generation === pipelineRead.current)
        setPipeline(value.stages.strm.scan_pending ? { ...value } : value);
    } catch {
      if (generation !== pipelineRead.current) return;
      setPipelineError(true);
      throw new Error("管线状态读取失败，请稍后重试");
    }
  });
  const sampleAttempts = useRef(0);
  useEffect(() => {
    if (!pipeline?.stages.strm.scan_pending) {
      sampleAttempts.current = 0;
      return;
    }
    if (pipelineError || sampleAttempts.current >= 5) return;
    const timer = window.setTimeout(
      () => {
        sampleAttempts.current++;
        void reloadPipeline().catch(() => undefined);
      },
      Math.min(4000, 800 * 2 ** sampleAttempts.current),
    );
    return () => window.clearTimeout(timer);
  }, [pipeline, pipelineError, reloadPipeline]);

  const reloadPan = useStableCallback(async () => {
    const generation = ++panRead.current;
    await Promise.all([
      queryClient
        .fetchQuery(resources.panStatus())
        .then((value) => {
          if (generation === panRead.current) {
            setPan(value);
            setPanError(null);
          }
        })
        .catch((error: unknown) => {
          if (generation !== panRead.current) return;
          setPan(null);
          setPanError(error instanceof Error ? error.message : String(error));
          throw error;
        }),
      api
        .panSettings()
        .then((settings) => {
          if (generation !== panRead.current) return;
          setPanSettings(settings);
          setDirDraft(settings.offline_directory_id ?? "");
          setClientIdDraft(settings.client_id);
          setClientSecretDraft("");
          setOlUserDraft(settings.openlist_username ?? "");
          setOlBrowsePath(settings.openlist_offline_path || "/");
        })
        .catch(() => undefined),
      reloadPipeline().catch(() => undefined),
    ]);
  });

  const mediaRead = useRef(0);
  const reloadMedia = useStableCallback(async () => {
    const generation = ++mediaRead.current;
    setMediaError(null);
    try {
      const value = await api.mediaServer();
      if (generation === mediaRead.current) setMedia(value);
    } catch (error) {
      if (generation !== mediaRead.current) return;
      setMedia(null);
      setMediaError(error instanceof Error ? error.message : String(error));
    }
  });

  const cancelReads = useStableCallback(() => {
    ++panRead.current;
    ++pipelineRead.current;
    ++mediaRead.current;
  });
  useEffect(() => {
    void reloadPan().catch(() => undefined);
    void reloadMedia();
    return cancelReads;
  }, [cancelReads, reloadMedia, reloadPan]);

  const notify = useStableCallback(report);
  useEffect(() => {
    if (!qr) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: number;
    async function poll(id: string) {
      try {
        const status = await api.panLoginStatus(id, signal);
        if (signal.aborted) return;
        setLoginState(status.state);
        if (status.state === "ok") {
          setQr(null);
          notify("115 登录成功");
          void reloadPan().catch(() => undefined);
          return;
        }
        if (["expired", "canceled", "error"].includes(status.state)) {
          notify(`115 登录结束：${status.state}${status.error ? " — " + status.error : ""}`);
          return;
        }
      } catch {
        // A transient failure should not end an otherwise valid login.
      }
      if (!signal.aborted) timer = window.setTimeout(() => void poll(id), 2000);
    }
    timer = window.setTimeout(() => void poll(qr.id), 2000);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [qr, notify, reloadPan]);

  return (
    <section className="panel-section settings-view">
      <div className="section-hero compact">
        <div>
          <p className="eyebrow">SYSTEM</p>
          <h1>设置</h1>
          <p className="muted">媒体库、来源、Emby 深链与 115 云下载 / STRM。</p>
        </div>
      </div>

      <div className="settings-section-tabs" role="tablist" aria-label="设置分区">
        {(
          [
            ["all", "全部"],
            ["pan", "网盘与管线"],
            ["library", "媒体库与 Emby"],
            ["scraping", "刮削与词典"],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            type="button"
            role="tab"
            aria-selected={section === key}
            className={section === key ? "active" : "ghost"}
            onClick={() => setSection(key)}
          >
            {label}
          </button>
        ))}
      </div>

      <div className="settings-grid" style={{ display: section === "scraping" ? "none" : undefined }}>
        <article className="settings-card" style={{ display: section === "library" ? "none" : undefined }}>
          <h2>115 网盘</h2>
          {panSettings && (
            <label>
              <span>网盘后端</span>
              <select
                value={panSettings.pan_backend}
                onChange={(e) => {
                  const pan_backend = e.target.value as "115_open" | "openlist";
                  void run(
                    "pan-backend",
                    async () => {
                      const saved = await api.savePanBackend({ pan_backend });
                      setPanSettings(saved);
                      setOlTest(null);
                      await reloadPan();
                      report(
                        pan_backend === "openlist" ? "已切换到 OpenList 后端" : "已切换到 115 Open 后端",
                      );
                    },
                    "none",
                  );
                }}
                disabled={busy === "pan-backend"}
              >
                <option value="115_open">115 Open 平台（二维码登录 / Token 导入）</option>
                <option value="openlist">OpenList（使用已挂载 115 的 OpenList）</option>
              </select>
            </label>
          )}
          <p className="muted">
            {pan
              ? `${pan.provider} · ${pan.available ? "可用" : "不可用"} — ${pan.reason}`
              : panError
                ? `状态读取失败：${panError}`
                : "正在读取 /api/pan/status…"}
          </p>
          {panError && (
            <button type="button" className="ghost" onClick={() => void reloadPan().catch(() => undefined)}>
              重试读取网盘状态
            </button>
          )}
          {pan?.needs_relogin && (
            <p className="danger-text" role="alert">
              需要重新登录：
              {pan.backend === "openlist"
                ? "OpenList 拒绝了已保存的令牌 / 密码，已清除，请重新填写凭据。"
                : "115 拒绝了已保存的登录，已清除，请重新扫码登录。"}
            </p>
          )}
          {pan?.account && (
            <p className="muted">
              账号 {pan.account.user_name || pan.account.user_id || "已连接"}
              {pan.account.expires_at ? ` · token 至 ${pan.account.expires_at}` : ""}
            </p>
          )}
          {panSettings?.pan_backend === "openlist" && (
            <form
              className="settings-form"
              style={{ marginTop: 12 }}
              onSubmit={(event) => {
                event.preventDefault();
                void run(
                  "openlist-save",
                  async () => {
                    const saved = await api.savePanBackend({
                      openlist_base_url: panSettings.openlist_base_url?.trim() || null,
                      openlist_strm_base_url: panSettings.openlist_strm_base_url?.trim() || null,
                      openlist_offline_path: panSettings.openlist_offline_path?.trim() || null,
                      openlist_offline_tool: panSettings.openlist_offline_tool.trim() || "115 Cloud",
                      openlist_delete_policy: panSettings.openlist_delete_policy,
                      openlist_strm_sign: panSettings.openlist_strm_sign,
                    });
                    const secrets: { token?: string; username?: string; password?: string } = {};
                    if (olTokenDraft.trim()) secrets.token = olTokenDraft.trim();
                    if (olUserDraft.trim() !== (saved.openlist_username ?? ""))
                      secrets.username = olUserDraft.trim();
                    if (olPasswordDraft) secrets.password = olPasswordDraft;
                    if (Object.keys(secrets).length > 0) await api.saveOpenListCredentials(secrets);
                    setOlTokenDraft("");
                    setOlPasswordDraft("");
                    await reloadPan();
                    report("OpenList 设置已保存");
                  },
                  "none",
                );
              }}
            >
              <p className="roadmap-note">
                离线下载、目录遍历和 STRM 全部通过 OpenList API 完成，115 凭证只保存在 OpenList 里。 OpenList
                需已挂载 115 存储（115 Cloud 或 115 Open 驱动），离线工具名需与挂载驱动对应。
              </p>
              <label>
                <span>OpenList 地址（本服务访问用）</span>
                <input
                  value={panSettings.openlist_base_url ?? ""}
                  onChange={(e) =>
                    setPanSettings({ ...panSettings, openlist_base_url: e.target.value || null })
                  }
                  placeholder="http://192.168.0.2:5244"
                />
              </label>
              <label>
                <span>API Token{panSettings.openlist_token_set ? "（已设置，留空保持不变）" : ""}</span>
                <input
                  type="password"
                  autoComplete="off"
                  value={olTokenDraft}
                  onChange={(e) => setOlTokenDraft(e.target.value)}
                  placeholder="OpenList 管理 → 设置 → 其他 → 令牌；或下方填用户名/密码"
                />
              </label>
              <div className="magnet-row" style={{ gridTemplateColumns: "1fr 1fr" }}>
                <input
                  value={olUserDraft}
                  autoComplete="off"
                  onChange={(e) => setOlUserDraft(e.target.value)}
                  placeholder="用户名（可选）"
                />
                <input
                  type="password"
                  autoComplete="off"
                  value={olPasswordDraft}
                  onChange={(e) => setOlPasswordDraft(e.target.value)}
                  placeholder={panSettings.openlist_password_set ? "密码已设置，留空保持" : "密码（可选）"}
                />
              </div>
              <label>
                <span>离线目标路径（OpenList 内 115 挂载下的目录）</span>
                <input
                  value={panSettings.openlist_offline_path ?? ""}
                  onChange={(e) =>
                    setPanSettings({ ...panSettings, openlist_offline_path: e.target.value || null })
                  }
                  placeholder="/115/云下载"
                />
              </label>
              <div className="magnet-row" style={{ gridTemplateColumns: "1fr auto auto" }}>
                <input
                  value={olBrowsePath}
                  onChange={(e) => setOlBrowsePath(e.target.value)}
                  placeholder="浏览路径"
                />
                <button
                  type="button"
                  className="secondary"
                  disabled={!pan?.connected || busy === "openlist-browse"}
                  onClick={() => {
                    void run(
                      "openlist-browse",
                      async () => {
                        const page = await api.openListFiles(olBrowsePath || "/", 1);
                        setOlBrowseItems(page.items.filter((item) => item.is_directory));
                        report(`已加载 ${page.items.length} 项`);
                      },
                      "none",
                    );
                  }}
                >
                  浏览
                </button>
                <button
                  type="button"
                  className="ghost"
                  onClick={() => setPanSettings({ ...panSettings, openlist_offline_path: olBrowsePath })}
                >
                  选用当前
                </button>
              </div>
              {olBrowseItems.length > 0 && (
                <ul className="muted" style={{ maxHeight: 160, overflow: "auto", paddingLeft: 18 }}>
                  {olBrowseItems.map((item) => (
                    <li key={item.path}>
                      <button
                        type="button"
                        className="ghost"
                        onClick={() => {
                          setOlBrowsePath(item.path);
                          setPanSettings({ ...panSettings, openlist_offline_path: item.path });
                        }}
                      >
                        {item.name}
                      </button>
                    </li>
                  ))}
                </ul>
              )}
              <label>
                <span>离线工具（tool）</span>
                <input
                  list="openlist-tools"
                  value={panSettings.openlist_offline_tool}
                  onChange={(e) => setPanSettings({ ...panSettings, openlist_offline_tool: e.target.value })}
                  placeholder="115 Cloud"
                />
                <datalist id="openlist-tools">
                  <option value="115 Cloud" />
                  <option value="115 Open" />
                </datalist>
              </label>
              <label>
                <span>删除策略（delete_policy）</span>
                <select
                  value={panSettings.openlist_delete_policy}
                  onChange={(e) => setPanSettings({ ...panSettings, openlist_delete_policy: e.target.value })}
                >
                  <option value="delete_on_upload_succeed">delete_on_upload_succeed（默认）</option>
                  <option value="delete_on_upload_failed">delete_on_upload_failed</option>
                  <option value="delete_never">delete_never</option>
                  <option value="delete_always">delete_always</option>
                </select>
              </label>
              <label>
                <span>STRM 中的 OpenList 地址（Emby 访问用，可选）</span>
                <input
                  value={panSettings.openlist_strm_base_url ?? ""}
                  onChange={(e) =>
                    setPanSettings({ ...panSettings, openlist_strm_base_url: e.target.value || null })
                  }
                  placeholder="留空 = 与上面的 OpenList 地址相同"
                />
              </label>
              <label className="check-line">
                <input
                  type="checkbox"
                  checked={panSettings.openlist_strm_sign}
                  onChange={(e) => setPanSettings({ ...panSettings, openlist_strm_sign: e.target.checked })}
                />
                /d 链接附带 ?sign=（OpenList 开启签名时勾选）
              </label>
              <div className="command-bar-row" style={{ gap: "0.5rem", flexWrap: "wrap" }}>
                <button type="submit" disabled={busy === "openlist-save"}>
                  保存 OpenList 设置
                </button>
                <button
                  type="button"
                  className="secondary"
                  disabled={busy === "openlist-test"}
                  onClick={() => {
                    void run(
                      "openlist-test",
                      async () => {
                        const result = await api.testOpenList();
                        setOlTest(result);
                        report(
                          result.ok
                            ? `OpenList 连接正常：${result.detail ?? ""}`
                            : `OpenList 连接失败：${result.detail ?? ""}`,
                        );
                      },
                      "none",
                    );
                  }}
                >
                  测试连接
                </button>
                <button
                  type="button"
                  className="ghost"
                  disabled={busy === "openlist-clear"}
                  onClick={() => {
                    void run(
                      "openlist-clear",
                      async () => {
                        await api.clearOpenListCredentials();
                        setOlUserDraft("");
                        await reloadPan();
                        report("已清除 OpenList 凭证");
                      },
                      "none",
                    );
                  }}
                >
                  清除凭证
                </button>
              </div>
              {olTest && (
                <p className="muted">
                  {olTest.ok ? "✓" : "✗"} 用户 {olTest.user ?? "—"}
                  {olTest.target_path
                    ? ` · 目标 ${olTest.target_path}：${olTest.target_ok ? `可访问（${olTest.target_entries ?? 0} 项${olTest.target_writable === false ? "，无写权限" : ""}）` : "不可访问"}`
                    : ""}
                  {olTest.tools ? ` · 可用工具 ${olTest.tools.join(" / ")}` : ""}
                  {olTest.detail ? ` — ${olTest.detail}` : ""}
                </p>
              )}
            </form>
          )}
          {panSettings?.pan_backend !== "openlist" && (
            <>
              <p className="roadmap-note">
                使用 Open Platform 设备码 + PKCE 登录。默认 client_id={pan?.client_id || "100197303"}
                （社区临时应用，建议在 open.115.com 申请自有应用并通过 SHADOW_MDC_PAN_CLIENT_ID 配置）。
                磁力仍保存在本地；「推到 115 离线」是单独动作。建议 115 请求直连（勿经代理），以免触发风控。
              </p>
              <div className="magnet-row" style={{ gridTemplateColumns: "1fr auto auto" }}>
                <span>{pan?.connected ? "已登录" : "未登录"}</span>
                <button
                  type="button"
                  disabled={busy === "pan-login"}
                  onClick={() => {
                    void run(
                      "pan-login",
                      async () => {
                        setQr(null);
                        const started = await api.panLogin();
                        setQr(started);
                        setLoginState("waiting");
                        report("请使用 115 App 扫描二维码");
                      },
                      "none",
                    );
                  }}
                >
                  二维码登录
                </button>
                <button
                  type="button"
                  className="secondary"
                  disabled={!pan?.connected || busy === "pan-disconnect"}
                  onClick={() => {
                    void run(
                      "pan-disconnect",
                      async () => {
                        setQr(null);
                        await api.panDisconnect();
                        await reloadPan();
                        report("已断开 115");
                      },
                      "none",
                    );
                  }}
                >
                  断开
                </button>
              </div>
              {qr && (
                <div style={{ marginTop: 12, textAlign: "center" }}>
                  <img
                    alt="115 login QR"
                    src={`data:image/png;base64,${qr.qr_code}`}
                    style={{ width: 220, height: 220, background: "#fff", borderRadius: 8 }}
                  />
                  <p className="muted">状态：{loginState || "waiting"}</p>
                </div>
              )}

              <form
                className="settings-form"
                style={{ marginTop: 16 }}
                onSubmit={(event) => {
                  event.preventDefault();
                  void run(
                    "pan-import-tokens",
                    async () => {
                      await api.panImportTokens({
                        access_token: accessTokenDraft,
                        refresh_token: refreshTokenDraft,
                      });
                      setAccessTokenDraft("");
                      setRefreshTokenDraft("");
                      await reloadPan();
                      report("OpenList Token 已导入");
                    },
                    "none",
                  );
                }}
              >
                <label>
                  <span>OpenList 115 access_token</span>
                  <input
                    type="password"
                    autoComplete="off"
                    value={accessTokenDraft}
                    onChange={(e) => setAccessTokenDraft(e.target.value)}
                  />
                </label>
                <label>
                  <span>OpenList 115 refresh_token</span>
                  <input
                    type="password"
                    autoComplete="off"
                    value={refreshTokenDraft}
                    onChange={(e) => setRefreshTokenDraft(e.target.value)}
                  />
                </label>
                <p className="muted">
                  Token 来自 OpenList 的 115 Open 存储；使用与 OpenList/Miyabi 相同的社区 client_id
                  100197303。导入可能使旧 refresh slot 失效（115 约允许 2 个）。
                </p>
                <button
                  type="submit"
                  disabled={!accessTokenDraft || !refreshTokenDraft || busy === "pan-import-tokens"}
                >
                  导入 OpenList Token
                </button>
              </form>
            </>
          )}

          {panSettings && (
            <form
              className="settings-form"
              style={{ marginTop: 16 }}
              onSubmit={(event) => {
                event.preventDefault();
                void run(
                  "pan-settings",
                  async () => {
                    const openlistMode = panSettings.pan_backend === "openlist";
                    const saved = await api.savePanSettings({
                      ...panSettings,
                      ...(openlistMode ? {} : { client_id: clientIdDraft.trim() }),
                      ...(!openlistMode && clientSecretDraft.trim()
                        ? { client_secret: clientSecretDraft.trim() }
                        : {}),
                      ...(strmTokenDraft !== null ? { strm_token: strmTokenDraft.trim() } : {}),
                      offline_directory_id: openlistMode
                        ? panSettings.offline_directory_id
                        : dirDraft.trim() || null,
                    });
                    setPanSettings(saved);
                    setStrmTokenDraft(null);
                    setClientIdDraft(saved.client_id);
                    setClientSecretDraft("");
                    if (!openlistMode)
                      await api.panSetDirectory(dirDraft.trim() || "0").catch(() => undefined);
                    await reloadPan();
                    report(openlistMode ? "STRM / 订阅设置已保存" : "115 设置已保存");
                  },
                  "none",
                );
              }}
            >
              {panSettings.pan_backend !== "openlist" && (
                <>
                  <label>
                    <span>115 Open 应用 client_id</span>
                    <input
                      value={clientIdDraft}
                      onChange={(e) => setClientIdDraft(e.target.value)}
                      placeholder="100197303（社区临时应用）"
                    />
                  </label>
                  <label>
                    <span>
                      可选 client_secret{panSettings.client_secret_set ? "（已设置，留空保持不变）" : ""}
                    </span>
                    <input
                      type="password"
                      autoComplete="off"
                      value={clientSecretDraft}
                      onChange={(e) => setClientSecretDraft(e.target.value)}
                      placeholder="不回显已保存 secret"
                    />
                  </label>
                  <p className="muted">切换 client_id 会清除当前 115 凭证，需重新登录或导入 Token。</p>
                  <label>
                    <span>离线目录 ID（cid）</span>
                    <input
                      value={dirDraft}
                      onChange={(e) => setDirDraft(e.target.value)}
                      placeholder="0 为根目录"
                    />
                  </label>
                  <div className="magnet-row" style={{ gridTemplateColumns: "1fr auto auto" }}>
                    <input
                      value={browseId}
                      onChange={(e) => setBrowseId(e.target.value)}
                      placeholder="浏览目录 id"
                    />
                    <button
                      type="button"
                      className="secondary"
                      disabled={!pan?.connected || busy === "pan-browse"}
                      onClick={() => {
                        void run(
                          "pan-browse",
                          async () => {
                            const page = await api.panFiles(browseId || "0", 1);
                            setBrowseItems(page.items.filter((item) => item.is_directory));
                            report(`已加载 ${page.items.length} 项`);
                          },
                          "none",
                        );
                      }}
                    >
                      浏览
                    </button>
                    <button
                      type="button"
                      className="ghost"
                      onClick={() => {
                        setDirDraft(browseId);
                        report(`已填入目录 ${browseId}`);
                      }}
                    >
                      选用当前
                    </button>
                  </div>
                  {browseItems.length > 0 && (
                    <ul className="muted" style={{ maxHeight: 160, overflow: "auto", paddingLeft: 18 }}>
                      {browseItems.map((item) => (
                        <li key={item.id}>
                          <button
                            type="button"
                            className="ghost"
                            onClick={() => {
                              setBrowseId(item.id);
                              setDirDraft(item.id);
                            }}
                          >
                            {item.name || item.id}
                          </button>
                          <small> {item.id}</small>
                        </li>
                      ))}
                    </ul>
                  )}
                </>
              )}
              {panSettings.strm_enabled && panSettings.strm_config_errors.length > 0 && (
                <div className="danger-text" role="alert">
                  <strong>STRM 设置不完整，已暂停导出和重写（不会写出半配置的媒体库）：</strong>
                  <ul>
                    {panSettings.strm_config_errors.map((item) => (
                      <li key={item}>{item}</li>
                    ))}
                  </ul>
                </div>
              )}
              <label className="check-line">
                <input
                  type="checkbox"
                  checked={panSettings.strm_enabled}
                  onChange={(e) => setPanSettings({ ...panSettings, strm_enabled: e.target.checked })}
                />
                离线完成后写 STRM
              </label>
              <label>
                <span>STRM 输出根目录</span>
                <input
                  value={panSettings.strm_output_root ?? ""}
                  onChange={(e) =>
                    setPanSettings({ ...panSettings, strm_output_root: e.target.value || null })
                  }
                  placeholder="/media/strm"
                />
              </label>
              <label>
                <span>STRM 模式</span>
                <select
                  value={panSettings.strm_mode}
                  onChange={(e) =>
                    setPanSettings({ ...panSettings, strm_mode: e.target.value as "openlist" | "relay" })
                  }
                >
                  <option value="openlist">
                    {panSettings.pan_backend === "openlist"
                      ? "OpenList /d 直链（{OpenList 地址}/d{路径}）"
                      : "OpenList /d 前缀（原有方式）"}
                  </option>
                  <option value="relay">
                    {panSettings.pan_backend === "openlist"
                      ? "本服务 302 中转 → OpenList /d 链接"
                      : "本服务 302 中转 /api/strm/play/{file_id}"}
                  </option>
                </select>
              </label>
              {panSettings.strm_mode === "openlist" &&
              panSettings.pan_backend === "openlist" ? null : panSettings.strm_mode === "openlist" ? (
                <label>
                  <span>STRM URL 前缀（OpenList /d/…）</span>
                  <input
                    value={panSettings.strm_url_prefix}
                    onChange={(e) => setPanSettings({ ...panSettings, strm_url_prefix: e.target.value })}
                    placeholder="http://openlist:5244/d/115"
                  />
                </label>
              ) : (
                <>
                  <label>
                    <span>对外地址（Emby/播放器访问本服务的 URL）</span>
                    <input
                      value={panSettings.strm_public_base_url ?? ""}
                      onChange={(e) =>
                        setPanSettings({ ...panSettings, strm_public_base_url: e.target.value || null })
                      }
                      placeholder="http://192.168.0.21:8700"
                    />
                  </label>
                  <label>
                    <span>
                      STRM 令牌（可选，附加 ?token=）{panSettings.strm_token_set ? " · 已设置" : ""}
                    </span>
                    <div className="magnet-row" style={{ gridTemplateColumns: "1fr auto auto" }}>
                      <input
                        value={strmTokenDraft ?? ""}
                        onChange={(e) => setStrmTokenDraft(e.target.value)}
                        placeholder={
                          panSettings.strm_token_set ? "留空保持现有令牌" : "未设置（仅建议局域网使用）"
                        }
                      />
                      <button
                        type="button"
                        className="secondary"
                        onClick={() => {
                          const bytes = new Uint8Array(18);
                          window.crypto.getRandomValues(bytes);
                          setStrmTokenDraft(
                            Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join(""),
                          );
                        }}
                      >
                        随机生成
                      </button>
                      <button type="button" className="ghost" onClick={() => setStrmTokenDraft("")}>
                        清除
                      </button>
                    </div>
                  </label>
                  <label>
                    <span>115 请求 User-Agent（播放器未带 UA 时使用）</span>
                    <input
                      value={panSettings.strm_user_agent ?? ""}
                      onChange={(e) =>
                        setPanSettings({ ...panSettings, strm_user_agent: e.target.value || null })
                      }
                      placeholder="默认 Chrome UA"
                    />
                  </label>
                </>
              )}
              <label>
                <span>导出目录模板（相对 STRM 根，多级）</span>
                <input
                  value={panSettings.strm_layout_template ?? "{studio}/{code}"}
                  onChange={(e) =>
                    setPanSettings({
                      ...panSettings,
                      strm_layout_template: e.target.value || "{studio}/{code}",
                    })
                  }
                  placeholder="{studio}/{code}"
                />
                <small>
                  默认 {"{studio}/{code}"} → SODクリエイト/STARS-145/（含 movie.nfo、poster、.strm）。可用
                  group/subgroup。
                </small>
              </label>
              <label>
                <span>Emby 看到的 STRM 根目录（容器路径，用于通知）</span>
                <input
                  value={panSettings.strm_emby_root ?? ""}
                  onChange={(e) => setPanSettings({ ...panSettings, strm_emby_root: e.target.value || null })}
                  placeholder="开启 Emby 通知时必填（路径相同也要填）"
                />
              </label>
              <label>
                <span>删除对账间隔（小时，0 关闭）</span>
                <input
                  type="number"
                  min={0}
                  max={720}
                  value={panSettings.strm_reconcile_interval_hours}
                  onChange={(e) =>
                    setPanSettings({
                      ...panSettings,
                      strm_reconcile_interval_hours: Number(e.target.value) || 0,
                    })
                  }
                />
              </label>
              <div className="command-bar-row" style={{ gap: "0.5rem", flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="secondary"
                  disabled={busy === "strm-rewrite"}
                  onClick={() => {
                    void run(
                      "strm-rewrite",
                      async () => {
                        const result = await api.strmRewrite();
                        report(
                          `STRM 重写：扫描 ${result.scanned}，改写 ${result.rewritten}，跳过 ${result.skipped}`,
                        );
                      },
                      "none",
                    );
                  }}
                >
                  按当前设置重写 STRM
                </button>
                <button
                  type="button"
                  className="ghost"
                  disabled={!(pan?.connected || pan?.available) || busy === "strm-reconcile"}
                  onClick={() => {
                    void run(
                      "strm-reconcile",
                      async () => {
                        const result = await api.strmReconcile();
                        report(result.started ? "已开始删除对账（后台运行）" : "对账/重写正在进行中");
                      },
                      "none",
                    );
                  }}
                >
                  立即删除对账
                </button>
              </div>
              <label className="check-line">
                <input
                  type="checkbox"
                  checked={panSettings.use_proxy}
                  onChange={(e) => setPanSettings({ ...panSettings, use_proxy: e.target.checked })}
                />
                115 请求走 SHADOW_MDC_PROXY_URL（默认关闭，降低风控；OpenList 后端始终直连）
              </label>
              <label className="check-line">
                <input
                  type="checkbox"
                  checked={panSettings.subscription_auto_offline}
                  onChange={(e) =>
                    setPanSettings({ ...panSettings, subscription_auto_offline: e.target.checked })
                  }
                />
                订阅 / 想看自动盯磁链并推离线（115 Open 或 OpenList，未配置时仅保存磁链）
              </label>
              <label className="check-line">
                <input
                  type="checkbox"
                  checked={panSettings.auto_switch ?? true}
                  onChange={(e) => setPanSettings({ ...panSettings, auto_switch: e.target.checked })}
                />
                离线失败 / 卡住时自动换下一个磁力（超时策略内置，最多 3 次）
              </label>
              <button type="submit" disabled={busy === "pan-settings"}>
                {panSettings.pan_backend === "openlist" ? "保存 STRM / 订阅设置" : "保存 115 设置"}
              </button>
            </form>
          )}

          <div className="flow-actions">
            <button type="button" className="ghost" onClick={() => navigate("intake")}>
              添加离线资源
            </button>
            <button type="button" className="ghost" onClick={() => navigate("downloads")}>
              查看离线进度
            </button>
          </div>
        </article>

        <article className="settings-card" style={{ display: section === "library" ? "none" : undefined }}>
          <h2>管线状态 · offline → STRM → NFO → Emby</h2>
          <p className="muted">
            借鉴 TgtoDrive 看板思路：OpenList 离线完成后自动导出 STRM/NFO，再进入 Emby
            通知队列（媒体服务器仍可关闭）。
          </p>
          <div className="command-bar-row" style={{ gap: "0.5rem", flexWrap: "wrap", marginBottom: 8 }}>
            <button
              type="button"
              className="secondary"
              disabled={busy === "pipeline-refresh"}
              onClick={() => {
                void run(
                  "pipeline-refresh",
                  async () => {
                    await reloadPipeline();
                    report("管线状态已刷新");
                  },
                  "none",
                );
              }}
            >
              刷新管线
            </button>
            <button
              type="button"
              className="ghost"
              disabled={!(pan?.connected || pan?.available) || busy === "strm-reconcile"}
              onClick={() => {
                void run(
                  "strm-reconcile",
                  async () => {
                    const result = await api.strmReconcile();
                    report(result.started ? "已开始增量对账（含孤儿 .strm 清理）" : "对账/重写正在进行中");
                    await reloadPan();
                  },
                  "none",
                );
              }}
            >
              增量对账 / 清孤儿 STRM
            </button>
          </div>
          {pipelineError && (
            <p role="alert">管线状态读取失败，请稍后重试。{pipeline && "下方为上次读取的结果。"}</p>
          )}
          {pipeline ? (
            <div className="magnet-list">
              <div className="magnet-row">
                <span>① 离线</span>
                <small className="muted">
                  {pipeline.stages.offline.connected ? "已连接" : "未就绪"}
                  {" · "}运行 {pipeline.stages.offline.counts.running}
                  {" / "}完成 {pipeline.stages.offline.counts.done}
                  {" / "}历史失败 {pipeline.stages.offline.counts.failed} 次
                  {pipeline.stages.offline.counts.failed_without_export != null && (
                    <> · 失败且无导出记录 {pipeline.stages.offline.counts.failed_without_export} 部</>
                  )}
                  {pipeline.stages.offline.auto_export_on_complete ? " · 完成后自动导出" : ""}
                </small>
              </div>
              <div className="magnet-row">
                <span>② STRM</span>
                <small className="muted">
                  {pipeline.stages.strm.enabled ? "开启" : "关闭"}
                  {pipeline.stages.strm.truncated && !pipeline.stages.strm.scan_pending && (
                    <>
                      {" "}
                      · 抽样统计（最多{" "}
                      {pipeline.stages.strm.directory_limit ?? pipeline.stages.strm.export_dirs}{" "}
                      个目录，非全量）
                    </>
                  )}
                  {pipeline.stages.strm.scan_pending ? (
                    " · 正在后台抽样，可稍后刷新"
                  ) : pipeline.stages.strm.truncated && !pipeline.stages.strm.export_dirs ? (
                    " · 暂未读到导出目录，请稍后刷新"
                  ) : (
                    <>
                      {" "}
                      · 目录 {pipeline.stages.strm.export_dirs} · 有 STRM {pipeline.stages.strm.with_strm} ·
                      孤儿 {pipeline.stages.strm.orphan_strm_files}
                    </>
                  )}
                  {pipeline.stages.strm.maintenance_running
                    ? ` · 维护中 ${pipeline.stages.strm.maintenance_running}`
                    : ""}
                  {pipeline.stages.strm.config_errors.length > 0
                    ? ` · 配置问题 ${pipeline.stages.strm.config_errors.length}`
                    : ""}
                  {!!pipeline.stages.strm.last_reconcile?.deferred &&
                    ` · 删除熔断，已保留 ${pipeline.stages.strm.last_reconcile.deferred} 个待复核目录`}
                </small>
              </div>
              <div className="magnet-row">
                <span>③ NFO</span>
                <small className="muted">
                  {pipeline.stages.strm.truncated && !pipeline.stages.strm.export_dirs ? (
                    "暂无抽样结果"
                  ) : (
                    <>
                      {pipeline.stages.strm.truncated && "同批抽样 · "}有 NFO {pipeline.stages.nfo.with_nfo} ·
                      缺 NFO {pipeline.stages.nfo.missing_nfo}
                    </>
                  )}
                </small>
              </div>
              <div className="magnet-row">
                <span>④ Emby 通知</span>
                <small className="muted">
                  {pipeline.stages.emby.notify_enabled
                    ? pipeline.stages.emby.ready
                      ? "就绪"
                      : "未就绪"
                    : "已关闭"}
                  {" · "}待发送 {pipeline.stages.emby.pending}
                  {pipeline.stages.emby.needs.length > 0
                    ? ` · 缺：${pipeline.stages.emby.needs.join("；")}`
                    : ""}
                </small>
              </div>
              {pipeline.playback?.notes && pipeline.playback.notes.length > 0 && (
                <p className="muted" style={{ marginTop: 8 }}>
                  播放：{pipeline.playback.notes[0]}
                </p>
              )}
            </div>
          ) : (
            !pipelineError && (
              <p className="muted" role="status">
                正在读取管线状态和导出目录…
              </p>
            )
          )}
        </article>

        <article className="settings-card" style={{ display: section === "pan" ? "none" : undefined }}>
          <h2>Emby / Jellyfin 深链</h2>
          {!media && mediaError && (
            <div className="offline-directory-actions">
              <small className="muted">读取失败：{mediaError}</small>
              <button type="button" className="ghost" onClick={reloadMedia}>
                重试读取
              </button>
            </div>
          )}
          {media && (
            <form
              className="settings-form"
              onSubmit={(event) => {
                event.preventDefault();
                void run(
                  "media-server",
                  async () => {
                    const saved = await api.saveMediaServer(media);
                    ++mediaRead.current;
                    setMedia(saved);
                    setNotificationRevision((value) => value + 1);
                    report("媒体服务器设置已保存");
                  },
                  "none",
                );
              }}
            >
              <label className="check-line">
                <input
                  type="checkbox"
                  checked={media.enabled}
                  onChange={(e) => setMedia({ ...media, enabled: e.target.checked })}
                />
                启用整理后刷新
              </label>
              <label>
                <span>类型</span>
                <select value={media.kind} onChange={(e) => setMedia({ ...media, kind: e.target.value })}>
                  <option value="emby">Emby</option>
                  <option value="jellyfin">Jellyfin</option>
                </select>
              </label>
              <label>
                <span>Base URL</span>
                <input
                  value={media.base_url ?? ""}
                  onChange={(e) => setMedia({ ...media, base_url: e.target.value || null })}
                  placeholder="https://emby.example:8096"
                />
              </label>
              <label>
                <span>API Key</span>
                <input
                  value={media.api_key ?? ""}
                  onChange={(e) => setMedia({ ...media, api_key: e.target.value || null })}
                  placeholder="可选"
                />
              </label>
              <label>
                <span>STRM 变更通知防抖（秒，批量调用 Library/Media/Updated）</span>
                <input
                  type="number"
                  min={0}
                  max={600}
                  value={media.notify_debounce_seconds ?? 5}
                  onChange={(e) =>
                    setMedia({ ...media, notify_debounce_seconds: Number(e.target.value) || 0 })
                  }
                />
              </label>
              <label>
                <span>深链模板（可选，支持 {"{query}"}）</span>
                <input
                  value={media.deep_link_template ?? ""}
                  onChange={(e) => setMedia({ ...media, deep_link_template: e.target.value || null })}
                  placeholder="留空则按 Base URL 自动生成搜索链"
                />
              </label>
              <button type="submit" disabled={busy === "media-server"}>
                保存媒体服务器
              </button>
            </form>
          )}
          {media && section !== "pan" && <NotificationTargets key={notificationRevision} />}
        </article>
      </div>

      {(section === "all" || section === "library") && (
        <div>
          <button type="button" className="ghost" onClick={() => navigate("libraries")}>
            管理媒体库与扫描
          </button>
        </div>
      )}
      {(section === "all" || section === "scraping") && (
        <>
          <div>
            <button type="button" className="ghost" onClick={() => navigate("intake")}>
              通过番号、网址或外部 ID 建档
            </button>
          </div>
          <FieldPrioritySettings busy={busy} run={run} report={report} />
          <ProviderDiagnostics />
          <FilterWordsEditor />
          <AliasEditor />
          <article className="settings-card">
            <h2>GFriends 女优头像</h2>
            <p className="muted">
              用社区女优头像库补全空的演员写真（只写入真实匹配图，不生成占位图）。支持罗马音/英文名→日文名别名匹配。图片缓存到本机
              data/actor-images；可将仍指向 CDN 的地址本地化。
            </p>
            <div className="command-bar-row" style={{ gap: "0.5rem", flexWrap: "wrap" }}>
              <button
                type="button"
                className="secondary"
                disabled={busy === "fill-gfriends-dry"}
                onClick={() =>
                  void run(
                    "fill-gfriends-dry",
                    async () => {
                      const result = await api.fillGfriendsActorImages({
                        dry_run: true,
                        download: false,
                        limit: 500,
                      });
                      report(
                        `预览：扫描 ${result.scanned} · 可匹配 ${result.matched} · 无匹配 ${result.skipped_no_match}（Filetree ${result.filetree_entries}）`,
                      );
                    },
                    "none",
                  )
                }
              >
                预览可补全
              </button>
              <button
                type="button"
                disabled={busy === "fill-gfriends"}
                onClick={() =>
                  void run(
                    "fill-gfriends",
                    async () => {
                      const result = await api.fillGfriendsActorImages({
                        download: true,
                        force_refresh: false,
                      });
                      report(
                        `新增可显示头像 ${result.visible_profiles} 个档案（来源写入 ${result.filled} · 下载 ${result.downloaded} · 失败 ${result.failed} · 无匹配 ${result.skipped_no_match}）`,
                      );
                    },
                    "actors",
                  )
                }
              >
                补全缺失头像
              </button>
              <button
                type="button"
                className="secondary"
                disabled={busy === "localize-gfriends"}
                onClick={() =>
                  void run(
                    "localize-gfriends",
                    async () => {
                      const result = await api.fillGfriendsActorImages({ localize: true, download: true });
                      report(
                        `CDN→本地 ${result.filled}/${result.scanned}（下载 ${result.downloaded} · 失败 ${result.failed}）`,
                      );
                    },
                    "actors",
                  )
                }
              >
                CDN 头像本地化
              </button>
            </div>
          </article>
          <CatalogImportEditor busy={busy} run={run} report={report} />
        </>
      )}
    </section>
  );
}
