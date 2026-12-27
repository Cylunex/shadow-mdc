import { useQuery } from "@tanstack/react-query";
import { lazy, memo, Suspense, useEffect, useMemo, useRef, useState } from "react";
import { z } from "zod";
import { api, appUrl } from "../api";
import {
  appendCatalogItems,
  InvalidCatalogCursor,
  queryCatalog,
  type CatalogCard as Card,
  type CatalogPage,
} from "../lib/catalogQuery";
import {
  applyCatalogFiltersToUrl,
  catalogReturnKeys,
  EMPTY_CATALOG_FILTERS,
  filtersSchema,
  invalidateCatalogReturn,
  metadataGapNames,
  readCatalogFilters,
  type Filters,
} from "../lib/catalogFilters";
import {
  CatalogPeopleEditor,
  PersonPicker,
  catalogRequest,
  usePeopleCards,
  usePersonLabels,
  type ManagedPerson,
} from "./CatalogManagement";
import { CatalogSearch, LibraryInput, QuickFilters, useLibraryLayout } from "./CatalogToolbar";
import { Icon } from "../components/Icon";
import { workPositions } from "../components/playbackProgress";
import { WorkCard } from "../components/WorkCard";
import { CatalogPersonActions, useCatalogActions } from "./CatalogActions";
import { CoverImage } from "../components/CoverImage";
import { CatalogTags, matchesTag } from "./CatalogTags";
import { Pagination } from "../components/Pagination";
import { useStableCallback } from "../hooks/useStableCallback";
import { useSessionState } from "../hooks/useSessionState";
import {
  CLASSIFICATION_KEYS,
  CLASSIFICATION_NAMES,
  migrateSavedClassifications,
} from "../lib/classifications";
import { queryClient } from "../query/client";
import { resources } from "../query/resources";
import { DURATION_OPTIONS, EMPTY_DURATION, durationLabel, durationOption } from "../lib/catalogDuration";
import {
  effectiveAvailability,
  effectiveWanted,
  mediaAvailabilitySchema,
  mediaCategoryNames,
} from "../lib/catalogTypes";

type Person = ManagedPerson;
type Facet = {
  id: string;
  name: string;
  count: number;
  role: string;
  aliases?: string[];
  group?: string;
  parent_id?: string | null;
  redirect_ids?: string[];
};
// Keep large option lists out of unrelated card, progress and input renders.
const FacetOptions = memo(function FacetOptions({
  values,
  kind,
}: {
  values?: Facet[];
  kind?: "organization" | "tag";
}) {
  return values?.map((f) => (
    <option key={f.id} value={f.id}>
      {f.name}
      {kind === "organization" && (f.role === "studio" ? " · 工作室" : " · 片商 / 公司")}
      {kind !== "tag" && ` · ${f.count}`}
    </option>
  ));
});

export type { Filters } from "../lib/catalogFilters";
export type CatalogFeedStart = { filters: Filters; items: Card[]; nextCursor: string | null; index?: number };
const ActorFilmography = lazy(() =>
  import("./ActorFilmography").then((m) => ({ default: m.ActorFilmography })),
);
const TaxonomyEditor = lazy(() => import("./TaxonomyEditor").then((m) => ({ default: m.TaxonomyEditor })));
const MetadataGapFilter = lazy(() => import("./MetadataGapFilter"));
const CatalogTools = lazy(() => import("./CatalogTools"));
const LocalSceneSearch = lazy(() => import("./LocalSceneSearch"));
const empty = EMPTY_CATALOG_FILTERS;
// A cursor depends on all filter fields, including inactive ones omitted by the URL.
// Send and remember the same defaults so returning from details can resume the next page.
function workQueryFilters(filters: Filters): Filters {
  return filtersSchema.parse({
    ...filters,
    category: filters.category ?? "all",
    collection: filters.collection ?? "",
    actor_name: filters.actor_name ?? "",
    studio_name: filters.studio_name ?? "",
    series_name: filters.series_name ?? "",
    organization_role: filters.organization_role ?? "",
    tags_all: filters.tags.length > 0 && filters.tags_all,
    actors_all: filters.actors.length > 0 && filters.actors_all,
    seed: filters.sort === "random" ? filters.seed : undefined,
    missing_metadata: filters.missing_metadata ?? undefined,
  });
}
const savedFiltersSchema = z.array(z.object({ name: z.string(), filters: filtersSchema }));

const actorBrowsingSchema = z.object({
  search: z.string().max(300),
  sort: z.enum(["works", "name"]),
  followed: z.boolean(),
  page: z.number().int().min(1),
  pageSize: z.union([z.literal(24), z.literal(48), z.literal(96)]),
});
const actorDefaults: z.infer<typeof actorBrowsingSchema> = {
  search: "",
  sort: "works",
  followed: false,
  page: 1,
  pageSize: 48,
};

