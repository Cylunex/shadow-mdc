import { appUrl } from "../api";

/** Resolve a list/detail media path; null when empty. */
export function mediaUrl(path: string | null | undefined): string | null {
  if (!path) return null;
  return appUrl(path);
}
