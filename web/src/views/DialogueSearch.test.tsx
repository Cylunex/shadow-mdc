import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { api } from "../api";
import { DialogueSearch } from "./DialogueSearch";

vi.mock("../api", () => ({ api: { searchDialogue: vi.fn() } }));

it("discards stale dialogue results and plays the selected opening line on its own cut", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const container = document.createElement("div");
  const root = createRoot(container);
  const play = vi.fn();
  const hit = {
    asset_id: "a",
    version_id: "cut",
    content_revision: "r1",
    track_id: "zh",
    track_revision: "t1",
    start_ms: 0,
    end_ms: 1100,
    excerpt: "末班车",
    label: "clip.zh.srt",
  };
  const search = vi.mocked(api.searchDialogue);
  let finish!: (page: Awaited<ReturnType<typeof api.searchDialogue>>) => void;
  search
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    )
    .mockResolvedValueOnce({ partial: false, hits: [hit] });
  try {
    await act(async () => root.render(<DialogueSearch workId="w" playerBusy={false} play={play} />));
    const input = container.querySelector("input")!;
    const submit = async (query: string) => {
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, query);
        input.dispatchEvent(new Event("input", { bubbles: true }));
      });
      await act(async () =>
        container
          .querySelector("form")!
          .dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })),
      );
    };
    await submit("旧请求");
    await submit("末班车");
    expect(search.mock.calls[0]![2]?.aborted).toBe(true);
    await act(async () => finish({ partial: false, hits: [{ ...hit, excerpt: "旧结果" }] }));
    expect(container.textContent).not.toContain("旧结果");
    expect(container.textContent).toContain("末班车");
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="button"]')!.click());
    expect(play).toHaveBeenCalledWith(expect.objectContaining({ version_id: "cut", timestamp_seconds: 0 }));
  } finally {
    await act(async () => root.unmount());
    vi.unstubAllGlobals();
  }
});
