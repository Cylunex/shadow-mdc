import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { IdentifyByUrlPanel } from "../components/IdentifyByUrlPanel";
import { invalidateCatalogReturn } from "../lib/catalogFilters";
import { queryCatalog, type CatalogPage } from "../lib/catalogQuery";
import { queryClient } from "../query/client";

// Keep an online session open while inspecting the library. No upstream ticket goes in the link.
export function StationLibrary({ title }: { title: string }) {
  const [open, setOpen] = useState(false);
  const [input, setInput] = useState(title.slice(0, 160));
  const [term, setTerm] = useState("");
  const result = useQuery({
    queryKey: ["library-lookup", term], enabled: open && !!term,
    queryFn: ({ signal }) => queryCatalog<CatalogPage>("works/query", { q: term, limit: 8 }, signal),
  }, queryClient);
  return <details className="station-library" onToggle={event => {
    setOpen(event.currentTarget.open);
    if (event.currentTarget.open && !term) setTerm(input.trim());
  }}>
    <summary>在片库查找</summary>
    <form className="flow-actions" onSubmit={e => {
      e.preventDefault();
      if (term === input.trim()) void result.refetch();
      else setTerm(input.trim());
    }}>
      <input aria-label="在片库查找" type="search" maxLength={160} value={input} onChange={e => setInput(e.target.value)} />
      <button disabled={!input.trim()}>查找</button>
    </form>
    {result.isFetching && <p role="status">正在查找…</p>}
    {result.error && <p role="alert">{result.error.message}</p>}
    {result.data && !result.data.total && <p className="muted">没有匹配作品，可改用番号或其他片名查找。</p>}
    {result.data?.items.map(w => <a key={w.id} className="flow-link" href={"?work=" + encodeURIComponent(w.id)}
      target="_blank" rel="noopener">{[w.code, w.title, w.has_local_media && "有文件"].filter(Boolean).join(" · ")} ↗</a>)}
    <details>
      <summary>补充资料并建档</summary>
      <IdentifyByUrlPanel onIdentified={code => {
        invalidateCatalogReturn();
        void queryClient.invalidateQueries({ queryKey: ["find", "library"] });
        if (code) { setInput(code); setTerm(code); }
        if (term && (!code || term === code)) void result.refetch();
      }} onOpenWork={id => window.open("?work=" + encodeURIComponent(id), "_blank", "noopener")} />
    </details>
  </details>;
}
