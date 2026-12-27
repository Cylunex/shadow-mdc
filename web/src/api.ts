import { responseError } from "./lib/httpError";
import { playSourceSchema } from "./lib/playbackSources";
import {
  indexStateSchema,
  indexUpdateSchema,
  sceneHitSchema,
  scenePageSchema,
  type ScenePoint,
  type SceneQuery,
} from "./lib/sceneSearch";
import { invalidateMutation, queryClient, queryKeys } from "./query/client";
import type { MediaCategory } from "./lib/catalogTypes";
import { z } from "zod";

const providerHealthSchema = z.object({
  providers: z.array(
    z.object({
      provider: z.string(),
      configured: z.boolean(),
      failures: z.number(),
      cooldown: z.boolean(),
      retry_in_seconds: z.number().nullable().optional(),
    }),
  ),
});

import {
  actorProfilesSchema,
  assetInboxListSchema,
  artworkDownloadSchema,
  batchApplySchema,
  batchPlanSchema,
  bulkTranslateSchema,
  candidateSchema,
  candidatesSchema,
  directoryActorAssignSchema,
  catalogImportResultSchema,
  filterWordsSchema,
  identifySchema,
  identityAliasesSchema,
  inboxBatchResultSchema,
  librariesSchema,
  librarySchema,
  nonJavActorSchema,
  nonJavActorsSchema,
  providerListSchema,
  providerDiagnoseSchema,
  sampleGenerateSchema,
  screenshotGenerateSchema,
  workSampleGenerateSchema,
  taskRunsSchema,
  workDetailSchema,
  workRelatedSchema,
  workSchema,
  workLookupSchema,
  worksSchema,
  workSearchSchema,
  actorWorksSchema,
  workTagFacetsSchema,
  categoriesPageSchema,
  collectionsSchema,
  collectionSchema,
  collectionSeedResultSchema,
  gfriendsFillResultSchema,
  fieldPrioritySchema,
  lexiconExportSchema,
  taskRunSchema,
  discoverPageSchema,
  discoverSeedSchema,
  multiSiteSearchSchema,
  magnetLinkSchema,
  workMagnetSchema,
  libraryPrefsSchema,
  subscriptionScanSchema,
  mediaServerSettingsSchema,
  panStatusSchema,
  panFilesSchema,
  panOfflineTaskSchema,
  panSettingsSchema,
  panPipelineSchema,
  openListTestSchema,
  openListFilesSchema,
  subscriptionWatchStatusSchema,
  panLoginStatusSchema,
  panLoginSchema,
  javRankingSectionsSchema,
  javRankingListSchema,
  javRankingSeedResultSchema,
} from "./model";
import type { FilterWords, IdentityAliases } from "./model";
import { tagDictionarySchema, tagTermSchema, tagTreeSchema } from "./lib/tagDictionary";
import {
  classificationsSchema,
  classificationTermSchema,
  taxonomySchema,
  type TaxonomyEdit,
} from "./lib/classifications";

export type DisplayMediaCategory = MediaCategory;

export type NonJavActorEditPayload = {
  name: string;
  aliases: string[];
  groups: string[];
  categories: DisplayMediaCategory[];
  x_handle?: string | null;
  biography: string | null;
  notes: string | null;
};

export type OrganizePayload = {
  mode: "sidecar" | "copy" | "move" | "hardlink" | "symlink";
  target_root?: string | null;
  template?: string | null;
};

const appBaseUrl = import.meta.env.BASE_URL.replace(/\/$/, "");

export function appUrl(path: string | null): string | null {
  if (path === null || !path.startsWith("/")) return path;
  return `${appBaseUrl}${path}`;
}

async function deleteResource(path: string): Promise<void> {
  const response = await fetch(appUrl(path) ?? path, { method: "DELETE" });
  if (!response.ok) throw await responseError(response);
  await invalidateMutation(path);
}

// Every preference mutation returns the entire snapshot. Preserve click order across
// pages so that an older response cannot erase a later edit. Reads remain concurrent.
let pendingPreferenceWrite: Promise<void> | undefined;

function writePreferences(path: string, init: RequestInit) {
  const send = () => request(libraryPrefsSchema, path, init);
  const result = pendingPreferenceWrite ? pendingPreferenceWrite.then(send) : send();
  const settled = result.then(
    () => undefined,
    () => undefined,
  );
  pendingPreferenceWrite = settled;
  void settled.then(() => {
    if (pendingPreferenceWrite === settled) pendingPreferenceWrite = undefined;
  });
  return result;
}

async function request<T>(schema: z.ZodType<T>, path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(appUrl(path) ?? path, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...init?.headers,
    },
  });
  if (!response.ok) {
    if (response.status === 404 && path.startsWith("/api/library-prefs/queue/")) {
      await invalidateMutation(path);
    }
    throw await responseError(response);
  }
  let result: T;
  try {
    const payload: unknown = await response.json();
    result = schema.parse(payload);
  } catch (error) {
    if (init?.method && init.method !== "GET") await invalidateMutation(path);
    throw error;
  }
  if (init?.method && init.method !== "GET") {
    if (Object.is(schema, libraryPrefsSchema)) {
      await queryClient.cancelQueries({ queryKey: queryKeys.prefs });
      queryClient.setQueryData(queryKeys.prefs, result);
    } else await invalidateMutation(path);
  }
  return result;
}

