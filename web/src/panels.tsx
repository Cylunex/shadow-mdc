import { FormEvent, useDeferredValue, useEffect, useMemo, useState } from "react";

import { api, type OrganizePayload } from "./api";
import { identityAliasesSchema } from "./model";
import type { Asset, BatchPlan, Candidate, IdentityAliases, Library, NonJavActor } from "./model";
import type { CatalogCategory } from "./lib/catalogTypes";

type DisplayCategory = CatalogCategory;

type RefreshMode = "none" | "works" | "actors" | "inbox" | "tasks" | "core" | "all";
type RunFn = (key: string, action: () => Promise<void>, refresh?: RefreshMode) => Promise<void>;

const INBOX_PAGE_SIZE = 15;
const DIRECTORY_FILE_PAGE_SIZE = 10;
const displayCategoryOptions: ReadonlyArray<{ value: DisplayCategory; label: string }> = [
  { value: "all", label: "全部分类" },
  { value: "Japan", label: "JAV" },
  { value: "China", label: "国产" },
  { value: "Korea", label: "韩国" },
  { value: "Europe", label: "欧美" },
  { value: "Other", label: "其他" },
];

function DisplayFilterBar(props: {
  query: string;
  category: DisplayCategory;
  visible: number;
  total: number;
  placeholder: string;
  setQuery: (value: string) => void;
  setCategory: (value: DisplayCategory) => void;
}) {
  const canReset = Boolean(props.query || props.category !== "all");
  return (
    <div className="display-filter" aria-label="展示筛选">
      <input
        id="shadow-mdc-search"
        value={props.query}
        onChange={(event) => props.setQuery(event.target.value)}
        placeholder={props.placeholder}
        aria-label="展示搜索"
        data-command-search="1"
      />
      <select
        value={props.category}
        onChange={(event) => props.setCategory(event.target.value as DisplayCategory)}
        aria-label="展示分类"
      >
        {displayCategoryOptions.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
      <span>
        显示 {props.visible} / {props.total}
      </span>
      {canReset && (
        <button
          type="button"
          className="ghost"
          onClick={() => {
            props.setQuery("");
            props.setCategory("all");
          }}
        >
          重置筛选
        </button>
      )}
    </div>
  );
}

function Pagination(props: {
  page: number;
  total: number;
  pageSize: number;
  unit?: string;
  setPage: (page: number) => void;
}) {
  const pageCount = Math.max(1, Math.ceil(props.total / props.pageSize));
  const page = Math.min(Math.max(1, props.page), pageCount);
  if (props.total <= props.pageSize) return null;
  const first = (page - 1) * props.pageSize + 1;
  const last = Math.min(page * props.pageSize, props.total);
  return (
    <div className="pagination" aria-label="分页导航">
      <button className="ghost" disabled={page === 1} onClick={() => props.setPage(1)}>
        首页
      </button>
      <button className="secondary" disabled={page === 1} onClick={() => props.setPage(page - 1)}>
        上一页
      </button>
      <span>
        第 {page} / {pageCount} 页 · {first}–{last} / {props.total} {props.unit ?? "个"}
      </span>
      <button className="secondary" disabled={page === pageCount} onClick={() => props.setPage(page + 1)}>
        下一页
      </button>
      <button className="ghost" disabled={page === pageCount} onClick={() => props.setPage(pageCount)}>
        末页
      </button>
    </div>
  );
}

export function Inbox(props: {
  assets: Asset[];
  libraries: Library[];
  nonJavActors: NonJavActor[];
  candidates: Record<string, Candidate[]>;
  busy: string | null;
  identify: (asset: Asset, payload: { title?: string; source_url?: string }) => Promise<void>;
  createManualCandidate: (asset: Asset, title: string | undefined, independent?: boolean) => Promise<void>;
  loadCandidates: (assetId: string) => Promise<void>;
  accept: (candidate: Candidate) => Promise<void>;
  assignDirectoryActor: (
    asset: Asset,
    actor: string,
    category: Exclude<DisplayCategory, "all">,
    directory: string,
  ) => Promise<void>;
  batchAccept: (ids: string[]) => Promise<void>;
  batchIgnore: (ids: string[]) => Promise<void>;
  batchActor: (ids: string[], actor: string, category: Exclude<DisplayCategory, "all">) => Promise<void>;
}) {
  const [query, setQuery] = useState("");
  const [category, setCategory] = useState<DisplayCategory>("all");
  const [stateFilter, setStateFilter] = useState<"all" | "new" | "review" | "error">("all");
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<Record<string, boolean>>({});
  const [batchActor, setBatchActor] = useState("");
  const [batchCategory, setBatchCategory] = useState<Exclude<DisplayCategory, "all">>("China");
  const deferredQuery = useDeferredValue(query);
  const normalizedQuery = deferredQuery.trim().toLocaleLowerCase();
  const visibleAssets = useMemo(
    () =>
      props.assets.filter((asset) => {
        if (category !== "all" && asset.hints.category !== category) return false;
        if (stateFilter !== "all" && asset.state !== stateFilter) return false;
        if (!normalizedQuery) return true;
        const text = [
          asset.path,
          asset.hints.code ?? "",
          asset.hints.title ?? "",
          asset.hints.studio ?? "",
          asset.hints.series ?? "",
          ...asset.hints.actors,
        ]
          .join(" ")
          .toLocaleLowerCase();
        return text.includes(normalizedQuery);
      }),
    [props.assets, category, stateFilter, normalizedQuery],
  );
  useEffect(() => setPage(1), [category, deferredQuery, stateFilter]);
  const directoryGroups = useMemo(() => groupAssetsByDirectory(visibleAssets), [visibleAssets]);
  const currentPage = Math.min(page, Math.max(1, Math.ceil(directoryGroups.length / INBOX_PAGE_SIZE)));
  const renderedGroups = directoryGroups.slice(
    (currentPage - 1) * INBOX_PAGE_SIZE,
    currentPage * INBOX_PAGE_SIZE,
  );
  const selectedIds = visibleAssets.filter((asset) => selected[asset.id]).map((asset) => asset.id);
  function toggleAllVisible(on: boolean) {
    setSelected((current) => {
      const next = { ...current };
      for (const asset of visibleAssets) next[asset.id] = on;
      return next;
    });
  }
  if (props.assets.length === 0) {
    return <Empty title="没有待确认文件" detail="扫描媒体库后，无法自动确认的影片会出现在这里。" />;
  }
  return (
    <>
      <DisplayFilterBar
        query={query}
        category={category}
        visible={visibleAssets.length}
        total={props.assets.length}
        placeholder="搜索文件名、番号、标题、演员或目录"
        setQuery={setQuery}
        setCategory={setCategory}
      />
      <div className="inbox-toolbar">
        <div className="state-filters">
          {(["all", "new", "review", "error"] as const).map((value) => (
            <button
              key={value}
              type="button"
              className={stateFilter === value ? "secondary" : "ghost"}
              onClick={() => setStateFilter(value)}
            >
              {value === "all" ? "全部状态" : value}
            </button>
          ))}
        </div>
        <div className="batch-actions">
          <label className="check-line">
            <input
              type="checkbox"
              checked={visibleAssets.length > 0 && selectedIds.length === visibleAssets.length}
              onChange={(event) => toggleAllVisible(event.target.checked)}
            />
            全选当前筛选 ({selectedIds.length})
          </label>
          <button
            className="secondary"
            disabled={selectedIds.length === 0 || props.busy !== null}
            onClick={() => void props.batchAccept(selectedIds)}
          >
            批量接受
          </button>
          <button
            className="ghost"
            disabled={selectedIds.length === 0 || props.busy !== null}
            onClick={() => {
              if (window.confirm(`将 ${selectedIds.length} 个文件标记为跳过/junk？`)) {
                void props.batchIgnore(selectedIds);
              }
            }}
          >
            批量跳过
          </button>
          <input
            list="non-jav-actor-options"
            value={batchActor}
            onChange={(event) => setBatchActor(event.target.value)}
            placeholder="批量演员"
          />
          <select
            value={batchCategory}
            onChange={(event) => setBatchCategory(event.target.value as Exclude<DisplayCategory, "all">)}
          >
            {displayCategoryOptions
              .filter((item) => item.value !== "all" && item.value !== "Japan")
              .map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
          </select>
          <button
            className="secondary"
            disabled={selectedIds.length === 0 || !batchActor.trim() || props.busy !== null}
            onClick={() => void props.batchActor(selectedIds, batchActor.trim(), batchCategory)}
          >
            批量应用演员
          </button>
        </div>
      </div>
      {visibleAssets.length === 0 ? (
        <Empty title="没有匹配的待确认文件" detail="可以清空关键词、切换分类或状态筛选。" />
      ) : (
        <>
          <datalist id="non-jav-actor-options">
            {props.nonJavActors.map((actor) => (
              <option key={actor.name} value={actor.name} />
            ))}
          </datalist>
          <div className="directory-list">
            {renderedGroups.map((group) => (
              <AssetDirectoryGroup
                key={group.directory}
                group={group}
                libraryRoot={
                  props.libraries.find((library) => library.id === group.assets[0]?.library_id)?.root_path
                }
                candidates={props.candidates}
                busy={props.busy}
                selected={selected}
                setSelected={setSelected}
                identify={props.identify}
                createManualCandidate={props.createManualCandidate}
                loadCandidates={props.loadCandidates}
                accept={props.accept}
                assignDirectoryActor={props.assignDirectoryActor}
              />
            ))}
          </div>
          <Pagination
            page={currentPage}
            total={directoryGroups.length}
            pageSize={INBOX_PAGE_SIZE}
            unit="个目录"
            setPage={setPage}
          />
        </>
      )}
    </>
  );
}

type AssetDirectoryGroupData = {
  directory: string;
  name: string;
  assets: Asset[];
};

function AssetDirectoryGroup(props: {
  group: AssetDirectoryGroupData;
  libraryRoot?: string;
  candidates: Record<string, Candidate[]>;
  busy: string | null;
  selected: Record<string, boolean>;
  setSelected: (
    value: Record<string, boolean> | ((current: Record<string, boolean>) => Record<string, boolean>),
  ) => void;
  identify: (asset: Asset, payload: { title?: string; source_url?: string }) => Promise<void>;
  createManualCandidate: (asset: Asset, title: string | undefined, independent?: boolean) => Promise<void>;
  loadCandidates: (assetId: string) => Promise<void>;
  accept: (candidate: Candidate) => Promise<void>;
  assignDirectoryActor: (
    asset: Asset,
    actor: string,
    category: Exclude<DisplayCategory, "all">,
    directory: string,
  ) => Promise<void>;
}) {
  const [filePage, setFilePage] = useState(1);
  const actorNames = [...new Set(props.group.assets.flatMap((asset) => asset.hints.actors))];
  const noCodeAssets = props.group.assets.filter((asset) => !asset.hints.code);
  const codeCount = props.group.assets.length - noCodeAssets.length;
  const categories = [...new Set(props.group.assets.map((asset) => asset.hints.category))];
  const onlyCategory = categories.length === 1 ? categories[0] : undefined;
  const [directoryActor, setDirectoryActor] = useState(actorNames.length === 1 ? (actorNames[0] ?? "") : "");
  const [directoryCategory, setDirectoryCategory] = useState<Exclude<DisplayCategory, "all">>(
    onlyCategory && onlyCategory !== "Japan" ? onlyCategory : "Other",
  );
  const directoryOptions = directoryAncestors(props.group.assets[0]?.path ?? "", props.libraryRoot);
  const [selectedDirectory, setSelectedDirectory] = useState(props.group.directory);
  const currentFilePage = Math.min(
    filePage,
    Math.max(1, Math.ceil(props.group.assets.length / DIRECTORY_FILE_PAGE_SIZE)),
  );
  const renderedAssets = props.group.assets.slice(
    (currentFilePage - 1) * DIRECTORY_FILE_PAGE_SIZE,
    currentFilePage * DIRECTORY_FILE_PAGE_SIZE,
  );
  const representative = noCodeAssets[0];

  return (
    <section className="directory-group">
      <div className="directory-head">
        <div className="directory-title">
          <span className="directory-icon">⌁</span>
          <div>
            <h2>{props.group.name}</h2>
            <p title={props.group.directory}>{props.group.directory}</p>
          </div>
        </div>
        <div className="directory-stats">
          <span>
            <b>{props.group.assets.length}</b> 个文件
          </span>
          {codeCount > 0 && (
            <span>
              <b>{codeCount}</b> 个有番号
            </span>
          )}
          {noCodeAssets.length > 0 && (
            <span>
              <b>{noCodeAssets.length}</b> 个无番号
            </span>
          )}
          {actorNames.map((actor) => (
            <span className="actor-clue" key={actor}>
              人物 · {actor}
            </span>
          ))}
        </div>
      </div>
      {representative && (
        <div className="directory-confirm">
          <div>
            <strong>确认多级目录的演员</strong>
            <small>选择演员所在层级后，会处理该目录及全部子目录；子目录名会进入作品标题和标签。</small>
          </div>
          <input
            list="non-jav-actor-options"
            value={directoryActor}
            onChange={(event) => setDirectoryActor(event.target.value)}
            placeholder="选择或输入演员"
          />
          <select value={selectedDirectory} onChange={(event) => setSelectedDirectory(event.target.value)}>
            {directoryOptions.map((option, index) => (
              <option key={option} value={option}>
                {index === 0 ? "当前目录" : `向上 ${index} 级`} · {fileName(option)}
              </option>
            ))}
          </select>
          <select
            value={directoryCategory}
            onChange={(event) => setDirectoryCategory(event.target.value as Exclude<DisplayCategory, "all">)}
          >
            {displayCategoryOptions
              .filter((item) => item.value !== "all" && item.value !== "Japan")
              .map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
          </select>
          <button
            className="secondary"
            disabled={!directoryActor.trim() || props.busy === `directory-${representative.id}`}
            onClick={() =>
              void props.assignDirectoryActor(
                representative,
                directoryActor.trim(),
                directoryCategory,
                selectedDirectory,
              )
            }
          >
            应用到所选目录及子目录
          </button>
        </div>
      )}
      <div className="directory-assets">
        {renderedAssets.map((asset) => (
          <AssetReview
            key={asset.id}
            asset={asset}
            candidates={props.candidates[asset.id] ?? []}
            busy={props.busy}
            checked={Boolean(props.selected[asset.id])}
            onCheckedChange={(checked) =>
              props.setSelected((current) => ({ ...current, [asset.id]: checked }))
            }
            identify={props.identify}
            createManualCandidate={props.createManualCandidate}
            loadCandidates={props.loadCandidates}
            accept={props.accept}
          />
        ))}
      </div>
      <Pagination
        page={currentFilePage}
        total={props.group.assets.length}
        pageSize={DIRECTORY_FILE_PAGE_SIZE}
        unit="个文件"
        setPage={setFilePage}
      />
    </section>
  );
}

const reviewReasons: Record<string, string> = {
  ambiguous_edition: "尾字母可能是版本号或分卷标记",
  ambiguous_move: "有多个旧文件可能对应此文件，无法自动沿用旧记录",
  identity_conflict: "来源提供的作品信息有冲突",
  external_id_conflict: "来源编号与指定编号不同",
  manual_independent: "单独建档，不使用原编号",
  code_format: "编号格式相似，需要其他证据",
};

function AssetReview(props: {
  asset: Asset;
  candidates: Candidate[];
  busy: string | null;
  checked: boolean;
  onCheckedChange: (checked: boolean) => void;
  identify: (asset: Asset, payload: { title?: string; source_url?: string }) => Promise<void>;
  createManualCandidate: (asset: Asset, title: string | undefined, independent?: boolean) => Promise<void>;
  loadCandidates: (assetId: string) => Promise<void>;
  accept: (candidate: Candidate) => Promise<void>;
}) {
  const [manual, setManual] = useState("");
  const [deferred, setDeferred] = useState(false);
  const isUrl = /^https?:\/\//i.test(manual);
  const top = props.asset.top_match;
  const conflict = props.candidates.some((item) =>
    item.evidence.some((evidence) =>
      ["ambiguous_edition", "ambiguous_move", "identity_conflict"].includes(String(evidence.kind)),
    ),
  );
  return (
    <article className="asset">
      <div className="asset-head">
        <label className="check-line">
          <input
            type="checkbox"
            checked={props.checked}
            onChange={(event) => props.onCheckedChange(event.target.checked)}
          />
        </label>
        <div>
          <span className={`pill ${props.asset.hints.family}`}>{props.asset.hints.family}</span>
          <span className="pill muted">{props.asset.state}</span>
          <h2>{fileName(props.asset.path)}</h2>
          <p>{props.asset.hints.code ?? props.asset.hints.title ?? "未提取身份"}</p>
          <div className="hint-line">
            {mediaSummary(props.asset) && <span>质量 · {mediaSummary(props.asset)}</span>}
            {props.asset.hints.media_locator && <span>STRM · {props.asset.hints.media_locator}</span>}
            {props.asset.hints.studio && <span>片商 · {props.asset.hints.studio}</span>}
            {props.asset.hints.series && <span>系列 · {props.asset.hints.series}</span>}
            {props.asset.hints.actors.map((actor) => (
              <span key={actor}>人物 · {actor}</span>
            ))}
          </div>
          {top && (
            <div className="match-evidence">
              <strong>
                匹配证据 · {top.provider} {Math.round(top.score * 100)}%
              </strong>
              <p>{top.title}</p>
              <div className="hint-line">
                {top.evidence.map((item, index) => (
                  <span key={`${item.kind}-${index}`}>
                    {reviewReasons[item.kind] ?? `${item.kind} · ${item.detail}`}
                  </span>
                ))}
              </div>
            </div>
          )}
        </div>
        <button disabled={props.busy === props.asset.id} onClick={() => void props.identify(props.asset, {})}>
          自动识别
        </button>
      </div>
      <div className="manual">
        <input
          value={manual}
          onChange={(event) => setManual(event.target.value)}
          placeholder="输入标题或粘贴详情页 URL"
        />
        <button
          className="secondary"
          disabled={!manual.trim() || props.busy === props.asset.id}
          onClick={() => void props.identify(props.asset, isUrl ? { source_url: manual } : { title: manual })}
        >
          指定查询
        </button>
        <button
          className="secondary"
          disabled={props.busy === `manual-${props.asset.id}`}
          onClick={() => void props.createManualCandidate(props.asset, manual.trim() || undefined)}
        >
          本地候选
        </button>
        <button
          className="ghost"
          onClick={() => {
            setDeferred(false);
            void props.loadCandidates(props.asset.id);
          }}
        >
          候选
        </button>
        {conflict && !deferred && (
          <>
            <button
              className="secondary"
              disabled={isUrl || props.busy === `manual-${props.asset.id}`}
              onClick={() => void props.createManualCandidate(props.asset, manual.trim() || undefined, true)}
            >
              生成独立作品候选
            </button>
            <button className="ghost" onClick={() => setDeferred(true)}>
              暂不处理
            </button>
          </>
        )}
      </div>
      {!deferred && props.candidates.length > 0 && (
        <div className="candidate-grid">
          {props.candidates.map((candidate) => (
            <div className="candidate" key={candidate.id}>
              <div>
                <span>{candidate.record.provider}</span>
                <b>{Math.round(candidate.score * 100)}%</b>
              </div>
              <h3>{candidate.record.title}</h3>
              <p>
                {[
                  candidate.record.code,
                  candidate.record.studio,
                  candidate.record.release_date,
                  candidate.record.runtime_seconds
                    ? `${Math.round(candidate.record.runtime_seconds / 60)} 分钟`
                    : null,
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </p>
              {conflict && candidate.provider !== "local-path" && <p>来源 ID · {candidate.external_id}</p>}
              {candidate.evidence.length > 0 && (
                <p className="evidence-line">
                  {candidate.evidence
                    .map(
                      (item) =>
                        reviewReasons[String(item.kind)] ??
                        `${String(item.kind ?? "")} · ${String(item.detail ?? "")}`,
                    )
                    .join(" · ")}
                </p>
              )}
              <button disabled={props.busy === candidate.id} onClick={() => void props.accept(candidate)}>
                {candidate.evidence.some((item) => item.kind === "manual_independent")
                  ? "独立成片"
                  : conflict
                    ? "选此版"
                    : "接受"}
              </button>
            </div>
          ))}
        </div>
      )}
    </article>
  );
}

function LibraryScanSchedule({
  libraryId,
  report,
}: {
  libraryId: string;
  report: (message: string) => void;
}) {
  const [interval, setIntervalHours] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  return (
    <details
      onToggle={(event) => {
        if (event.currentTarget.open && interval === null) {
          api
            .scanSchedule(libraryId)
            .then((value) => setIntervalHours(value.interval_hours))
            .catch((error) => report(String(error)));
        }
      }}
    >
      <summary>定时增量扫描</summary>
      <label>
        每隔小时数（0 为关闭）
        <input
          type="number"
          min={0}
          max={168}
          step={1}
          disabled={interval === null || busy}
          value={interval ?? ""}
          onChange={(event) => setIntervalHours(Number(event.target.value))}
        />
      </label>
      <button
        disabled={busy || interval === null || !Number.isInteger(interval) || interval < 0 || interval > 168}
        onClick={() => {
          if (interval === null) return;
          setBusy(true);
          api
            .saveScanSchedule(libraryId, interval)
            .then(() =>
              report(interval ? `定时增量扫描已保存，每 ${interval} 小时一次` : "定时增量扫描已关闭"),
            )
            .catch((error) => report(String(error)))
            .finally(() => setBusy(false));
        }}
      >
        保存扫描周期
      </button>
    </details>
  );
}
export function Libraries(props: {
  libraries: Library[];
  busy: string | null;
  run: RunFn;
  report: (message: string) => void;
}) {
  const [name, setName] = useState("");
  const [path, setPath] = useState("");
  const [recognitionScope, setRecognitionScope] = useState<"all" | "jav_only">("all");
  const [displayQuery, setDisplayQuery] = useState("");
  const [displayScope, setDisplayScope] = useState<"any" | "all" | "jav_only">("any");
  const normalizedDisplayQuery = displayQuery.trim().toLocaleLowerCase();
  const visibleLibraries = props.libraries.filter((library) => {
    const scopeMatches = displayScope === "any" || library.recognition_scope === displayScope;
    const text = `${library.name} ${library.root_path}`.toLocaleLowerCase();
    return scopeMatches && (!normalizedDisplayQuery || text.includes(normalizedDisplayQuery));
  });
  function scan(library: Library, onlyNew: boolean) {
    void props.run(
      `scan-${library.id}`,
      async () => {
        const task = await api.scan(library.id, { only_new: onlyNew });
        const mode = onlyNew ? "增量扫描" : "全量扫描";
        const active =
          task.status === "running" ||
          (typeof task.summary.only_new === "boolean" && task.summary.only_new !== onlyNew);
        props.report(
          active ? "该库已有扫描任务，请在「运行记录」查看" : `${mode}已提交，进度可在「运行记录」查看`,
        );
      },
      "tasks",
    );
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    void props.run(
      "create-library",
      async () => {
        await api.createLibrary({ name, root_path: path, recognition_scope: recognitionScope });
        setName("");
        setPath("");
      },
      "core",
    );
  }
  return (
    <>
      <form className="library-form" onSubmit={submit}>
        <input
          value={name}
          onChange={(event) => setName(event.target.value)}
          placeholder="媒体库名称"
          required
        />
        <input
          value={path}
          onChange={(event) => setPath(event.target.value)}
          placeholder="本地路径、Z:\\媒体 或 \\\\server\\share"
          required
        />
        <select
          value={recognitionScope}
          onChange={(event) => setRecognitionScope(event.target.value as "all" | "jav_only")}
          aria-label="新媒体库处理范围"
        >
          <option value="all">处理全部内容</option>
          <option value="jav_only">仅处理 JAV</option>
        </select>
        <button disabled={props.busy === "create-library"}>添加媒体库</button>
      </form>
      <p className="library-note">
        分类按每个文件自动识别：番号优先，其次目录关键词和中日韩/英文脚本。支持网络磁盘和 UNC
        共享；写入需要共享目录有写权限。
      </p>
      {props.libraries.length > 0 && (
        <div className="display-filter" aria-label="媒体库展示筛选">
          <input
            value={displayQuery}
            onChange={(event) => setDisplayQuery(event.target.value)}
            placeholder="搜索媒体库名称或路径"
            aria-label="媒体库展示搜索"
          />
          <select
            value={displayScope}
            onChange={(event) => setDisplayScope(event.target.value as "any" | "all" | "jav_only")}
            aria-label="媒体库处理范围筛选"
          >
            <option value="any">全部处理范围</option>
            <option value="all">全部内容模式</option>
            <option value="jav_only">仅 JAV 模式</option>
          </select>
          <span>
            显示 {visibleLibraries.length} / {props.libraries.length}
          </span>
          {(displayQuery || displayScope !== "any") && (
            <button
              type="button"
              className="ghost"
              onClick={() => {
                setDisplayQuery("");
                setDisplayScope("any");
              }}
            >
              清空筛选
            </button>
          )}
        </div>
      )}
      {props.libraries.length > 0 && visibleLibraries.length === 0 ? (
        <Empty title="没有匹配的媒体库" detail="可以清空关键词或切换处理范围筛选。" />
      ) : (
        <div className="library-list">
          {visibleLibraries.map((library) => (
            <article key={library.id}>
              <div className="library-head">
                <div>
                  <h2>{library.name} · 自动分类</h2>
                  <p>{library.root_path}</p>
                  <label>
                    <span>处理范围</span>
                    <select
                      value={library.recognition_scope}
                      disabled={props.busy === `scope-${library.id}`}
                      onChange={(event) =>
                        void props.run(
                          `scope-${library.id}`,
                          async () => {
                            const recognition_scope = event.target.value as "all" | "jav_only";
                            await api.updateLibrary(library.id, { recognition_scope });
                            props.report(
                              recognition_scope === "jav_only"
                                ? "该媒体库已切换为仅识别 JAV"
                                : "该媒体库已恢复识别全部内容",
                            );
                          },
                          "core",
                        )
                      }
                    >
                      <option value="all">全部内容</option>
                      <option value="jav_only">仅 JAV</option>
                    </select>
                  </label>
                </div>
                <button
                  disabled={props.busy === `scan-${library.id}`}
                  title="检查新增和变化的媒体、NFO、海报及背景图"
                  onClick={() => scan(library, true)}
                >
                  增量扫描
                </button>
                <button
                  className="secondary"
                  disabled={props.busy === `scan-${library.id}`}
                  title="重新读取全部文件的识别线索，适用于文件名规则调整后"
                  onClick={() => scan(library, false)}
                >
                  全量扫描
                </button>
                <button
                  className="secondary"
                  disabled={props.busy === `identify-${library.id}`}
                  onClick={() =>
                    void props.run(
                      `identify-${library.id}`,
                      async () => {
                        await api.identifyLibrary(library.id);
                        props.report("识别已提交，进度可在「运行记录」查看");
                      },
                      "tasks",
                    )
                  }
                >
                  识别并优化媒体
                </button>
                <button
                  className="ghost"
                  disabled={props.busy === `identify-continue-${library.id}`}
                  title="从剩余未处理身份继续，默认每批 50"
                  onClick={() =>
                    void props.run(
                      `identify-continue-${library.id}`,
                      async () => {
                        await api.identifyLibrary(library.id, 50);
                        props.report("下一批识别已提交，进度可在「运行记录」查看");
                      },
                      "tasks",
                    )
                  }
                >
                  继续剩余识别
                </button>
                <LibraryScanSchedule libraryId={library.id} report={props.report} />
                <button
                  className="secondary"
                  disabled={props.busy === `screenshots-${library.id}`}
                  onClick={() =>
                    void props.run(
                      `screenshots-${library.id}`,
                      async () => {
                        const result = await api.generateScreenshots(library.id);
                        const errorSummary =
                          result.errors.length > 0
                            ? `；失败示例：${result.errors.slice(0, 2).join("；")}`
                            : "";
                        props.report(
                          `非 JAV 截图：生成 ${result.generated}/${result.attempted}，` +
                            `STRM 免截图 ${result.skipped_strm}，已缓存 ${result.skipped_cached}，` +
                            `严格校验未通过 ${result.skipped_untrusted}，` +
                            `失败 ${result.failed}${errorSummary}`,
                        );
                      },
                      "works",
                    )
                  }
                >
                  生成非 JAV 截图
                </button>
                <button
                  className="ghost"
                  disabled={props.busy === `samples-${library.id}`}
                  title="优先拉取来源站点样本图，不足再用本地 ffmpeg 补帧"
                  onClick={() =>
                    void props.run(
                      `samples-${library.id}`,
                      async () => {
                        const result = await api.generateLibrarySamples(library.id);
                        const errorSummary =
                          result.errors.length > 0
                            ? `；失败示例：${result.errors.slice(0, 2).join("；")}`
                            : "";
                        props.report(
                          `样本帧：完成 ${result.enriched}/${result.attempted}，` +
                            `网页 ${result.web_downloaded}，本地补帧 ${result.local_generated}，` +
                            `已够用 ${result.skipped_cached}，无媒体 ${result.skipped_no_media}，` +
                            `失败 ${result.failed}${errorSummary}`,
                        );
                      },
                      "works",
                    )
                  }
                >
                  生成样本帧
                </button>
              </div>
              <LibraryOrganizer library={library} busy={props.busy} run={props.run} report={props.report} />
            </article>
          ))}
        </div>
      )}
    </>
  );
}

function LibraryOrganizer(props: {
  library: Library;
  busy: string | null;
  run: RunFn;
  report: (message: string) => void;
}) {
  const [mode, setMode] = useState<OrganizePayload["mode"]>("sidecar");
  const [targetRoot, setTargetRoot] = useState("");
  const [template, setTemplate] = useState(props.library.organize_template);
  const [nfoPolicy, setNfoPolicy] = useState<"error" | "skip" | "replace">("replace");
  const [plan, setPlan] = useState<BatchPlan | null>(null);
  const key = `organize-${props.library.id}`;
  const payload: OrganizePayload = {
    mode,
    target_root: mode === "sidecar" ? null : targetRoot,
    template: mode === "sidecar" ? null : template,
  };

  function preview() {
    setPlan(null);
    void props.run(
      `${key}-plan`,
      async () => {
        const next = await api.planLibrary(props.library.id, payload);
        setPlan(next);
        props.report(`整理预览完成：${next.asset_count} 个文件，${next.conflict_count} 个冲突`);
      },
      "none",
    );
  }

  function apply() {
    if (!plan || !window.confirm(`确认执行 ${plan.asset_count} 个文件的整理计划？`)) return;
    void props.run(
      `${key}-apply`,
      async () => {
        const result = await api.applyLibraryPlan(props.library.id, {
          ...payload,
          token: plan.token,
          nfo_policy: nfoPolicy,
        });
        setPlan(null);
        props.report(`整理完成：成功 ${result.succeeded}，失败 ${result.failed}`);
      },
      "tasks",
    );
  }

  return (
    <section className="organizer">
      <div className="organizer-grid">
        <label>
          <span>输出模式</span>
          <select
            value={mode}
            onChange={(event) => {
              setMode(event.target.value as OrganizePayload["mode"]);
              setPlan(null);
            }}
          >
            <option value="sidecar">当前文件夹 + movie.nfo + 图片</option>
            <option value="copy">复制到新路径 + NFO + 图片</option>
            <option value="move">移动到新路径 + NFO + 图片 + 清理空目录</option>
            <option value="hardlink">硬链接到新路径 + NFO + 图片</option>
            <option value="symlink">软链接到新路径 + NFO + 图片</option>
          </select>
        </label>
        {mode !== "sidecar" && (
          <>
            <label>
              <span>目标根目录</span>
              <input
                value={targetRoot}
                onChange={(event) => {
                  setTargetRoot(event.target.value);
                  setPlan(null);
                }}
                placeholder="D:\\Media 或 \\\\server\\share\\Media"
              />
            </label>
            <label className="template-field">
              <span>目录模板</span>
              <input
                value={template}
                onChange={(event) => {
                  setTemplate(event.target.value);
                  setPlan(null);
                }}
              />
            </label>
          </>
        )}
        <label>
          <span>已有 NFO</span>
          <select
            value={nfoPolicy}
            onChange={(event) => setNfoPolicy(event.target.value as "error" | "skip" | "replace")}
          >
            <option value="replace">覆盖</option>
            <option value="skip">跳过</option>
            <option value="error">视为冲突</option>
          </select>
        </label>
        <div className="organizer-actions">
          <button className="secondary" disabled={props.busy !== null} onClick={preview}>
            预览计划
          </button>
          <button disabled={props.busy !== null || plan === null} onClick={apply}>
            确认执行
          </button>
        </div>
      </div>
      {plan && <PlanPreview plan={plan} />}
    </section>
  );
}

function PlanPreview(props: { plan: BatchPlan }) {
  const [checked, setChecked] = useState<Record<string, boolean>>({});
  const rows = props.plan.samples
    .flatMap((item) =>
      item.operations.map((operation, index) => ({
        key: `${item.asset_id}-${operation.destination}-${index}`,
        assetId: item.asset_id,
        operation,
      })),
    )
    .slice(0, 12);
  return (
    <div className="plan-preview">
      <strong>
        {props.plan.asset_count} 个文件 / {props.plan.operation_count} 项操作 / {props.plan.conflict_count}{" "}
        个现存目标
      </strong>
      {props.plan.conflict_count > 0 && (
        <p className="conflict">
          注意：有 {props.plan.conflict_count} 个目标已存在；媒体目标永不覆盖，请确认 NFO 策略。
        </p>
      )}
      {rows.map((row) => (
        <label key={row.key} className={row.operation.conflict ? "plan-row conflict" : "plan-row"}>
          <input
            type="checkbox"
            checked={Boolean(checked[row.key])}
            onChange={(event) => setChecked((current) => ({ ...current, [row.key]: event.target.checked }))}
          />
          <span>
            {row.operation.kind} → {row.operation.destination}
            {row.operation.conflict ? "（冲突：已存在）" : ""}
            {row.operation.detail ? ` · ${row.operation.detail}` : ""}
          </span>
        </label>
      ))}
      {props.plan.truncated && (
        <small>这里只显示前 50 个文件的部分操作，勾选仅用于本地核对，执行仍覆盖完整计划令牌。</small>
      )}
    </div>
  );
}

export function CatalogImportEditor(props: {
  busy: string | null;
  run: RunFn;
  report: (message: string) => void;
}) {
  const [path, setPath] = useState("");
  const [dryRun, setDryRun] = useState(false);
  const [actorsOnly, setActorsOnly] = useState(false);
  const [worksOnly, setWorksOnly] = useState(false);
  const [status, setStatus] = useState(
    "从其它服务器合并词库与策展作品；不会覆盖媒体库、扫描状态或整库数据库。聊天分卷包需先全部解压合并到同一文件夹（或打成一个 .tar.gz/.zip）再导入；单上传一个 images/artwork 分卷只会补媒体。",
  );

  function summarize(result: Awaited<ReturnType<typeof api.importCatalogFromPath>>) {
    return (
      `${result.dry_run ? "预览" : "已合并"} ${result.bundle_kind}：` +
      `演员 +${result.actors_added}/更新 ${result.actors_updated}，` +
      `头像 ${result.actor_images_copied}，` +
      `作品 +${result.works_created}/更新 ${result.works_updated}，` +
      `海报文件 ${result.artwork_copied}，` +
      `正式作品 ${result.formal_works_imported}` +
      (result.notes.length ? `；${result.notes.join("；")}` : "")
    );
  }

  return (
    <section className="alias-editor">
      <div>
        <h2>导入词库</h2>
        <p>{status}</p>
      </div>
      <label>
        <span>服务器本地路径（已合并的目录 / .zip / .tar.gz；勿只传单个分卷）</span>
        <input
          value={path}
          onChange={(event) => setPath(event.target.value)}
          placeholder="/data/import/catalog-bundle"
        />
      </label>
      <div className="group-chip-bar" aria-label="导入选项">
        <label>
          <input type="checkbox" checked={dryRun} onChange={(event) => setDryRun(event.target.checked)} />
          仅预览
        </label>
        <label>
          <input
            type="checkbox"
            checked={actorsOnly}
            onChange={(event) => {
              setActorsOnly(event.target.checked);
              if (event.target.checked) setWorksOnly(false);
            }}
          />
          仅演员
        </label>
        <label>
          <input
            type="checkbox"
            checked={worksOnly}
            onChange={(event) => {
              setWorksOnly(event.target.checked);
              if (event.target.checked) setActorsOnly(false);
            }}
          />
          仅作品
        </label>
      </div>
      <div className="organizer-actions">
        <button
          disabled={props.busy !== null || !path.trim()}
          onClick={() =>
            void props.run(
              "catalog-import-path",
              async () => {
                const result = await api.importCatalogFromPath({
                  path: path.trim(),
                  dry_run: dryRun,
                  actors_only: actorsOnly,
                  works_only: worksOnly,
                });
                const message = summarize(result);
                setStatus(message);
                props.report(message);
              },
              dryRun ? "none" : "all",
            )
          }
        >
          从路径合并导入
        </button>
        <label className="ghost" style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
          上传压缩包
          <input
            type="file"
            accept=".zip,.tar.gz,.tgz,application/zip,application/gzip"
            disabled={props.busy !== null}
            onChange={(event) => {
              const file = event.target.files?.[0];
              event.target.value = "";
              if (!file) return;
              void props.run(
                "catalog-import-upload",
                async () => {
                  const result = await api.importCatalogUpload(file, {
                    dry_run: dryRun,
                    actors_only: actorsOnly,
                    works_only: worksOnly,
                  });
                  const message = summarize(result);
                  setStatus(message);
                  props.report(message);
                },
                dryRun ? "none" : "all",
              );
            }}
          />
        </label>
      </div>
    </section>
  );
}

export function ProviderDiagnostics() {
  const [code, setCode] = useState("SONE-118");
  const [status, setStatus] = useState("输入一个已知番号，实际请求所有可用来源。这里只检测，不修改作品库。");
  const [running, setRunning] = useState(false);

  async function diagnose() {
    setRunning(true);
    try {
      const result = await api.diagnoseProviders(code);
      const items = result.diagnostics.map((item) => {
        const state =
          item.status === "success"
            ? `精确命中 ${item.accepted} 条（返回 ${item.records} 条）`
            : item.status === "failed"
              ? `失败 / ${item.reason ?? "未知原因"}`
              : item.status === "no_result"
                ? "可访问，但无结果"
                : item.status === "candidates"
                  ? `返回 ${item.records} 条，但没有精确匹配`
                  : item.status === "not_configured"
                    ? "未配置"
                    : "不适用于番号";
        return `${item.provider}: ${state}`;
      });
      setStatus(
        `${result.proxy_configured ? "已配置代理" : "未配置代理"}，重试 ${result.retries} 次；${items.join("；")}`,
      );
    } catch (error) {
      setStatus(errorMessage(error));
    } finally {
      setRunning(false);
    }
  }

  return (
    <section className="provider-diagnostics">
      <div>
        <h2>在线来源诊断</h2>
        <p>{status}</p>
      </div>
      <input value={code} onChange={(event) => setCode(event.target.value)} aria-label="诊断番号" />
      <button disabled={running || !code.trim()} onClick={() => void diagnose()}>
        测试来源
      </button>
    </section>
  );
}

export function FilterWordsEditor() {
  const [value, setValue] = useState("");
  const [status, setStatus] = useState("正在读取规则…");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    void api
      .filterWords()
      .then((rules) => {
        setValue(rules.words.join("\n"));
        setStatus("扫描和离线导出 STRM 时按相对路径匹配。每行一个关键词，忽略空行，不支持正则表达式。");
      })
      .catch((error: unknown) => setStatus(errorMessage(error)));
  }, []);

  async function save() {
    setSaving(true);
    try {
      const words = value
        .split(/\r?\n/)
        .map((word) => word.trim())
        .filter(Boolean);
      const saved = await api.saveFilterWords({ words });
      setValue(saved.words.join("\n"));
      setStatus(`已保存 ${saved.words.length} 条规则，下次扫描和离线导出 STRM 时生效。`);
    } catch (error) {
      setStatus(errorMessage(error));
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="alias-editor filter-editor">
      <div>
        <h2>垃圾文件过滤词</h2>
        <p>{status}</p>
      </div>
      <textarea
        value={value}
        onChange={(event) => setValue(event.target.value)}
        spellCheck={false}
        aria-label="垃圾文件过滤词"
      />
      <button disabled={saving} onClick={() => void save()}>
        保存规则
      </button>
    </section>
  );
}

export function AliasEditor() {
  const [value, setValue] = useState("");
  const [status, setStatus] = useState("正在读取规则…");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    void api
      .identityAliases()
      .then((rules) => {
        setValue(JSON.stringify(rules, null, 2));
        setStatus("文件名和最近三级目录会使用这些别名作为片商、系列和人物线索。");
      })
      .catch((error: unknown) => setStatus(errorMessage(error)));
  }, []);

  async function save() {
    setSaving(true);
    try {
      const parsed: unknown = JSON.parse(value);
      const rules: IdentityAliases = identityAliasesSchema.parse(parsed);
      const saved = await api.saveIdentityAliases(rules);
      setValue(JSON.stringify(saved, null, 2));
      setStatus("别名规则已保存，下一次扫描时生效。");
    } catch (error) {
      setStatus(errorMessage(error));
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="alias-editor">
      <div>
        <h2>无番号别名规则</h2>
        <p>{status}</p>
      </div>
      <textarea
        value={value}
        onChange={(event) => setValue(event.target.value)}
        spellCheck={false}
        aria-label="无番号别名规则 JSON"
      />
      <button disabled={saving || !value.trim()} onClick={() => void save()}>
        保存规则
      </button>
    </section>
  );
}

export function Empty({ title, detail }: { title: string; detail: string }) {
  return (
    <div className="empty">
      <div>◇</div>
      <h2>{title}</h2>
      <p>{detail}</p>
    </div>
  );
}

function fileName(path: string) {
  return path.split(/[\\/]/).at(-1) ?? path;
}

function directoryAncestors(mediaPath: string, rootPath?: string): string[] {
  const result: string[] = [];
  const normalizedRoot = rootPath?.replace(/[\\/]+$/, "").toLocaleLowerCase();
  let current = parentDirectory(mediaPath);
  while (current) {
    if (normalizedRoot && !current.toLocaleLowerCase().startsWith(normalizedRoot)) break;
    result.push(current);
    if (normalizedRoot && current.toLocaleLowerCase() === normalizedRoot) break;
    const parent = parentDirectory(current);
    if (!parent || parent === current) break;
    current = parent;
  }
  return result;
}

function parentDirectory(path: string): string | null {
  const trimmed = path.replace(/[\\/]+$/, "");
  const separator = Math.max(trimmed.lastIndexOf("\\"), trimmed.lastIndexOf("/"));
  if (separator <= 2) return null;
  return trimmed.slice(0, separator);
}

function groupAssetsByDirectory(assets: Asset[]): AssetDirectoryGroupData[] {
  const groups = new Map<string, Asset[]>();
  for (const asset of assets) {
    const separator = Math.max(asset.path.lastIndexOf("\\"), asset.path.lastIndexOf("/"));
    const directory = separator >= 0 ? asset.path.slice(0, separator) : asset.path;
    const current = groups.get(directory);
    if (current) current.push(asset);
    else groups.set(directory, [asset]);
  }
  return [...groups.entries()]
    .map(([directory, groupedAssets]) => ({
      directory,
      name: fileName(directory),
      assets: groupedAssets.sort((left, right) => fileName(left.path).localeCompare(fileName(right.path))),
    }))
    .sort((left, right) => left.directory.localeCompare(right.directory));
}

function mediaSummary(asset: Asset) {
  const info = asset.media_info;
  return [
    info.quality_label,
    info.video_codec?.toUpperCase(),
    info.hdr_format,
    info.audio_codec?.toUpperCase(),
  ]
    .filter(Boolean)
    .join(" · ");
}

function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : "发生未知错误";
}
