import { httpDetail } from "./httpError";
import { appUrl } from "../api";

type CatalogRead = "works/query" | "facets" | "metadata-gaps" | "works/resolve-codes";
export type CatalogCard = {
  id: string;
  title: string;
  code: string | null;
  year: number | null;
  duration_ms: number | null;
  actors: string[];
  tags: string[];
  poster: string;
  studio: string | null;
  category: string;
  release_date: string | null;
  has_local_media: boolean;
  rating_value: number | null;
  rating_max: number | null;
  javranking_rank: number | null;
  javranking_score: number | null;
  has_strm?: boolean;
};
export type CatalogPage = { items: CatalogCard[]; next_cursor: string | null; total: number };

export class InvalidCatalogCursor extends Error {}

/** Catalog searches use POST for their payload but must not invalidate active readers. */
export async function queryCatalog<T>(path: CatalogRead, body: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch(appUrl("/api/catalog/" + path)!, {
    method: "POST",
    signal,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    if (path === "works/query" && response.status === 400 && error?.detail === "invalid catalog cursor") {
      throw new InvalidCatalogCursor("分页已失效，筛选条件已保留。");
    }
    throw new Error(httpDetail(error, "读取失败（" + response.status + "）"));
  }
  return response.json() as Promise<T>;
}

/** Retain the first position of each work, with the newest card when pages overlap. */
export function appendCatalogItems<T extends { id: string }>(current: T[], added: T[]): T[] {
  const items = new Map<string, T>();
  for (const item of current) items.set(item.id, item);
  for (const item of added) items.set(item.id, item);
  return Array.from(items.values());
}
