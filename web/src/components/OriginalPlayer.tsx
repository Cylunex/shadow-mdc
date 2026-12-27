import { useState } from "react";
import { Icon } from "./Icon";

// The adapter must explicitly advertise this capability for the issued card.
// An external frame is created only after a click, never by the swipe preloader.
export function OriginalPlayer({ page }: { page: string }) {
  const [opened, setOpened] = useState<string>();
  let url: URL;
  try {
    url = new URL(page);
  } catch {
    return <p role="alert">原站播放器地址无效</p>;
  }
  const match = /^\/videos\/([a-zA-Z0-9_-]+)$/.exec(url.pathname);
  if (
    !match?.[1] ||
    url.protocol !== "https:" ||
    url.origin === window.location.origin ||
    page !== url.origin + url.pathname ||
    url.port
  ) {
    return <p role="alert">原站播放器地址无效</p>;
  }
  const token = match[1].match(/-(xh[a-zA-Z0-9]{4,30})$/)?.[1] ?? match[1];
  const active = opened === page;
  return (
    <div className="original-player" data-playing={active}>
      {active ? (
        <iframe
          title="原站播放器"
          src={url.origin + "/embed/" + token}
          sandbox="allow-scripts allow-same-origin allow-presentation"
          referrerPolicy="no-referrer"
          allow="fullscreen; picture-in-picture"
          allowFullScreen
        />
      ) : (
        <div className="original-prompt">
          <Icon name="tvbox" size={30} />
          <strong>使用原站播放器</strong>
          <span>点击后将连接 {url.hostname}，播放和验证由原站提供。</span>
        </div>
      )}
      <div className="original-actions">
        <button
          type="button"
          className={active ? "ghost" : ""}
          onClick={() => setOpened(active ? undefined : page)}
        >
          <Icon name={active ? "close" : "play"} size={16} />
          {active ? "关闭播放器" : "在此播放"}
        </button>
        <a className="flow-link" href={page} target="_blank" rel="noopener noreferrer">
          在原站观看 ↗
        </a>
      </div>
    </div>
  );
}