// Local search POSTs have no effect on library records or active work detail queries.
async function localSearchRequest<T>(
  path: "state" | "rebuild" | "remove" | "query" | "resolve",
  schema: z.ZodType<T>,
  owner: string,
  signal: AbortSignal,
  payload?: ScenePoint | SceneQuery | { work_ids: string[] },
): Promise<T> {
  const response = await fetch(appUrl("/api/local-search/" + path)!, {
    method: payload ? "POST" : "GET",
    signal,
    cache: "no-store",
    headers: { "Content-Type": "application/json", "X-Catalog-Owner": owner },
    body: payload ? JSON.stringify(payload) : undefined,
  });
  if (!response.ok) throw await responseError(response);
  return schema.parse(await response.json());
}

export type WorkUpdate = {
  title?: string;
  actors?: string[];
  studio?: string | null;
  series?: string | null;
  tags?: string[];
  plot?: string | null;
  lock_edited?: boolean;
  field_locks?: string[];
};

const option = z.object({ id: z.string(), label: z.string() });
const facets = z.object({
  filters: z.array(option.extend({ options: z.array(option), multiple: z.boolean().optional() })).optional(),
  sorts: z.array(option).optional(),
});
const subcategory = option.extend(facets.shape);
const channelCard = z.object({
  recovery: z.string().nullish(),
  season: z.number().nullish(),
  site: z.string().min(1),
  siteName: z.string().optional(),
  ticket: z.string().min(1),
  id: z.union([z.string().min(1), z.number()]),
  title: z.string().optional(),
  duration: z.union([z.number(), z.string()]).nullish(),
  views: z.string().nullish(),
  cover: z.string().nullish(),
  kind: z.enum(["video", "article"]).optional(),
  description: z.string().optional(),
  badge: z.string().optional(),
  people: z.array(z.object({ name: z.string(), role: z.string() })).optional(),
  tags: z.array(z.string()).optional(),
  author: z.object({ id: z.string(), name: z.string() }).nullish(),
  publishedAt: z.number().nullish(),
  year: z.number().nullish(),
  score: z.number().nullish(),
  type: z.string().optional(),
});
export type ChannelCard = z.infer<typeof channelCard>;
const swipeEpisode = z.object({
  id: z.string(),
  title: z.string(),
  playlistId: z.string().nullish(),
  line: z.string().nullish(),
  season: z.number().nullish(),
  episodeNumber: z.number().nullish(),
  index: z.number().nullish(),
  ambiguous_line: z.boolean().optional(),
  truncated_line: z.boolean().optional(),
});
const swipePlaylist = z.object({
  season: z.number().nullish(),
  id: z.string(),
  label: z.string().nullish(),
  loaded: z.number(),
  nextCursor: z.string().nullish(),
  episodeCount: z.number().nullish(),
  totalEpisodes: z.number().nullish(),
  complete: z.boolean().optional(),
});

