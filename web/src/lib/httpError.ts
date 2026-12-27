/** FastAPI returns a string for business errors and an array for request validation.
 * Never include the original input or validation context, which can contain credentials.
 */
export function httpDetail(payload: unknown, fallback: string): string {
  if (typeof payload !== "object" || payload === null || !("detail" in payload)) return fallback;
  const { detail } = payload;
  if (typeof detail === "string" && detail.trim()) return detail.trim();
  if (!Array.isArray(detail)) return fallback;
  const messages: string[] = [];
  for (const issue of detail) {
    if (typeof issue?.msg !== "string") continue;
    const path = Array.isArray(issue.loc) ? issue.loc.slice(1).join(".") : "";
    messages.push(path ? `${path} · ${issue.msg}` : issue.msg);
    if (messages.length === 3) break;
  }
  return messages.join("，") || fallback;
}

export class ExternalPlaybackError extends Error {
  constructor(readonly page: string) {
    super("该来源只支持在原站观看，可打开原站或滑到下一条");
  }
}

export async function responseError(response: Response): Promise<Error> {
  const text = (await response.text()).trim();
  const fallback = `HTTP ${response.status}`;
  if (text.startsWith("{") || text.startsWith("[")) {
    try {
      const payload = JSON.parse(text);
      if (
        response.status === 422 &&
        payload?.detail?.code === "external_playback" &&
        typeof payload.detail.page === "string"
      ) {
        const page = new URL(payload.detail.page);
        if (page.protocol === "https:" && !page.username && !page.password && !page.search && !page.hash) {
          return new ExternalPlaybackError(page.href);
        }
      }
      return new Error(httpDetail(payload, fallback));
    } catch {
      return new Error(fallback);
    }
  }
  return new Error(text && !text.startsWith("<") ? text : fallback);
}
