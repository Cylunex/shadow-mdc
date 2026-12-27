import { useRef, useState } from "react";
import { Icon } from "../components/Icon";
import type { Filters } from "../lib/catalogFilters";
import { effectiveAvailability, effectiveWanted } from "../lib/catalogTypes";

export type LibraryLayout = "grid" | "list";

export function useLibraryLayout() {
  const [layout, setLayout] = useState<LibraryLayout>(() => {
    try {
      return localStorage.getItem("mdc:library-layout") === "list" ? "list" : "grid";
    } catch {
      return "grid";
    }
  });
  const picker = (
    <div className="layout-switch" role="group" aria-label="显示方式">
      {(["grid", "list"] as const).map((option) => {
        const label = option === "grid" ? "海报视图" : "列表视图";
        return (
          <button
            type="button"
            key={option}
            aria-label={label}
            title={label}
            aria-pressed={layout === option}
            onClick={() => {
              setLayout(option);
              try {
                localStorage.setItem("mdc:library-layout", option);
              } catch {
                /* In-memory choice still works. */
              }
            }}
          >
            <Icon name={option === "grid" ? "categories" : "list"} size={17} />
          </button>
        );
      })}
    </div>
  );
  return { layout, picker };
}

type Props = {
  filters: Filters;
  patch: (value: Partial<Filters>) => void;
};

function newSeed(seed = 0) {
  return (seed + 1 + Math.floor(Math.random() * 1_000_000)) % 1_000_001;
}

export function QuickFilters({ filters, patch }: Props) {
  const availability = effectiveAvailability(filters);
  const wanted = effectiveWanted(filters);
  const select = (value: "files" | "strm" | "metadata") =>
    patch({ status: "all", wanted, availability: availability === value ? "all" : value });
  return (
    <div role="group" aria-label="快捷筛选" className="library-quick">
      <button
        type="button"
        aria-pressed={availability === "all" && wanted === undefined}
        onClick={() => patch({ status: "all", availability: "all", wanted: undefined })}
      >
        <Icon name="works" size={16} />
        全部媒体
      </button>
      <button
        type="button"
        title="本地文件或已导出 STRM"
        aria-pressed={availability === "files"}
        onClick={() => select("files")}
      >
        <Icon name="folder" size={16} />
        有文件
      </button>
      <button
        type="button"
        title="有导出记录，播放可用性以实际解析为准"
        aria-pressed={availability === "strm"}
        onClick={() => select("strm")}
      >
        已导出 STRM
      </button>
      <button type="button" aria-pressed={availability === "metadata"} onClick={() => select("metadata")}>
        <Icon name="document" size={16} />
        仅资料
      </button>
      <button
        type="button"
        aria-pressed={wanted === true}
        onClick={() => patch({ status: "all", availability, wanted: wanted ? undefined : true })}
      >
        <Icon name="book" size={15} filled={wanted === true} />
        想看
      </button>
    </div>
  );
}

export function LibraryInput({
  value,
  label,
  placeholder,
  onChange,
  maxLength = 200,
}: {
  value: string;
  label: string;
  placeholder: string;
  onChange: (value: string) => void;
  maxLength?: number;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [draft, setDraft] = useState<string | null>(null);
  const clear = () => {
    setDraft(null);
    onChange("");
    input.current?.focus();
  };
  return (
    <div className="library-input">
      <Icon name="search" size={19} />
      <input
        ref={input}
        id="shadow-mdc-search"
        value={draft ?? value}
        maxLength={maxLength}
        aria-label={label}
        placeholder={placeholder}
        autoComplete="off"
        onCompositionStart={() => setDraft(value)}
        onCompositionEnd={(e) => {
          setDraft(null);
          onChange(e.currentTarget.value);
        }}
        onKeyDown={(event) => {
          if (event.key === "Escape" && draft === null && !event.nativeEvent.isComposing && value) clear();
        }}
        onChange={(e) => (draft !== null ? setDraft(e.target.value) : onChange(e.target.value))}
      />
      {value && draft === null ? (
        <button type="button" aria-label="清空搜索" onClick={clear}>
          <Icon name="close" />
        </button>
      ) : (
        <kbd>{navigator.platform.includes("Mac") ? "⌘" : "Ctrl"} K</kbd>
      )}
    </div>
  );
}

export function CatalogSearch({
  filters,
  patch,
  expanded,
  onToggle,
}: Props & { expanded: boolean; onToggle: () => void }) {
  return (
    <div className="catalog-search">
      <LibraryInput
        label="检索作品"
        placeholder="片名、番号、演员、片商"
        value={filters.q}
        onChange={(q) => patch({ q })}
      />
      <label className="library-sort">
        <Icon name="sort" />
        <select
          aria-label="排序"
          value={filters.sort}
          onChange={(event) =>
            patch({
              sort: event.target.value as Filters["sort"],
              seed: event.target.value === "random" ? newSeed(filters.seed) : undefined,
            })
          }
        >
          <option value="added">最近入库</option>
          <option value="newest">最新发行</option>
          <option value="oldest">最早发行</option>
          <option value="title">片名</option>
          <option value="code">番号</option>
          <option value="ranked">榜单热度</option>
          <option value="random">随机</option>
        </select>
        <Icon name="down" size={14} />
      </label>
      {filters.sort === "random" && (
        <button
          type="button"
          className="ghost reshuffle"
          aria-label="换一批"
          title="换一批"
          onClick={() => patch({ seed: newSeed(filters.seed) })}
        >
          <Icon name="shuffle" />
          <span>换一批</span>
        </button>
      )}
      <button
        type="button"
        className="ghost filters-toggle"
        aria-label={expanded ? "收起筛选" : "分类与筛选"}
        aria-expanded={expanded}
        onClick={onToggle}
      >
        <Icon name="filter" />
        <span>{expanded ? "收起筛选" : "分类与筛选"}</span>
      </button>
    </div>
  );
}
