import { CoverImage } from "./CoverImage";
import { memo, useEffect, useMemo, useRef, useState } from "react";
import { copyToClipboard } from "../lib/clipboard";
import { mediaUrl } from "../lib/mediaUrl";
import type { CatalogCard } from "../lib/catalogQuery";
import { workSchema, type Work } from "../model";
import { ActionMenu } from "./ActionMenu";
import { Icon } from "./Icon";
import { playbackTime, type WorkPosition } from "./playbackProgress";

type Props = {
  row: CatalogCard;
  wanted: boolean;
  index: number;
  onEdit: (row: CatalogCard) => void;
  position?: WorkPosition;
  savingWant: boolean;
  refreshing: boolean;
  onPlay?: (index: number) => void;
  onSelect: (workId: string) => void;
  onRefresh?: (work: Work) => void;
  onToggleWant?: (work: Work) => void;
  onFilterStudio?: (studio: string) => void;
  onFilterCast?: (name: string) => void;
};

export const WorkCard = memo(function WorkCard({
  row,
  wanted,
  index,
  onEdit,
  position,
  savingWant,
  refreshing,
  onPlay,
  onSelect,
  onRefresh,
  onToggleWant,
  onFilterStudio,
  onFilterCast,
}: Props) {
  // Appending a page keeps the existing row objects and their parsed card data.
  const work = useMemo(
    () =>
      workSchema.parse({
        ...row,
        family: "",
        category: row.category ?? "Other",
        created_at: "",
        updated_at: "",
        primary_code: row.code,
        image_url: row.poster,
        want_list: wanted,
        runtime_seconds: row.duration_ms ? row.duration_ms / 1000 : null,
        release_date: row.release_date ?? (row.year ? String(row.year) : null),
      }),
    [row, wanted],
  );
  const thumb = mediaUrl(work.image_url);
  const [copied, setCopied] = useState(false);
  const copyTimer = useRef<number | null>(null);
  useEffect(
    () => () => {
      if (copyTimer.current !== null) window.clearTimeout(copyTimer.current);
    },
    [],
  );
  function handleCopyCode() {
    if (!work.primary_code) return;
    void copyToClipboard(work.primary_code).then((ok) => {
      if (!ok) return;
      setCopied(true);
      if (copyTimer.current !== null) window.clearTimeout(copyTimer.current);
      copyTimer.current = window.setTimeout(() => setCopied(false), 1400);
    });
  }
  return (
    <article className="work work-tile" onClick={() => onSelect(work.id)}>
      <div className="poster">
        {thumb ? (
          <CoverImage
            src={thumb}
            loading={index < 4 ? "eager" : "lazy"}
            fetchPriority={index < 2 ? "high" : undefined}
          />
        ) : (
          <div className="poster-fallback" aria-hidden />
        )}
        {onPlay && (
          <button
            type="button"
            className="poster-play"
            aria-label={`从《${work.title}》开始刷片`}
            title="从这部开始刷片"
            onClick={(event) => {
              event.stopPropagation();
              onPlay(index);
            }}
          >
            <Icon name="play" size={20} filled />
          </button>
        )}
        {onToggleWant && (
          <button
            type="button"
            className="poster-want"
            aria-pressed={work.want_list}
            title={work.want_list ? "取消想看" : "想看"}
            disabled={savingWant}
            onClick={(event) => {
              event.stopPropagation();
              onToggleWant(work);
            }}
          >
            <Icon name="book" size={17} filled={work.want_list} />
            <span className="visually-hidden">{work.want_list ? "取消想看" : "想看"}</span>
          </button>
        )}
        <div className="poster-facts">
          {work.rating_value != null && (
            <span className="work-score" title={work.rating_source ?? undefined}>
              <Icon name="star" size={13} filled />
              <span className="visually-hidden">评分 </span>
              {work.rating_value}
              {work.rating_max != null && <em>/{work.rating_max}</em>}
            </span>
          )}
          {work.has_local_media && (
            <span className="file-indicator" title="有关联文件">
              <Icon name="folder" size={15} />
              <span className="visually-hidden">有文件</span>
            </span>
          )}
          {row.has_strm && (
            <span className="file-indicator" title="已导出网盘 STRM">
              STRM
            </span>
          )}
          {position ? (
            <span className="viewed-time">
              <Icon name="play" filled size={12} />
              已看 {playbackTime(position.seconds)}
            </span>
          ) : work.runtime_seconds && work.runtime_seconds > 0 ? (
            <span>{playbackTime(work.runtime_seconds)}</span>
          ) : null}
        </div>
        {position?.fraction != null && (
          <div className="watched-track" aria-hidden="true">
            <div style={{ width: position.fraction * 100 + "%" }} />
          </div>
        )}
        {work.javranking_rank != null && (
          <span
            className="rank-badge cover-rank-badge"
            title={
              work.javranking_score != null
                ? `JavRanking 第 ${work.javranking_rank} 名 · ${work.javranking_score} 分`
                : `JavRanking 第 ${work.javranking_rank} 名`
            }
          >
            #{work.javranking_rank}
            {work.javranking_score != null && (
              <span> · {Math.round(work.javranking_score).toLocaleString("en-US")} 分</span>
            )}
          </span>
        )}
        {work.javranking_rank == null && work.javranking_score != null && (
          <span className="cover-rank-badge" title="JavRanking 热度分">
            {Math.round(work.javranking_score).toLocaleString("en-US")} 分
          </span>
        )}
      </div>
      <div className="work-body">
        <ActionMenu label={`管理 ${work.primary_code || work.title}`}>
          {onPlay && (
            <button type="button" onClick={() => onPlay(index)}>
              从这部开始刷片
            </button>
          )}
          <button type="button" className="ghost" onClick={() => onEdit(row)}>
            编辑分类
          </button>
          {work.primary_code && onRefresh && (
            <button type="button" disabled={refreshing} onClick={() => onRefresh(work)}>
              刷新元数据
            </button>
          )}
        </ActionMenu>
        <h2>
          <button type="button" className="work-title" title={work.title}>
            {work.title}
          </button>
        </h2>
        {work.original_title && work.original_title !== work.title && (
          <p className="original-title">原文：{work.original_title}</p>
        )}
        <div className="work-meta-line">
          {work.primary_code && (
            <button
              type="button"
              className={copied ? "work-code is-copied" : "work-code"}
              title={`复制番号 ${work.primary_code}`}
              onClick={(event) => {
                event.stopPropagation();
                handleCopyCode();
              }}
            >
              {copied ? `${work.primary_code} ✓` : work.primary_code}
            </button>
          )}
          {work.studio ? (
            onFilterStudio ? (
              <button
                type="button"
                className="meta-link-chip"
                title={`按片商「${work.studio}」筛选`}
                onClick={(event) => {
                  event.stopPropagation();
                  onFilterStudio(work.studio!);
                }}
              >
                {work.studio}
              </button>
            ) : (
              <span>{work.studio}</span>
            )
          ) : null}
          {work.release_date && (
            <time dateTime={work.release_date} title={work.release_date}>
              <span className="release-full">{work.release_date}</span>
              <span className="release-short">{work.release_date.slice(0, 4)}</span>
            </time>
          )}
        </div>
        <div className="work-byline">
          <div className="tags">
            {(work.actor_entities.length
              ? work.actor_entities
              : work.actors.map((name) => ({ id: name, name }))
            )
              .slice(0, 4)
              .map(({ id, name }) =>
                onFilterCast ? (
                  <button
                    key={id}
                    type="button"
                    className="meta-link-chip"
                    title={`按演员「${name}」筛选`}
                    onClick={(event) => {
                      event.stopPropagation();
                      onFilterCast(name);
                    }}
                  >
                    {name}
                  </button>
                ) : (
                  <span key={id}>{name}</span>
                ),
              )}
          </div>
        </div>
      </div>
    </article>
  );
});
