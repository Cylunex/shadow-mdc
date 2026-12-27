import { z } from "zod";
import { mediaCategorySchema, libraryPresenceSchema } from "./lib/catalogTypes";

export const librarySchema = z.object({
  id: z.string(),
  name: z.string(),
  root_path: z.string(),
  category: mediaCategorySchema,
  recursive: z.boolean(),
  recognition_scope: z.enum(["all", "jav_only"]),
  organize_template: z.string(),
  created_at: z.string()
});
export const librariesSchema = z.array(librarySchema);

export const artworkSchema = z.object({
  url: z.string(),
  kind: z.string(),
  width: z.number().nullable().optional(),
  height: z.number().nullable().optional()
});

export const hintsSchema = z.object({
  term: z.string(),
  mode: z.string(),
  family: z.string(),
  category: mediaCategorySchema,
  code: z.string().nullable(),
  title: z.string().nullable(),
  source_url: z.string().nullable(),
  external_ids: z.record(z.string(), z.string()),
  fingerprints: z.record(z.string(), z.string()),
  duration_seconds: z.number().nullable(),
  file_path: z.string().nullable(),
  media_locator: z.string().nullable(),
  studio: z.string().nullable(),
  series: z.string().nullable(),
  actors: z.array(z.string()),
  alias_evidence: z.array(z.string())
});

export const identityAliasesSchema = z.object({
  studios: z.record(z.string(), z.string()),
  series: z.record(z.string(), z.string()),
  actors: z.record(z.string(), z.string())
});

export const mediaTechnicalInfoSchema = z.object({
  duration_seconds: z.number().nullable(),
  container: z.string().nullable(),
  video_codec: z.string().nullable(),
  audio_codec: z.string().nullable(),
  width: z.number().nullable(),
  height: z.number().nullable(),
  frame_rate: z.number().nullable(),
  overall_bitrate: z.number().nullable(),
  video_bitrate: z.number().nullable(),
  audio_bitrate: z.number().nullable(),
  bit_depth: z.number().nullable(),
  audio_channels: z.number().nullable(),
  audio_sample_rate: z.number().nullable(),
  hdr_format: z.string().nullable(),
  quality_label: z.string().nullable()
});

export const assetSchema = z.object({
  id: z.string(),
  library_id: z.string(),
  work_id: z.string().nullable(),
  path: z.string(),
  size: z.number(),
  modified_ns: z.number(),
  duration_seconds: z.number().nullable(),
  media_info: mediaTechnicalInfoSchema,
  oshash: z.string().nullable(),
  state: z.string(),
  hints: hintsSchema,
  error: z.string().nullable(),
  created_at: z.string(),
  updated_at: z.string()
});
export const assetsSchema = z.array(assetSchema);

export const inboxMatchEvidenceSchema = z.object({
  kind: z.string(),
  contribution: z.number(),
  detail: z.string()
});

export const inboxMatchSummarySchema = z.object({
  candidate_id: z.string(),
  provider: z.string(),
  title: z.string(),
  score: z.number(),
  decision: z.string(),
  evidence: z.array(inboxMatchEvidenceSchema)
});

export const assetInboxSchema = z.object({
  id: z.string(),
  library_id: z.string(),
  path: z.string(),
  state: z.string(),
  hints: z.object({
    family: z.string(),
    category: mediaCategorySchema,
    code: z.string().nullable(),
    title: z.string().nullable(),
    media_locator: z.string().nullable(),
    studio: z.string().nullable(),
    series: z.string().nullable(),
    actors: z.array(z.string())
  }),
  media_info: z.object({
    video_codec: z.string().nullable(),
    audio_codec: z.string().nullable(),
    hdr_format: z.string().nullable(),
    quality_label: z.string().nullable()
  }),
  top_match: inboxMatchSummarySchema.nullable().optional()
});
export const assetInboxListSchema = z.array(assetInboxSchema);

export const providerRecordSchema = z.object({
  provider: z.string(),
  external_id: z.string(),
  source_url: z.string().nullable(),
  code: z.string().nullable(),
  title: z.string(),
  original_title: z.string().nullable(),
  family: z.string(),
  category: mediaCategorySchema,
  release_date: z.string().nullable(),
  runtime_seconds: z.number().nullable(),
  studio: z.string().nullable(),
  label: z.string().nullable(),
  series: z.string().nullable(),
  plot: z.string().nullable(),
  actors: z.array(z.string()),
  directors: z.array(z.string()),
  tags: z.array(z.string()),
  artwork: z.array(artworkSchema),
  fingerprints: z.record(z.string(), z.string()),
  language: z.string().nullable()
});

