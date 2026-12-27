import { QueryClient, type Query } from "@tanstack/react-query";
import type { LibraryPrefs } from "../model";

export const queryKeys = {
  all: ["mdc"] as const,
  works: ["mdc", "works"] as const,
  actors: ["mdc", "actors"] as const,
  nonJavActors: ["mdc", "non-jav-actors"] as const,
  personCards: ["mdc", "person-cards"] as const,
  libraries: ["mdc", "libraries"] as const,
  prefs: ["mdc", "preferences"] as const,
  tasks: ["mdc", "tasks"] as const,
  offlineList: ["mdc", "offline-list"] as const,
  panStatus: ["mdc", "pan-status"] as const,
  pipeline: ["mdc", "pipeline"] as const,
  inbox: ["mdc", "inbox"] as const,
  detail: (id: string) => ["mdc", "detail", id] as const,
  related: (id: string) => ["mdc", "related", id] as const,
  offline: (id: string) => ["mdc", "offline", id] as const,
  categories: (onlyWithWorks: boolean) => ["mdc", "categories", onlyWithWorks] as const,
  classifications: ["mdc", "classifications"] as const,
  tagDictionary: (q: string, offset: number) => ["mdc", "tag-dictionary", q, offset] as const,
  tagTree: ["mdc", "tag-tree"] as const,
  taxonomy: (id: string) => ["mdc", "taxonomy", id] as const,
  actorWorks: (ref: string) => ["mdc", "actor-works", ref] as const,
};

/** One client for imperative readers and React observers; no disk persistence. */
export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      networkMode: "always",
      retry: false,
      staleTime: 30_000,
      gcTime: 5 * 60_000,
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
      // Parsed large library responses need not be recursively compared with old rows.
      structuralSharing: false,
    },
  },
});

// API writes already publish the returned snapshot. Skip duplicate observer notifications.
export function cachePreferences(next: LibraryPrefs) {
  if (queryClient.getQueryData(queryKeys.prefs) !== next) queryClient.setQueryData(queryKeys.prefs, next);
}

const libraryGroups = new Set([
  "works",
  "actors",
  "non-jav-actors",
  "person-cards",
  "detail",
  "related",
  "categories",
  "classifications",
  "tag-dictionary",
  "tag-tree",
  "taxonomy",
  "actor-works",
  "inbox",
]);
async function invalidateGroups(groups: ReadonlySet<string>): Promise<void> {
  const filters = {
    predicate: (query: { queryKey: readonly unknown[] }) =>
      query.queryKey[0] === "mdc" && groups.has(String(query.queryKey[1])),
  };
  // Cancel old reads before refetching: a response begun before a write must not win.
  await queryClient.cancelQueries(filters);
  void queryClient.invalidateQueries(filters);
}
export const invalidateLibrary = (): Promise<void> => invalidateGroups(libraryGroups);
export const invalidateCatalogEntity = (): Promise<void> =>
  invalidateGroups(
    new Set(["detail", "related", "actor-works", "actors", "non-jav-actors", "categories", "person-cards"]),
  );

/** Successful API mutations share the same invalidation path as background tasks. */
export async function invalidateMutation(path: string): Promise<void> {
  // Playback resolution and diagnostics use POST but do not change library data.
  if (path.startsWith("/api/swipe/") || path === "/api/pan/openlist/test") return;
  if (path.startsWith("/api/library-prefs")) {
    await queryClient.cancelQueries({ queryKey: queryKeys.prefs });
    void queryClient.invalidateQueries({ queryKey: queryKeys.prefs });
    return;
  }
  if (path.startsWith("/api/tasks")) {
    await invalidateGroups(new Set(["tasks"]));
    return;
  }
  if (path.startsWith("/api/providers") || path.endsWith("/organize/plan")) return;
  if (path.startsWith("/api/settings") && !path.endsWith("/identity-aliases")) return;
  if (path.startsWith("/api/pan")) {
    await invalidateGroups(new Set(["offline", "offline-list", "pan-status", "pipeline"]));
    return;
  }
  if (/^\/api\/works\/[^/]+\/offline$/.test(path)) {
    await invalidateGroups(new Set(["offline", "offline-list", "pipeline"]));
    return;
  }
  if (/^\/api\/works\/[^/]+\/magnets(\/[^/]+)?$/.test(path)) {
    await invalidateGroups(new Set(["detail"]));
    return;
  }
  await invalidateLibrary();
  void queryClient.invalidateQueries({ queryKey: queryKeys.libraries });
  void queryClient.invalidateQueries({ queryKey: queryKeys.tasks });
}

// Bound inactive entries in last-use order. Do not scan or sort the whole cache
// on every progress notification, and never evict a live observer or pending read.
const cache = queryClient.getQueryCache();
const inactive = new Set<Query>();
const inactiveLimit = 96;
cache.subscribe(({ type, query }) => {
  if (type !== "updated" && type !== "observerAdded" && type !== "observerRemoved" && type !== "removed")
    return;
  inactive.delete(query);
  if (type === "removed" || query.getObserversCount() || query.state.fetchStatus !== "idle") return;
  inactive.add(query);
  if (inactive.size > inactiveLimit) {
    const oldest = inactive.values().next().value;
    if (oldest) cache.remove(oldest);
  }
});
