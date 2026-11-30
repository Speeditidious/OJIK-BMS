import { useCallback, useEffect, useRef, useState } from "react";
import i18next from "i18next";

import { classifySyncStartError, shortUuid } from "../lib/bmz-profile";
import { fromEvent, makeEntry } from "../lib/log-format";
import { formatNumber } from "../lib/format";
import { subscribe } from "../lib/tauri-events";
import { cancelSync, startSync } from "../tauri";
import type {
  LogEntry,
  LogEvent,
  SyncProgressEvent,
  SyncRequest,
  SyncResult,
  SyncStage,
} from "../types";

export type SyncState = "idle" | "running" | "finished" | "error" | "cancelled";

interface ProgressMap {
  global?: SyncProgressEvent;
  lr2?: SyncProgressEvent;
  beatoraja?: SyncProgressEvent;
  bmz?: SyncProgressEvent;
}

// Use the i18next singleton (non-hook API) for log messages in this hook.
function t(key: string, opts?: Record<string, unknown>): string {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  return i18next.t(key, opts as any) as string;
}

export function useSyncStore() {
  const [state, setState] = useState<SyncState>("idle");
  const [progress, setProgress] = useState<ProgressMap>({});
  const [stage, setStage] = useState<SyncStage | null>(null);
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [lastResult, setLastResult] = useState<SyncResult | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const currentRunId = useRef<string | null>(null);

  const pushLog = useCallback((entry: LogEntry) => {
    setLogs((prev) => [...prev, entry]);
  }, []);

  const clearLogs = useCallback(() => {
    setLogs([]);
  }, []);

  useEffect(() => {
    const unlisteners: Array<() => void> = [];
    let active = true;
    const collect = (promise: Promise<() => void>) => {
      promise.then((fn) => {
        if (active) {
          unlisteners.push(fn);
        } else {
          fn();
        }
      });
    };

    collect(subscribe<{ sync_run_id: string; client_filter: string; full_sync: boolean }>(
      "sync:started",
      (payload) => {
        currentRunId.current = payload.sync_run_id;
        setState("running");
        setProgress({});
        setStage("validating");
        setErrorMessage(null);
        pushLog(
          makeEntry({
            level: "info",
            message: t("client.sync.logs.start", {
              filter: payload.client_filter,
              fullSuffix: payload.full_sync ? t("client.sync.logs.fullSuffix") : "",
            }),
          }),
        );
      },
    ));

    collect(subscribe<SyncProgressEvent>("sync:progress", (payload) => {
      setStage(payload.stage);
      setProgress((prev) => {
        const next = { ...prev };
        if (!payload.client) {
          next.global = payload;
        } else {
          next[payload.client] = payload;
        }
        return next;
      });
    }));

    collect(subscribe<LogEvent>("sync:log", (payload) => {
      pushLog(fromEvent(payload));
    }));

    collect(subscribe<SyncResult>("sync:finished", (payload) => {
      setLastResult(payload);
      setStage("done");
      const errorCount = payload.errors.filter((entry) => entry.level !== "warn").length;
      if (errorCount > 0) {
        const firstError = payload.errors.find((entry) => entry.level !== "warn");
        const message = firstError?.detail ?? firstError?.message ?? t("client.sync.logs.failed", { count: errorCount });
        setState("error");
        setErrorMessage(message);
        pushLog(
          makeEntry({
            level: "error",
            message: t("client.sync.logs.failed", { count: errorCount }),
          }),
        );
        return;
      }
      setState("finished");
      pushLog(
        makeEntry({
          level: "info",
          message: t("client.sync.logs.complete", {
            inserted: formatNumber(payload.inserted),
            updated: formatNumber(payload.metadata_updated),
          }),
        }),
      );
    }));

    collect(subscribe<{ message: string }>("sync:error", (payload) => {
      setErrorMessage(payload.message);
      setState("error");
      pushLog(makeEntry({ level: "error", message: payload.message }));
    }));

    collect(subscribe<{ sync_run_id: string }>("sync:cancelled", () => {
      setState("cancelled");
      pushLog(makeEntry({ level: "warn", message: t("client.sync.logs.cancelled") }));
    }));

    return () => {
      active = false;
      unlisteners.forEach((fn) => fn());
    };
  }, [pushLog]);

  const start = useCallback(
    async (request: SyncRequest) => {
      try {
        const handle = await startSync(request);
        currentRunId.current = handle.id;
        return handle;
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        const classified = classifySyncStartError(msg);
        if (classified.kind === "profileChanged") {
          // Not a failure: the preflight is waiting for the user's confirmation.
          pushLog(
            makeEntry({
              level: "warn",
              message: t("client.sync.logs.bmzProfileChanged", {
                old: shortUuid(classified.oldUuid),
                new: shortUuid(classified.newUuid),
              }),
            }),
          );
          throw err;
        }
        const display = classified.kind === "bmzPathMissing" ? t("client.sync.errors.bmzPathMissing") : msg;
        setErrorMessage(display);
        setState("error");
        pushLog(makeEntry({ level: "error", message: display }));
        throw display === msg && err instanceof Error ? err : new Error(display);
      }
    },
    [pushLog],
  );

  const cancel = useCallback(async () => {
    if (!currentRunId.current) return;
    try {
      await cancelSync(currentRunId.current);
    } catch (err) {
      pushLog(
        makeEntry({
          level: "error",
          message: t("client.sync.logs.cancelFailed", {
            message: err instanceof Error ? err.message : String(err),
          }),
        }),
      );
    }
  }, [pushLog]);

  return {
    state,
    stage,
    progress,
    logs,
    lastResult,
    errorMessage,
    start,
    cancel,
    clearLogs,
    pushLog,
  };
}
