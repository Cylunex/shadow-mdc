import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../api";
import { queryClient } from "../query/client";
import { Icon } from "./Icon";

type Props = {
  onOpenWork: (id: string) => void;
  onIdentified: (code?: string | null) => void;
  onSearch?: () => void;
};

export function IdentifyByUrlPanel({ onOpenWork, onIdentified, onSearch }: Props) {
  const [code, setCode] = useState("");
  const [source, setSource] = useState("");
  const [externalId, setExternalId] = useState("");
  const [provider, setProvider] = useState("theporndb");
  const lookup = useMutation(
    {
      mutationFn: () =>
        api.lookupWork({
          code: code.trim() || undefined,
          source_url: source.trim() || undefined,
          external_ids: externalId.trim() ? { [provider]: externalId.trim() } : {},
        }),
      onSuccess: (result) => {
        if (result.work) onIdentified(result.work.primary_code);
      },
    },
    queryClient,
  );
  const work = lookup.data?.work;
  const ready = !lookup.isPending && Boolean(code.trim() || source.trim() || externalId.trim());
  return (
    <form
      className="flow-panel"
      onChange={() => lookup.reset()}
      onSubmit={(e) => {
        e.preventDefault();
        if (ready) lookup.mutate();
      }}
    >
      <h2>
        <Icon name="document" /> 查找并建档
      </h2>
      <p>可只填一项。识别成功后保存作品资料，不下载影片。</p>
      <label>
        番号
        <input value={code} disabled={lookup.isPending} onChange={(e) => setCode(e.target.value)} />
      </label>
      <label>
        来源详情页
        <input
          type="url"
          placeholder="https://…"
          value={source}
          disabled={lookup.isPending}
          onChange={(e) => setSource(e.target.value)}
        />
      </label>
      <details>
        <summary>使用外部 ID</summary>
        <div className="flow-actions">
          <select
            value={provider}
            disabled={lookup.isPending}
            onChange={(e) => setProvider(e.target.value)}
            aria-label="资料提供方"
          >
            <option value="theporndb">ThePornDB</option>
            <option value="javdb">JavDB</option>
            <option value="r18dev">R18.dev</option>
            <option value="jsonld">JSON-LD</option>
          </select>
          <input
            value={externalId}
            aria-label="外部 ID"
            disabled={lookup.isPending}
            onChange={(e) => setExternalId(e.target.value)}
            placeholder="外部 ID"
          />
        </div>
      </details>
      <div className="flow-actions">
        <button disabled={!ready}>{lookup.isPending ? "查找中…" : "查找并建档"}</button>
        {onSearch && (
          <button type="button" className="ghost" onClick={onSearch}>
            按片名找片
          </button>
        )}
      </div>
      {lookup.error && <p role="alert">{lookup.error.message}</p>}
      {lookup.isSuccess &&
        (work ? (
          <button type="button" className="secondary" onClick={() => onOpenWork(work.id)}>
            查看作品 · {work.title || work.primary_code}
          </button>
        ) : (
          <p role="status">未找到可自动确认的作品，请核对番号或换一个来源。</p>
        ))}
    </form>
  );
}
