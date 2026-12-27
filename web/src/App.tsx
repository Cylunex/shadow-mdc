import { Icon } from "./components/Icon";
import { useQuery } from "@tanstack/react-query";
import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";

import { api } from "./api";
import { categoryWorksHref, invalidateCatalogReturn, invalidateWantedReturn } from "./lib/catalogFilters";
import { cachePreferences, invalidateLibrary, queryClient, queryKeys } from "./query/client";
import { resources } from "./query/resources";
import { TopNav, pageViews as APP_VIEWS, type AppView, type PageView } from "./components/TopNav";
import type { Asset, Candidate, LibraryPrefs, TaskRun } from "./model";
import { UnifiedCatalogView, type CatalogFeedStart } from "./views/UnifiedCatalogView";
import { useStableCallback } from "./hooks/useStableCallback";
import type { SwipeLibrarySnapshot } from "./views/SwipeFeedView";
import { patchWorksFilters, type WorksFilterState } from "./lib/worksFilters";

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function readWorkIdFromUrl(): string | null {
  try {
    return new URLSearchParams(window.location.search).get("work");
  } catch {
    return null;
  }
}

function readActorRefFromUrl(): string | null {
  try {
    return new URLSearchParams(window.location.search).get("actor");
  } catch {
    return null;
  }
}

// Fetch the code chunk on navigation intent. Data reads stay with the mounted page.
const pageModules = {
  categories: () => import("./views/CategoriesView"),
  inbox: () => import("./panels"),
  tasks: () => import("./components/TaskCenter"),
  tvbox: () => import("./views/TvBoxView"),
  search: () => import("./views/FindView"),
  sources: () => import("./views/SourceCenter"),
  intake: () => import("./views/CollectionViews"),
  settings: () => import("./views/SettingsView"),
  rankings: () => import("./components/DiscoverPanel"),
  subscriptions: () => import("./views/SubscriptionsView"),
  swipe: () => import("./views/SwipeFeedView"),
};
const navigationModules: Partial<Record<PageView, () => Promise<unknown>>> = {
  ...pageModules,
  libraries: pageModules.inbox,
  stations: pageModules.sources,
  imports: pageModules.sources,
  publish: pageModules.sources,
  downloads: pageModules.intake,
};
function preparePage(view: PageView) {
  void navigationModules[view]?.().catch(() => {
    // Navigation retries if a speculative chunk load fails.
  });
}

const CategoriesView = lazy(() =>
  pageModules.categories().then((module) => ({ default: module.CategoriesView })),
);
const Inbox = lazy(() => pageModules.inbox().then((module) => ({ default: module.Inbox })));
const Libraries = lazy(() => pageModules.inbox().then((module) => ({ default: module.Libraries })));
const TaskCenter = lazy(() => pageModules.tasks().then((module) => ({ default: module.TaskCenter })));
const WorkDetailView = lazy(() =>
  import("./views/WorkDetailView").then((module) => ({ default: module.WorkDetailView })),
);
const TvBoxView = lazy(() => pageModules.tvbox().then((module) => ({ default: module.TvBoxView })));

const FindView = lazy(() => pageModules.search().then((module) => ({ default: module.FindView })));
const PanelDialog = lazy(() => pageModules.search().then((module) => ({ default: module.PanelDialog })));
const SourceCenter = lazy(() => pageModules.sources().then((module) => ({ default: module.SourceCenter })));
const StationsView = lazy(() => pageModules.sources().then((module) => ({ default: module.StationsView })));
const IntakeView = lazy(() => pageModules.intake().then((module) => ({ default: module.IntakeView })));
const DownloadsView = lazy(() => pageModules.intake().then((module) => ({ default: module.DownloadsView })));

/** Deep link for a top-nav tab (`?view=actors`); detail params win over it. */
function readViewFromUrl(): AppView | null {
  try {
    const value = new URLSearchParams(window.location.search).get("view");
    return value && APP_VIEWS.has(value) ? (value as AppView) : null;
  } catch {
    return null;
  }
}

function writeViewToUrl(
  view: AppView,
  mode: "replace" | "push" = "replace",
  site?: string,
  fromDirectory = false,
): void {
  const url = new URL(window.location.href);
  url.searchParams.delete("work");
  url.searchParams.delete("actor");
  if (view === "stations" && site) url.searchParams.set("site", site);
  else url.searchParams.delete("site");
  if (APP_VIEWS.has(view) && view !== "works") url.searchParams.set("view", view);
  else url.searchParams.delete("view");
  const next = `${url.pathname}${url.search}${url.hash}`;
  const current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
  if (next === current) return;
  const state = { view, fromDirectory };
  if (mode === "push") window.history.pushState(state, "", next);
  else window.history.replaceState(state, "", next);
}