export const candidateSchema = z.object({
  id: z.string(),
  asset_id: z.string(),
  provider: z.string(),
  external_id: z.string(),
  score: z.number(),
  decision: z.string(),
  state: z.string(),
  record: providerRecordSchema,
  evidence: z.array(z.record(z.string(), z.unknown())),
  created_at: z.string()
});
export const candidatesSchema = z.array(candidateSchema);

export const identitySchema = z.object({
  provider: z.string(),
  kind: z.string(),
  value: z.string(),
  source_url: z.string().nullable()
});

export const actorSummarySchema = z.object({
  id: z.string(),
  name: z.string(),
  image_url: z.string().nullable().optional().default(null),
  x_handle: z.string().nullable().optional(),
  x_url: z.string().nullable().optional()
});


export const collectionSummarySchema = z.object({
  id: z.string(),
  name: z.string(),
  kind: z.enum(["series", "studio", "platform", "label", "organization"]),
  aliases: z.array(z.string()).default([])
});

export const collectionSchema = collectionSummarySchema.extend({
  description: z.string().nullable().optional(),
  work_count: z.number().default(0),
  created_at: z.string(),
  updated_at: z.string()
});
export const collectionsSchema = z.array(collectionSchema);

export const collectionSeedResultSchema = z.object({
  collections_total: z.number(),
  collections_created: z.number(),
  links_added: z.number(),
  kind_series: z.number().default(0),
  kind_studio: z.number().default(0),
  kind_platform: z.number().default(0),
  kind_label: z.number().default(0)
});


export const gfriendsFillResultSchema = z.object({
  scanned: z.number(),
  matched: z.number(),
  filled: z.number(),
  planned: z.number().default(0),
  visible_profiles: z.number().default(0),
  skipped_no_match: z.number(),
  downloaded: z.number(),
  failed: z.number(),
  dry_run: z.boolean(),
  filetree_source: z.string(),
  filetree_entries: z.number()
});
export type GfriendsFillResult = z.infer<typeof gfriendsFillResultSchema>;


export const workSchema = z.object({
  id: z.string(),
  title: z.string(),
  original_title: z.string().nullable().optional().default(null),
  primary_code: z.string().nullable().optional().default(null),
  family: z.string(),
  category: mediaCategorySchema,
  release_date: z.string().nullable().optional().default(null),
  runtime_seconds: z.number().nullable().optional().default(null),
  studio: z.string().nullable().optional().default(null),
  label: z.string().nullable().optional().default(null),
  series: z.string().nullable().optional().default(null),
  plot: z.string().nullable().optional().default(null),
  original_plot: z.string().nullable().optional().default(null),
  actors: z.array(z.string()).default([]),
  actor_entities: z.array(actorSummarySchema).default([]),
  directors: z.array(z.string()).default([]),
  tags: z.array(z.string()).default([]),
  artwork: z.array(z.record(z.string(), z.unknown())).default([]),
  image_url: z.string().nullable().optional().default(null),
  fanart_url: z.string().nullable().optional().default(null),
  sample_urls: z.array(z.string()).optional().default([]),
  rating_value: z.number().nullable().optional().default(null),
  rating_max: z.number().nullable().optional().default(null),
  rating_count: z.number().nullable().optional().default(null),
  rating_source: z.string().nullable().optional().default(null),
  javranking_rank: z.number().nullable().optional().default(null),
  javranking_score: z.number().nullable().optional().default(null),
  reviews: z.array(z.record(z.string(), z.unknown())).optional().default([]),
  display_tags: z.array(z.string()).optional().default([]),
  tag_refs: z.array(z.object({
    id: z.string(), name: z.string(),
  })).default([]),
  field_sources: z.record(z.string(), z.string()).default({}),
  field_locks: z.array(z.string()).default([]),
  identities: z.array(identitySchema).default([]),
  collections: z.array(collectionSummarySchema).default([]),
  want_list: z.boolean().optional().default(false),
  has_local_media: z.boolean().optional().default(false),
  created_at: z.string(),
  updated_at: z.string()
});
export const worksSchema = z.array(workSchema);

export const workSearchSchema = z.object({
  items: z.array(workSchema),
  match_reasons: z.record(z.string(), z.string()).optional(),
  total: z.number(),
  offset: z.number().default(0),
  limit: z.number().default(48),
  query: z.string().default("")
});
export type WorkSearch = z.infer<typeof workSearchSchema>;

