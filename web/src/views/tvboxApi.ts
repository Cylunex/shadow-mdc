import { httpDetail } from "../lib/httpError";
import { appUrl } from "../api";

export type TvBoxSite = {
  id: string;
  name: string;
  enabled: boolean;
  failure: string | null;
  searchable?: boolean;
  withdrawn?: boolean;
  stale?: boolean;
  stages?: { name: string; state: "pending" | "passed" | "failed"; attempts: number; note: string }[];
  hidden?: boolean;
  pinned?: boolean;
  active_revision: string | null;
  previous_revision: string | null;
  priority: number;
};
export type TvBoxCard = {
  site_id: string;
  id: string;
  title: string;
  image: boolean;
  overview: string;
  year?: string;
  remarks?: string;
  actors?: string;
  director?: string;
  tags?: string;
};
export type TvBoxEpisode = {
  id: string;
  title: string;
  line: string;
  season?: number | null;
  number?: number | null;
  playlist_id?: string | null;
  ambiguous_line?: boolean;
  truncated_line?: boolean;
};
export type TvBoxPolicy = "auto" | "prefer" | "locked";
export type TvBoxPlayback = {
  url: string;
  mime_type: string;
  chosen?: TvBoxEpisode;
  requested_episode_id?: string;
  actual_source_id?: string;
  fallback_reason?: string | null;
  attempt_id?: string;
};
export type TvBoxDetail = TvBoxCard & { episodes: TvBoxEpisode[]; truncated?: boolean };
export type TvBoxGroup = { id: string; name: string; site_ids: string[] };
export type TvBoxRetry = { site_id: string; name: string; token: string };
export type TvBoxSearchSite = {
  site_id: string;
  name: string;
  state: "pending" | "complete" | "failed";
  count: number;
  reason: string;
};
export type TvBoxPage = {
  items: TvBoxCard[];
  next_page: number | null;
  failures: string[];
  retries?: TvBoxRetry[];
  sources?: TvBoxSearchSite[];
};
export type TvBoxJob = {
  id: string;
  result: {
    sites: TvBoxSite[];
    skipped: number;
    warnings: string[];
    status?: string;
    discovered?: number;
    withdrawn?: string[];
    retained_shared?: string[];
    migrated?: Record<string, number>;
  } | null;
};

async function tvboxFetch(path: string, method: string, body?: unknown, signal?: AbortSignal) {
  const response = await fetch(appUrl(`/api/tvbox${path}`)!, {
    method,
    signal,
    headers: body && !(body instanceof FormData) ? { "Content-Type": "application/json" } : undefined,
    body: body instanceof FormData ? body : body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    throw new Error(httpDetail(payload, `请求失败（${response.status}）`));
  }
  return response;
}

export async function tvboxRequest<T>(
  path: string,
  method = "GET",
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const response = await tvboxFetch(path, method, body, signal);
  return response.status === 204 ? (undefined as T) : (response.json() as Promise<T>);
}

export function mergeSearchPage(previous: TvBoxPage, update: TvBoxPage): TvBoxPage {
  const sources = new Map(previous.sources?.map((row) => [row.site_id, row]));
  for (const row of update.sources ?? []) sources.set(row.site_id, row);
  const retries = new Map(previous.retries?.map((row) => [row.site_id, row]));
  for (const row of update.sources ?? []) retries.delete(row.site_id);
  for (const retry of update.retries ?? []) retries.set(retry.site_id, retry);
  return {
    items: previous.items.concat(update.items),
    next_page: previous.next_page ?? update.next_page,
    sources: [...sources.values()],
    retries: [...retries.values()],
    failures: [...retries.values()].map((row) => row.name),
  };
}

export async function tvboxSearch(
  params: URLSearchParams,
  signal: AbortSignal,
  publish: (page: TvBoxPage) => void,
): Promise<TvBoxPage> {
  params.set("progressive", "true");
  const response = await tvboxFetch(`/search?${params}`, "GET", undefined, signal);
  if (!response.body || !response.headers.get("content-type")?.includes("application/x-ndjson")) {
    return response.json() as Promise<TvBoxPage>;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let tail = "";
  let page: TvBoxPage | undefined;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (signal.aborted) throw new DOMException("搜索已取消", "AbortError");
      const chunks = (tail + decoder.decode(value, { stream: !done })).split("\n");
      tail = done ? "" : (chunks.pop() ?? "");
      let changed = false;
      for (const line of chunks) {
        if (!line.trim()) continue;
        const update = JSON.parse(line) as TvBoxPage;
        page = page ? mergeSearchPage(page, update) : update;
        changed = true;
      }
      if (page && changed) publish(page);
      if (done) break;
    }
    if (!page || page.sources?.some((row) => row.state === "pending")) {
      throw new Error("搜索连接已中断，部分站点尚未返回");
    }
    return page;
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}

export function tvboxItemPath(card: TvBoxCard): string {
  return `/sites/${card.site_id}/items/${card.id}`;
}

export function tvboxCardKey(card: TvBoxCard): string {
  return `${card.site_id}:${card.id}`;
}