function writeDetailToUrl(
  opts: { workId?: string | null; actorRef?: string | null; actorFrom?: "works" | "actors" },
  mode: "push" | "replace" = "push",
): void {
  const url = new URL(window.location.href);
  const workId = opts.workId ?? null;
  const actorRef = opts.actorRef ?? null;
  if (workId) {
    url.searchParams.set("work", workId);
    url.searchParams.delete("actor");
  } else if (actorRef) {
    url.searchParams.set("actor", actorRef);
    url.searchParams.delete("work");
  } else {
    url.searchParams.delete("work");
    url.searchParams.delete("actor");
  }
  const next = `${url.pathname}${url.search}${url.hash}`;
  const current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
  if (next === current) return;
  const source = window.history.state?.categoryReturn;
  const actorCatalog = opts.actorFrom
    ? { ref: actorRef, from: opts.actorFrom, filters: {} }
    : workId || actorRef
      ? window.history.state?.actorCatalog
      : undefined;
  const state = {
    workId,
    actorRef,
    actorCatalog,
    ...(source && {
      categoryReturn: { ...source, steps: source.steps + (mode === "push" ? 1 : 0) },
    }),
  };
  if (mode === "replace") window.history.replaceState(state, "", next);
  else window.history.pushState(state, "", next);
}

function applyWorksFilterPatch(
  patch: Partial<WorksFilterState>,
  options: { replaceAll?: boolean; message?: string } = {},
): void {
  patchWorksFilters(patch, {
    replaceAll: options.replaceAll,
    clearDetail: true,
    mode: "push",
  });
}

const SettingsView = lazy(() => pageModules.settings().then((module) => ({ default: module.SettingsView })));
const DiscoverPanel = lazy(() =>
  pageModules.rankings().then((module) => ({ default: module.DiscoverPanel })),
);
const SubscriptionsView = lazy(() =>
  pageModules.subscriptions().then((module) => ({ default: module.SubscriptionsView })),
);
const SwipeFeedView = lazy(() => pageModules.swipe().then((module) => ({ default: module.SwipeFeedView })));
const CatalogFeedView = lazy(() =>
  import("./views/CatalogFeedView").then((module) => ({ default: module.CatalogFeedView })),
);
const EMPTY_ROWS: never[] = [];
const EMPTY_PREFS: LibraryPrefs = { want_list: [], actor_tags: {}, subscriptions: [], queue: [] };

type DetailReturnView =
  | "works"
  | "actors"
  | "actor-detail"
  | "swipe"
  | "rankings"
  | "categories"
  | "subscriptions"
  | "intake"
  | "downloads"
  | "search"
  | "playlists"
  | "maintenance";

function workReturnView(view: AppView | null, actorRef?: string | null): DetailReturnView {
  if (actorRef || view === "actor-detail") return "actor-detail";
  if (
    view === "actors" ||
    view === "swipe" ||
    view === "rankings" ||
    view === "categories" ||
    view === "subscriptions" ||
    view === "intake" ||
    view === "search" ||
    view === "downloads" ||
    view === "playlists" ||
    view === "maintenance"
  )
    return view;
  return "works";
}

const RETURN_LABELS: Record<DetailReturnView, string> = {
  works: "← 返回影片列表",
  actors: "← 返回演员库",
  "actor-detail": "← 返回演员详情",
  swipe: "← 返回刷流",
  rankings: "← 返回榜单",
  categories: "← 返回分类",
  subscriptions: "← 返回订阅",
  search: "← 返回查找结果",
  intake: "← 返回添加资源",
  downloads: "← 返回离线进度",
  playlists: "← 返回片单",
  maintenance: "← 返回资料维护",
};

function looksLikeErrorMessage(text: string): boolean {
  return /(失败|错误|异常|超时|无法|不可用|拒绝|HTTP \d{3}|Error:)/i.test(text);
}