export const actorWorksSchema = z.object({
  actor_id: z.string().nullable().optional(),
  name: z.string(),
  work_count: z.number().default(0),
  works: z.array(z.object({
    id: z.string(),
    title: z.string(),
    code: z.string().nullable().optional().default(null),
    category: z.string(),
    image_url: z.string().nullable().optional().default(null),
    release_date: z.string().nullable().optional().default(null),
    studio: z.string().nullable().optional().default(null)
  }))
});
export type ActorWorks = z.infer<typeof actorWorksSchema>;


export const workTagFacetSchema = z.object({
  id: z.string().optional(),
  name: z.string(),
  count: z.number(),
  aliases: z.array(z.string()).default([]),
});
export const workTagFacetsSchema = z.object({
  tags: z.array(workTagFacetSchema).default([])
});
export type WorkTagFacet = z.infer<typeof workTagFacetSchema>;

export const categoryItemSchema = z.object({
  id: z.string().optional(),
  slug: z.string(),
  label: z.string(),
  image_url: z.string().nullable().optional().default(null),
  work_count: z.number().default(0),
  aliases: z.array(z.string()).optional().default([]),
  parent_id: z.string().nullable().optional(),
  path: z.array(z.object({ id: z.string(), name: z.string() })).optional(),
});
export const categoriesPageSchema = z.object({
  categories: z.array(categoryItemSchema).default([])
});
export type CategoryItem = z.infer<typeof categoryItemSchema>;


export const magnetLinkSchema = z.object({
  provider: z.string(),
  info_hash: z.string(),
  uri: z.string(),
  name: z.string().nullable().optional(),
  size_bytes: z.number().nullable().optional(),
  has_subtitle: z.boolean().optional(),
  hd: z.boolean().optional(),
  files_count: z.number().nullable().optional()
});
export const workMagnetSchema = magnetLinkSchema.extend({
  id: z.string(),
  work_id: z.string(),
  created_at: z.string()
});


export const javRankingHonorSchema = z.object({
  slug: z.string(),
  name: z.string(),
  source: z.string().nullable().optional(),
  scope: z.string().nullable().optional(),
  year: z.number().nullable().optional(),
  position: z.number(),
  label: z.string(),
  url: z.string().nullable().optional()
});

export const javRankingInfoSchema = z.object({
  video_id: z.number(),
  code: z.string().nullable().optional(),
  rank: z.number().nullable().optional(),
  score: z.number().nullable().optional(),
  detail_url: z.string(),
  honors: z.array(javRankingHonorSchema).default([]),
  compact_badge: z.string().nullable().optional()
});

export const samplePreviewSchema = z.object({
  url: z.string(),
  sample_id: z.string().nullish(),
  asset_id: z.string().nullish(),
  content_revision: z.string().nullish(),
  version_id: z.string().nullish(),
  timestamp_seconds: z.number().nonnegative().nullish(),
});
export type SamplePreview = z.infer<typeof samplePreviewSchema>;

export const workDetailSchema = workSchema.extend({
  assets: z.array(assetSchema).default([]),
  sample_previews: z.array(samplePreviewSchema).optional(),
  magnets: z.array(workMagnetSchema).optional().default([]),
  javranking: javRankingInfoSchema.nullable().optional().default(null)
});

export const workRelatedSchema = z.object({
  by_actor: z.array(workSchema).default([]),
  by_tag: z.array(workSchema).default([])
});

export const actorJavRankingHonorSchema = z.object({
  list_slug: z.string(),
  list_title: z.string(),
  position: z.number(),
  score: z.number().nullable().optional(),
  appearances: z.number().optional().default(0),
  label: z.string(),
  url: z.string().nullable().optional()
});

export const actorJavRankingInfoSchema = z.object({
  name: z.string(),
  slug: z.string().nullable().optional(),
  honors: z.array(actorJavRankingHonorSchema).default([]),
  compact_badge: z.string().nullable().optional()
});

export const actorProfileSchema = z.object({
  id: z.string().nullable(),
  name: z.string(),
  aliases: z.array(z.string()),
  categories: z.array(z.string()),
  work_count: z.number(),
  works: z.array(z.object({
    id: z.string(),
    title: z.string(),
    code: z.string().nullable(),
    category: z.string(),
    image_url: z.string().nullable(),
    release_date: z.string().nullable().optional(),
    studio: z.string().nullable().optional()
  })),
  work_codes: z.array(z.string()).optional().default([]),
  image_url: z.string().nullable().optional(),
  x_handle: z.string().nullable().optional(),
  x_url: z.string().nullable().optional(),
  javranking: actorJavRankingInfoSchema.nullable().optional().default(null)
});
export const actorProfilesSchema = z.array(actorProfileSchema);