export const api = {
  libraries: (signal?: AbortSignal) => request(librariesSchema, "/api/libraries", { signal }),
  createLibrary: (payload: { name: string; root_path: string; recognition_scope: "all" | "jav_only" }) =>
    request(librarySchema, "/api/libraries", { method: "POST", body: JSON.stringify(payload) }),
  updateLibrary: (libraryId: string, payload: { recognition_scope: "all" | "jav_only" }) =>
    request(librarySchema, `/api/libraries/${libraryId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  scan: (libraryId: string, options: { only_new?: boolean } = {}) =>
    request(taskRunSchema, `/api/libraries/${libraryId}/scan/jobs`, {
      method: "POST",
      body: JSON.stringify({ only_new: Boolean(options.only_new) }),
    }),
  scanSchedule: (libraryId: string) =>
    request(z.object({ interval_hours: z.number() }), `/api/libraries/${libraryId}/scan/schedule`),
  saveScanSchedule: (libraryId: string, intervalHours: number) =>
    request(z.object({ interval_hours: z.number() }), `/api/libraries/${libraryId}/scan/schedule`, {
      method: "PUT",
      body: JSON.stringify({ interval_hours: intervalHours }),
    }),
  matchingReplay: () => {
    const counts = z.object({
      samples: z.number(),
      manual_review: z.number(),
      automatic: z.number(),
      disagreed: z.number(),
    });
    return request(z.object({ code: counts, without_code: counts }), "/api/matching/replay");
  },
  generateScreenshots: (libraryId: string, limit = 50) =>
    request(screenshotGenerateSchema, `/api/libraries/${libraryId}/screenshots`, {
      method: "POST",
      body: JSON.stringify({ limit }),
    }),
  generateLibrarySamples: (libraryId: string, limit = 50, targetCount = 5) =>
    request(sampleGenerateSchema, `/api/libraries/${libraryId}/samples`, {
      method: "POST",
      body: JSON.stringify({ limit, target_count: targetCount }),
    }),
  generateWorkSamples: (workId: string, targetCount = 5, assetId?: string) =>
    request(
      workSampleGenerateSchema,
      `/api/works/${workId}/samples?target_count=${targetCount}` +
        (assetId ? "&asset_id=" + encodeURIComponent(assetId) : ""),
      {
        method: "POST",
      },
    ),
  identifyLibrary: (
    libraryId: string,
    limit = 20,
    options: {
      continue_failed?: boolean;
      skip_identified?: boolean;
      skip_remote_when_identified?: boolean;
    } = {},
  ) =>
    request(taskRunSchema, `/api/libraries/${libraryId}/identify/jobs`, {
      method: "POST",
      body: JSON.stringify({
        limit,
        continue_failed: Boolean(options.continue_failed),
        skip_identified: options.skip_identified !== false,
        skip_remote_when_identified: options.skip_remote_when_identified !== false,
      }),
    }),
  tasks: (signal?: AbortSignal) => request(taskRunsSchema, "/api/tasks", { signal }),
  cancelTask: (taskId: string) => request(taskRunSchema, `/api/tasks/${taskId}/cancel`, { method: "POST" }),
  discoverBrowse: (
    params: { provider?: string; list?: string; page?: number } = {},
    signal?: AbortSignal,
  ) => {
    const query = new URLSearchParams();
    if (params.provider) query.set("provider", params.provider);
    if (params.list) query.set("list", params.list);
    if (params.page) query.set("page", String(params.page));
    const suffix = query.toString() ? `?${query}` : "";
    return request(discoverPageSchema, `/api/discover/browse${suffix}`, { signal });
  },
  discoverSearch: (q: string, params: { provider?: string; page?: number } = {}, signal?: AbortSignal) => {
    const query = new URLSearchParams({ q });
    if (params.provider) query.set("provider", params.provider);
    if (params.page) query.set("page", String(params.page));
    return request(discoverPageSchema, `/api/discover/search?${query}`, { signal });
  },
  discoverMultiSearch: (q: string, includeMagnets = true, signal?: AbortSignal) => {
    const query = new URLSearchParams({ q, include_magnets: includeMagnets ? "true" : "false" });
    return request(multiSiteSearchSchema, `/api/discover/multi-search?${query}`, { signal });
  },
  discoverSeed: (payload: { provider: string; external_id?: string; source_url?: string; code?: string }) =>
    request(discoverSeedSchema, "/api/discover/seed", { method: "POST", body: JSON.stringify(payload) }),
  javrankingSections: (forceRefresh = false, signal?: AbortSignal) => {
    const query = forceRefresh ? "?force_refresh=true" : "";
    return request(javRankingSectionsSchema, `/api/javranking/sections${query}`, { signal });
  },
  javrankingList: (slug: string, forceRefresh = false, signal?: AbortSignal) => {
    const query = forceRefresh ? "?force_refresh=true" : "";
    return request(javRankingListSchema, `/api/javranking/lists/${encodeURIComponent(slug)}${query}`, {
      signal,
    });
  },
  javrankingSeed: (payload: {
    list_slug?: string;
    ranking_slug?: string;
    min_rank?: number;
    limit?: number;
    dry_run?: boolean;
    force_refresh?: boolean;
  }) =>
    request(javRankingSeedResultSchema, "/api/javranking/seed", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  discoverMagnets: (provider: string, externalId: string, sourceUrl?: string) => {
    const query = sourceUrl ? `?${new URLSearchParams({ source_url: sourceUrl })}` : "";
    return request(z.array(magnetLinkSchema), `/api/discover/${provider}/${externalId}/magnets${query}`);
  },
  workMagnets: (workId: string) => request(z.array(workMagnetSchema), `/api/works/${workId}/magnets`),
  saveWorkMagnets: (workId: string, magnets: unknown[], provider?: string) =>
    request(z.array(workMagnetSchema), `/api/works/${workId}/magnets`, {
      method: "POST",
      body: JSON.stringify({ magnets, provider }),
    }),
  deleteWorkMagnet: (workId: string, magnetId: string) =>
    deleteResource(`/api/works/${workId}/magnets/${magnetId}`),
  retryTask: (taskId: string) => request(taskRunSchema, `/api/tasks/${taskId}/retry`, { method: "POST" }),
  providerHealth: () => request(providerHealthSchema, "/api/providers/health"),
  assets: (signal?: AbortSignal) => request(assetInboxListSchema, "/api/inbox", { signal }),
  candidates: (assetId: string) => request(candidatesSchema, `/api/assets/${assetId}/candidates`),
  manualCandidate: (assetId: string, payload: { title?: string; independent?: boolean }) =>
    request(candidateSchema, `/api/assets/${assetId}/manual-candidate`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  identify: (assetId: string, payload: { title?: string; source_url?: string }) =>
    request(identifySchema, `/api/assets/${assetId}/identify`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  accept: (candidateId: string) =>
    request(workSchema, `/api/candidates/${candidateId}/accept`, { method: "POST" }),
  batchAcceptInbox: (assetIds: string[]) =>
    request(inboxBatchResultSchema, "/api/inbox/batch/accept", {
      method: "POST",
      body: JSON.stringify({ asset_ids: assetIds }),
    }),
  batchIgnoreInbox: (assetIds: string[]) =>
    request(inboxBatchResultSchema, "/api/inbox/batch/ignore", {
      method: "POST",
      body: JSON.stringify({ asset_ids: assetIds }),
    }),
  batchApplyActorInbox: (assetIds: string[], actor: string, category: DisplayMediaCategory) =>
    request(inboxBatchResultSchema, "/api/inbox/batch/actor", {
      method: "POST",
      body: JSON.stringify({ asset_ids: assetIds, actor, category }),
    }),
  works: (
    params?: {
      collection_id?: string;
      collection_kind?: string;
      collection?: string;
      tags?: string[];
    },
    signal?: AbortSignal,
  ) => {
    const query = new URLSearchParams();
    query.set("compact", "true");
    if (params?.collection_id) query.set("collection_id", params.collection_id);
    if (params?.collection_kind) query.set("collection_kind", params.collection_kind);
    if (params?.collection) query.set("collection", params.collection);
    for (const tag of params?.tags ?? []) {
      if (tag.trim()) query.append("tag", tag.trim());
    }
    const suffix = query.toString() ? `?${query}` : "";
    return request(worksSchema, `/api/works${suffix}`, { signal });
  },
  searchWorks: (params: {
    q: string;
    limit?: number;
    offset?: number;
    category?: string;
    tags?: string[];
  }) => {
    const query = new URLSearchParams();
    query.set("q", params.q);
    if (params.limit != null) query.set("limit", String(params.limit));
    if (params.offset != null) query.set("offset", String(params.offset));
    if (params.category && params.category !== "all") query.set("category", params.category);
    for (const tag of params.tags ?? []) {
      if (tag.trim()) query.append("tag", tag.trim());
    }
    return request(workSearchSchema, `/api/works/search?${query}`);
  },
  actorWorks: (actorRef: string, signal?: AbortSignal) =>
    request(actorWorksSchema, `/api/actors/${encodeURIComponent(actorRef)}/works`, { signal }),
  workTagFacets: (limit = 40) => request(workTagFacetsSchema, `/api/works/tags?limit=${limit}`),
  categories: (params: { onlyWithWorks?: boolean } = {}, signal?: AbortSignal) => {
    const query = params.onlyWithWorks ? "?only_with_works=true" : "";
    return request(categoriesPageSchema, `/api/categories${query}`, { signal });
  },
  tagDictionary: (q: string, offset: number, signal?: AbortSignal) =>
    request(
      tagDictionarySchema,
      `/api/catalog/tags?${new URLSearchParams({ q, offset: String(offset), limit: "100" })}`,
      { signal },
    ),
  tagTree: (signal?: AbortSignal) => request(tagTreeSchema, "/api/catalog/tags/tree", { signal }),
  createTag: (payload: {
    name: string;
    aliases: string[];
    group?: string;
    parent_id?: string | null;
    hidden: boolean;
  }) => request(tagTermSchema, "/api/catalog/tags", { method: "POST", body: JSON.stringify(payload) }),
  editTag: (
    id: string,
    payload: {
      name: string;
      aliases: string[];
      group?: string;
      parent_id?: string | null;
      hidden: boolean;
      revision: number;
    },
  ) =>
    request(tagTermSchema, "/api/catalog/tags", {
      method: "PUT",
      body: JSON.stringify({ ...payload, tag_id: id }),
    }),
  classifications: (signal?: AbortSignal) =>
    request(classificationsSchema, "/api/catalog/classifications", { signal }),
  workTaxonomy: (id: string, signal?: AbortSignal) =>
    request(taxonomySchema, `/api/catalog/works/${encodeURIComponent(id)}/taxonomy`, { signal }),
  saveWorkTaxonomy: (id: string, payload: TaxonomyEdit) =>
    request(taxonomySchema, `/api/catalog/works/${encodeURIComponent(id)}/taxonomy`, {
      method: "PUT",
      body: JSON.stringify(taxonomySchema.omit({ classification_refs: true }).parse(payload)),
    }),
  createClassification: (dimension: string, name: string, aliases: string[]) =>
    request(classificationTermSchema, "/api/catalog/classifications/terms", {
      method: "POST",
      body: JSON.stringify({ dimension, name, aliases }),
    }),
  editClassification: (id: string, name: string, aliases: string[], revision: number) =>
    request(classificationTermSchema, `/api/catalog/classifications/terms/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify({ name, aliases, revision }),
    }),
  collections: (params?: { kind?: string; q?: string; seed_if_empty?: boolean }) => {
    const query = new URLSearchParams();
    if (params?.kind) query.set("kind", params.kind);
    if (params?.q) query.set("q", params.q);
    if (params?.seed_if_empty) query.set("seed_if_empty", "true");
    const suffix = query.toString() ? `?${query}` : "";
    return request(collectionsSchema, `/api/collections${suffix}`);
  },
  collection: (collectionId: string) => request(collectionSchema, `/api/collections/${collectionId}`),
  seedCollections: () => request(collectionSeedResultSchema, "/api/collections/seed", { method: "POST" }),
  fillGfriendsActorImages: (
    payload: {
      dry_run?: boolean;
      download?: boolean;
      limit?: number | null;
      force_refresh?: boolean;
      localize?: boolean;
    } = {},
  ) =>
    request(gfriendsFillResultSchema, "/api/actors/fill-gfriends-images", {
      method: "POST",
      body: JSON.stringify({
        dry_run: payload.dry_run ?? false,
        download: payload.download ?? true,
        limit: payload.limit ?? null,
        force_refresh: payload.force_refresh ?? false,
        localize: payload.localize ?? false,
      }),
    }),
  workDetail: (workId: string, signal?: AbortSignal) =>
    request(workDetailSchema, `/api/works/${workId}`, { signal }),
  workRelated: (workId: string, limit = 18, signal?: AbortSignal) =>
    request(workRelatedSchema, `/api/works/${workId}/related?limit=${limit}`, { signal }),
  updateWork: (workId: string, payload: WorkUpdate) =>
    request(workDetailSchema, `/api/works/${workId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  updateWorkLocks: (workId: string, locks: string[]) =>
    request(workDetailSchema, `/api/works/${workId}/locks`, {
      method: "PUT",
      body: JSON.stringify({ locks }),
    }),
  preferWorkPoster: (workId: string, artworkIndex: number) =>
    request(workDetailSchema, `/api/works/${workId}/artwork/prefer`, {
      method: "POST",
      body: JSON.stringify({ artwork_index: artworkIndex }),
    }),
  actors: (signal?: AbortSignal) => request(actorProfilesSchema, "/api/actors", { signal }),
  nonJavActors: (signal?: AbortSignal) => request(nonJavActorsSchema, "/api/non-jav-actors", { signal }),
  createNonJavActor: (payload: NonJavActorEditPayload) =>
    request(nonJavActorSchema, "/api/non-jav-actors", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateNonJavActor: (actorName: string, payload: NonJavActorEditPayload) =>
    request(nonJavActorSchema, `/api/non-jav-actors/${encodeURIComponent(actorName)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteNonJavActor: (actorName: string) =>
    deleteResource(`/api/non-jav-actors/${encodeURIComponent(actorName)}`),
  uploadNonJavActorImage: (actorName: string, file: File) =>
    request(nonJavActorSchema, `/api/non-jav-actors/${encodeURIComponent(actorName)}/image`, {
      method: "POST",
      body: file,
      headers: { "Content-Type": file.type || "application/octet-stream" },
    }),
  assignDirectoryActor: (assetId: string, actor: string, category: DisplayMediaCategory, directory: string) =>
    request(directoryActorAssignSchema, `/api/assets/${assetId}/directory-actor`, {
      method: "POST",
      body: JSON.stringify({ actor, category, directory }),
    }),
  translateWorks: (limit = 200) =>
    request(bulkTranslateSchema, "/api/works/translate", {
      method: "POST",
      body: JSON.stringify({ limit }),
    }),
  lookupWork: (payload: { code?: string; source_url?: string; external_ids?: Record<string, string> }) =>
    request(workLookupSchema, "/api/works/lookup", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  patchActor: (actorId: string, x_handle: string | null) =>
    request(
      z.object({
        id: z.string(),
        name: z.string(),
        image_url: z.string().nullable().optional(),
        x_handle: z.string().nullable().optional(),
        x_url: z.string().nullable().optional(),
      }),
      `/api/actors/${actorId}`,
      {
        method: "PATCH",
        body: JSON.stringify({ x_handle }),
      },
    ),
  fieldPriority: () => request(fieldPrioritySchema, "/api/settings/field-priority"),
  saveFieldPriority: (priorities: Record<string, string[]>) =>
    request(fieldPrioritySchema, "/api/settings/field-priority", {
      method: "PUT",
      body: JSON.stringify({ priorities }),
    }),
  exportLexicon: () => request(lexiconExportSchema, "/api/lexicon/export"),
  refreshWork: (workId: string) =>
    request(identifySchema, `/api/works/${workId}/refresh`, { method: "POST" }),
  downloadArtwork: (workId: string) =>
    request(artworkDownloadSchema, `/api/works/${workId}/artwork/download`, { method: "POST" }),
  providers: () => request(providerListSchema, "/api/providers"),
  diagnoseProviders: (code: string) =>
    request(providerDiagnoseSchema, "/api/providers/diagnose", {
      method: "POST",
      body: JSON.stringify({ code }),
    }),
  planLibrary: (libraryId: string, payload: OrganizePayload) =>
    request(batchPlanSchema, `/api/libraries/${libraryId}/organize/plan`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  applyLibraryPlan: (
    libraryId: string,
    payload: OrganizePayload & { token: string; nfo_policy: "error" | "skip" | "replace" },
  ) =>
    request(batchApplySchema, `/api/libraries/${libraryId}/organize/apply`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  identityAliases: () => request(identityAliasesSchema, "/api/settings/identity-aliases"),
  saveIdentityAliases: (payload: IdentityAliases) =>
    request(identityAliasesSchema, "/api/settings/identity-aliases", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  filterWords: () => request(filterWordsSchema, "/api/settings/filter-words"),
  saveFilterWords: (payload: FilterWords) =>
    request(filterWordsSchema, "/api/settings/filter-words", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  importCatalogFromPath: (payload: {
    path: string;
    dry_run?: boolean;
    actors_only?: boolean;
    works_only?: boolean;
    include_formal?: boolean;
  }) =>
    request(catalogImportResultSchema, "/api/catalog/import", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  importCatalogUpload: async (
    file: File,
    options: {
      dry_run?: boolean;
      actors_only?: boolean;
      works_only?: boolean;
      include_formal?: boolean;
    } = {},
  ) => {
    const params = new URLSearchParams();
    if (options.dry_run) params.set("dry_run", "true");
    if (options.actors_only) params.set("actors_only", "true");
    if (options.works_only) params.set("works_only", "true");
    if (options.include_formal === false) params.set("include_formal", "false");
    const query = params.toString();
    const path = `/api/catalog/import/upload${query ? `?${query}` : ""}`;
    const body = new FormData();
    body.append("file", file);
    const response = await fetch(appUrl(path) ?? path, { method: "POST", body });
    if (!response.ok) throw await responseError(response);
    const result = catalogImportResultSchema.parse(await response.json());
    if (!options.dry_run) await invalidateMutation(path);
    return result;
  },
  libraryPrefs: (signal?: AbortSignal) => request(libraryPrefsSchema, "/api/library-prefs", { signal }),
  setWantList: (work_id: string, wanted: boolean) =>
    writePreferences("/api/library-prefs/want-list", {
      method: "PUT",
      body: JSON.stringify({ work_id, wanted }),
    }),
  setActorTags: (payload: {
    actor_key: string;
    favorite?: boolean;
    subscribe?: boolean;
    blacklist?: boolean;
  }) =>
    writePreferences("/api/library-prefs/actor-tags", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  upsertSubscription: (payload: {
    actor_key: string;
    actor_name: string;
    start_date: string;
    max_cast: number;
    enabled: boolean;
    notes?: string | null;
  }) =>
    writePreferences("/api/library-prefs/subscriptions", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  removeSubscription: (actorKey: string) =>
    writePreferences(`/api/library-prefs/subscriptions/${encodeURIComponent(actorKey)}`, {
      method: "DELETE",
    }),
  patchQueueItem: (itemId: string, status: "pending" | "accepted" | "dismissed") =>
    writePreferences(`/api/library-prefs/queue/${itemId}`, {
      method: "PATCH",
      body: JSON.stringify({ status }),
    }),
  scanSubscriptions: () =>
    request(subscriptionScanSchema, "/api/library-prefs/subscriptions/scan", { method: "POST" }),
  mediaServer: () => request(mediaServerSettingsSchema, "/api/settings/media-server"),
  saveMediaServer: (payload: {
    enabled: boolean;
    kind: string;
    base_url: string | null;
    api_key: string | null;
    verify_nfo_fields: boolean;
    deep_link_template?: string | null;
    notify_debounce_seconds?: number;
  }) =>
    request(mediaServerSettingsSchema, "/api/settings/media-server", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  panStatus: (signal?: AbortSignal) => request(panStatusSchema, "/api/pan/status", { signal }),
  panImportTokens: (payload: {
    access_token: string;
    refresh_token: string;
    expires_in?: number;
    user_id?: string | null;
    user_name?: string | null;
  }) =>
    request(panStatusSchema, "/api/pan/credentials", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  panLogin: () => request(panLoginSchema, "/api/pan/login", { method: "POST" }),
  panLoginStatus: (id: string, signal?: AbortSignal) =>
    request(panLoginStatusSchema, `/api/pan/login/${encodeURIComponent(id)}`, { signal }),
  panAccount: () =>
    request(
      z
        .object({
          connected: z.boolean(),
          account: z.unknown().optional(),
          directory: z.object({ id: z.string().nullable() }).nullable().optional(),
          strm: z.unknown().optional(),
          use_proxy: z.boolean().optional(),
          client_id: z.string().optional(),
        })
        .passthrough(),
      "/api/pan/account",
    ),
  panDisconnect: () => deleteResource("/api/pan/account"),
  panFiles: (directoryId = "0", page = 1, signal?: AbortSignal) => {
    const query = new URLSearchParams({ directory_id: directoryId, page: String(page) });
    return request(panFilesSchema, `/api/pan/files?${query}`, { signal });
  },
  panSetDirectory: (id: string) =>
    request(z.object({ id: z.string().nullable() }), "/api/pan/directory", {
      method: "PUT",
      body: JSON.stringify({ id }),
    }),
  panSettings: () => request(panSettingsSchema, "/api/pan/settings"),
  savePanSettings: (payload: {
    offline_directory_id: string | null;
    strm_enabled: boolean;
    strm_output_root: string | null;
    strm_url_prefix: string;
    strm_mode?: "openlist" | "relay";
    strm_public_base_url?: string | null;
    strm_token?: string;
    strm_user_agent?: string | null;
    strm_emby_root?: string | null;
    strm_layout_template?: string;
    strm_reconcile_interval_hours?: number;
    use_proxy: boolean;
    subscription_auto_offline: boolean;
    auto_switch?: boolean;
    client_id?: string;
    client_secret?: string;
    pan_backend?: "115_open" | "openlist";
    openlist_base_url?: string | null;
    openlist_strm_base_url?: string | null;
    openlist_offline_path?: string | null;
    openlist_offline_tool?: string;
    openlist_delete_policy?: string;
    openlist_strm_sign?: boolean;
  }) =>
    request(panSettingsSchema, "/api/pan/settings", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  savePanBackend: (payload: {
    pan_backend?: "115_open" | "openlist";
    openlist_base_url?: string | null;
    openlist_strm_base_url?: string | null;
    openlist_offline_path?: string | null;
    openlist_offline_tool?: string;
    openlist_delete_policy?: string;
    openlist_strm_sign?: boolean;
  }) =>
    request(panSettingsSchema, "/api/pan/settings", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  saveOpenListCredentials: (payload: { token?: string; username?: string; password?: string }) =>
    request(
      z.object({
        openlist_username: z.string().nullable(),
        openlist_token_set: z.boolean(),
        openlist_password_set: z.boolean(),
      }),
      "/api/pan/openlist/credentials",
      { method: "POST", body: JSON.stringify(payload) },
    ),
  clearOpenListCredentials: () => deleteResource("/api/pan/openlist/credentials"),
  testOpenList: () => request(openListTestSchema, "/api/pan/openlist/test", { method: "POST" }),
  openListFiles: (path = "/", page = 1, signal?: AbortSignal) => {
    const query = new URLSearchParams({ path, page: String(page) });
    return request(openListFilesSchema, `/api/pan/openlist/files?${query}`, { signal });
  },
  strmRewrite: () =>
    request(
      z.object({ scanned: z.number(), rewritten: z.number(), skipped: z.number() }),
      "/api/pan/strm/rewrite",
      { method: "POST" },
    ),
  strmReconcile: () =>
    request(z.object({ started: z.boolean() }).passthrough(), "/api/pan/strm/reconcile", { method: "POST" }),
  panOfflineTasks: (signal?: AbortSignal) =>
    request(z.array(panOfflineTaskSchema), "/api/pan/offline/tasks", { signal }),
  panOfflineCancel: (taskId: string) =>
    request(panOfflineTaskSchema, `/api/pan/offline/tasks/${taskId}/cancel`, { method: "POST" }),
  panOfflineNext: (taskId: string) =>
    request(panOfflineTaskSchema, `/api/pan/offline/tasks/${taskId}/next`, { method: "POST" }),
  panPipeline: (signal?: AbortSignal) => request(panPipelineSchema, "/api/pan/pipeline", { signal }),
  panOfflineIntake: (payload: { url: string; work_id?: string; code?: string; directory_id?: string }) =>
    request(panOfflineTaskSchema, "/api/pan/offline/intake", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  strmStatus: () => request(z.record(z.string(), z.unknown()), "/api/pan/strm/status"),
  notificationTargets: (payload?: { source: string; token: string; confirmed: true }) =>
    request(
      z.object({
        destination: z.string(),
        ready: z.boolean(),
        groups: z.array(
          z.object({
            source: z.string(),
            label: z.string(),
            token: z.string(),
            total: z.number(),
            conflicts: z.number(),
            changes: z.array(z.object({ path: z.string(), operation: z.string(), revision: z.number() })),
          }),
        ),
      }),
      "/api/pan/strm/notify/targets",
      payload ? { method: "POST", body: JSON.stringify(payload) } : {},
    ),
  retryMediaNotifications: () =>
    request(z.object({ pending: z.number() }), "/api/pan/strm/notify/retry", { method: "POST" }),
  subscriptionWatchStatus: () => request(subscriptionWatchStatusSchema, "/api/pan/subscription-watch/status"),
  runSubscriptionWatch: () =>
    request(subscriptionWatchStatusSchema, "/api/pan/subscription-watch/run", { method: "POST" }),
  submitWorkOffline: (workId: string, payload: { magnet_id?: string; url?: string; directory_id?: string }) =>
    request(panOfflineTaskSchema, `/api/works/${workId}/offline`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  workOfflineTasks: (workId: string, signal?: AbortSignal) =>
    request(z.array(panOfflineTaskSchema), `/api/works/${workId}/offline`, { signal }),
  workEmbyLink: async (workId: string): Promise<string | null> => {
    const path = `/api/works/${workId}/emby-link`;
    const response = await fetch(appUrl(path) ?? path);
    if (!response.ok) throw await responseError(response);
    const payload = z.object({ url: z.string().nullable() }).parse(await response.json());
    return payload.url;
  },
  localIndexState: (owner: string, signal: AbortSignal) =>
    localSearchRequest("state", indexStateSchema, owner, signal),
  rebuildLocalIndex: (owner: string, ids: string[], signal: AbortSignal) =>
    localSearchRequest("rebuild", indexUpdateSchema, owner, signal, { work_ids: ids }),
  removeLocalIndex: (owner: string, ids: string[], signal: AbortSignal) =>
    localSearchRequest("remove", indexStateSchema, owner, signal, { work_ids: ids }),
  searchLocalIndex: (owner: string, params: SceneQuery, signal: AbortSignal) =>
    localSearchRequest("query", scenePageSchema, owner, signal, params),
  resolveLocalHit: (owner: string, point: ScenePoint, signal: AbortSignal) =>
    localSearchRequest("resolve", sceneHitSchema, owner, signal, point),
  searchDialogue: (workId: string, q: string, signal?: AbortSignal) =>
    request(
      z.object({
        partial: z.boolean(),
        hits: z.array(
          z.object({
            asset_id: z.string(),
            version_id: z.string(),
            content_revision: z.string(),
            track_id: z.string(),
            track_revision: z.string(),
            label: z.string(),
            start_ms: z.number().int().nonnegative(),
            end_ms: z.number().int().positive(),
            excerpt: z.string(),
          }),
        ),
      }),
      `/api/works/${workId}/subtitle-search?${new URLSearchParams({ q })}`,
      { signal },
    ),
  workPlayResolve: (workId: string, signal?: AbortSignal, localOnly = false) =>
    request(
      z.object({
        work_id: z.string(),
        code: z.string().nullable().optional(),
        preferred: playSourceSchema.nullish(),
        chosen: playSourceSchema.nullish(),
        sources: z.array(playSourceSchema),
        failures: z
          .array(
            z.object({
              stage: z.string(),
              provider: z.string().nullable().optional(),
              reason: z.string(),
              detail: z.string().nullable().optional(),
              elapsed_ms: z.number().nullable().optional(),
            }),
          )
          .optional(),
        emby_in_library: z.boolean(),
        sites_loaded: z.boolean().optional(),
        external_site_count: z.number().optional(),
        vod_provider_count: z.number().optional(),
        resolve_ms: z.number().optional(),
      }),
      `/api/works/${workId}/play${localOnly ? "?local_only=true" : ""}`,
      { signal },
    ),
  workPlayerUrl: (workId: string) => appUrl(`/api/works/${workId}/player`) ?? `/api/works/${workId}/player`,

  swipeHome: (site: string, cursor: string | null, signal: AbortSignal) =>
    request(
      z.object({
        items: z.array(
          z.object({
            id: z.string(),
            title: z.string(),
            layout: z.enum(["banner", "row", "grid", "list"]),
            more: z.boolean(),
            imageAspect: z.string(),
            items: z.array(channelCard),
          }),
        ),
        nextCursor: z.string().nullish(),
      }),
      "/api/swipe/v1/home",
      { method: "POST", body: JSON.stringify({ site, cursor }), signal },
    ),
  swipeArticles: (site: string, cursor: string | null, signal: AbortSignal) =>
    request(
      z.object({
        items: z.array(channelCard),
        nextCursor: z.string().nullish(),
      }),
      "/api/swipe/v1/articles",
      { method: "POST", body: JSON.stringify({ site, cursor }), signal },
    ),
  swipeFilters: (site: string, category: string | undefined, signal: AbortSignal) =>
    request(facets, "/api/swipe/v1/filters", {
      method: "POST",
      body: JSON.stringify({ site, category }),
      signal,
    }),
  swipeSuggest: (site: string, query: string, signal: AbortSignal) =>
    request(z.array(z.string()), "/api/swipe/v1/suggest", {
      method: "POST",
      body: JSON.stringify({ site, query }),
      signal,
    }),
  swipeLink: (
    card: { site: string; ticket: string },
    workId?: string,
    unlink?: boolean,
    signal?: AbortSignal,
  ) =>
    request(z.object({ workId: z.string().nullable() }), "/api/swipe/v1/queue/link", {
      method: "POST",
      body: JSON.stringify({ site: card.site, ticket: card.ticket, workId, unlink }),
      signal,
    }),
  swipeDetail: ({ site, ticket, recovery }: ChannelCard, signal: AbortSignal) =>
    request(
      channelCard.extend({
        episodes: z.array(swipeEpisode),
        related: z.array(channelCard),
        linked: channelCard.nullish(),
        playlists: z.array(swipePlaylist).optional(),
        episodeCount: z.number().nullish(),
        totalEpisodes: z.number().nullish(),
        blocks: z.array(
          z.object({
            kind: z.enum(["text", "heading", "image", "quote"]),
            text: z.string(),
            image: z.string().nullish(),
          }),
        ),
      }),
      site === "queue" ? "/api/swipe/v1/queue/detail" : "/api/swipe/v1/detail",
      {
        method: "POST",
        body: JSON.stringify({ site, ticket, recovery: recovery || undefined }),
        signal,
      },
    ),
  swipeEpisodes: ({ site, ticket }: ChannelCard, playlistId: string, cursor: string, signal: AbortSignal) =>
    request(
      z.object({ episodes: z.array(swipeEpisode), playlist: swipePlaylist }),
      site === "queue" ? "/api/swipe/v1/queue/episodes" : "/api/swipe/v1/episodes",
      { method: "POST", body: JSON.stringify({ site, ticket, playlistId, cursor }), signal },
    ),
  swipeFeed: (
    params: {
      retryPages?: boolean;
      progressive?: boolean;
      mode?: "mixed" | "library";
      seed?: number;
      workId?: string;
      sites?: string[];
      category?: string;
      query?: string;
      cursor?: string | null;
      limit?: number;
      filters?: Record<string, string[]>;
      sort?: string;
      section?: string;
    },
    signal?: AbortSignal,
  ) =>
    request(
      z.object({
        items: z.array(channelCard),
        nextCursor: z.string().nullish(),
        hasMore: z.boolean().optional(),
        failures: z.array(z.string()).optional(),
        retries: z
          .array(
            z.object({
              site: z.string(),
              name: z.string(),
              cursor: z.string(),
              stage: z.enum(["page", "waiting"]).optional(),
              message: z.string().nullish(),
            }),
          )
          .optional(),
        stops: z.array(z.object({ site: z.string(), reason: z.string() })).optional(),
        siteStates: z
          .record(z.string(), z.enum(["queued", "waiting", "complete", "more", "failed", "stopped"]))
          .optional(),
      }),
      params.mode ? "/api/swipe/v1/queue/page" : "/api/swipe/v1/feed",
      { method: "POST", body: JSON.stringify(params), signal },
    ),
  swipeSites: (signal?: AbortSignal) =>
    request(
      z.object({
        sites: z.array(
          z.object({
            id: z.string(),
            name: z.string(),
            kind: z.enum(["hpp", "tube", "tvbox"]),
            sourceId: z.string().nullish(),
            version: z.string(),
            capabilities: z.array(z.string()),
          }),
        ),
        unavailable: z.number(),
        unsupported: z.record(z.string(), z.array(z.string())).optional(),
        stale: z.array(z.string()).optional(),
        checks: z
          .record(z.string(), z.record(z.string(), z.enum(["passed", "failed", "untested"])))
          .optional(),
        rejectedChecks: z
          .record(z.string(), z.record(z.string(), z.enum(["passed", "failed", "untested"])))
          .optional(),
        reads: z
          .record(
            z.string(),
            z.object({
              pages: z.number(),
              empty: z.number(),
              failed: z.number(),
              elapsedMs: z.number(),
              cancelled: z.number().optional(),
            }),
          )
          .optional(),
      }),
      "/api/swipe/v1/sites",
      { signal },
    ),
  swipeCategories: (site: string, signal: AbortSignal) =>
    request(
      z.array(subcategory.extend({ children: z.array(subcategory).optional() })),
      `/api/swipe/v1/categories?site=${encodeURIComponent(site)}`,
      { signal },
    ),
  swipeResolve: (
    params: {
      recovery?: string;
      site: string;
      ticket: string;
      reason: "play" | "preload" | "refresh";
      selection?: { id: string; playlistId?: string | null };
      policy?: "auto" | "prefer" | "locked";
    },
    signal?: AbortSignal,
  ) =>
    request(
      z.object({
        episodes: z.array(swipeEpisode),
        official_page: z.string().nullish(),
        chosen: swipeEpisode,
        expiresAt: z.number().nullable(),
        actual_source_id: z.string().nullish(),
        requested_episode_id: z.string().nullish(),
        fallback_reason: z.string().nullish(),
        attempt_id: z.string().nullish(),
        subtitles: playSourceSchema.shape.subtitles,
        qualities: z.array(
          z.object({ label: z.string(), url: z.string(), mime_type: z.string(), source_id: z.string() }),
        ),
      }),
      params.site === "queue" ? "/api/swipe/v1/queue/resolve" : "/api/swipe/v1/resolve",
      { method: "POST", body: JSON.stringify(params), signal },
    ),
  swipeHealth: () =>
    request(
      z.object({
        ok: z.boolean(),
        upstream: z.string().nullable().optional(),
        status: z.number().optional(),
        error: z.string().optional(),
      }),
      "/api/swipe/health",
    ),
  /** Same-origin media proxy for external m3u8/mp4 (Referer/ORB). */
  swipeMediaProxyUrl: (rawUrl: string, opts: { type?: "hls" | "stream"; referer?: string } = {}) => {
    const kind =
      opts.type === "stream" || (!/\.m3u8/i.test(rawUrl) && opts.type !== "hls") ? "stream" : "hls";
    const q = new URLSearchParams({ u: rawUrl });
    if (opts.referer) q.set("r", opts.referer);
    return appUrl(`/api/swipe/${kind}?${q.toString()}`) ?? `/api/swipe/${kind}?${q.toString()}`;
  },
};