export function UnifiedCatalogView({
  workspace,
  mode,
  onOpenWork,
  onOpenActor,
  initialPersonRef,
  onStartFeed,
  refresh = 0,
}: {
  workspace?: "playlists" | "maintenance";
  mode: "works" | "actors";
  initialPersonRef?: string;
  refresh?: number;
  onStartFeed?: (state: CatalogFeedStart) => void;
  onOpenWork: (id: string) => void;
  onOpenActor: (id: string) => void;
}) {
  const [filters, setFilters] = useState<Filters>(() => {
    const actorCatalog = window.history.state?.actorCatalog;
    if (initialPersonRef && actorCatalog?.ref === initialPersonRef) {
      const stored = filtersSchema.safeParse(actorCatalog.filters);
      if (stored.success) return stored.data;
    }
    return readCatalogFilters(window.location.search);
  });
  const returnKey = initialPersonRef ? catalogReturnKeys.actor : catalogReturnKeys.library;
  const workFilters = useMemo(() => workQueryFilters(filters), [filters]);
  const workRequest = useRef<AbortController | null>(null);
  const initialFilters = useRef(filters);
  const [displayedFilters, setDisplayedFilters] = useState<Filters | null>(null);
  const hasLoaded = useRef(false);
  const [rows, setRows] = useState<Card[]>([]);
  const [facets, setFacets] = useState<Record<string, Facet[]>>({});
  const [cursor, setCursor] = useState<string | null>(null);
  const [total, setTotal] = useState(0);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [workError, setWorkError] = useState<{ message: string; retry: "first" | "more" | "restart" } | null>(
    null,
  );
  const [facetError, setFacetError] = useState("");
  const [showFilters, setShowFilters] = useState(false);
  const [scenesOpen, setScenesOpen] = useState(false);
  const [showTags, setShowTags] = useState(false);
  const [loadingFacets, setLoadingFacets] = useState(false);
  const [showMore, setShowMore] = useState(false);
  const [toolsMounted, setToolsMounted] = useState(Boolean(workspace));
  const [actorBrowsing, setActorBrowsing] = useSessionState(
    "mdc:actor-browsing",
    actorBrowsingSchema,
    actorDefaults,
  );
  const actorHeading = useRef<HTMLDivElement>(null);
  const results = useRef<HTMLDivElement>(null);
  const actorOffset = (actorBrowsing.page - 1) * actorBrowsing.pageSize;
  const activePersonRef = initialPersonRef;
  const [personError, setPersonError] = useState("");
  const [personRetry, setPersonRetry] = useState(0);
  const [resolvedRef, setResolvedRef] = useState("");
  const {
    page: people,
    error: peopleError,
    loading: peopleLoading,
    retry: retryPeople,
  } = usePeopleCards(
    actorBrowsing.search,
    actorBrowsing.sort,
    actorBrowsing.followed,
    actorOffset,
    mode === "actors" && !initialPersonRef,
    actorBrowsing.pageSize,
  );
  useEffect(() => {
    if (!people) return;
    const lastPage = Math.max(1, Math.ceil(people.total / actorBrowsing.pageSize));
    if (actorBrowsing.page > lastPage) setActorBrowsing((previous) => ({ ...previous, page: lastPage }));
  }, [people, actorBrowsing.page, actorBrowsing.pageSize, setActorBrowsing]);
  const actorPagination = {
    label: "演员",
    page: actorBrowsing.page,
    pageSize: actorBrowsing.pageSize,
    total: people?.total ?? 0,
    busy: peopleLoading,
    onPageChange: (page: number) => {
      setActorBrowsing((previous) => ({ ...previous, page }));
      actorHeading.current?.scrollIntoView?.({ block: "start" });
    },
    onPageSizeChange: (pageSize: number) =>
      setActorBrowsing((previous) => ({ ...previous, page: 1, pageSize: pageSize as 24 | 48 | 96 })),
  };
  const [selectedPerson, setSelectedPerson] = useState<Person | null>(null);
  const [initialSaved] = useState<{ name: string; filters: Filters }[]>(() => {
    try {
      return savedFiltersSchema.parse(JSON.parse(localStorage.getItem("mdc:saved-filters") ?? "[]"));
    } catch {
      return [];
    }
  });
  const [saved, setSaved] = useState(initialSaved);
  const [migratingSaved, setMigratingSaved] = useState(saved.length > 0);
  useEffect(() => {
    let active = true;
    async function migrate() {
      try {
        if (!initialSaved.length || localStorage.getItem("mdc:saved-classification-version") === "1") return;
        const schema = await queryClient.fetchQuery(resources.classifications());
        if (!active) return;
        const migrated = await migrateSavedClassifications(
          initialSaved,
          schema.dimensions,
          (dimension, name) => api.createClassification(dimension, name, []),
          schema.legacy_terms,
        );
        if (active) {
          localStorage.setItem("mdc:saved-filters", JSON.stringify(migrated));
          localStorage.setItem("mdc:saved-classification-version", "1");
          setSaved(migrated);
        }
      } catch {
        if (active) setError("已保存的分类筛选迁移失败，原数据已保留。重新打开页面可重试。");
      } finally {
        if (active) setMigratingSaved(false);
      }
    }
    void migrate();
    return () => {
      active = false;
    };
  }, [initialSaved]);
  const [editing, setEditing] = useState<Card | null>(null);
  const [revision, setRevision] = useState(0);
  const actions = useCatalogActions(
    () => setRevision((value) => value + 1),
    effectiveWanted(filters) !== undefined,
  );
  const { layout, picker } = useLibraryLayout();
  const [positions] = useState(workPositions);
  const wantedIds = useMemo(() => new Set(actions.prefs?.want_list), [actions.prefs?.want_list]);
  const showingWorks = mode !== "actors" || Boolean(initialPersonRef);
  const waitingForPerson = Boolean(initialPersonRef && initialPersonRef !== resolvedRef);
  const actorChips =
    showingWorks && !waitingForPerson ? filters.actors.filter((id) => id !== selectedPerson?.id) : [];
  const actorNames = usePersonLabels(actorChips);
  const categoryQuery = useQuery(
    {
      ...resources.categories(),
      enabled: showingWorks && (filters.tags.length > 0 || filters.exclude_tags.length > 0),
    },
    queryClient,
  );
  function tagLabel(id: string) {
    const facet = facets.tags?.find((tag) => matchesTag(tag, id));
    if (facet) return facet.name;
    const category = categoryQuery.data?.categories.find((item) =>
      matchesTag({ id: item.id ?? item.slug, name: item.label, aliases: item.aliases }, id),
    );
    if (category) return category.label;
    const origin = window.history.state?.categoryReturn;
    if (origin?.id === id && typeof origin.label === "string") return origin.label;
    if (id.startsWith("raw:")) {
      try {
        return decodeURIComponent(id.slice(4));
      } catch {
        return id.slice(4);
      }
    }
    return id.startsWith("tag:") ? id.slice(4) : id;
  }
  const [saveName, setSaveName] = useState("");
  const [workRetry, setWorkRetry] = useState(0);
  const [facetRetry, setFacetRetry] = useState(0);
  const [toolsVisible, setToolsVisible] = useState(Boolean(workspace));
  const patch = (value: Partial<Filters>) => setFilters((previous) => ({ ...previous, ...value }));
  const applySaved = (value: Filters) => {
    const next = filtersSchema.parse(value);
    if (selectedPerson) next.actors = [...new Set([selectedPerson.id, ...next.actors])];
    setFilters(next);
  };
  const reset = (keepSearch = false) =>
    setFilters({
      ...empty,
      actors: selectedPerson ? [selectedPerson.id] : [],
      ...(keepSearch ? { q: filters.q, sort: filters.sort, seed: filters.seed } : {}),
    });
  const availability = effectiveAvailability(filters);
  const wanted = effectiveWanted(filters);
  useEffect(() => {
    if (!activePersonRef) return;
    const controller = new AbortController();
    setPersonError("");
    catalogRequest<Person>(
      "people/" + encodeURIComponent(activePersonRef),
      "GET",
      undefined,
      controller.signal,
    )
      .then((person) => {
        if (controller.signal.aborted) return;
        setSelectedPerson(person);
        setFilters((previous) => {
          const mapped = [...new Set(previous.actors.map((id) => (id === activePersonRef ? person.id : id)))];
          const actors = mapped.includes(person.id) ? mapped : [person.id];
          const unchanged =
            actors.length === previous.actors.length &&
            actors.every((id, index) => id === previous.actors[index]);
          return unchanged && !previous.actor_name ? previous : { ...previous, actors, actor_name: "" };
        });
        setResolvedRef(activePersonRef);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setPersonError(String(e));
      });
    return () => controller.abort();
  }, [activePersonRef, revision, refresh, personRetry]);
  useEffect(() => {
    if (!showingWorks || waitingForPerson) return;
    try {
      const url = new URL(window.location.href);
      if (initialPersonRef) {
        // Keep the library URL intact. Actor searches belong to this history entry.
        if (url.searchParams.get("actor") === initialPersonRef) {
          const actorCatalog = { from: history.state?.actorCatalog?.from, ref: initialPersonRef, filters };
          history.replaceState({ ...history.state, actorCatalog }, "");
        }
        return;
      }
      applyCatalogFiltersToUrl(url, filters);
      if (url.href !== window.location.href) history.replaceState(history.state, "", url);
    } catch {
      /* Navigation can remain usable if history updates are blocked. */
    }
  }, [filters, showingWorks, initialPersonRef, waitingForPerson]);
  useEffect(() => {
    if (initialPersonRef) return;
    const restore = () => setFilters(readCatalogFilters(window.location.search));
    window.addEventListener("popstate", restore);
    return () => window.removeEventListener("popstate", restore);
  }, [initialPersonRef]);
  useEffect(() => {
    if (waitingForPerson || !showingWorks) {
      setLoading(false);
      return;
    }
    const controller = new AbortController();
    workRequest.current = controller;
    const { signal } = controller;
    setWorkError(null);
    let snapshot: {
      scope: string;
      rows: Card[];
      cursor: string | null;
      total: number;
      scroll: number;
      at: number;
    } | null = null;
    if (!workRetry && !hasLoaded.current && !filters.missing_metadata) {
      try {
        snapshot = JSON.parse(sessionStorage.getItem(returnKey) ?? "null");
      } catch {
        /* Optional cache. */
      }
    }
    if (
      snapshot &&
      Array.isArray(snapshot.rows) &&
      Date.now() - snapshot.at < 300000 &&
      snapshot.scope === JSON.stringify(workFilters)
    ) {
      hasLoaded.current = true;
      setDisplayedFilters(filters);
      setRows(snapshot.rows);
      setCursor(snapshot.cursor);
      setTotal(snapshot.total);
      setLoading(false);
      const position = snapshot.scroll;
      const frame = requestAnimationFrame(() => window.scrollTo(0, position));
      return () => {
        controller.abort();
        cancelAnimationFrame(frame);
      };
    }
    setLoading(true);

    function loadWorks() {
      queryCatalog<CatalogPage>("works/query", workFilters, signal)
        .then((page) => {
          if (signal.aborted) return;
          hasLoaded.current = true;
          setDisplayedFilters(filters);
          setRows(page.items);
          setCursor(page.next_cursor);
          setTotal(page.total);
        })
        .catch((e) => {
          if (!signal.aborted) setWorkError({ message: String(e), retry: "first" });
        })
        .finally(() => {
          if (!signal.aborted) setLoading(false);
        });
    }
    if (filters === initialFilters.current) {
      loadWorks();
      return () => controller.abort();
    }
    const timer = setTimeout(loadWorks, 180);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [filters, workFilters, revision, refresh, waitingForPerson, showingWorks, workRetry, returnKey]);
  const needFacets =
    showFilters ||
    showTags ||
    (
      [
        ...CLASSIFICATION_KEYS,
        "organizations",
        "series",
        "labels",
        "platforms",
        "genres",
        "subtitle_languages",
      ] as const
    ).some((field) => filters[field].length > 0);
  // Ordering and shuffle seed affect the grid but never the facet counts.
  const facetScope = JSON.stringify({ ...filters, sort: undefined, seed: undefined });
  const initialFacetScope = useRef(facetScope);
  const lastFacets = useRef<{ key: string; at: number } | null>(null);
  useEffect(() => {
    if (!showingWorks || waitingForPerson || !needFacets) return;
    const key = JSON.stringify([facetScope, revision, refresh, facetRetry]);
    if (lastFacets.current?.key === key && Date.now() - lastFacets.current.at < 15000) {
      setLoadingFacets(false);
      setFacetError("");
      return;
    }
    const controller = new AbortController();
    setFacetError("");
    setLoadingFacets(true);
    const load = () => {
      void queryCatalog<Record<string, Facet[]>>("facets", JSON.parse(facetScope), controller.signal)
        .then((values) => {
          if (controller.signal.aborted) return;
          lastFacets.current = { key, at: Date.now() };
          setFacets(values);
        })
        .catch((e) => {
          if (!controller.signal.aborted) setFacetError("分类统计读取失败 · " + String(e));
        })
        .finally(() => {
          if (!controller.signal.aborted) setLoadingFacets(false);
        });
    };
    if (facetScope === initialFacetScope.current) {
      load();
      return () => controller.abort();
    }
    const timer = setTimeout(load, 180);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [facetRetry, facetScope, revision, refresh, showingWorks, waitingForPerson, needFacets]);
  const loadingMore = useRef<AbortSignal | null>(null);
  const hasCurrentRows = displayedFilters === filters;
  const nextPage = useRef<{
    signal: AbortSignal;
    cursor: string;
    expires: number;
    request: Promise<CatalogPage>;
  } | null>(null);
  function readNext(signal: AbortSignal, after: string) {
    const previous = nextPage.current;
    if (previous?.signal === signal && previous.cursor === after && Date.now() < previous.expires) {
      return previous.request;
    }
    const request = queryCatalog<CatalogPage>("works/query", { ...workFilters, cursor: after }, signal);
    nextPage.current = { signal, cursor: after, request, expires: Infinity };
    void request.then(
      () => {
        if (nextPage.current?.request === request) nextPage.current.expires = Date.now() + 5000;
      },
      () => {
        if (nextPage.current?.request === request) nextPage.current = null;
      },
    );
    return request;
  }
  function prepareNext() {
    const signal = workRequest.current?.signal;
    if (hasCurrentRows && cursor && !loading && signal && !signal.aborted) void readNext(signal, cursor);
  }
  async function more() {
    const signal = workRequest.current?.signal;
    if (!hasCurrentRows || !cursor || loading || !signal || signal.aborted || loadingMore.current === signal)
      return;
    loadingMore.current = signal;
    setLoading(true);
    setWorkError(null);
    try {
      const page = await readNext(signal, cursor);
      if (signal.aborted) return;
      nextPage.current = null;
      setRows((previous) => appendCatalogItems(previous, page.items));
      setTotal(page.total);
      setCursor(page.next_cursor);
    } catch (e) {
      if (signal.aborted) return;
      if (e instanceof InvalidCatalogCursor) {
        // A changed ordering cannot resume here. Keep cards visible but never save this page again.
        setDisplayedFilters(null);
        setCursor(null);
        invalidateCatalogReturn();
        setWorkError({ message: e.message, retry: "restart" });
      } else {
        setWorkError({ message: String(e), retry: "more" });
      }
    } finally {
      if (loadingMore.current === signal) loadingMore.current = null;
      if (!signal.aborted) setLoading(false);
    }
  }
  function rememberList() {
    if (!hasCurrentRows) return;
    try {
      sessionStorage.setItem(
        returnKey,
        JSON.stringify({
          scope: JSON.stringify(workFilters),
          filterByWant: wanted !== undefined,
          rows,
          cursor,
          total,
          scroll: window.scrollY,
          at: Date.now(),
        }),
      );
    } catch {
      /* Navigation remains available without storage. */
    }
  }
  const openWork = useStableCallback((id: string) => {
    rememberList();
    onOpenWork(id);
  });
  const startFeed = useStableCallback((index: number) => {
    if (!onStartFeed || !hasCurrentRows || !rows[index]) return;
    rememberList();
    onStartFeed({ filters: workFilters, items: rows, nextCursor: cursor, index });
  });
  const toggleWant = useStableCallback(actions.toggleWant);
  const refreshWork = useStableCallback(actions.refreshWork);
  const filterCast = useStableCallback((name: string) => patch({ actor_name: name }));
  const filterStudio = useStableCallback((name: string) => patch({ studio_name: name }));
  function save() {
    if (migratingSaved || !saveName.trim()) return;
    const next = [
      ...saved.filter((item) => item.name !== saveName.trim()),
      { name: saveName.trim(), filters },
    ];
    try {
      localStorage.setItem("mdc:saved-filters", JSON.stringify(next));
      setSaved(next);
      setSaveName("");
    } catch {
      setError("无法保存本机筛选");
    }
  }
  const peopleEditor = (
    <CatalogPeopleEditor
      key={selectedPerson?.id}
      person={selectedPerson}
      onSaved={() => {
        invalidateCatalogReturn();
        setRevision((value) => value + 1);
      }}
    >
      {selectedPerson && <CatalogPersonActions person={selectedPerson} actions={actions} />}
    </CatalogPeopleEditor>
  );
  const workSearch = (
    <CatalogSearch
      filters={filters}
      patch={patch}
      expanded={showFilters}
      onToggle={() => setShowFilters((value) => !value)}
    />
  );
  return (
    <section className="panel-section unified-catalog">
      <div className="catalog-heading">
        <div className="catalog-title">
          <h1>
            {mode === "actors"
              ? (selectedPerson?.name ?? "演员库")
              : workspace === "playlists"
                ? "片单"
                : workspace === "maintenance"
                  ? "资料维护"
                  : "作品库"}
          </h1>
          <p className="muted">
            {showingWorks
              ? `${total.toLocaleString()} 部作品`
              : people
                ? `${people.total.toLocaleString()} 位演员`
                : "演员档案与参演作品"}
          </p>
        </div>
        {showingWorks && !initialPersonRef && workSearch}
        {!showingWorks && (
          <div className="catalog-people-search" ref={actorHeading}>
            <LibraryInput
              label="搜索演员与别名"
              placeholder="演员、别名"
              maxLength={300}
              value={actorBrowsing.search}
              onChange={(search) => setActorBrowsing((previous) => ({ ...previous, search, page: 1 }))}
            />
            <select
              aria-label="演员排序"
              value={actorBrowsing.sort}
              onChange={(e) =>
                setActorBrowsing((previous) => ({
                  ...previous,
                  sort: e.target.value as "works" | "name",
                  page: 1,
                }))
              }
            >
              <option value="works">库内作品数</option>
              <option value="name">姓名</option>
            </select>
            <label>
              <input
                type="checkbox"
                checked={actorBrowsing.followed}
                onChange={(e) =>
                  setActorBrowsing((previous) => ({ ...previous, followed: e.target.checked, page: 1 }))
                }
              />
              仅已关注
            </label>
            {(actorBrowsing.search || actorBrowsing.followed) && (
              <button
                type="button"
                className="ghost"
                onClick={() =>
                  setActorBrowsing((previous) => ({ ...previous, search: "", followed: false, page: 1 }))
                }
              >
                清除演员筛选
              </button>
            )}
          </div>
        )}
        {showingWorks && (
          <div className="library-actions">
            {picker}
            {mode === "works" && !workspace && (
              <button
                className="ghost"
                type="button"
                aria-expanded={scenesOpen}
                onClick={() => setScenesOpen((value) => !value)}
              >
                台词与画面
              </button>
            )}
            {onStartFeed && (
              <button
                type="button"
                className="library-play"
                aria-label="按当前筛选刷片"
                title="按当前筛选刷片"
                disabled={!hasCurrentRows || rows.length === 0 || loading}
                onClick={() => startFeed(0)}
              >
                <Icon name="play" size={16} filled />
                刷片
              </button>
            )}
          </div>
        )}
      </div>

      {scenesOpen && mode === "works" && !workspace && (
        <Suspense fallback={<p role="status">正在打开本地检索…</p>}>
          <LocalSceneSearch rows={hasCurrentRows ? rows : []} openWork={openWork} />
        </Suspense>
      )}
      {actions.message && (
        <p className="library-feedback" role="status">
          {actions.message}
        </p>
      )}
      {error && <p role="alert">{error}</p>}
      {workError?.retry === "first" && (
        <div className="catalog-error" role="alert">
          <span>{workError.message}</span>
          <button
            type="button"
            className="ghost"
            disabled={loading}
            onClick={() => setWorkRetry((value) => value + 1)}
          >
            重试作品
          </button>
        </div>
      )}
      {needFacets && facetError && (
        <div className="catalog-error" role="alert">
          <span>{facetError}</span>
          <button type="button" className="ghost" onClick={() => setFacetRetry((value) => value + 1)}>
            重试统计
          </button>
        </div>
      )}
      {personError && (
        <div className="catalog-error" role="alert">
          <span>{personError}</span>
          <button className="ghost" onClick={() => setPersonRetry((value) => value + 1)}>
            重试演员资料
          </button>
        </div>
      )}
      {waitingForPerson && !personError && <p role="status">正在读取演员资料…</p>}
      {mode === "actors" && (
        <>
          {!initialPersonRef && (
            <>
              {peopleLoading && <p role="status">正在读取人物…</p>}
              {peopleError && (
                <div className="catalog-error" role="alert">
                  <span>{peopleError.message}</span>
                  <button
                    type="button"
                    className="ghost"
                    disabled={peopleLoading}
                    onClick={() => void retryPeople()}
                  >
                    重试演员
                  </button>
                </div>
              )}
              {people && <Pagination {...actorPagination} />}
              {!peopleLoading && people?.items.length === 0 && (
                <div className="empty">
                  <h2>没有匹配的演员</h2>
                  <p>试试姓名或别名，或关闭“仅已关注”。</p>
                </div>
              )}
              <div className="actor-grid" aria-label="演员列表" aria-busy={peopleLoading}>
                {people?.items.map((p) => (
                  <button type="button" key={p.id} className="actor-card" onClick={() => onOpenActor(p.id)}>
                    <div className="actor-thumb" data-initial={p.name.slice(0, 1)}>
                      <CoverImage src={appUrl(p.image_url) ?? ""} />
                    </div>
                    <strong>{p.name}</strong>
                    {p.same_name && <span>档案 {p.id.slice(-6)}</span>}
                    {p.aliases.length > 0 && (
                      <span className="actor-card-aliases" title={p.aliases.join(" / ")}>
                        {p.aliases.join(" / ")}
                      </span>
                    )}
                    <span className="actor-card-count">
                      <Icon name="works" size={14} />
                      {p.work_count.toLocaleString()} 部作品
                    </span>
                  </button>
                ))}
              </div>
              {people && people.total > actorBrowsing.pageSize && (
                <Pagination {...actorPagination} position="底部" />
              )}
            </>
          )}
          {selectedPerson && (
            <article className="catalog-actor-hero">
              <div className="catalog-actor-portrait" data-initial={selectedPerson.name.slice(0, 1)}>
                <CoverImage src={appUrl(selectedPerson.image_url) ?? ""} />
              </div>
              <div className="catalog-actor-meta">
                {(selectedPerson.aliases ?? []).length > 0 && (
                  <p className="actor-page-aliases">别名：{(selectedPerson.aliases ?? []).join(" / ")}</p>
                )}
                {selectedPerson.biography && <p className="catalog-actor-bio">{selectedPerson.biography}</p>}
                {selectedPerson.x_handle && (
                  <a
                    className="x-handle-link"
                    href={"https://x.com/" + encodeURIComponent(selectedPerson.x_handle)}
                    target="_blank"
                    rel="noreferrer"
                  >
                    X · {selectedPerson.x_handle}
                  </a>
                )}
                {peopleEditor}
                {Boolean(selectedPerson.collaborators?.length) && (
                  <div className="catalog-actor-rel-group">
                    <small>常合作演员</small>
                    {selectedPerson.collaborators?.map((other) => (
                      <button
                        type="button"
                        className="display-tag-chip"
                        key={other.id}
                        onClick={() => patch({ actors: [selectedPerson.id, other.id], actors_all: true })}
                      >
                        {other.name} · {other.count}
                      </button>
                    ))}
                  </div>
                )}
                {Boolean(selectedPerson.organizations?.length) && (
                  <div className="catalog-actor-rel-group">
                    <small>合作机构</small>
                    {selectedPerson.organizations?.map((other) => (
                      <button
                        type="button"
                        className="display-tag-chip"
                        key={other.id}
                        onClick={() => patch({ actors: [selectedPerson.id], organizations: [other.id] })}
                      >
                        {other.name} · {other.count}
                      </button>
                    ))}
                  </div>
                )}
                {Boolean(selectedPerson.series?.length) && (
                  <div className="catalog-actor-rel-group">
                    <small>参演系列</small>
                    {selectedPerson.series?.map((other) => (
                      <button
                        type="button"
                        className="display-tag-chip"
                        key={other.id}
                        onClick={() => patch({ actors: [selectedPerson.id], series: [other.id] })}
                      >
                        {other.name} · {other.count}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            </article>
          )}
          {selectedPerson && (
            <Suspense fallback={<p role="status">正在打开作品列表…</p>}>
              <ActorFilmography
                key={selectedPerson.id + ":" + selectedPerson.revision}
                personId={selectedPerson.id}
                onOpenWork={onOpenWork}
              />
            </Suspense>
          )}
          {!initialPersonRef && peopleEditor}
        </>
      )}
      {showingWorks && !waitingForPerson && (
        <>
          {initialPersonRef && workSearch}
          {showFilters && (
            <div className="works-extra-filters">
              <label>
                地区
                <select
                  aria-label="筛选地区分类"
                  value={filters.category ?? "all"}
                  onChange={(e) => patch({ category: e.target.value as Filters["category"] })}
                >
                  <option value="all">全部地区</option>
                  {Object.entries(mediaCategoryNames).map(([id, label]) => (
                    <option key={id} value={id}>
                      {label}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                时长
                <select
                  aria-label="筛选时长"
                  value={
                    durationOption(filters)?.id ??
                    (filters.duration_min !== undefined || filters.duration_max !== undefined ? "custom" : "")
                  }
                  onChange={(event) =>
                    patch({
                      ...EMPTY_DURATION,
                      ...DURATION_OPTIONS.find((option) => option.id === event.target.value)?.filters,
                    })
                  }
                >
                  <option value="">全部时长</option>
                  <option value="custom" hidden>
                    自定义时长
                  </option>
                  {DURATION_OPTIONS.map((option) => (
                    <option key={option.id} value={option.id}>
                      {option.name} · {facets.durations?.find((facet) => facet.id === option.id)?.count ?? 0}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                年代
                <select
                  aria-label="年代"
                  value={
                    filters.unknown_year
                      ? "unknown"
                      : filters.year_from && filters.year_to === filters.year_from + 9
                        ? String(filters.year_from)
                        : ""
                  }
                  onChange={(e) =>
                    patch(
                      e.target.value === "unknown"
                        ? { unknown_year: true, year_from: undefined, year_to: undefined }
                        : {
                            unknown_year: false,
                            year_from: e.target.value ? Number(e.target.value) : undefined,
                            year_to: e.target.value ? Number(e.target.value) + 9 : undefined,
                          },
                    )
                  }
                >
                  <option value="">全部年代</option>
                  {(facets.decades ?? []).map((f) => (
                    <option key={f.id} value={f.id}>
                      {f.id === "unknown" ? "年份待补" : f.name + " 年代"} · {f.count}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                发行年份
                <select
                  aria-label="发行年份"
                  value={filters.year_from === filters.year_to ? String(filters.year_from ?? "") : ""}
                  onChange={(e) =>
                    patch({
                      unknown_year: false,
                      year_from: e.target.value ? Number(e.target.value) : undefined,
                      year_to: e.target.value ? Number(e.target.value) : undefined,
                    })
                  }
                >
                  <option value="">全部年份</option>
                  {(facets.years ?? [])
                    .filter((f) => f.id !== "unknown")
                    .map((f) => (
                      <option key={f.id} value={f.id}>
                        {f.name} · {f.count}
                      </option>
                    ))}
                </select>
              </label>
              <label>
                媒体
                <select
                  aria-label="媒体可用性"
                  value={availability}
                  onChange={(e) =>
                    patch({
                      status: "all",
                      wanted,
                      availability: mediaAvailabilitySchema.parse(e.target.value),
                    })
                  }
                >
                  <option value="all">全部媒体情况</option>
                  <option value="files">有文件（本地或 STRM）</option>
                  <option value="local">本地文件</option>
                  <option value="strm">已导出 STRM</option>
                  <option value="undownloaded">无关联文件</option>
                  <option value="emby">已关联 Emby</option>
                  <option value="metadata">仅资料</option>
                </select>
              </label>
              <label>
                想看
                <select
                  aria-label="想看偏好"
                  value={wanted === undefined ? "all" : wanted ? "yes" : "no"}
                  onChange={(e) =>
                    patch({
                      status: "all",
                      availability,
                      wanted: e.target.value === "all" ? undefined : e.target.value === "yes",
                    })
                  }
                >
                  <option value="all">全部偏好</option>
                  <option value="yes">想看</option>
                  <option value="no">未标记想看</option>
                </select>
              </label>
              <Suspense
                fallback={
                  <label>
                    资料待补
                    <select disabled>
                      <option>正在加载…</option>
                    </select>
                  </label>
                }
              >
                <MetadataGapFilter
                  filters={filters}
                  revision={revision}
                  refresh={refresh}
                  onSelect={(missing_metadata) => patch({ missing_metadata })}
                />
              </Suspense>
              <label>
                系列
                <select
                  aria-label="筛选系列"
                  value={filters.series[0] ?? ""}
                  onChange={(e) =>
                    patch({ series: e.target.value ? [e.target.value] : [], collection: "", series_name: "" })
                  }
                >
                  <option value="">全部系列</option>
                  <FacetOptions values={facets.series} />
                </select>
              </label>
              <label>
                制作机构
                <select
                  aria-label="筛选制作机构"
                  value={filters.organizations[0] ?? ""}
                  onChange={(e) =>
                    patch({ organizations: e.target.value ? [e.target.value] : [], organization_role: "" })
                  }
                >
                  <option value="">全部片商及工作室</option>
                  <FacetOptions values={facets.organizations} kind="organization" />
                </select>
              </label>
              {(["labels", "platforms"] as const).map((field) => (
                <label key={field}>
                  {field === "labels" ? "厂牌" : "发布平台"}
                  <select
                    aria-label={field === "labels" ? "筛选厂牌" : "筛选发布平台"}
                    value={filters[field][0] ?? ""}
                    onChange={(e) => patch({ [field]: e.target.value ? [e.target.value] : [] })}
                  >
                    <option value="">{field === "labels" ? "全部厂牌" : "全部发布平台"}</option>
                    <FacetOptions values={facets[field]} />
                  </select>
                </label>
              ))}
              <button
                type="button"
                className="ghost"
                aria-expanded={showMore}
                onClick={() => setShowMore((value) => !value)}
              >
                {showMore ? "收起更多筛选" : "更多筛选"}
              </button>
              {CLASSIFICATION_KEYS.filter((field) => field !== "types" || showMore).map((field) => (
                <label key={field}>
                  {CLASSIFICATION_NAMES[field]}
                  <select
                    aria-label={`筛选${CLASSIFICATION_NAMES[field]}`}
                    value=""
                    onChange={(event) => {
                      if (event.target.value)
                        patch({ [field]: [...new Set([...filters[field], event.target.value])] });
                    }}
                  >
                    <option value="">追加{CLASSIFICATION_NAMES[field]}</option>
                    {(facets[field] ?? []).map((facet) => (
                      <option key={facet.id} value={facet.id}>
                        {facet.name} · {facet.count}
                      </option>
                    ))}
                  </select>
                </label>
              ))}
              <PersonPicker
                label="追加演员"
                onSelect={(person) => patch({ actors: [...new Set([...filters.actors, person.id])] })}
              />
              <label>
                <input
                  type="checkbox"
                  checked={filters.actors_all}
                  onChange={(e) => patch({ actors_all: e.target.checked })}
                />
                共同出演
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={filters.tags_all}
                  onChange={(e) => patch({ tags_all: e.target.checked })}
                />
                全部标签
              </label>
              <label>
                排除标签
                <select
                  aria-label="排除标签"
                  value=""
                  onChange={(e) => {
                    if (e.target.value)
                      patch({ exclude_tags: [...new Set([...filters.exclude_tags, e.target.value])] });
                  }}
                >
                  <option value="">排除某标签</option>
                  <FacetOptions values={facets.tags} kind="tag" />
                </select>
              </label>
              <div className="filter-actions">
                <button type="button" className="ghost" onClick={() => reset()}>
                  清除条件
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setShowFilters(false);
                    results.current?.focus({ preventScroll: true });
                  }}
                >
                  查看结果
                </button>
              </div>
            </div>
          )}
          <div className="filter-summary">
            <div className="active-filter-chips">
              {filters.category && filters.category !== "all" && (
                <button
                  type="button"
                  className="active-filter-chip"
                  onClick={() => patch({ category: "all" })}
                >
                  {mediaCategoryNames[filters.category]} ×
                </button>
              )}
              {filters.missing_metadata && (
                <button
                  type="button"
                  className="active-filter-chip"
                  onClick={() => patch({ missing_metadata: undefined })}
                >
                  {metadataGapNames[filters.missing_metadata]} ×
                </button>
              )}
              {filters.collection && (
                <button
                  type="button"
                  className="active-filter-chip"
                  onClick={() => patch({ collection: "" })}
                >
                  {filters.collection} ×
                </button>
              )}
              {filters.actor_name && (
                <button
                  type="button"
                  className="active-filter-chip"
                  onClick={() => patch({ actor_name: "" })}
                >
                  {filters.actor_name} ×
                </button>
              )}
              {filters.studio_name && (
                <button
                  type="button"
                  className="active-filter-chip"
                  onClick={() => patch({ studio_name: "" })}
                >
                  {filters.studio_name} ×
                </button>
              )}
              {filters.series_name && (
                <button
                  type="button"
                  className="active-filter-chip"
                  onClick={() => patch({ series_name: "" })}
                >
                  系列：{filters.series_name} ×
                </button>
              )}
              {(["series", "labels", "platforms"] as const).flatMap((field) =>
                filters[field].map((id) => (
                  <button
                    type="button"
                    className="active-filter-chip"
                    key={`${field}:${id}`}
                    onClick={() => patch({ [field]: filters[field].filter((value) => value !== id) })}
                  >
                    {{ series: "系列", labels: "厂牌", platforms: "发布平台" }[field]}：
                    {facets[field]?.find((value) => value.id === id)?.name ?? id} ×
                  </button>
                )),
              )}
              {filters.tags.map((id) => (
                <button
                  type="button"
                  className="active-filter-chip"
                  key={"tag:" + id}
                  onClick={() => patch({ tags: filters.tags.filter((t) => t !== id) })}
                >
                  {tagLabel(id)} ×
                </button>
              ))}
              {(["genres", "subtitle_languages"] as const).flatMap((field) =>
                filters[field].map((id) => (
                  <button
                    type="button"
                    className="active-filter-chip"
                    key={field + id}
                    onClick={() => patch({ [field]: filters[field].filter((value) => value !== id) })}
                  >
                    {field === "genres" ? "题材" : "历史字幕"}：
                    {facets[field]?.find((value) => value.id === id)?.name ?? id} ×
                  </button>
                )),
              )}
              {([...CLASSIFICATION_KEYS, "organizations"] as const).flatMap((field) =>
                filters[field].map((id) => (
                  <button
                    type="button"
                    className="active-filter-chip"
                    key={field + id}
                    onClick={() => patch({ [field]: filters[field].filter((value) => value !== id) })}
                  >
                    {facets[field]?.find((value) => value.id === id)?.name ?? id} ×
                  </button>
                )),
              )}
              {(filters.year_from || filters.year_to || filters.unknown_year) && (
                <button
                  type="button"
                  className="active-filter-chip"
                  onClick={() => patch({ year_from: undefined, year_to: undefined, unknown_year: false })}
                >
                  {filters.unknown_year
                    ? "年份待补"
                    : filters.year_from === filters.year_to
                      ? filters.year_from
                      : `${filters.year_from ?? "不限"}–${filters.year_to ?? "不限"}`}{" "}
                  ×
                </button>
              )}
              {(filters.duration_min !== undefined ||
                filters.duration_max !== undefined ||
                filters.unknown_duration) && (
                <button type="button" className="active-filter-chip" onClick={() => patch(EMPTY_DURATION)}>
                  {durationLabel(filters)} ×
                </button>
              )}
              {availability !== "all" && (
                <button
                  type="button"
                  className="active-filter-chip"
                  onClick={() => patch({ status: "all", availability: "all", wanted })}
                >
                  {
                    {
                      emby: "已关联 Emby",
                      files: "有关联文件",
                      local: "本地文件",
                      strm: "已导出 STRM",
                      metadata: "仅资料",
                      undownloaded: "无关联文件",
                    }[availability]
                  }{" "}
                  ×
                </button>
              )}
              {wanted !== undefined && (
                <button
                  type="button"
                  className="active-filter-chip"
                  onClick={() => patch({ status: "all", availability, wanted: undefined })}
                >
                  {wanted ? "想看" : "未标记想看"} ×
                </button>
              )}
              {filters.exclude_tags.map((id) => (
                <button
                  type="button"
                  className="active-filter-chip"
                  key={id}
                  onClick={() => patch({ exclude_tags: filters.exclude_tags.filter((t) => t !== id) })}
                >
                  排除 {tagLabel(id)} ×
                </button>
              ))}
              {actorChips.map((id) => (
                <button
                  type="button"
                  className="active-filter-chip"
                  key={id}
                  onClick={() => patch({ actors: filters.actors.filter((a) => a !== id) })}
                >
                  {actorNames?.[id] ?? id} ×
                </button>
              ))}
            </div>
            <button type="button" className="clear-chips" onClick={() => reset(true)}>
              清空筛选
            </button>
          </div>
          <div className="catalog-controls">
            <QuickFilters filters={filters} patch={patch} />
            <button
              type="button"
              className="tools-toggle"
              aria-expanded={toolsVisible}
              onClick={(event) => {
                if (toolsVisible) {
                  event.currentTarget.parentElement
                    ?.querySelectorAll<HTMLDetailsElement>(":scope > details[open]")
                    .forEach((panel) => {
                      panel.open = false;
                    });
                }
                setToolsVisible(!toolsVisible);
              }}
            >
              工具
              <Icon name="down" size={14} />
            </button>
            <CatalogTags
              tags={facets.tags ?? []}
              selected={filters.tags}
              preview={false}
              onOpenChange={(open) => {
                setShowTags(open);
                if (open) setToolsVisible(true);
              }}
              loading={loadingFacets && needFacets}
              onToggle={(id) => {
                const tag = facets.tags?.find((value) => value.id === id);
                const selected = tag
                  ? filters.tags.some((value) => matchesTag(tag, value))
                  : filters.tags.includes(id);
                patch({
                  tags: selected
                    ? filters.tags.filter((value) => (tag ? !matchesTag(tag, value) : value !== id))
                    : [...filters.tags, id],
                });
              }}
            />
            <details
              open={workspace ? true : undefined}
              className="catalog-management"
              onToggle={(event) => {
                // Leave editors mounted on collapse so unsaved input survives.
                if (event.currentTarget.open) {
                  setToolsMounted(true);
                  setToolsVisible(true);
                }
              }}
            >
              <summary>
                <Icon name="folder" size={16} />
                {workspace === "playlists"
                  ? "编辑片单"
                  : workspace === "maintenance"
                    ? "词条与批量工具"
                    : "片单与资料工具"}
              </summary>
              {toolsMounted && (
                <Suspense fallback={<p role="status">正在读取资料工具…</p>}>
                  <CatalogTools
                    workspace={workspace}
                    actions={actions}
                    works={hasCurrentRows ? rows : []}
                    onOpenWork={openWork}
                    filters={filters}
                    patch={patch}
                    onApplyFilters={applySaved}
                    onSaved={() => {
                      invalidateCatalogReturn();
                      setRevision((value) => value + 1);
                    }}
                  />
                </Suspense>
              )}
            </details>
            <details
              className="catalog-saved"
              onToggle={(event) => {
                if (event.currentTarget.open) setToolsVisible(true);
              }}
            >
              <summary>
                <Icon name="save" size={16} />
                保存的筛选
              </summary>
              {saved.map((item) => (
                <button
                  type="button"
                  key={item.name}
                  className="ghost"
                  disabled={migratingSaved}
                  onClick={() => applySaved(item.filters)}
                >
                  {item.name}
                </button>
              ))}
              <form
                onSubmit={(event) => {
                  event.preventDefault();
                  save();
                }}
              >
                <input
                  value={saveName}
                  aria-label="筛选名称"
                  onChange={(e) => setSaveName(e.target.value)}
                  placeholder="筛选名称"
                />
                <button type="submit" disabled={migratingSaved || !saveName.trim()}>
                  保存到本机
                </button>
              </form>
            </details>
          </div>
          {loading && !workError && !error && (
            <span className="visually-hidden" role="status">
              正在读取…
            </span>
          )}
          <div
            className="work-grid"
            data-layout={layout}
            role="region"
            ref={results}
            tabIndex={-1}
            aria-label="作品列表"
            aria-busy={loading || (!hasCurrentRows && !workError)}
          >
            {loading &&
              !rows.length &&
              Array.from({ length: 8 }, (_, index) => (
                <div key={index} className="work-placeholder" aria-hidden="true">
                  <i />
                  <span />
                </div>
              ))}
            {rows.map((row, index) => (
              <WorkCard
                key={row.id}
                row={row}
                wanted={wantedIds.has(row.id)}
                position={positions.get(row.id)}
                index={index}
                onSelect={openWork}
                onPlay={onStartFeed && hasCurrentRows ? startFeed : undefined}
                savingWant={actions.pending.has(`want-${row.id}`)}
                refreshing={actions.pending.has(`work-${row.id}`)}
                onToggleWant={toggleWant}
                onRefresh={refreshWork}
                onFilterCast={filterCast}
                onFilterStudio={filterStudio}
                onEdit={setEditing}
              />
            ))}
          </div>
          {editing && (
            <Suspense fallback={<p role="status">正在打开分类编辑…</p>}>
              <TaxonomyEditor
                key={editing.id}
                work={editing}
                onClose={() => setEditing(null)}
                onSaved={() => {
                  setEditing(null);
                  setRevision((value) => value + 1);
                }}
              />
            </Suspense>
          )}

          {!loading && !workError && rows.length === 0 && (
            <div className="library-empty">
              <Icon name="search" size={30} />
              <h2>没有符合条件的作品</h2>
              <p>试试其他片名或番号，或移除部分筛选条件。</p>
              <button type="button" className="ghost" onClick={() => reset()}>
                重置筛选与搜索
              </button>
            </div>
          )}
          <div className="catalog-load-more">
            <span className="muted" role="status">
              已显示 {rows.length} / {total} 部作品
            </span>
            {workError && workError.retry !== "first" ? (
              <div className="catalog-error" role="alert">
                <span>{workError.message}</span>
                <button
                  type="button"
                  className="ghost"
                  disabled={loading}
                  onClick={() => {
                    if (workError.retry === "more") return void more();
                    results.current?.scrollIntoView?.({ block: "start" });
                    setWorkRetry((value) => value + 1);
                  }}
                >
                  {workError.retry === "more" ? "重试作品" : "从第一页重新加载"}
                </button>
              </div>
            ) : cursor ? (
              <button
                type="button"
                disabled={!hasCurrentRows || loading}
                onPointerEnter={prepareNext}
                onFocus={prepareNext}
                onClick={() => void more()}
              >
                {loading ? "正在加载…" : "加载下一页"}
              </button>
            ) : (
              !loading && rows.length > 0 && !workError && <span className="muted">已显示全部作品</span>
            )}
            {rows.length > 0 && (
              <button
                type="button"
                className="ghost back-to-catalog"
                onClick={() =>
                  document.getElementById("shadow-mdc-search")?.scrollIntoView({ block: "center" })
                }
              >
                <Icon name="up" size={15} />
                返回筛选
              </button>
            )}
          </div>
        </>
      )}
    </section>
  );
}
