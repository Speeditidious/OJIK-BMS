import { invoke } from "@tauri-apps/api/core";
import { open as openDialog } from "@tauri-apps/plugin-dialog";
import { openUrl } from "@tauri-apps/plugin-opener";
import { relaunch } from "@tauri-apps/plugin-process";
import { check, type DownloadEvent } from "@tauri-apps/plugin-updater";

import type {
  AuthStatus,
  BmzDetectedPaths,
  ClientConfig,
  DiagnosticsInfo,
  PathProbe,
  SyncRequest,
  SyncRunHandle,
  UpdatePolicy,
} from "./types";

const browserConfig: ClientConfig = {
  api_url: import.meta.env.DEV ? "http://localhost:8000" : "https://api.ojikbms.kr",
  bms_folders: [],
  lr2_db_path: null,
  lr2_song_db_path: null,
  beatoraja_db_dir: null,
  beatoraja_songdata_db_path: null,
  beatoraja_songinfo_db_path: null,
  bmz_score_db_path: null,
  bmz_library_db_path: null,
  bmz_player_uuid: null,
  bmz_last_history_id: null,
  bmz_last_course_id: null,
  bmz_last_synced_at: null,
  last_synced_at: null,
  client_types: ["lr2", "beatoraja", "bmz"],
  refresh_token_expire_days: 30,
  last_update_check_at: null,
  dismissed_update_id: null,
  dismissed_update_until: null,
  skipped_update_version: null,
  update_channel: "stable",
  last_update_failure_at: null,
  last_update_failure_version: null,
  last_update_failure_stage: null,
  last_update_failure_message: null,
  debug_mode: false,
  verbose_disk_logging: true,
  language: "ko",
};

let mockConfig: ClientConfig | null = null;

export const isTauriRuntime = () =>
  typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;

export async function getConfig(): Promise<ClientConfig> {
  if (!isTauriRuntime()) {
    mockConfig ??= { ...browserConfig };
    return mockConfig;
  }
  return invoke<ClientConfig>("get_config");
}

export async function saveConfig(config: ClientConfig): Promise<ClientConfig> {
  if (!isTauriRuntime()) {
    mockConfig = { ...config };
    return mockConfig;
  }
  return invoke<ClientConfig>("save_config", { config });
}

export async function importLegacyConfig(path: string): Promise<ClientConfig> {
  if (!isTauriRuntime()) {
    return getConfig();
  }
  return invoke<ClientConfig>("import_legacy_config", { path });
}

export async function pickFile(kind: string): Promise<string | null> {
  if (!isTauriRuntime()) return null;
  const selected = await openDialog({
    multiple: false,
    directory: false,
    filters: kind.includes("config")
      ? [{ name: "JSON config", extensions: ["json"] }]
      : [{ name: "SQLite database", extensions: ["db", "sqlite", "sqlite3"] }],
  });
  return normalizeSingleSelection(selected);
}

export async function getDiagnosticsInfo(): Promise<DiagnosticsInfo> {
  if (!isTauriRuntime()) {
    return {
      os: navigator.platform || null,
      config_dir: null,
      logs_dir: null,
    };
  }
  return invoke<DiagnosticsInfo>("get_diagnostics_info");
}

/**
 * Detect the active BMZ profile's score.db / library.db.
 * Without `dataDir` the platform default and portable locations are searched;
 * with it, that BMZ data folder is inspected. IPC failures degrade to "not found".
 */
export async function detectBmzPaths(dataDir?: string | null): Promise<BmzDetectedPaths> {
  const empty: BmzDetectedPaths = { score_db_path: null, library_db_path: null, data_dir: null };
  if (!isTauriRuntime()) return empty;
  try {
    return await invoke<BmzDetectedPaths>("detect_bmz_paths", { dataDir: dataDir ?? null });
  } catch {
    return empty;
  }
}

export async function pickFolder(kind: string): Promise<string | null> {
  if (!isTauriRuntime()) return null;
  void kind;
  const selected = await openDialog({
    multiple: false,
    directory: true,
  });
  return normalizeSingleSelection(selected);
}

function normalizeSingleSelection(selected: string | string[] | null): string | null {
  if (Array.isArray(selected)) return selected[0] ?? null;
  return selected;
}

