import { useEffect, useRef, useState } from "react";
import { useStableCallback } from "../hooks/useStableCallback";
import { api, appUrl } from "../api";
import { InAppPlayer, type PlayerSource } from "../components/InAppPlayer";
import { playbackTime } from "../components/playbackProgress";
import type { CatalogCard } from "../lib/catalogQuery";
import { sampleSource } from "../lib/samplePlayback";
import {
  imagePayload,
  type IndexState,
  type SceneHit,
  type ScenePage,
  type SceneWork,
} from "../lib/sceneSearch";
import { catalogOwner } from "./CatalogManagement";
import "./LocalSceneSearch.css";

type Props = { rows: CatalogCard[]; openWork: (id: string) => void };
type Playback = { work: SceneWork; hit: SceneHit; source: PlayerSource; position: number; started: number };
type Reference = { frame_key: string; sample_url: string };
const labels = {
  title: "片名",
  code: "编号",
  actor: "演员",
  source: "资料来源",
  plot: "简介",
  subtitle: "字幕",
  frame: "截图",
};
const emptyTotals = { count: 0, text: 0, fused: 0 };

function bytes(value: number) {
  return value < 1024 * 1024
    ? (value / 1024).toFixed(1) + " KiB"
    : (value / (1024 * 1024)).toFixed(2) + " MiB";
}

function playable(hit: SceneHit) {
  return Boolean(
    hit.origin_key &&
    hit.version_id &&
    hit.asset_id &&
    hit.content_revision &&
    hit.start_ms != null &&
    (hit.kind !== "subtitle" || (hit.track_id && hit.track_revision)),
  );
}

function nextPoint(player: Playback) {
  const points = player.work.hits
    .filter(playable)
    .sort(
      (a, b) => (a.asset_id ?? "").localeCompare(b.asset_id ?? "") || (a.start_ms ?? 0) - (b.start_ms ?? 0),
    );
  return points[points.indexOf(player.hit) + 1];
}

function clock(ms: number) {
  const fraction = ms % 1000;
  return playbackTime(ms / 1000) + (fraction ? "." + String(fraction).padStart(3, "0") : "");
}

