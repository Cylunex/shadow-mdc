import { z } from "zod";

export const indexStateSchema = z.object({
  work_ids: z.array(z.string()),
  partial_ids: z.array(z.string()),
  trigram: z.boolean(),
  index_bytes: z.number().default(0),
  media_seconds: z.number().nullish(),
  read_bytes_per_hour: z.number().nullish(),
  index_bytes_per_hour: z.number().nullish(),
  max_works: z.number(),
  max_batch: z.number(),
});

export const indexUpdateSchema = z.object({
  state: indexStateSchema,
  updated: z.number(),
  skipped: z.number(),
  frames: z.number(),
  cues: z.number(),
  read_bytes: z.number().optional(),
  elapsed_ms: z.number().optional(),
});

export const sceneHitSchema = z.object({
  kind: z.enum(["title", "code", "actor", "source", "plot", "subtitle", "frame"]),
  label: z.string(),
  excerpt: z.string(),
  asset_id: z.string().nullish(),
  version_id: z.string().nullish(),
  content_revision: z.string().nullish(),
  track_id: z.string().nullish(),
  track_revision: z.string().nullish(),
  start_ms: z.number().int().nonnegative().nullish(),
  end_ms: z.number().int().positive().nullish(),
  sample_url: z.string().nullish(),
  frame_key: z.string().nullish(),
  origin_key: z.string().nullish(),
});

const sceneWorkSchema = z.object({
  work_id: z.string(),
  title: z.string(),
  code: z.string().nullish(),
  hits: z.array(sceneHitSchema),
  text_rank: z.number().nullish(),
  image_rank: z.number().nullish(),
  reference: z.object({ frame_key: z.string(), sample_url: z.string() }).nullish(),
});

export const scenePageSchema = z.object({
  items: z.array(sceneWorkSchema),
  needs_refresh: z.boolean(),
  compared: z.boolean().optional(),
  elapsed_ms: z.number().optional(),
});

export type IndexState = z.infer<typeof indexStateSchema>;
export type SceneWork = z.infer<typeof sceneWorkSchema>;
export type SceneHit = z.infer<typeof sceneHitSchema>;
export type ScenePage = z.infer<typeof scenePageSchema>;
export type SceneQuery = { q: string; frame_key?: string; image_base64?: string };
export type ScenePoint = { work_id: string; origin_key: string; start_ms: number; end_ms?: number | null };

export async function imagePayload(file: File): Promise<string> {
  if (file.size > 3 * 1024 * 1024 || !["image/jpeg", "image/png", "image/webp"].includes(file.type)) {
    throw new Error("请选用不超过 3 MiB 的 JPEG、PNG 或 WebP 参考图");
  }
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("无法读取所选图片"));
    reader.onload = () => {
      const encoded = typeof reader.result === "string" && reader.result.split(",")[1];
      if (encoded) resolve(encoded);
      else reject(new Error("参考图为空"));
    };
    reader.readAsDataURL(file);
  });
}