export const nonJavActorWorkSchema = z.object({
  id: z.string(),
  title: z.string(),
  code: z.string().nullable(),
  category: z.string(),
  studio: z.string().nullable().optional(),
  series: z.string().nullable().optional(),
  release_date: z.string().nullable().optional(),
  image_url: z.string().nullable()
});

export const nonJavActorSchema = z.object({
  name: z.string(),
  aliases: z.array(z.string()),
  groups: z.array(z.string()),
  categories: z.array(mediaCategorySchema),
  match_names: z.array(z.string()),
  image_url: z.string().nullable(),
  x_handle: z.string().nullable().optional(),
  x_url: z.string().nullable().optional(),
  biography: z.string().nullable(),
  notes: z.string().nullable(),
  work_count: z.number().default(0),
  works: z.array(nonJavActorWorkSchema).default([])
});
export const nonJavActorsSchema = z.array(nonJavActorSchema);

export const directoryActorAssignSchema = z.object({
  directory: z.string(),
  actor: z.string(),
  matched_assets: z.number(),
  cataloged: z.number(),
  skipped: z.number()
});

export const workLookupSchema = z.object({
  work: workSchema.nullable(),
  matched_records: z.number(),
  failures: z.array(z.object({
    provider: z.string(),
    reason: z.string(),
    detail: z.string()
  }))
});

export const bulkTranslateSchema = z.object({
  attempted: z.number(),
  translated: z.number(),
  skipped: z.number(),
  failed: z.number(),
  remaining: z.number(),
  errors: z.array(z.string())
});

export const providerListSchema = z.object({
  providers: z.array(z.object({
    id: z.string(),
    name: z.string(),
    query_modes: z.array(z.string()).or(z.set(z.string())),
    families: z.array(z.string()).or(z.set(z.string())),
    requirements: z.array(z.string()).or(z.set(z.string())),
    configured: z.boolean()
  }))
});

export const providerDiagnoseSchema = z.object({
  code: z.string(),
  proxy_configured: z.boolean(),
  retries: z.number(),
  diagnostics: z.array(z.object({
    provider: z.string(),
    status: z.string(),
    records: z.number(),
    accepted: z.number(),
    reason: z.string().nullable(),
    detail: z.string().nullable()
  }))
});

export const operationSchema = z.object({
  kind: z.string(),
  source: z.string().nullable(),
  destination: z.string(),
  conflict: z.boolean(),
  detail: z.string().nullable()
});
export const planSchema = z.object({
  asset_id: z.string(),
  token: z.string(),
  operations: z.array(operationSchema)
});
export const batchPlanSchema = z.object({
  token: z.string(),
  asset_count: z.number(),
  operation_count: z.number(),
  conflict_count: z.number(),
  samples: z.array(planSchema),
  truncated: z.boolean()
});
export const batchApplySchema = z.object({
  token: z.string(),
  attempted: z.number(),
  succeeded: z.number(),
  failed: z.number(),
  errors: z.array(z.string())
});

export const artworkDownloadSchema = z.object({
  work_id: z.string(),
  downloaded: z.number(),
  cached: z.number(),
  failed: z.number(),
  errors: z.array(z.string())
});

export const screenshotGenerateSchema = z.object({
  attempted: z.number(),
  generated: z.number(),
  skipped_strm: z.number(),
  skipped_cached: z.number(),
  skipped_untrusted: z.number(),
  failed: z.number(),
  errors: z.array(z.string())
});

export const sampleGenerateSchema = z.object({
  attempted: z.number(),
  enriched: z.number(),
  web_downloaded: z.number(),
  local_generated: z.number(),
  skipped_cached: z.number(),
  skipped_strm: z.number(),
  skipped_no_media: z.number(),
  failed: z.number(),
  errors: z.array(z.string())
});

export const workSampleGenerateSchema = z.object({
  work_id: z.string(),
  web_downloaded: z.number(),
  web_cached: z.number(),
  local_generated: z.number(),
  sample_count: z.number(),
  sample_urls: z.array(z.string()).optional().default([]),
  skipped_strm: z.boolean().optional().default(false),
  skipped_no_media: z.boolean().optional().default(false),
  errors: z.array(z.string()).optional().default([])
});

export const taskRunSchema = z.object({
  id: z.string(),
  kind: z.string(),
  scope: z.string(),
  status: z.string(),
  summary: z.record(z.string(), z.unknown()),
  error: z.string().nullable(),
  created_at: z.string(),
  finished_at: z.string().nullable()
});
export const taskRunsSchema = z.array(taskRunSchema);