export default function LocalSceneSearch({ rows, openWork }: Props) {
  const [owner, setOwner] = useState(catalogOwner);
  const [state, setState] = useState<IndexState>();
  const [batch, setBatch] = useState(0);
  const [selected, setSelected] = useState<string[]>([]);
  const [query, setQuery] = useState("");
  const [file, setFile] = useState<File>();
  const [reference, setReference] = useState<Reference>();
  const [page, setPage] = useState<ScenePage>();
  const [player, setPlayer] = useState<Playback>();
  const [notice, setNotice] = useState("");
  const [expected, setExpected] = useState("");
  const [totals, setTotals] = useState(emptyTotals);
  const [frameReport, setFrameReport] = useState("");
  const measured = useRef<Playback | undefined>(undefined);
  const [busy, setBusy] = useState("");
  const [confirmClear, setConfirmClear] = useState(false);
  const pending = useRef<AbortController | null>(null);
  const imageInput = useRef<HTMLInputElement>(null);
  const size = state?.max_batch ?? 8;
  const pages = Math.max(1, Math.ceil(rows.length / size));
  const current = Math.min(pages - 1, batch);
  const visible = rows.slice(current * size, (current + 1) * size);
  const ids = visible.map((row) => row.id).filter((id) => selected.includes(id));
  const indexed = state?.work_ids ?? [];
  const next = player && nextPoint(player);

  async function run(label: string, action: (signal: AbortSignal) => Promise<void>) {
    pending.current?.abort();
    const request = new AbortController();
    pending.current = request;
    setBusy(label);
    setNotice("");
    setConfirmClear(false);
    try {
      await action(request.signal);
    } catch (error) {
      if (!request.signal.aborted) setNotice(error instanceof Error ? error.message : "请求失败，请重试");
    } finally {
      if (!request.signal.aborted) {
        pending.current = null;
        setBusy("");
      }
    }
  }

  const loadState = useStableCallback(() => {
    void run("正在读取索引状态…", async (signal) => {
      const value = await api.localIndexState(owner, signal);
      if (!signal.aborted) setState(value);
    });
  });

  useEffect(() => {
    loadState();
    const reset = (event: StorageEvent) => {
      if (event.key !== null && event.key !== "mdc:catalog-owner") return;
      const active = catalogOwner();
      if (active === owner) return;
      pending.current?.abort();
      setPlayer(undefined);
      setState(undefined);
      clearImage();
      setQuery("");
      setExpected("");
      setTotals(emptyTotals);
      setSelected([]);
      setOwner(active);
    };
    window.addEventListener("storage", reset);
    return () => {
      pending.current?.abort();
      window.removeEventListener("storage", reset);
    };
  }, [owner, loadState]);

  function update(remove: boolean, workIds: string[]) {
    void run(remove ? "正在移除检索记录…" : "正在读取选中作品的简介、字幕和本地截图…", async (signal) => {
      if (remove) {
        const result = await api.removeLocalIndex(owner, workIds, signal);
        if (signal.aborted) return;
        setState(result);
        setNotice("已移除所选检索记录，原文件和作品资料均保留");
      } else {
        const result = await api.rebuildLocalIndex(owner, workIds, signal);
        if (signal.aborted) return;
        setState(result.state);
        setNotice(
          `已更新 ${result.updated} 部作品，收录 ${result.cues} 条字幕、${result.frames} 张截图` +
            (result.read_bytes != null ? `，读取字幕与截图 ${bytes(result.read_bytes)}` : "") +
            (result.elapsed_ms != null ? `，用时 ${result.elapsed_ms} ms` : "") +
            (result.skipped ? `。${result.skipped} 部在读取时发生变化或不可用，请稍后重试` : ""),
        );
      }
      setSelected([]);
      setPage(undefined);
      setReference(undefined);
      setTotals(emptyTotals);
      setExpected("");
    });
  }

  function clearImage() {
    if (imageInput.current) imageInput.current.value = "";
    setFile(undefined);
    setReference(undefined);
    setPage(undefined);
  }

  function search(frame = reference, words = query) {
    setPage(undefined);
    void run("正在核对版本并检索…", async (signal) => {
      const image = !frame && file ? await imagePayload(file) : undefined;
      if (signal.aborted) return;
      const result = await api.searchLocalIndex(
        owner,
        {
          q: words.trim(),
          image_base64: image,
          frame_key: frame?.frame_key,
        },
        signal,
      );
      if (signal.aborted) return;
      setPage(result);
      if (expected && result.compared && !result.needs_refresh) {
        const target = result.items.find((item) => item.work_id === expected);
        const inText = target?.text_rank != null && target.text_rank <= 5;
        const inFusion = result.items.slice(0, 5).some((item) => item.work_id === expected);
        setTotals((previous) => ({
          count: previous.count + 1,
          text: previous.text + Number(inText),
          fused: previous.fused + Number(inFusion),
        }));
      }
    });
  }

  function findSimilar(frame: Reference) {
    clearImage();
    setReference(frame);
    setQuery("");
    search(frame, "");
  }

  function play(work: SceneWork, hit: SceneHit) {
    if (!playable(hit) || hit.start_ms == null || !hit.origin_key) return;
    const started = performance.now();
    const point = {
      work_id: work.work_id,
      origin_key: hit.origin_key,
      start_ms: hit.start_ms,
      end_ms: hit.end_ms,
    };
    void run("正在定位本地版本…", async (signal) => {
      const current = await api.resolveLocalHit(owner, point, signal);
      if (signal.aborted) return;
      if (
        !playable(current) ||
        current.start_ms == null ||
        current.origin_key !== hit.origin_key ||
        current.version_id !== hit.version_id ||
        current.content_revision !== hit.content_revision
      ) {
        throw new Error("命中位置已变化，请重新检索");
      }
      const position = current.start_ms / 1000;
      const playback = await api.workPlayResolve(work.work_id, signal, true);
      if (signal.aborted) return;
      const source = sampleSource(
        {
          asset_id: current.asset_id,
          version_id: current.version_id,
          content_revision: current.content_revision,
          track_id: current.track_id ?? undefined,
          track_revision: current.track_revision ?? undefined,
          timestamp_seconds: position,
        },
        playback.sources,
      );
      if (!source) throw new Error("该版本或字幕轨已不可用，请重新检索");
      setFrameReport("");
      setPlayer({ work, hit, source, position, started });
    });
  }

  function closePlayer() {
    pending.current?.abort();
    setBusy("");
    setPlayer(undefined);
  }

  function measurePoint(video: HTMLVideoElement, attempt: Playback) {
    if (measured.current === attempt || typeof video.requestVideoFrameCallback !== "function") return;
    measured.current = attempt;
    video.requestVideoFrameCallback((now, frame) => {
      if (!video.isConnected || measured.current !== attempt || video.error || video.seeking) return;
      const delta = Math.round(Math.abs(frame.mediaTime - attempt.position) * 1000);
      setFrameReport(`点击至采样帧 ${Math.round(now - attempt.started)} ms · 与目标时间相差 ${delta} ms`);
    });
  }

  return (
    <section className="local-scenes" aria-label="本地台词与画面检索">
      <header>
        <h2>台词与画面</h2>
        {state && (
          <small>
            本机已选 {indexed.length} / {state.max_works} 部
            {indexed.length > 0 && (state.trigram ? " · 全文索引" : " · 文字匹配")}
          </small>
        )}
      </header>
      {!state && !busy && (
        <button type="button" onClick={loadState}>
          重新读取索引
        </button>
      )}
      {state && (
        <>
          <details open={!indexed.length || undefined}>
            <summary>选择作品与管理索引</summary>
            <p className="muted">
              从下方作品库已加载的作品中选择。每次最多 {size}{" "}
              部，仅处理简介、已有本地字幕和可核对版本的截图，不抽取新画面。
            </p>
            <small>
              每部最多处理 4 个文件、6 条字幕轨和 6
              张截图。更换文件或字幕后可在这里更新，移除索引会保留原文件。
            </small>
            <fieldset disabled={Boolean(busy)}>
              <div className="scene-actions">
                <button
                  type="button"
                  className="ghost"
                  disabled={!current}
                  onClick={() => {
                    setBatch(current - 1);
                    setSelected([]);
                  }}
                >
                  上一组
                </button>
                <span>
                  {current + 1} / {pages}
                </span>
                <button
                  type="button"
                  className="ghost"
                  disabled={current + 1 >= pages}
                  onClick={() => {
                    setBatch(current + 1);
                    setSelected([]);
                  }}
                >
                  下一组
                </button>
                <button
                  type="button"
                  className="ghost"
                  disabled={!visible.length}
                  onClick={() =>
                    setSelected(ids.length === visible.length ? [] : visible.map((row) => row.id))
                  }
                >
                  {ids.length === visible.length && ids.length ? "取消全选" : "选中本组"}
                </button>
              </div>
              <div className="scene-choices">
                {visible.map((row) => (
                  <label key={row.id}>
                    <input
                      type="checkbox"
                      checked={ids.includes(row.id)}
                      onChange={(event) =>
                        setSelected(
                          event.target.checked ? [...ids, row.id] : ids.filter((id) => id !== row.id),
                        )
                      }
                    />
                    <span title={row.title}>{row.code || row.title}</span>
                    {indexed.includes(row.id) && (
                      <small>{state.partial_ids.includes(row.id) ? "部分收录" : "已收录"}</small>
                    )}
                  </label>
                ))}
              </div>
              {!visible.length && <p>暂无作品，请先调整作品库筛选。</p>}
              <div className="scene-actions">
                <button type="button" disabled={!ids.length} onClick={() => update(false, ids)}>
                  建立或更新索引（{ids.length}）
                </button>
                <button
                  type="button"
                  className="secondary"
                  disabled={!ids.some((id) => indexed.includes(id))}
                  onClick={() =>
                    update(
                      true,
                      ids.filter((id) => indexed.includes(id)),
                    )
                  }
                >
                  移除所选索引
                </button>
                {indexed.length > 0 && (
                  <button
                    type="button"
                    className="ghost"
                    onClick={() => (confirmClear ? update(true, indexed) : setConfirmClear(true))}
                  >
                    {confirmClear ? "确认清空本机检索记录" : "清空本机索引"}
                  </button>
                )}
                {confirmClear && (
                  <button type="button" className="ghost" onClick={() => setConfirmClear(false)}>
                    取消
                  </button>
                )}
              </div>
            </fieldset>
          </details>
          {state.partial_ids.length > 0 && (
            <p className="muted">部分作品有不可读或超出处理上限的内容，结果可能不完整。</p>
          )}
          {indexed.length > 0 && (
            <small>
              索引有效页 {bytes(state.index_bytes)}
              {state.media_seconds && state.read_bytes_per_hour != null && state.index_bytes_per_hour != null
                ? ` · 按最近建索引的 ${(state.media_seconds / 3600).toFixed(2)} 小时素材折算，每小时读取字幕与截图 ${bytes(state.read_bytes_per_hour)}，索引 ${bytes(state.index_bytes_per_hour)}`
                : " · 缺少完整媒体时长，暂不折算每小时成本"}
            </small>
          )}
          {indexed.length > 0 && (
            <form
              onSubmit={(event) => {
                event.preventDefault();
                search();
              }}
            >
              <fieldset disabled={Boolean(busy)}>
                <div className="scene-actions">
                  <input
                    type="search"
                    aria-label="搜索已收录作品"
                    value={query}
                    maxLength={200}
                    placeholder="编号、片名、演员、资料来源、简介或台词"
                    onChange={(event) => {
                      setQuery(event.target.value);
                      setPage(undefined);
                    }}
                  />
                  <input
                    ref={imageInput}
                    type="file"
                    hidden
                    accept="image/jpeg,image/png,image/webp"
                    onChange={(event) => {
                      setFile(event.target.files?.[0]);
                      setReference(undefined);
                      setPage(undefined);
                    }}
                  />
                  <button type="button" className="secondary" onClick={() => imageInput.current?.click()}>
                    选择参考图
                  </button>
                  <button disabled={!query.trim() && !file && !reference}>检索已收录作品</button>
                </div>
                {(file || reference) && (
                  <div className="scene-actions">
                    {reference && <img src={appUrl(reference.sample_url) ?? ""} alt="参考截图" />}
                    <span>{file?.name ?? "使用命中截图"}</span>
                    <button type="button" className="ghost" onClick={clearImage}>
                      移除参考图
                    </button>
                  </div>
                )}
                {(file || reference) && query.trim() && (
                  <label>
                    对比用目标作品
                    <select value={expected} onChange={(event) => setExpected(event.target.value)}>
                      <option value="">可选，指定后统计前五命中</option>
                      {indexed.map((id) => {
                        const row = rows.find((item) => item.id === id);
                        return (
                          <option key={id} value={id}>
                            {row?.code || row?.title || id}
                          </option>
                        );
                      })}
                    </select>
                  </label>
                )}
              </fieldset>
              <small>
                参考图仅发给当前 MDC 做本次比对，不保存原图。按轮廓与色彩找相似截图，可与文字结果综合排序。
              </small>
            </form>
          )}
        </>
      )}
      {(busy || notice) && <p role="status">{busy || notice}</p>}
      {page?.needs_refresh && <p role="status">部分来源已变化，旧命中已隐藏。请选中相应作品更新索引。</p>}
      {totals.count > 0 && (
        <div className="scene-actions">
          <small>
            本次会话前五命中 · 纯文字 {totals.text}/{totals.count} · 图文融合 {totals.fused}/{totals.count}
            {" · 变化 "}
            {(((totals.fused - totals.text) / totals.count) * 100).toFixed(1)} 个百分点
          </small>
          <button type="button" className="ghost" onClick={() => setTotals(emptyTotals)}>
            清零
          </button>
        </div>
      )}
      {page && (
        <div className="scene-results">
          <strong>
            {page.items.length ? `找到 ${page.items.length} 部作品` : "已收录的可用内容中未找到匹配"}
          </strong>
          {page.elapsed_ms != null && (
            <small>
              服务端检索 {page.elapsed_ms} ms
              {page.compared &&
                ` · 融合前五新增 ${page.items.slice(0, 5).filter((work) => (work.text_rank ?? Infinity) > 5).length} 部`}
            </small>
          )}
          {page.items.map((work, position) => (
            <article key={work.work_id}>
              {page.compared && (
                <small>
                  文字 {work.text_rank ?? "未命中"} · 截图 {work.image_rank ?? "未命中"} · 融合 {position + 1}
                </small>
              )}
              <button type="button" className="ghost" onClick={() => openWork(work.work_id)}>
                {work.code ? `${work.code} · ${work.title}` : work.title}
              </button>
              {work.reference && (
                <div className="scene-actions">
                  <img
                    src={appUrl(work.reference.sample_url) ?? ""}
                    alt="可作参考的本地截图"
                    loading="lazy"
                  />
                  <button
                    type="button"
                    className="ghost"
                    disabled={Boolean(busy)}
                    onClick={() => work.reference && findSimilar(work.reference)}
                  >
                    用本片截图找相似画面
                  </button>
                </div>
              )}
              {work.hits.map((hit, index) => (
                <div className="scene-hit" key={index}>
                  {hit.sample_url && <img src={appUrl(hit.sample_url) ?? ""} alt="匹配截图" loading="lazy" />}
                  <div>
                    <small>
                      {labels[hit.kind]}
                      {hit.asset_id && hit.label && " · " + hit.label}
                      {hit.start_ms != null && " · " + clock(hit.start_ms)}
                      {hit.end_ms != null && " – " + clock(hit.end_ms)}
                    </small>
                    {hit.excerpt && <p>{hit.excerpt}</p>}
                  </div>
                  <div className="scene-actions">
                    {playable(hit) && (
                      <button
                        type="button"
                        className="secondary"
                        disabled={Boolean(busy)}
                        onClick={() => play(work, hit)}
                      >
                        从此处播放
                      </button>
                    )}
                    {hit.sample_url && hit.frame_key && (
                      <button
                        type="button"
                        className="ghost"
                        disabled={Boolean(busy)}
                        onClick={() => {
                          if (!hit.sample_url || !hit.frame_key) return;
                          findSimilar({ frame_key: hit.frame_key, sample_url: hit.sample_url });
                        }}
                      >
                        用此图再找
                      </button>
                    )}
                  </div>
                </div>
              ))}
            </article>
          ))}
        </div>
      )}
      {player && (
        <div className="in-app-player-portal" role="dialog" aria-modal="true" aria-label="命中点播放">
          <div
            className="scene-player"
            key={player.started}
            onPlayingCapture={(event) => {
              if (event.target instanceof HTMLVideoElement) measurePoint(event.target, player);
            }}
          >
            <InAppPlayer
              title={player.work.title}
              playbackKey={`work:${player.work.work_id}`}
              sources={[player.source]}
              initialPosition={player.position}
              onClose={closePlayer}
              onReport={setNotice}
            />
            <div className="scene-actions">
              {next && (
                <button type="button" disabled={Boolean(busy)} onClick={() => play(player.work, next)}>
                  下一命中 · {next.asset_id !== player.hit.asset_id && "另一剪辑 · "}
                  {clock(next.start_ms ?? 0)}
                </button>
              )}
              {(busy || notice) && <span role="status">{busy || notice}</span>}
              {frameReport && <small>{frameReport}</small>}
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
