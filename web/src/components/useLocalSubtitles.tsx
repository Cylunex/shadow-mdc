import { useEffect, useState } from "react";

import { appUrl } from "../api";
import type { PlaySource, Subtitle } from "../lib/playbackSources";

function trackName(track: Subtitle) {
  const language = track.language;
  const known: Record<string, string> = {
    "zh-Hans": "简体中文",
    "zh-Hant": "繁体中文",
    zh: "中文",
    en: "英语",
    ja: "日语",
    ko: "韩语",
  };
  const name = (language && known[language]) || track.label;
  return [name, track.default && "默认", track.forced && "强制", track.hearing_impaired && "SDH"]
    .filter(Boolean)
    .join(" · ");
}

function identity(track: Subtitle) {
  return JSON.stringify([
    track.track_id ?? track.label,
    track.language,
    !!track.forced,
    !!track.hearing_impaired,
  ]);
}

type Choice = { shown: boolean; manual?: string; language?: string; sdh?: boolean };
// Only keep non-resource identifiers for reconnects in the current tab.
const choices = new Map<string, Choice>();
const initial: Choice = { shown: true };

function priority(track: Subtitle, choice: Choice, audio?: string) {
  const language = choice.language?.toLowerCase();
  const tag = track.language?.toLowerCase();
  const matches = language && tag && language.split("-")[0] === tag.split("-")[0];
  const sameAudio = matches && audio?.toLowerCase().split("-")[0] === tag?.split("-")[0];
  return (
    (matches ? 32 : 0) +
    (language && tag === language ? 16 : 0) +
    (choice.sdh && track.hearing_impaired ? 8 : 0) +
    (track.forced && sameAudio && !choice.sdh ? 4 : 0) +
    (track.default ? 2 : 0) +
    (!track.forced ? 1 : 0)
  );
}

/** Only the selected sidecar is fetched. A broken track never fails over the video. */
export function useLocalSubtitles(
  source: PlaySource | null,
  embedded: boolean,
  report?: (message: string) => void,
  playbackKey?: string,
  audioLanguage?: string,
) {
  const key = playbackKey && source?.version_id ? JSON.stringify([playbackKey, source.version_id]) : "";
  const version = key || source?.version_id || source?.url;
  const [local, setLocal] = useState<{ version?: string; choice: Choice; url?: string }>();
  const active = local?.version === version ? local : undefined;
  const choice = active?.choice ?? choices.get(key) ?? initial;
  const { shown, manual } = choice;
  function change(next: Choice, url?: string) {
    if (key) {
      choices.delete(key);
      choices.set(key, next);
      if (choices.size > 100) choices.delete(choices.keys().next().value!);
    }
    setLocal({ version, choice: next, url });
  }
  const [failed, setFailed] = useState<Set<string>>(() => new Set());
  const sourceUrl = source?.url;
  useEffect(() => {
    setFailed(new Set());
  }, [sourceUrl]);
  const tracks: Subtitle[] =
    source?.kind === "local"
      ? source.subtitles?.length
        ? source.subtitles
        : source.subtitle_url
          ? [{ url: source.subtitle_url, label: "外挂字幕" }]
          : []
      : (source?.subtitles ?? []).filter((row) =>
          /^\/api\/swipe\/v1\/plugins\/[A-Za-z0-9_.-]+\/subtitle\/[A-Za-z0-9_-]+\.vtt$/.test(row.url),
        );
  const same = manual ? tracks.filter((row) => identity(row) === manual) : [];
  const match = same.find((row) => row.url === active?.url) ?? (same.length === 1 ? same[0] : undefined);
  useEffect(() => {
    if (!manual || !sourceUrl || match || !shown) return;
    report?.("已选字幕不再可用，已恢复自动选择");
    change({ ...choice, manual: undefined });
  });
  if (!tracks.length) return {};

  const ranked = [...tracks].sort(
    (a, b) => priority(b, choice, audioLanguage) - priority(a, choice, audioLanguage),
  );
  const current =
    (match && !failed.has(match.url) ? match : undefined) ?? ranked.find((track) => !failed.has(track.url));
  const visible = shown && current !== undefined;
  const label = !current ? "重试字幕" : visible ? "隐藏字幕" : "显示字幕";
  const counts = new Map<string, number>();
  const options = tracks.map((track) => {
    const name = trackName(track);
    counts.set(name, (counts.get(name) ?? 0) + 1);
    return { track, name };
  });
  const controls = (
    <div className={embedded ? "player-subtitles player-subtitles--embedded" : "player-subtitles"}>
      {tracks.length > 1 && (
        <select
          aria-label="选择字幕"
          value={
            current && !manual ? (choice.language ? "lang:" + choice.language : "auto") : (current?.url ?? "")
          }
          title={current?.label}
          onChange={(event) => {
            const pick = tracks.find((row) => row.url === event.target.value);
            const mode = event.target.value;
            change(
              {
                ...choice,
                shown: true,
                manual: pick && identity(pick),
                ...(!pick && { language: mode.startsWith("lang:") ? mode.slice(5) : undefined }),
              },
              pick?.url,
            );
            setFailed(new Set());
          }}
        >
          {!current && (
            <option disabled value="">
              字幕加载失败
            </option>
          )}
          {options.map(({ track, name }) => (
            <option value={track.url} key={track.url}>
              {name}
              {counts.get(name) === 1 ? "" : " · " + track.label}
              {failed.has(track.url) ? "（加载失败）" : ""}
            </option>
          ))}
          <option value="auto">
            自动选择{!manual && !choice.language && current ? " · " + trackName(current) : ""}
          </option>
          {[...new Set(tracks.map((t) => t.language))].map(
            (lang) =>
              lang && (
                <option key={lang} value={"lang:" + lang}>
                  自动 · {lang}
                </option>
              ),
          )}
        </select>
      )}
      {!manual && tracks.some((t) => t.hearing_impaired) && (
        <button
          type="button"
          className="ghost"
          title="自动选择时优先听障字幕"
          aria-pressed={!!choice.sdh}
          onClick={() => change({ ...choice, sdh: !choice.sdh })}
        >
          SDH
        </button>
      )}
      <button
        type="button"
        className={visible ? "secondary" : "ghost"}
        aria-pressed={visible}
        aria-label={label}
        onClick={() => {
          if (!current) setFailed(new Set());
          change({ ...choice, shown: !visible }, active?.url);
        }}
      >
        {embedded && current ? "字幕" : label}
      </button>
    </div>
  );

  // Native track load errors do not bubble. Handle them before the video error path.
  const track = visible ? (
    <track
      key={current.url}
      kind={current.hearing_impaired ? "captions" : "subtitles"}
      src={appUrl(current.url) ?? current.url}
      label={trackName(current)}
      srcLang={current.language ?? "und"}
      default
      onErrorCapture={() => {
        setFailed((previous) => new Set(previous).add(current.url));
        if (match?.url === current.url) change({ ...choice, manual: undefined });
        const next = ranked.find((other) => other.url !== current.url && !failed.has(other.url));
        report?.(next ? "字幕加载失败，已切换到" + trackName(next) : "字幕加载失败，视频可继续播放");
      }}
    />
  ) : null;
  return { controls, track };
}