export const scanSchema = z.object({
  discovered: z.number(),
  updated: z.number(),
  queued: z.number(),
  identified: z.number(),
  filtered: z.number(),
  skipped: z.number(),
  errors: z.array(z.string())
});

export const bulkIdentifySchema = z.object({
  queried_identities: z.number(),
  code_queries: z.number(),
  title_queries: z.number(),
  attempted_assets: z.number(),
  identified: z.number(),
  online_identified: z.number(),
  catalog_reused: z.number(),
  local_optimized: z.number(),
  unresolved: z.number(),
  provider_failures: z.number(),
  remaining_identities: z.number(),
  scope_skipped: z.number()
});

export const filterWordsSchema = z.object({
  words: z.array(z.string())
});

export const catalogImportResultSchema = z.object({
  dry_run: z.boolean(),
  bundle_kind: z.string(),
  actors_added: z.number(),
  actors_updated: z.number(),
  actors_unchanged: z.number(),
  actor_images_copied: z.number(),
  works_created: z.number(),
  works_updated: z.number(),
  works_posters: z.number(),
  works_actors_added: z.number(),
  artwork_copied: z.number(),
  formal_works_imported: z.number(),
  jav_actors_merged: z.number(),
  aliases_keys_added: z.number(),
  filter_words_added: z.number(),
  notes: z.array(z.string())
});

export const inboxBatchResultSchema = z.object({
  attempted: z.number(),
  succeeded: z.number(),
  skipped: z.number(),
  errors: z.array(z.string())
});

export const identifySchema = z.object({
  asset_id: z.string(),
  candidate_ids: z.array(z.string()),
  accepted_work_id: z.string().nullable(),
  failures: z.array(z.object({
    provider: z.string(),
    reason: z.string(),
    detail: z.string()
  }))
});

export type Library = z.infer<typeof librarySchema>;
export type Asset = z.infer<typeof assetInboxSchema>;
export type Candidate = z.infer<typeof candidateSchema>;
export type Work = z.infer<typeof workSchema>;
export type Collection = z.infer<typeof collectionSchema>;
export type CollectionSummary = z.infer<typeof collectionSummarySchema>;

export const javRankingSectionSchema = z.object({
  id: z.string(),
  title: z.string(),
  kind: z.string(),
  slug: z.string(),
  year: z.number().nullable().optional(),
  item_count: z.number().default(0),
  revision: z.string().nullable().optional(),
  fetched_at: z.number().nullable().optional()
});
export const javRankingSectionsSchema = z.object({
  sections: z.array(javRankingSectionSchema).default([]),
  index_revision: z.string().nullable().optional()
});
export const javRankingListItemSchema = z.object({
  position: z.number(),
  code: z.string().nullable().optional(),
  title: z.string(),
  video_id: z.number().nullable().optional(),
  score: z.number().nullable().optional(),
  name: z.string().nullable().optional(),
  actor_slug: z.string().nullable().optional(),
  url: z.string().nullable().optional(),
  thumb_url: z.string().nullable().optional(),
  release_date: z.string().nullable().optional(),
  state: z.string().nullable().optional(),
  work_id: z.string().nullable().optional(),
  appearances: z.number().nullable().optional()
});
export const javRankingListSchema = z.object({
  section: javRankingSectionSchema,
  items: z.array(javRankingListItemSchema).default([]),
  revision: z.string().nullable().optional(),
  source_format: z.string().nullable().optional(),
  canonical_url: z.string().nullable().optional()
});
export const javRankingSeedResultSchema = z.object({
  run_date: z.string(),
  dry_run: z.boolean(),
  limit: z.number(),
  revision: z.string().nullable().optional(),
  seeded_count: z.number(),
  skipped_count: z.number(),
  failure_count: z.number(),
  seeded: z.array(z.record(z.string(), z.unknown())).default([]),
  failures: z.array(z.record(z.string(), z.unknown())).default([]),
  run_log_path: z.string().nullable().optional()
});