export async function getAuthStatus(): Promise<AuthStatus> {
  if (!isTauriRuntime()) {
    return { logged_in: false, refresh_token_expire_days: null };
  }
  return invoke<AuthStatus>("get_auth_status");
}

export async function startLogin(): Promise<AuthStatus> {
  if (!isTauriRuntime()) {
    throw new Error("client.tauri.discordDesktopOnly");
  }
  return invoke<AuthStatus>("start_login");
}

export async function logout(): Promise<AuthStatus> {
  if (!isTauriRuntime()) {
    return { logged_in: false, refresh_token_expire_days: null };
  }
  return invoke<AuthStatus>("logout");
}

export async function startSync(request: SyncRequest): Promise<SyncRunHandle> {
  if (!isTauriRuntime()) {
    return { id: `mock-${Date.now()}` };
  }
  return invoke<SyncRunHandle>("start_sync", { request });
}

export async function cancelSync(syncRunId: string): Promise<void> {
  if (!isTauriRuntime()) return;
  await invoke<void>("cancel_sync", { syncRunId });
}

export async function checkUpdatePolicy(manual: boolean): Promise<UpdatePolicy> {
  if (!isTauriRuntime()) {
    return {
      update_available: false,
      message: manual ? "client.tauri.updateSkippedInBrowser" : null,
    };
  }
  return invoke<UpdatePolicy>("check_update_policy", { manual });
}

export interface InstallUpdateOptions {
  onProgress?: (progress: { downloaded: number; total?: number | null }) => void;
  onStage?: (stage: "check" | "download" | "verify" | "install" | "restart") => void;
}

export async function installUpdate(_updateId: string, options: InstallUpdateOptions = {}): Promise<void> {
  if (!isTauriRuntime()) return;

  options.onStage?.("check");
  const update = await check({ timeout: 30_000 });
  if (!update) {
    throw new Error("client.tauri.signedUpdateNotFound");
  }

  let downloaded = 0;
  let total: number | null = null;

  options.onStage?.("download");
  await update.downloadAndInstall((event: DownloadEvent) => {
    if (event.event === "Started") {
      downloaded = 0;
      total = event.data.contentLength ?? null;
      options.onProgress?.({ downloaded, total });
      return;
    }
    if (event.event === "Progress") {
      downloaded += event.data.chunkLength;
      options.onProgress?.({ downloaded, total });
      return;
    }
    if (event.event === "Finished") {
      options.onStage?.("install");
    }
  });

  options.onStage?.("restart");
  await relaunch();
}

export async function openDownloadPage(): Promise<string> {
  if (!isTauriRuntime()) {
    return "https://www.ojikbms.kr/download";
  }
  return invoke<string>("open_download_page");
}

export const SITE_URL = import.meta.env.DEV
  ? "http://localhost:3000/"
  : "https://www.ojikbms.kr/";

export async function openSite(): Promise<string> {
  if (!isTauriRuntime()) {
    window.open(SITE_URL, "_blank", "noopener,noreferrer");
    return SITE_URL;
  }
  await openUrl(SITE_URL);
  return SITE_URL;
}

/**
 * Open an external URL via the OS default browser.
 * In Tauri webview `window.open` is unreliable; this helper delegates to
 * the opener plugin which always shells out to the OS handler.
 */
export async function openExternalUrl(url: string): Promise<void> {
  const parsed = new URL(url);
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`Unsupported external URL protocol: ${parsed.protocol}`);
  }
  const normalizedUrl = parsed.toString();
  if (!isTauriRuntime()) {
    const opened = window.open(normalizedUrl, "_blank", "noopener,noreferrer");
    if (!opened) throw new Error("Popup was blocked by the browser.");
    return;
  }
  await openUrl(normalizedUrl);
}

/**
 * Probe a filesystem path. Backend command may not exist yet (Phase 2);
 * returns null on any IPC error so the UI gracefully degrades to
 * "unknown" validity instead of blocking the user.
 */
export async function probePath(path: string): Promise<PathProbe | null> {
  if (!path) return null;
  if (!isTauriRuntime()) {
    return { path, exists: true, kind: path.endsWith("/") ? "dir" : "file" };
  }
  try {
    return await invoke<PathProbe>("probe_path", { path });
  } catch {
    return null;
  }
}