export function App() {
  const [{ initialWorkId, initialActorRef, initialView }] = useState(() => ({
    initialWorkId: typeof window !== "undefined" ? readWorkIdFromUrl() : null,
    initialActorRef: typeof window !== "undefined" ? readActorRefFromUrl() : null,
    initialView: typeof window !== "undefined" ? readViewFromUrl() : null,
  }));
  const [view, setView] = useState<AppView>(
    initialWorkId ? "work-detail" : initialActorRef ? "actor-detail" : (initialView ?? "works"),
  );
  const [selectedWorkId, setSelectedWorkId] = useState<string | null>(initialWorkId);
  const actorCatalog = typeof window !== "undefined" ? window.history.state?.actorCatalog : undefined;
  const actorReturnView = actorCatalog?.from === "works" ? "works" : "actors";
  const [selectedActorRef, setSelectedActorRef] = useState<string | null>(
    initialActorRef ?? (initialWorkId ? (actorCatalog?.ref ?? null) : null),
  );
  const [worksListScroll, setWorksListScroll] = useState(0);
  const [actorsListScroll, setActorsListScroll] = useState(0);
  const [detailReturnView, setDetailReturnView] = useState<DetailReturnView>(
    workReturnView(initialView, actorCatalog?.ref),
  );
  const [siteId, setSiteId] = useState(
    () => new URLSearchParams(window.location.search).get("site") ?? undefined,
  );
  const [workPanel, setWorkPanel] = useState<
    { initial: string; alternative?: string } | { work: { id: string; title: string } }
  >();
  useEffect(() => {
    setWorkPanel(undefined);
  }, [selectedWorkId]);
  const searchScroll = useRef(0);
  const [catalogFeed, setCatalogFeed] = useState<CatalogFeedStart | null>(null);
  const [catalogFeedReturn, setCatalogFeedReturn] = useState<AppView>("works");
  function startCatalogFeed(state: CatalogFeedStart) {
    setCatalogFeed(state);
    setCatalogFeedReturn(view);
    setView("swipe");
  }
  const [swipeLibrary, setSwipeLibrary] = useState<SwipeLibrarySnapshot>();
  const [catalogRefresh, setCatalogRefresh] = useState(0);
  const refreshCatalog = useCallback(() => {
    invalidateCatalogReturn();
    setCatalogRefresh((value) => value + 1);
  }, []);
  const showingInbox = view === "inbox";
  const libraryQuery = useQuery(
    { ...resources.libraries(), enabled: view === "libraries" || showingInbox },
    queryClient,
  );
  const nonJavQuery = useQuery({ ...resources.nonJavActors(), enabled: showingInbox }, queryClient);
  const inboxQuery = useQuery(
    { ...resources.inbox(), enabled: view === "tasks" || view === "libraries" || showingInbox },
    queryClient,
  );
  const tasksQuery = useQuery({ ...resources.tasks(), enabled: view === "tasks" }, queryClient);
  const prefsQuery = useQuery(resources.prefs(), queryClient);
  const libraries = libraryQuery.data ?? EMPTY_ROWS;
  const assets = inboxQuery.data ?? EMPTY_ROWS;
  const nonJavActors = nonJavQuery.data ?? EMPTY_ROWS;
  const tasks = tasksQuery.data ?? EMPTY_ROWS;
  const prefs = prefsQuery.data ?? EMPTY_PREFS;
  const setPrefs = useCallback((next: LibraryPrefs) => {
    invalidateWantedReturn();
    cachePreferences(next);
  }, []);
  const setTasks = useCallback((next: TaskRun[]) => {
    void queryClient.cancelQueries({ queryKey: queryKeys.tasks });
    queryClient.setQueryData(queryKeys.tasks, next);
  }, []);
  const lastTasks = useRef<TaskRun[] | undefined>(undefined);
  useEffect(() => {
    const next = tasksQuery.data;
    const previous = lastTasks.current;
    const finished = new Map(previous?.map((task) => [task.id, task.finished_at]));
    if (previous && next?.some((task) => task.finished_at && task.finished_at !== finished.get(task.id))) {
      refreshCatalog();
      void invalidateLibrary();
      void queryClient.invalidateQueries({ queryKey: queryKeys.prefs });
    }
    lastTasks.current = next;
  }, [tasksQuery.data, refreshCatalog]);
  const [candidates, setCandidates] = useState<Record<string, Candidate[]>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessageState] = useState("");
  const [messageError, setMessageError] = useState(false);
  const [toast, setToast] = useState<{ text: string; isError: boolean } | null>(null);
  const toastTimer = useRef<number | null>(null);

  useEffect(
    () => () => {
      if (toastTimer.current !== null) window.clearTimeout(toastTimer.current);
    },
    [],
  );
  const setMessage = useStableCallback((nextText: string, explicitError?: boolean) => {
    const isErr = explicitError ?? looksLikeErrorMessage(nextText);
    setMessageState(nextText);
    setMessageError(isErr);
    const shouldToast = isErr || view === "swipe" || (typeof window !== "undefined" && window.scrollY > 100);
    if (shouldToast) {
      setToast({ text: nextText, isError: isErr });
      if (toastTimer.current !== null) window.clearTimeout(toastTimer.current);
      toastTimer.current = window.setTimeout(() => setToast(null), 3600);
    }
  });
  const refreshCore = useCallback(async () => {
    await queryClient.fetchQuery({ ...resources.prefs(), staleTime: 0 });
  }, []);
  const refreshWorks = useCallback(async () => {
    refreshCatalog();
    await queryClient.invalidateQueries({ queryKey: queryKeys.works, refetchType: "none" });
  }, [refreshCatalog]);
  const refreshActors = useCallback(
    async (refreshGrid: boolean) => {
      if (refreshGrid) refreshCatalog();
      void queryClient.invalidateQueries({ queryKey: queryKeys.personCards });
      if (!showingInbox) {
        await Promise.all(
          [queryKeys.actors, queryKeys.nonJavActors].map((queryKey) =>
            queryClient.invalidateQueries({ queryKey, refetchType: "none" }),
          ),
        );
        return;
      }
      await queryClient.fetchQuery({ ...resources.nonJavActors(), staleTime: 0 });
    },
    [showingInbox, refreshCatalog],
  );
  const refreshInbox = useCallback(async () => {
    if (view === "tasks" || view === "inbox" || view === "libraries")
      await queryClient.fetchQuery({ ...resources.inbox(), staleTime: 0 });
    else await queryClient.invalidateQueries({ queryKey: queryKeys.inbox, refetchType: "none" });
  }, [view]);
  const refreshTasks = useCallback(async () => {
    await queryClient.fetchQuery(resources.tasks());
  }, []);

  useEffect(() => {
    const error = [
      prefsQuery.error,
      libraryQuery.error,
      nonJavQuery.error,
      inboxQuery.error,
      tasksQuery.error,
    ].find(Boolean);
    if (error) setMessage(errorMessage(error), true);
    else if (prefsQuery.data) {
      setMessageState("");
      setMessageError(false);
    }
  }, [
    prefsQuery.error,
    prefsQuery.data,
    libraryQuery.error,
    nonJavQuery.error,
    inboxQuery.error,
    tasksQuery.error,
    setMessage,
  ]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || document.querySelector("dialog[open]")) return;
      if (!(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== "k") return;
      event.preventDefault();
      const currentSearch = (Array.from(document.querySelectorAll<HTMLInputElement>(".find-controls input"))
        .filter((node) => !node.closest("[hidden]"))
        .at(-1) ??
        document.getElementById("shadow-mdc-lookup") ??
        document.getElementById("shadow-mdc-search") ??
        document.querySelector<HTMLInputElement>(
          ".discover-search input, .tvbox-search input",
        )) as HTMLInputElement | null;
      if (currentSearch) {
        currentSearch.focus();
        currentSearch.select();
      } else {
        setSelectedWorkId(null);
        setSelectedActorRef(null);
        writeViewToUrl("works", "push");
        setView("works");
        window.setTimeout(() => {
          const next = (document.getElementById("shadow-mdc-lookup") ??
            document.getElementById("shadow-mdc-search")) as HTMLInputElement | null;
          next?.focus();
          next?.select();
        }, 50);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const inbox = useMemo(() => assets.filter((asset) => asset.state !== "identified"), [assets]);

  async function run(
    key: string,
    action: () => Promise<void>,
    refresh: "none" | "works" | "actors" | "inbox" | "tasks" | "core" | "all" = "all",
  ) {
    setBusy(key);
    try {
      await action();
      await Promise.all([
        ...(refresh === "works" || refresh === "all" ? [refreshWorks()] : []),
        ...(refresh === "actors" || refresh === "all" ? [refreshActors(refresh === "actors")] : []),
        ...(refresh === "inbox" || refresh === "all" ? [refreshInbox()] : []),
        ...(refresh === "tasks" ? [refreshTasks()] : []),
        ...(refresh === "core" || refresh === "all" ? [refreshCore()] : []),
      ]);
    } catch (error) {
      setMessage(errorMessage(error), true);
    } finally {
      setBusy(null);
    }
  }

  function toggleWant(workId: string, wanted: boolean) {
    return run(
      `want-${workId}`,
      async () => {
        setPrefs(await api.setWantList(workId, wanted));
        setMessage(wanted ? "已加入想看" : "已移出想看", false);
      },
      "none",
    );
  }

  async function identify(asset: Asset, payload: { title?: string; source_url?: string }) {
    await run(
      asset.id,
      async () => {
        const result = await api.identify(asset.id, payload);
        const next = await api.candidates(asset.id);
        setCandidates((current) => ({ ...current, [asset.id]: next }));
        const failures = result.failures
          .map((failure) => `${failure.provider}: ${failure.reason}`)
          .join("；");
        setMessage(
          result.accepted_work_id
            ? "已按高置信结果自动识别"
            : `得到 ${result.candidate_ids.length} 个候选${failures ? `；${failures}` : ""}`,
        );
      },
      "inbox",
    );
  }

  async function loadCandidates(assetId: string) {
    await run(
      `candidate-${assetId}`,
      async () => {
        const next = await api.candidates(assetId);
        setCandidates((current) => ({ ...current, [assetId]: next }));
      },
      "none",
    );
  }

  async function createManualCandidate(asset: Asset, title: string | undefined, independent = false) {
    await run(
      `manual-${asset.id}`,
      async () => {
        const candidate = await api.manualCandidate(asset.id, { title, independent });
        const next = await api.candidates(asset.id);
        setCandidates((current) => ({ ...current, [asset.id]: next }));
        setMessage(
          independent
            ? "已生成独立候选。确认后将单独建档，不关联现有编号。"
            : `已生成本地候选：${candidate.record.title}`,
        );
      },
      "none",
    );
  }

  async function accept(candidate: Candidate) {
    await run(
      candidate.id,
      async () => {
        await api.accept(candidate.id);
        setMessage(`已接受 ${candidate.record.provider} 候选`);
      },
      "all",
    );
  }

  const openWorkDetail = useCallback(
    (workId: string, swipeState?: SwipeLibrarySnapshot) => {
      if (view === "works") setWorksListScroll(window.scrollY);
      if (view !== "work-detail") setDetailReturnView(workReturnView(view));
      if (view === "search") searchScroll.current = window.scrollY;
      if (view === "swipe") setSwipeLibrary(swipeState);
      setSelectedWorkId(workId);
      setView("work-detail");
      writeDetailToUrl({ workId }, "push");
    },
    [view],
  );

  const openActorDetail = useCallback(
    (actorRef: string) => {
      if (view === "actors") setActorsListScroll(window.scrollY);
      setSelectedActorRef(actorRef);
      setSelectedWorkId(null);
      setView("actor-detail");
      const actorFrom = view === "actor-detail" ? actorReturnView : view === "actors" ? "actors" : "works";
      writeDetailToUrl({ actorRef, actorFrom }, "push");
    },
    [view, actorReturnView],
  );

  const navigateToFilteredWorks = useCallback(
    (patch: Partial<WorksFilterState>, message: string, replaceAll = true) => {
      if (view === "works") setWorksListScroll(window.scrollY);
      setSelectedWorkId(null);
      setSelectedActorRef(null);
      applyWorksFilterPatch(patch, { replaceAll });
      writeViewToUrl("works");
      setView("works");
      setMessage(message, false);
      requestAnimationFrame(() => window.scrollTo(0, 0));
    },
    [view, setMessage],
  );

  const closeWorkDetail = useCallback(() => {
    setSelectedWorkId(null);
    if (detailReturnView === "actor-detail" && selectedActorRef) {
      setView("actor-detail");
      writeDetailToUrl({ actorRef: selectedActorRef }, "replace");
      return;
    }
    const next = detailReturnView === "actor-detail" ? "actors" : detailReturnView;
    setView(next);
    writeDetailToUrl({}, "replace");
    writeViewToUrl(next, "replace");
    if (next === "search") {
      requestAnimationFrame(() => window.scrollTo(0, searchScroll.current));
    } else if (next === "works") {
      requestAnimationFrame(() => window.scrollTo(0, worksListScroll));
    } else if (next === "actors") {
      requestAnimationFrame(() => window.scrollTo(0, actorsListScroll));
    }
  }, [worksListScroll, actorsListScroll, detailReturnView, selectedActorRef]);

  const closeActorDetail = useCallback(() => {
    setSelectedActorRef(null);
    setView(actorReturnView);
    writeDetailToUrl({}, "replace");
    writeViewToUrl(actorReturnView, "replace");
    requestAnimationFrame(() =>
      window.scrollTo(0, actorReturnView === "works" ? worksListScroll : actorsListScroll),
    );
  }, [actorsListScroll, worksListScroll, actorReturnView]);

  useEffect(() => {
    function onPopState() {
      const workId = readWorkIdFromUrl();
      const actorRef = readActorRefFromUrl();
      if (workId) {
        const parent = window.history.state?.actorCatalog?.ref;
        setSelectedActorRef(parent ?? null);
        setDetailReturnView(workReturnView(readViewFromUrl(), parent));
        setSelectedWorkId(workId);
        setView("work-detail");
      } else if (actorRef) {
        setSelectedActorRef(actorRef);
        setSelectedWorkId(null);
        setView("actor-detail");
      } else {
        setSelectedWorkId(null);
        setSelectedActorRef(null);
        setCatalogFeed(null);
        const resolved = readViewFromUrl() ?? "works";
        setSiteId(new URLSearchParams(window.location.search).get("site") ?? undefined);
        setView(resolved);
        if (resolved === "works") {
          requestAnimationFrame(() => window.scrollTo(0, worksListScroll));
        } else if (resolved === "actors") {
          requestAnimationFrame(() => window.scrollTo(0, actorsListScroll));
        }
      }
    }
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [worksListScroll, actorsListScroll]);

  const cameFromDirectory = view === "stations" && Boolean(window.history.state?.fromDirectory);
  function navigate(next: PageView, site?: string) {
    setSelectedWorkId(null);
    setSelectedActorRef(null);
    setCatalogFeed(null);
    setSiteId(site);
    setView(next);
    if (!messageError) setMessageState("");
    const selectingSite = next === "stations" && Boolean(site);
    writeViewToUrl(
      next,
      selectingSite && view === "stations" ? "replace" : "push",
      site,
      selectingSite && (view === "sources" || cameFromDirectory),
    );
    window.scrollTo(0, 0);
  }

  const badges = {
    inbox: inbox.length || undefined,
    subscriptions: prefs.queue.filter((item) => item.status === "pending").length || undefined,
  };

  return (
    <div className={view === "swipe" ? "app-shell swipe-mode" : "app-shell"}>
      <TopNav
        onPrepare={preparePage}
        view={view}
        onChange={navigate}
        badges={badges}
        status={
          prefsQuery.isError
            ? "同步异常"
            : prefsQuery.isFetching
              ? "同步中…"
              : prefsQuery.data
                ? "已同步"
                : "连接中…"
        }
        error={prefsQuery.isError}
        onRefresh={() => {
          void (async () => {
            try {
              refreshCatalog();
              await queryClient.cancelQueries({ queryKey: queryKeys.all });
              await Promise.all([
                queryClient.invalidateQueries({ queryKey: queryKeys.all }, { throwOnError: true }),
                queryClient.invalidateQueries(
                  { queryKey: ["tvbox", "channels", "sites"] },
                  { throwOnError: true },
                ),
                queryClient.invalidateQueries({ queryKey: ["find", "library"] }, { throwOnError: true }),
              ]);
              setMessage("已强制刷新", false);
            } catch (error) {
              setMessage(errorMessage(error), true);
            }
          })();
        }}
      />
      <main className="app-main">
        {message && (
          <div className={messageError ? "status-bar is-error" : "status-bar"} role="status">
            <span>{message}</span>
            <button
              type="button"
              className="ghost"
              aria-label="关闭提示"
              onClick={() => {
                setMessageState("");
                setMessageError(false);
              }}
            >
              ×
            </button>
          </div>
        )}

        {view === "works" && window.history.state?.categoryReturn && (
          <div className="category-return">
            <a
              href={window.history.state.categoryReturn.href}
              onClick={(event) => {
                if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)
                  return;
                event.preventDefault();
                window.history.go(-window.history.state.categoryReturn.steps);
              }}
            >
              ← 返回分类目录
            </a>
            <span aria-hidden="true">/</span>
            <strong>{window.history.state.categoryReturn.label}</strong>
          </div>
        )}
        {(view === "actors" || view === "works" || view === "playlists" || view === "maintenance") && (
          <UnifiedCatalogView
            key={view}
            mode={view === "actors" ? "actors" : "works"}
            workspace={view === "playlists" || view === "maintenance" ? view : undefined}
            refresh={catalogRefresh}
            onStartFeed={startCatalogFeed}
            onOpenWork={openWorkDetail}
            onOpenActor={openActorDetail}
          />
        )}
        {view === "categories" && (
          <Suspense fallback={<p role="status">正在打开分类…</p>}>
            <CategoriesView
              onOpenTag={(id, name) => {
                const href = window.location.pathname + window.location.search + window.location.hash;
                window.history.pushState(
                  { categoryReturn: { href, id, label: name ?? id, steps: 1 } },
                  "",
                  categoryWorksHref(id),
                );
                setView("works");
                requestAnimationFrame(() => window.scrollTo(0, 0));
              }}
            />
          </Suspense>
        )}
        {view === "actor-detail" && selectedActorRef && (
          <>
            <button type="button" className="ghost actor-back" onClick={closeActorDetail}>
              <Icon name="prev" size={16} />
              {actorReturnView === "works" ? "返回作品库" : "返回演员库"}
            </button>
            <UnifiedCatalogView
              key={selectedActorRef}
              mode="actors"
              initialPersonRef={selectedActorRef}
              refresh={catalogRefresh}
              onStartFeed={startCatalogFeed}
              onOpenWork={openWorkDetail}
              onOpenActor={openActorDetail}
            />
          </>
        )}

        {view === "work-detail" && selectedWorkId && (
          <Suspense
            fallback={
              <p className="muted" role="status">
                正在打开作品详情…
              </p>
            }
          >
            <WorkDetailView
              key={selectedWorkId}
              workId={selectedWorkId}
              busy={busy}
              backLabel={RETURN_LABELS[detailReturnView]}
              onBack={closeWorkDetail}
              onCollect={(title) => setWorkPanel({ work: { id: selectedWorkId, title } })}
              onFindOnline={(initial, alternative) => setWorkPanel({ initial, alternative })}
              onOpenWork={openWorkDetail}
              report={setMessage}
              onToggleWant={toggleWant}
              onSelectGenreTag={(id, name) => {
                navigateToFilteredWorks({ tags: [id] }, `已筛选标签：${name ?? id}`, true);
              }}
              onSelectStudio={(studio) => {
                navigateToFilteredWorks({ studio }, `已筛选片商：${studio}`, true);
              }}
              onSelectSeries={(series) => {
                navigateToFilteredWorks({ collection: `series:${series}` }, `已筛选系列：${series}`, true);
              }}
              onSelectYear={(year) => {
                navigateToFilteredWorks({ year }, `已筛选年份：${year}`, true);
              }}
              onSelectCategory={(category) => {
                navigateToFilteredWorks(
                  { category: category as WorksFilterState["category"] },
                  `已筛选分类：${category}`,
                  true,
                );
              }}
              onOpenActor={openActorDetail}
              onSave={(workId, payload) =>
                run(
                  `edit-${workId}`,
                  async () => {
                    await api.updateWork(workId, payload);
                    setMessage("作品字段已保存（仅改 Work，来源快照不变）");
                  },
                  "works",
                )
              }
              onLocks={(workId, locks) =>
                run(
                  `locks-${workId}`,
                  async () => {
                    await api.updateWorkLocks(workId, locks);
                    setMessage(`已更新字段锁：${locks.length ? locks.join("、") : "无"}`);
                  },
                  "works",
                )
              }
              onPreferPoster={(workId, index) =>
                run(
                  `poster-${workId}`,
                  async () => {
                    await api.preferWorkPoster(workId, index);
                    setMessage("已选用缓存海报");
                  },
                  "works",
                )
              }
              onDeleteMagnet={(workId, magnetId) =>
                run(
                  `magnet-del-${magnetId}`,
                  async () => {
                    await api.deleteWorkMagnet(workId, magnetId);
                    setMessage("已移除磁力链接");
                  },
                  "none",
                )
              }
              onRefresh={(workId) => {
                void run(
                  `work-${workId}`,
                  async () => {
                    const result = await api.refreshWork(workId);
                    const failures = result.failures.map((failure) => failure.provider).join("、");
                    setMessage(
                      result.accepted_work_id
                        ? "已刷新元数据"
                        : `未找到可自动接受的在线结果${failures ? `；失败来源：${failures}` : ""}`,
                    );
                  },
                  "works",
                );
              }}
              onDownload={(workId) => {
                void run(
                  `artwork-${workId}`,
                  async () => {
                    const result = await api.downloadArtwork(workId);
                    setMessage(
                      `图片缓存：新下载 ${result.downloaded}，已有 ${result.cached}，失败 ${result.failed}`,
                    );
                  },
                  "works",
                );
              }}
            />
          </Suspense>
        )}

        <Suspense
          fallback={
            <p className="muted" role="status">
              正在打开页面…
            </p>
          }
        >
          {view === "work-detail" && workPanel && (
            <PanelDialog label="返回作品" close={() => setWorkPanel(undefined)}>
              {"work" in workPanel ? (
                <IntakeView
                  work={workPanel.work}
                  onOpenWork={openWorkDetail}
                  navigate={navigate}
                  onChanged={refreshCatalog}
                />
              ) : (
                <FindView {...workPanel} />
              )}
            </PanelDialog>
          )}
          {(view === "search" || (view === "work-detail" && detailReturnView === "search")) && (
            <div hidden={view !== "search"}>
              <FindView
                onWork={openWorkDetail}
                onBrowse={() => navigate("stations")}
                onRankings={() => navigate("rankings")}
              />
            </div>
          )}
          {view === "stations" && (
            <StationsView
              key={siteId}
              siteId={siteId}
              onSelect={(id) => navigate("stations", id)}
              back={cameFromDirectory ? () => window.history.back() : undefined}
            />
          )}
          {(view === "sources" || cameFromDirectory) && (
            <div hidden={view !== "sources"}>
              <SourceCenter navigate={navigate} open={(id) => navigate("stations", id)} />
            </div>
          )}
          {view === "tvbox" && <TvBoxView manage={() => navigate("imports")} />}
          {(view === "imports" || view === "publish") && (
            <TvBoxView key={view} section={view} browse={() => navigate("tvbox")} />
          )}
          {(view === "intake" || (view === "work-detail" && detailReturnView === "intake")) && (
            <div hidden={view !== "intake"}>
              <IntakeView onOpenWork={openWorkDetail} navigate={navigate} onChanged={refreshCatalog} />
            </div>
          )}
          {(view === "downloads" || (view === "work-detail" && detailReturnView === "downloads")) && (
            <div hidden={view !== "downloads"}>
              <DownloadsView onOpenWork={openWorkDetail} navigate={navigate} report={setMessage} />
            </div>
          )}
        </Suspense>

        {view === "swipe" && catalogFeed && (
          <Suspense
            fallback={
              <p className="muted" aria-busy="true">
                正在打开播放器…
              </p>
            }
          >
            <CatalogFeedView
              initial={catalogFeed}
              onState={setCatalogFeed}
              onOpenWork={openWorkDetail}
              onClose={() => {
                setCatalogFeed(null);
                setView(catalogFeedReturn);
              }}
            />
          </Suspense>
        )}
        {view === "swipe" && !catalogFeed && (
          <Suspense
            fallback={
              <p className="muted" aria-busy="true">
                正在打开播放器…
              </p>
            }
          >
            <SwipeFeedView
              pagedLibrary
              initialLibrary={swipeLibrary}
              onOpenDetail={openWorkDetail}
              report={setMessage}
            />
          </Suspense>
        )}

        {view === "rankings" && (
          <Suspense
            fallback={
              <p className="muted" aria-busy="true">
                正在打开页面…
              </p>
            }
          >
            <DiscoverPanel
              busy={busy}
              report={setMessage}
              onOpenWork={openWorkDetail}
              onFilterByCode={(code) => {
                navigateToFilteredWorks({ q: code }, `已按番号筛选：${code}`, true);
              }}
              wantListIds={prefs.want_list}
              onToggleWant={toggleWant}
              onSeeded={async () => {
                await refreshWorks();
              }}
            />
          </Suspense>
        )}

        {view === "subscriptions" && (
          <Suspense
            fallback={
              <p className="muted" aria-busy="true">
                正在打开页面…
              </p>
            }
          >
            <SubscriptionsView
              prefs={prefs}
              busy={busy}
              report={setMessage}
              onChanged={setPrefs}
              onOpenWork={openWorkDetail}
            />
          </Suspense>
        )}

        <Suspense
          fallback={
            <p className="muted" role="status">
              正在打开页面…
            </p>
          }
        >
          {view === "libraries" && (
            <section className="panel-section flow-page">
              <div className="flow-actions">
                <h1>扫描与整理</h1>
                <button className="ghost" onClick={() => navigate("inbox")}>
                  查看待确认
                </button>
                <button className="ghost" onClick={() => navigate("tasks")}>
                  查看运行记录
                </button>
              </div>
              <Libraries
                libraries={libraries}
                busy={busy}
                run={(key, action, refresh = "core") => run(key, action, refresh)}
                report={setMessage}
              />
            </section>
          )}
          {(view === "tasks" || showingInbox) && (
            <section className="panel-section">
              <div className="flow-actions">
                <h1>{showingInbox ? "待确认" : "运行记录"}</h1>
                {!showingInbox && (
                  <button className="ghost" onClick={() => navigate("downloads")}>
                    查看离线进度
                  </button>
                )}
              </div>
              {showingInbox ? (
                <Inbox
                  assets={inbox}
                  libraries={libraries}
                  nonJavActors={nonJavActors}
                  candidates={candidates}
                  busy={busy}
                  identify={identify}
                  createManualCandidate={createManualCandidate}
                  loadCandidates={loadCandidates}
                  accept={accept}
                  assignDirectoryActor={(asset, actor, category, directory) =>
                    run(
                      `directory-${asset.id}`,
                      async () => {
                        const result = await api.assignDirectoryActor(asset.id, actor, category, directory);
                        setMessage(
                          `目录 ${result.directory} 已绑定 ${result.actor}：处理 ${result.cataloged} 个，跳过 ${result.skipped} 个`,
                        );
                      },
                      "all",
                    )
                  }
                  batchAccept={(ids) =>
                    run(
                      "batch-accept",
                      async () => {
                        const result = await api.batchAcceptInbox(ids);
                        setMessage(
                          `批量接受：成功 ${result.succeeded}，跳过 ${result.skipped}${result.errors[0] ? `；${result.errors[0]}` : ""}`,
                        );
                      },
                      "all",
                    )
                  }
                  batchIgnore={(ids) =>
                    run(
                      "batch-ignore",
                      async () => {
                        const result = await api.batchIgnoreInbox(ids);
                        setMessage(`批量标记跳过：成功 ${result.succeeded}，跳过 ${result.skipped}`);
                      },
                      "inbox",
                    )
                  }
                  batchActor={(ids, actor, category) =>
                    run(
                      "batch-actor",
                      async () => {
                        const result = await api.batchApplyActorInbox(ids, actor, category);
                        setMessage(`批量应用演员 ${actor}：成功 ${result.succeeded}，跳过 ${result.skipped}`);
                      },
                      "all",
                    )
                  }
                />
              ) : (
                <TaskCenter
                  tasks={tasks}
                  busy={busy}
                  onChanged={async () => {
                    await refreshTasks();
                  }}
                  report={setMessage}
                  onTasksSnapshot={setTasks}
                />
              )}
            </section>
          )}
        </Suspense>
        {view === "settings" && (
          <Suspense
            fallback={
              <p className="muted" aria-busy="true">
                正在打开页面…
              </p>
            }
          >
            <SettingsView
              navigate={navigate}
              busy={busy}
              run={(key, action, refresh = "core") => run(key, action, refresh)}
              report={setMessage}
            />
          </Suspense>
        )}
      </main>
      {toast && (
        <div
          className={toast.isError ? "status-toast is-error" : "status-toast"}
          role="status"
          aria-live="polite"
        >
          <span>{toast.text}</span>
          <button type="button" className="ghost" aria-label="关闭提示" onClick={() => setToast(null)}>
            ×
          </button>
        </div>
      )}
    </div>
  );
}