export type JavRankingHonor = z.infer<typeof javRankingHonorSchema>;
export type JavRankingInfo = z.infer<typeof javRankingInfoSchema>;
export type ActorJavRankingInfo = z.infer<typeof actorJavRankingInfoSchema>;
export type JavRankingSection = z.infer<typeof javRankingSectionSchema>;
export type JavRankingSections = z.infer<typeof javRankingSectionsSchema>;
export type JavRankingListItem = z.infer<typeof javRankingListItemSchema>;
export type JavRankingList = z.infer<typeof javRankingListSchema>;
export type JavRankingSeedResult = z.infer<typeof javRankingSeedResultSchema>;
export type WorkDetail = z.infer<typeof workDetailSchema>;
export type WorkRelated = z.infer<typeof workRelatedSchema>;
export type InboxBatchResult = z.infer<typeof inboxBatchResultSchema>;
export type ActorProfile = z.infer<typeof actorProfileSchema>;
export type NonJavActor = z.infer<typeof nonJavActorSchema>;
export type IdentityAliases = z.infer<typeof identityAliasesSchema>;
export type FilterWords = z.infer<typeof filterWordsSchema>;
export type CatalogImportResult = z.infer<typeof catalogImportResultSchema>;
export type BatchPlan = z.infer<typeof batchPlanSchema>;
export type TaskRun = z.infer<typeof taskRunSchema>;


export const fieldPrioritySchema = z.object({
  priorities: z.record(z.string(), z.array(z.string()))
});
export type FieldPriority = z.infer<typeof fieldPrioritySchema>;

export const lexiconExportSchema = z.object({
  filter_words: z.array(z.string()),
  identity_aliases: z.record(z.string(), z.unknown()),
  field_priority: z.record(z.string(), z.array(z.string())),
  exported_at: z.string()
});

export const discoverItemSchema = z.object({
  provider: z.string(),
  external_id: z.string(),
  source_url: z.string(),
  code: z.string().nullable().optional(),
  title: z.string(),
  thumb_url: z.string().nullable().optional(),
  release_date: z.string().nullable().optional(),
  state: z.enum(["not_in_library", "catalog_only", "in_library"]),
  presence: libraryPresenceSchema.optional(),
  work_id: z.string().nullable().optional(),
  has_local_media: z.boolean().optional()
});
export const discoverPageSchema = z.object({
  provider: z.string(),
  list_name: z.string().nullable().optional(),
  query: z.string().nullable().optional(),
  page: z.number(),
  items: z.array(discoverItemSchema)
});
export const providerSearchHitSchema = z.object({
  provider: z.string(),
  item: discoverItemSchema,
  magnets: z.array(magnetLinkSchema),
  magnets_error: z.string().nullable().optional()
});
export const multiSiteSearchSchema = z.object({
  query: z.string(),
  code: z.string().nullable(),
  hits: z.array(providerSearchHitSchema),
  failures: z.array(z.string())
});
export const discoverSeedSchema = z.object({
  work_id: z.string(),
  created: z.boolean(),
  title: z.string(),
  primary_code: z.string().nullable(),
  note: z.string()
});
export type DiscoverItem = z.infer<typeof discoverItemSchema>;
export type MagnetLink = z.infer<typeof magnetLinkSchema>;
export type WorkMagnet = z.infer<typeof workMagnetSchema>;
export type MultiSiteSearch = z.infer<typeof multiSiteSearchSchema>;


