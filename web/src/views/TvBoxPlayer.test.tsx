import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { PlayerSource } from "../components/InAppPlayer";
import { memoryStorage } from "../test/storage";
import { TvBoxPlayer } from "./TvBoxPlayer";
import type { TvBoxEpisode } from "./tvboxApi";

const first = { id: "one", line: "A", title: "第一集" };
const second = { id: "two", line: "A", title: "第二集" };
const other = { id: "three", line: "B", title: "特辑" };
const third = { id: "last", line: "A", title: "第三集" };
const episodes = [first, second, third, other];
const sources = (ep: TvBoxEpisode): PlayerSource[] => [
  { url: "/" + ep.id + ".mp4", label: ep.title, version_id: ep.id, kind: "vod", skip_proxy: true },
];
let container: HTMLDivElement;
let root: Root;
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("localStorage", memoryStorage());
  vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
  vi.spyOn(HTMLMediaElement.prototype, "pause").mockImplementation(() => undefined);
  vi.spyOn(HTMLMediaElement.prototype, "load").mockImplementation(() => undefined);
  container = document.createElement("div");
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function render(resolve = async (ep: TvBoxEpisode, _signal: AbortSignal) => sources(ep)) {
  await act(async () => root.render(<TvBoxPlayer episodes={episodes} title="示例" poster={null}
    playbackKey="work:demo" loading={false} retry={vi.fn()} onBack={vi.fn()} resolve={resolve} />));
}
async function click(text: string) {
  const button = [...container.querySelectorAll("button")].find(item => item.textContent === text);
  expect(button).toBeDefined();
  await act(async () => button!.click());
}

it("continues the episode from the library without leaking progress to the previous episode", async () => {
  localStorage.setItem("shadow-mdc:playback:v1", JSON.stringify([
    { key: "work:demo:version:two", seconds: 75, updatedAt: Date.now() },
  ]));
  await render();
  await click("继续播放");
  const video = container.querySelector("video")!;
  expect(video.getAttribute("src")).toBe("/two.mp4");
  Object.defineProperty(video, "duration", { value: 300 });
  await act(async () => video.dispatchEvent(new Event("loadedmetadata")));
  expect(video.currentTime).toBe(75);
  await click("上一集");
  const previous = container.querySelector("video")!;
  Object.defineProperty(previous, "duration", { value: 300 });
  await act(async () => previous.dispatchEvent(new Event("loadedmetadata")));
  expect(previous.currentTime).toBe(0);
});

it.each([[-100, "two"], [100, "one"]] as const)("compares the TV shelf start time with swipe progress (%i ms)", async (offset, id) => {
  const now = Date.now() - 1000;
  localStorage.setItem("shadow-mdc:playback:v1", JSON.stringify([
    { key: "work:demo:version:two", seconds: 75, updatedAt: now },
  ]));
  await act(async () => root.render(<TvBoxPlayer episodes={episodes} title="示例" poster={null}
    playbackKey="work:demo" savedId={first.id} savedAt={now + offset} loading={false}
    retry={vi.fn()} onBack={vi.fn()} resolve={async ep => sources(ep)} />));
  await click("继续播放");
  expect(container.querySelector("video")?.getAttribute("src")).toBe(`/${id}.mp4`);
});

it("ignores a late result after switching to a line with different episodes", async () => {
  let finish!: () => void;
  await render(ep => new Promise(resolve => { finish = () => resolve(sources(ep)); }));
  await click("第一集");
  const select = container.querySelector("select")!;
  await act(async () => {
    select.value = "B";
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await act(async () => finish());
  expect(container.querySelector("video")).toBeNull();
  expect(container.querySelector("button:disabled")).toBeNull();
});

it("does not let automatic advance cancel a manual selection", async () => {
  let finish!: () => void;
  const resolve = vi.fn(async (ep: TvBoxEpisode) => {
    if (ep === third) await new Promise<void>(done => { finish = done; });
    return sources(ep);
  });
  await render(resolve);
  await click("第一集");
  await click("第三集");
  await act(async () => container.querySelector("video")!.dispatchEvent(new Event("ended")));
  expect(resolve).toHaveBeenCalledTimes(2);
  await act(async () => finish());
  expect(container.querySelector("video")?.getAttribute("src")).toBe("/last.mp4");
});
