import { useMemo, useState } from "react";

const PAGE_SIZE = 50;
type Member = { id: string; title: string };

export type CodeMatch = {
  code: string;
  status: "matched" | "missing" | "ambiguous" | "invalid";
  work: Member | null;
};

export function mergeCodeMatches(current: string[], matches: CodeMatch[]) {
  const ids = new Set(current);
  const added: Member[] = [];
  let duplicates = 0;
  const issues: string[] = [];
  for (const { code, status, work } of matches) {
    if (status !== "matched" || !work) {
      const reason =
        status === "ambiguous" ? "对应多部作品" : status === "missing" ? "库内缺失" : "格式不支持";
      issues.push(code + " · " + reason);
    } else if (ids.has(work.id)) {
      duplicates++;
    } else {
      ids.add(work.id);
      added.push(work);
    }
  }
  return { ids: [...ids], added, duplicates, issues };
}

type Props = {
  ids: string[];
  works: Member[];
  titles: Map<string, string>;
  onChange: (ids: string[]) => void;
  onOpenWork: (id: string) => void;
};

export function PlaylistMembers({ ids, works, titles, onChange, onOpenWork }: Props) {
  const [page, setPage] = useState(0);
  const [filter, setFilter] = useState("");
  const names = useMemo(() => {
    const result = new Map(titles);
    for (const work of works) result.set(work.id, work.title);
    return result;
  }, [works, titles]);
  const term = filter.trim().normalize("NFKC").toLowerCase();
  const shown = useMemo(
    () =>
      ids
        .map((id, index) => ({ id, index }))
        .filter(({ id }) => !term || names.get(id)?.normalize("NFKC").toLowerCase().includes(term)),
    [ids, names, term],
  );
  const lastPage = Math.max(0, Math.ceil(shown.length / PAGE_SIZE) - 1);
  const current = Math.min(page, lastPage);
  const start = current * PAGE_SIZE;

  function move(index: number, step: number) {
    const next = index + step;
    if (next < 0 || next >= ids.length) return;
    const result = ids.slice();
    [result[index], result[next]] = [result[next]!, result[index]!];
    onChange(result);
    setPage(Math.floor(next / PAGE_SIZE));
  }

  return (
    <>
      <select
        aria-label="添加当前结果中的作品"
        value=""
        onChange={(e) => {
          if (e.target.value && !ids.includes(e.target.value)) onChange([...ids, e.target.value]);
        }}
      >
        <option value="">添加当前结果中的作品</option>
        {works.map((work) => (
          <option key={work.id} value={work.id}>
            {work.title}
          </option>
        ))}
      </select>
      <button
        type="button"
        disabled={!works.length}
        onClick={() => onChange([...new Set([...ids, ...works.map((work) => work.id)])])}
      >
        加入当前已加载作品
      </button>
      {ids.length > 0 && (
        <div className="playlist-pages">
          <input
            type="search"
            aria-label="在片单内搜索片名"
            placeholder="在片单内搜索片名"
            value={filter}
            onChange={(event) => {
              setFilter(event.target.value);
              setPage(0);
            }}
          />
          <span>
            {term ? "找到 " + shown.length + " 部，" : ""}共 {ids.length} 部
          </span>
          {lastPage > 0 && (
            <>
              <button type="button" disabled={!current} onClick={() => setPage(current - 1)}>
                上一页
              </button>
              <span>
                {current + 1} / {lastPage + 1}
              </span>
              <button type="button" disabled={current === lastPage} onClick={() => setPage(current + 1)}>
                下一页
              </button>
            </>
          )}
        </div>
      )}
      <ol className="playlist-members">
        {shown.slice(start, start + PAGE_SIZE).map(({ id, index }) => (
          <li key={id} value={index + 1}>
            <button type="button" onClick={() => onOpenWork(id)}>
              {names.get(id) ?? "作品详情"}
            </button>
            {!term && (
              <>
                <button
                  type="button"
                  aria-label="上移"
                  onClick={() => move(index, -1)}
                  disabled={index === 0}
                >
                  ↑
                </button>
                <button
                  type="button"
                  aria-label="下移"
                  onClick={() => move(index, 1)}
                  disabled={index === ids.length - 1}
                >
                  ↓
                </button>
              </>
            )}
            <button type="button" onClick={() => onChange(ids.filter((work) => work !== id))}>
              移出片单
            </button>
          </li>
        ))}
      </ol>
    </>
  );
}