export const actorTagStateSchema = z.object({
  favorite: z.boolean().default(false),
  subscribe: z.boolean().default(false),
  blacklist: z.boolean().default(false)
});
export const actorSubscriptionSchema = z.object({
  actor_key: z.string(),
  actor_name: z.string(),
  start_date: z.string(),
  max_cast: z.number(),
  enabled: z.boolean(),
  notes: z.string().nullable().optional(),
  created_at: z.string(),
  updated_at: z.string()
});
export const subscriptionQueueItemSchema = z.object({
  id: z.string(),
  actor_key: z.string(),
  actor_name: z.string(),
  work_id: z.string().nullable().optional(),
  code: z.string().nullable().optional(),
  title: z.string(),
  release_date: z.string().nullable().optional(),
  cast_count: z.number().default(0),
  status: z.string(),
  created_at: z.string()
});
export const libraryPrefsSchema = z.object({
  want_list: z.array(z.string()).default([]),
  actor_tags: z.record(z.string(), actorTagStateSchema).default({}),
  subscriptions: z.array(actorSubscriptionSchema).default([]),
  queue: z.array(subscriptionQueueItemSchema).default([])
});
export const subscriptionScanSchema = z.object({
  scanned_subscriptions: z.number(),
  queued: z.number(),
  skipped: z.number(),
  notes: z.array(z.string()).default([])
});
export const mediaServerSettingsSchema = z.object({
  enabled: z.boolean(),
  kind: z.string(),
  base_url: z.string().nullable(),
  api_key: z.string().nullable(),
  verify_nfo_fields: z.boolean(),
  deep_link_template: z.string().nullable().optional(),
  notify_debounce_seconds: z.number().optional().default(5)
});
export const panStatusSchema = z.object({
  provider: z.string(),
  backend: z.string().optional(),
  offline_target: z.string().nullable().optional(),
  offline_ready: z.boolean().optional(),
  configured: z.boolean(),
  available: z.boolean(),
  reason: z.string(),
  connected: z.boolean().optional(),
  client_id: z.string().optional(),
  offline_directory_id: z.string().nullable().optional(),
  strm_enabled: z.boolean().optional(),
  strm_output_root: z.string().nullable().optional(),
  strm_url_prefix: z.string().optional(),
  needs_relogin: z.boolean().optional(),
  auth_rejected_at: z.string().nullable().optional(),
  account: z.object({
    user_id: z.string().nullable().optional(),
    user_name: z.string().nullable().optional(),
    expires_at: z.string().nullable().optional()
  }).nullable().optional()
});
export const panLoginSchema = z.object({
  id: z.string(),
  qr_code: z.string()
});
export const panLoginStatusSchema = z.object({
  state: z.string(),
  error: z.string().nullable().optional()
});
export const panSettingsSchema = z.object({
  offline_directory_id: z.string().nullable(),
  strm_enabled: z.boolean(),
  strm_output_root: z.string().nullable(),
  strm_url_prefix: z.string(),
  strm_mode: z.enum(["openlist", "relay"]).catch("openlist").default("openlist"),
  strm_public_base_url: z.string().nullable().optional().default(null),
  strm_token_set: z.boolean().optional().default(false),
  strm_user_agent: z.string().nullable().optional().default(null),
  strm_emby_root: z.string().nullable().optional().default(null),
  strm_layout_template: z.string().optional().default("{studio}/{code}"),
  strm_reconcile_interval_hours: z.number().optional().default(24),
  use_proxy: z.boolean(),
  subscription_auto_offline: z.boolean().default(true),
  auto_switch: z.boolean().default(true),
  client_id: z.string(),
  client_secret_set: z.boolean(),
  pan_backend: z.enum(["115_open", "openlist"]).catch("115_open").default("115_open"),
  openlist_base_url: z.string().nullable().optional().default(null),
  openlist_strm_base_url: z.string().nullable().optional().default(null),
  openlist_offline_path: z.string().nullable().optional().default(null),
  openlist_offline_tool: z.string().optional().default("115 Cloud"),
  openlist_delete_policy: z.string().optional().default("delete_on_upload_succeed"),
  openlist_strm_sign: z.boolean().optional().default(false),
  openlist_username: z.string().nullable().optional().default(null),
  openlist_token_set: z.boolean().optional().default(false),
  openlist_password_set: z.boolean().optional().default(false),
  strm_config_errors: z.array(z.string()).optional().default([])
});
export const openListTestSchema = z.object({
  ok: z.boolean(),
  base_url: z.string().nullable().optional(),
  user: z.string().nullable().optional(),
  base_path: z.string().nullable().optional(),
  permission: z.number().nullable().optional(),
  target_path: z.string().nullable().optional(),
  target_ok: z.boolean().nullable().optional(),
  target_entries: z.number().nullable().optional(),
  target_writable: z.boolean().nullable().optional(),
  tool: z.string().nullable().optional(),
  tools: z.array(z.string()).nullable().optional(),
  tool_available: z.boolean().nullable().optional(),
  detail: z.string().nullable().optional()
});
export type OpenListTest = z.infer<typeof openListTestSchema>;
export const openListFilesSchema = z.object({
  path: z.string(),
  page: z.number(),
  total: z.number(),
  items: z.array(z.object({
    name: z.string(),
    path: z.string(),
    is_directory: z.boolean(),
    size: z.number().nullable().optional()
  }))
});
export const panOfflineTaskSchema = z.object({
  id: z.string(),
  work_id: z.string(),
  magnet_id: z.string().nullable().optional(),
  info_hash: z.string(),
  url: z.string().nullable().optional(),
  directory_id: z.string(),
  status: z.string(),
  progress: z.number(),
  file_id: z.string().nullable().optional(),
  remote_name: z.string().nullable().optional(),
  remote_path: z.string().nullable().optional(),
  strm_path: z.string().nullable().optional(),
  error: z.string().nullable().optional(),
  backend: z.string().nullable().optional(),
  remote_task_id: z.string().nullable().optional(),
  created_at: z.string(),
  updated_at: z.string(),
  download_state: z.string().nullable().optional(),
  attempt_count: z.number().nullable().optional(),
  switch_reason: z.string().nullable().optional(),
  can_cancel: z.boolean().nullable().optional(),
  can_switch: z.boolean().nullable().optional()
});
export const panFilesSchema = z.object({
  directory_id: z.string(),
  page: z.number(),
  limit: z.number(),
  total: z.number(),
  items: z.array(z.object({
    id: z.string(),
    name: z.string(),
    is_directory: z.boolean(),
    size: z.number().nullable().optional(),
    pick_code: z.unknown().optional(),
    parent_id: z.string().nullable().optional()
  })),
  path: z.array(z.unknown()).optional()
});
export type LibraryPrefs = z.infer<typeof libraryPrefsSchema>;
export type ActorSubscription = z.infer<typeof actorSubscriptionSchema>;
export type SubscriptionQueueItem = z.infer<typeof subscriptionQueueItemSchema>;
export type MediaServerSettings = z.infer<typeof mediaServerSettingsSchema>;
export type PanStatus = z.infer<typeof panStatusSchema>;
export const subscriptionWatchStatusSchema = z.object({
  enabled: z.boolean(),
  last_check_at: z.string().nullable(),
  last_targets: z.number(),
  last_refreshed: z.number(),
  last_submitted: z.number(),
  last_skipped_pan: z.number(),
  last_errors: z.array(z.string()),
  last_hunting: z.number().optional().default(0),
  last_queued: z.number().optional().default(0),
  last_due: z.number().optional().default(0),
  batch_cursor: z.number().optional().default(0),
  batch_total: z.number().optional().default(0),
  draining: z.boolean().optional().default(false)
});
export type SubscriptionWatchStatus = z.infer<typeof subscriptionWatchStatusSchema>;
export type PanSettings = z.infer<typeof panSettingsSchema>;
export type PanOfflineTask = z.infer<typeof panOfflineTaskSchema>;
export const panPipelineSchema = z.object({
  backend: z.string().optional(),
  connected: z.boolean().optional(),
  reason: z.string().nullable().optional(),
  flow: z.array(z.string()).optional().default([]),
  stages: z.object({
    offline: z.object({
      backend: z.string().optional(),
      connected: z.boolean().optional(),
      offline_ready: z.boolean().optional(),
      target: z.string().nullable().optional(),
      counts: z.object({
        running: z.number(),
        done: z.number(),
        failed: z.number(),
        failed_without_export: z.number().optional(),
        other: z.number().optional().default(0)
      }),
      auto_export_on_complete: z.boolean().optional(),
      recent: z.array(z.record(z.string(), z.unknown())).optional().default([])
    }).passthrough(),
    strm: z.object({
      enabled: z.boolean(),
      mode: z.string().optional(),
      output_root: z.string().nullable().optional(),
      layout_template: z.string().optional(),
      config_errors: z.array(z.string()).optional().default([]),
      export_dirs: z.number().optional().default(0),
      with_strm: z.number().optional().default(0),
      orphan_strm_files: z.number().optional().default(0),
      truncated: z.boolean().optional(),
      directory_limit: z.number().optional(),
      maintenance_running: z.string().nullable().optional(),
      last_reconcile_at: z.string().nullable().optional(),
      last_reconcile: z.object({ deferred: z.number().optional() }).passthrough().optional().nullable(),
      last_rewrite_at: z.string().nullable().optional(),
      last_rematerialize_at: z.string().nullable().optional()
    }).passthrough(),
    nfo: z.object({
      with_nfo: z.number().optional().default(0),
      missing_nfo: z.number().optional().default(0),
      note: z.string().optional()
    }).passthrough(),
    emby: z.object({
      notify_enabled: z.boolean().optional(),
      ready: z.boolean().optional(),
      kind: z.string().optional(),
      base_url_set: z.boolean().optional(),
      api_key_set: z.boolean().optional(),
      strm_emby_root: z.string().nullable().optional(),
      pending: z.number().optional().default(0),
      needs: z.array(z.string()).optional().default([]),
      last: z.object({
        attempted: z.boolean(),
        ok: z.boolean(),
        sent: z.number(),
        detail: z.string()
      }).nullable().optional()
    }).passthrough()
  }).passthrough(),
  playback: z.object({
    mode: z.string().optional(),
    notes: z.array(z.string()).optional().default([])
  }).passthrough().optional(),
  subscription_watch: z.record(z.string(), z.unknown()).nullable().optional()
}).passthrough();
export type PanPipeline = z.infer<typeof panPipelineSchema>;
