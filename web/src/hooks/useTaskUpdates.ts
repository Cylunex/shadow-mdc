import { useEffect, useRef, useState } from "react";

import { appUrl } from "../api";
import { taskRunsSchema, type TaskRun } from "../model";

// The server emits an immediate snapshot and a ping after 15 seconds of inactivity.
const FIRST_SNAPSHOT_MS = 8000;
const SILENCE_MS = 40000;

type Options = {
  enabled: boolean;
  onChanged: () => Promise<void>;
  onTasksSnapshot?: (tasks: TaskRun[]) => void;
};

/** Keep one stream per mounted view; callback and snapshot changes do not reconnect it. */
export function useTaskUpdates({ enabled, onChanged, onTasksSnapshot }: Options): boolean {
  const [live, setLive] = useState(false);
  const callbacks = useRef({ onChanged, onTasksSnapshot });
  useEffect(() => {
    callbacks.current = { onChanged, onTasksSnapshot };
  }, [onChanged, onTasksSnapshot]);

  useEffect(() => {
    setLive(false);
    if (!enabled) return;
    let disposed = false;
    let polling: number | undefined;
    let refreshing = false;
    const refresh = async () => {
      if (disposed || refreshing) return;
      refreshing = true;
      try {
        await callbacks.current.onChanged();
      } catch {
        // Keep retrying while the stream reconnects; request failures are transient.
      } finally {
        refreshing = false;
      }
    };
    const startPolling = () => {
      if (polling !== undefined) return;
      void refresh();
      polling = window.setInterval(() => {
        void refresh();
      }, 2500);
    };
    const stopPolling = () => {
      if (polling !== undefined) window.clearInterval(polling);
      polling = undefined;
    };
    let deadline: number | undefined;
    let receivedSnapshot = false;
    const fallback = () => {
      if (disposed) return;
      window.clearTimeout(deadline);
      setLive(false);
      startPolling();
    };
    const armDeadline = (delay: number) => {
      window.clearTimeout(deadline);
      deadline = window.setTimeout(fallback, delay);
    };
    const url = appUrl("/api/tasks/events");
    let source: EventSource | undefined;
    if (url && typeof EventSource !== "undefined") {
      try {
        source = new EventSource(url);
      } catch {
        // Browsers can expose the constructor but refuse this connection.
      }
    }
    if (source) {
      armDeadline(FIRST_SNAPSHOT_MS);
      source.addEventListener("ping", () => {
        // A heartbeat alone cannot replace a missing or malformed snapshot.
        if (!disposed && receivedSnapshot && polling === undefined) armDeadline(SILENCE_MS);
      });
      source.addEventListener("tasks", (event) => {
        if (disposed) return;
        try {
          const payload = taskRunsSchema.parse(JSON.parse((event as MessageEvent).data));
          receivedSnapshot = true;
          setLive(true);
          stopPolling();
          armDeadline(SILENCE_MS);
          if (callbacks.current.onTasksSnapshot) callbacks.current.onTasksSnapshot(payload);
          else void refresh();
        } catch {
          fallback();
        }
      });
      source.onerror = fallback;
    } else {
      startPolling();
    }
    return () => {
      disposed = true;
      window.clearTimeout(deadline);
      stopPolling();
      source?.close();
    };
  }, [enabled]);
  return live;
}
