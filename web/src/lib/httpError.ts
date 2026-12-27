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

export async function responseError(response: Response): Promise<Error> {
  const text = (await response.text()).trim();
  const fallback = `HTTP ${response.status}`;
  if (text.startsWith("{") || text.startsWith("[")) {
    try {
      return new Error(httpDetail(JSON.parse(text), fallback));
    } catch {
      return new Error(fallback);
    }
  }
  return new Error(text && !text.startsWith("<") ? text : fallback);
}
