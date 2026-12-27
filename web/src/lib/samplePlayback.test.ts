import { describe, expect, it } from "vitest";
import { samplePreviewSchema } from "../model";
import { canPlaySample, sampleGallery, sampleSource } from "./samplePlayback";

describe("local preview playback", () => {
  const sample = samplePreviewSchema.parse({
    url: "/samples/1",
    timestamp_seconds: 0,
    asset_id: "a",
    version_id: "cut-a",
    content_revision: "r1",
  });
  const source = {
    kind: "local",
    label: "A",
    url: "/local/a",
    source_id: "a",
    version_id: "cut-a",
    playable_in_app: true,
  };

  it("uses structured previews as a unit and never infers a time for legacy URLs", () => {
    const fallback = sampleGallery({ sample_urls: ["/legacy"] });
    expect(fallback).toEqual([{ url: "/legacy" }]);
    expect(canPlaySample(fallback[0]!)).toBe(false);
    expect(sampleGallery({ sample_urls: ["/legacy"], sample_previews: [sample] })).toEqual([sample]);
    expect(canPlaySample({ ...sample, content_revision: null })).toBe(false);
    expect(canPlaySample(sample)).toBe(true);
  });

  it("chooses only the exact local cut with the captured revision, retaining subtitles", () => {
    const wrong = [
      { ...source, kind: "vod" },
      { ...source, version_id: "b" },
      { ...source, source_id: "b" },
      { ...source, playable_in_app: false },
    ];
    expect(sampleSource(sample, wrong)).toBeUndefined();
    expect(sampleSource(sample, [...wrong, { ...source, subtitle_url: "/sub" }])).toMatchObject({
      url: "/local/a?revision=r1",
      subtitle_url: "/sub",
    });
  });

  it("requires the searched track and pins both revisions even at the opening cue", () => {
    const hit = { ...sample, track_id: "zh", track_revision: "r2" };
    const tracks = ["en", "zh"].map((label) => ({ label, url: "/subtitle.vtt?track=" + label }));
    expect(sampleSource(hit, [source])).toBeUndefined();
    const selected = sampleSource(hit, [{ ...source, subtitles: tracks }]);
    expect(selected?.url).toBe("/local/a?revision=r1&track_revision=r2&track=zh");
    expect(selected?.subtitles).toEqual([
      {
        label: "zh",
        default: true,
        url: "/subtitle.vtt?track=zh&revision=r1&track_revision=r2",
      },
    ]);
  });
});
