import type { SamplePreview, WorkDetail } from "../model";
import type { PlaySource } from "./playbackSources";

export function sampleGallery(work: Pick<WorkDetail, "sample_urls" | "sample_previews">): SamplePreview[] {
  return work.sample_previews ?? work.sample_urls.map((url) => ({ url }));
}

export type LocalTarget = Omit<SamplePreview, "url"> & { track_id?: string; track_revision?: string };

export function canPlaySample(sample: LocalTarget): boolean {
  return Boolean(
    sample.asset_id &&
    sample.version_id &&
    sample.content_revision &&
    sample.timestamp_seconds != null &&
    Number.isFinite(sample.timestamp_seconds) &&
    sample.timestamp_seconds >= 0,
  );
}

/** Recheck the local cut at playback. The file route also verifies its revision on every range read. */
export function sampleSource(sample: LocalTarget, sources: PlaySource[]): PlaySource | undefined {
  if (!canPlaySample(sample) || !sample.content_revision) return;
  const match = sources.find(
    (source) =>
      source.kind === "local" &&
      source.playable_in_app &&
      source.source_id === sample.asset_id &&
      source.version_id === sample.version_id,
  );
  if (!match) return;
  const query = new URLSearchParams({ revision: sample.content_revision });
  if (sample.track_id || sample.track_revision) {
    if (!sample.track_id || !sample.track_revision) return;
    const track = match.subtitles?.find(
      (item) => new URLSearchParams(item.url.split("?")[1]).get("track") === sample.track_id,
    );
    if (!track) return;
    query.set("track_revision", sample.track_revision);
    const subtitle = { ...track, default: true, url: track.url + "&" + query };
    query.set("track", sample.track_id);
    return {
      ...match,
      subtitle_url: subtitle.url,
      subtitles: [subtitle],
      url: match.url + (match.url.includes("?") ? "&" : "?") + query,
    };
  }
  return { ...match, url: match.url + (match.url.includes("?") ? "&" : "?") + query };
}
