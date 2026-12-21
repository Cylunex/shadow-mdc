import { useEffect, useState } from "react";

import { appUrl } from "../api";
import type { PlaySource, Subtitle } from "../lib/playbackSources";

function trackName(track: Subtitle) {
  const language = track.language;
  const known: Record<string, string> = {
    "zh-Hans": "简体中文", "zh-Hant": "繁体中文", zh: "中文", en: "英语", ja: "日语", ko: "韩语",
  };
  const name = language && known[language] || track.label;
  return [name, track.default && "默认", track.forced && "强制", track.hearing_impaired && "SDH"]
    .filter(Boolean).join(" · ");
}

/** Only the selected sidecar is fetched. A broken track never fails over the video. */
export function useLocalSubtitles(source: PlaySource | null, embedded: boolean, report?: (message: string) => void) {
  const [shown, setShown] = useState(true);
  const [selected, setSelected] = useState<string>();
  const [failed, setFailed] = useState<Set<string>>(() => new Set());
  const sourceUrl = source?.url;
  useEffect(() => {
    setSelected(undefined);
    setFailed(new Set());
  }, [sourceUrl]);
  if (source?.kind !== "local") return {};
  const tracks: Subtitle[] = source.subtitles?.length ? source.subtitles
    : source.subtitle_url ? [{ url: source.subtitle_url, label: "外挂字幕" }] : [];
  if (!tracks.length) return {};

  const current = tracks.find(track => track.url === selected && !failed.has(track.url))
    ?? tracks.find(track => !failed.has(track.url));
  const visible = shown && current !== undefined;
  const label = !current ? "重试字幕" : visible ? "隐藏字幕" : "显示字幕";
  const counts = new Map<string, number>();
  const options = tracks.map(track => {
    const name = trackName(track);
    counts.set(name, (counts.get(name) ?? 0) + 1);
    return { track, name };
  });
  const controls = <div className={embedded ? "player-subtitles player-subtitles--embedded" : "player-subtitles"}>
    {tracks.length > 1 && <select aria-label="选择字幕" value={current?.url ?? ""} title={current?.label}
      onChange={event => {
        setSelected(event.target.value);
        setFailed(new Set());
        setShown(true);
      }}>
      {!current && <option disabled value="">字幕加载失败</option>}
      {options.map(({ track, name }) => <option value={track.url} key={track.url}>
        {name}{counts.get(name) === 1 ? "" : " · " + track.label}{failed.has(track.url) ? "（加载失败）" : ""}
      </option>)}
    </select>}
    <button type="button" className={visible ? "secondary" : "ghost"} aria-pressed={visible} aria-label={label}
      onClick={() => {
        if (!current) setFailed(new Set());
        setShown(!visible);
      }}>{embedded && current ? "字幕" : label}</button>
  </div>;

  // Native track load errors do not bubble. Handle them before the video error path.
  const track = visible ? <track key={current.url} kind={current.hearing_impaired ? "captions" : "subtitles"}
    src={appUrl(current.url) ?? current.url} label={trackName(current)} srcLang={current.language ?? "und"}
    default onErrorCapture={() => {
      setFailed(previous => new Set(previous).add(current.url));
      const next = tracks.find(other => other.url !== current.url && !failed.has(other.url));
      report?.(next ? "字幕加载失败，已切换到" + trackName(next) : "字幕加载失败，视频可继续播放");
    }} /> : null;
  return { controls, track };
}
