import { api, type ChannelCard } from "../api";
import { queryCatalog, type CatalogPage } from "./catalogQuery";
import type { SwipeFilter } from "../views/SwipeSources";

export type LibraryItem = {
  work: true; site: "library"; siteName: string; id: string; title: string; cover?: string;
  duration?: number; views?: never;
};
export type FeedItem = LibraryItem | ChannelCard;
type OnlinePage = Awaited<ReturnType<typeof api.swipeFeed>>;
// undefined starts a lane; null permanently exhausts it for this sequence.
export type MixedCursor = { library?: string | null; online?: string | null; sites?: string[] };

async function onlinePage(options: SwipeFilter, cursor: MixedCursor, signal: AbortSignal) {
  if (cursor.online === null) return;
  let sites = cursor.sites ?? options.sites;
  if (!sites.length) {
    const directory = await api.swipeSites(signal);
    sites = directory.sites.filter(s => options.query ? s.capabilities.includes("search")
      : s.capabilities.some(c => c === "home" || c === "feed")).map(s => s.id);
    if (!sites.length) return;
    if (sites.length > 512) throw new Error("请用选源缩小在线范围");
  }
  const page = await api.swipeFeed({ ...options, sites, cursor: cursor.online, limit: 6 }, signal);
  return { sites, page };
}

// Neither the catalog cursor nor a work's identity is ever posted to an online site.
export async function mixedFeed(options: SwipeFilter, seed: number, cursor: MixedCursor, signal: AbortSignal) {
  const [library, online] = await Promise.allSettled([
    cursor.library === null ? undefined : queryCatalog<CatalogPage>("works/query", {
      status: "files", sort: "swipe", seed, q: options.query, cursor: cursor.library, limit: 6,
    }, signal),
    onlinePage(options, cursor, signal),
  ]);
  signal.throwIfAborted();
  const local = library.status === "fulfilled" ? library.value : undefined;
  const remote = online.status === "fulfilled" ? online.value : undefined;
  if (!remote && library.status === "rejected") throw library.reason;
  if (!local && online.status === "rejected") throw online.reason;
  const failures = [...(remote?.page.failures ?? [])];
  if (library.status === "rejected") failures.push("片库");
  if (online.status === "rejected") failures.push("在线站点");
  const next: MixedCursor = {
    sites: remote?.sites,
    library: local?.next_cursor ?? null,
    online: remote?.page.nextCursor ?? null,
  };
  const works = local?.items ?? [];
  const cards: OnlinePage["items"] = remote?.page.items ?? [];
  const items: FeedItem[] = [];
  for (let i = 0; i < Math.max(works.length, cards.length); i++) {
    const work = works[i];
    if (work) items.push({
      work: true, site: "library", siteName: "本库", id: work.id, title: work.title || work.code || work.id,
      cover: work.poster || undefined, duration: work.duration_ms ? Math.floor(work.duration_ms / 1000) : undefined,
    });
    const card = cards[i];
    if (card) items.push(card);
  }
  const nextCursor = next.library || next.online || null;
  return { items, failures, next, nextCursor, hasMore: Boolean(nextCursor) };
}
