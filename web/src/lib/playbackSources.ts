import { z } from "zod";

const subtitleSchema = z.object({
  track_id: z.string().nullish(),
  url: z.string(),
  label: z.string(),
  language: z.string().nullish(),
  default: z.boolean().optional(),
  forced: z.boolean().optional(),
  hearing_impaired: z.boolean().optional(),
});

export const playSourceSchema = z.object({
  kind: z.string(),
  label: z.string(),
  url: z.string(),
  playable_in_app: z.boolean().optional(),
  app_scheme: z.string().nullish(),
  item_id: z.string().nullish(),
  provider: z.string().nullish(),
  note: z.string().nullish(),
  probe_ok: z.boolean().nullish(),
  probe_reason: z.string().nullish(),
  mime_type: z.string().nullish(),
  subtitle_url: z.string().nullish(),
  subtitles: z.array(subtitleSchema).optional(),
  version_id: z.string().nullish(),
  source_id: z.string().nullish(),
});

export type Subtitle = z.infer<typeof subtitleSchema>;
export type PlaySource = z.infer<typeof playSourceSchema>;

export function channelPlaybackKey(item: { site: string; id: string | number }): string {
  return item.site === "queue" ? `work:${item.id}` : `${item.site}:${item.id}`;
}

export function channelVersionId(site: string, ep: { id: string; playlistId?: string | null }): string {
  return site === "queue" || site.startsWith("tvbox:") ? ep.id : JSON.stringify([ep.playlistId, ep.id]);
}

export function orderedSources(result: {
  sources: PlaySource[];
  preferred?: PlaySource | null;
  chosen?: PlaySource | null;
}) {
  const list = [...result.sources];
  const preferred = result.chosen ?? result.preferred;
  if (preferred) {
    const index = list.findIndex(
      (item) =>
        item.url === preferred.url && (!preferred.version_id || item.version_id === preferred.version_id),
    );
    if (index > 0) list.unshift(list.splice(index, 1)[0]!);
  }
  return list;
}
