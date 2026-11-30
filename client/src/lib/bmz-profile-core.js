// Pure BMZ helpers shared by the React UI and the Node tests (no DOM, no Tauri).

const PROFILE_CHANGED_RE = /BMZ_PROFILE_CHANGED:([0-9A-Za-z-]+):([0-9A-Za-z-]+)/;
const PATH_NOT_CONFIGURED_RE = /BMZ score\.db path is not configured/;

// Path templates are never translated; `<ID>` is the BMZ profile folder name.
const GUIDANCE_PATHS = {
  windows: "%APPDATA%\\BMZ Player\\profiles\\<ID>\\score.db",
  linux: "$XDG_DATA_HOME/bmz-player/profiles/<ID>/score.db",
  macos: "~/Library/Application Support/BMZ Player/profiles/<ID>/score.db",
  portable: "<BMZ folder>/data/profiles/<ID>/score.db",
};

/** Parse the preflight rejection `BMZ_PROFILE_CHANGED:<old>:<new>` raised by the Rust sync command. */
export function parseBmzProfileChanged(message) {
  const match = PROFILE_CHANGED_RE.exec(message ?? "");
  return match ? { oldUuid: match[1], newUuid: match[2] } : null;
}

/** Classify a `start_sync` rejection so the UI can confirm, explain or fall back to a generic message. */
export function classifySyncStartError(message) {
  const changed = parseBmzProfileChanged(message);
  if (changed) return { kind: "profileChanged", ...changed };
  if (PATH_NOT_CONFIGURED_RE.test(message ?? "")) return { kind: "bmzPathMissing" };
  return { kind: "other" };
}

/** Build a start_sync request; the confirmation flag is only sent after the user confirmed. */
export function buildSyncRequest(clientFilter, fullSync, confirmProfileChange) {
  const request = { client_filter: clientFilter, full_sync: fullSync };
  if (confirmProfileChange) request.bmz_confirm_profile_change = true;
  return request;
}

/** Shorten a profile UUID for display, e.g. `184a802a…6813`. */
export function shortUuid(uuid) {
  return uuid.length > 12 ? `${uuid.slice(0, 8)}…${uuid.slice(-4)}` : uuid;
}

/** Resolve `diagnosticsInfo.os` (Tauri `"linux x86_64"`) or `navigator.platform` into an OS family. */
export function detectOsFamily(os) {
  const value = (os ?? "").toLowerCase();
  if (!value) return "unknown";
  // "darwin" contains "win", so macOS must be tested first.
  if (value.includes("mac") || value.includes("darwin")) return "macos";
  if (value.includes("win")) return "windows";
  if (value.includes("linux")) return "linux";
  return "unknown";
}

/** Default BMZ data locations to show: detected OS + portable, or every OS when unknown. */
export function bmzGuidancePaths(family) {
  const kinds = family === "unknown" ? ["windows", "linux", "macos"] : [family];
  return [...kinds, "portable"].map((kind) => ({ kind, path: GUIDANCE_PATHS[kind] }));
}

function splitPath(path) {
  return path.replace(/[\\/]+$/, "").split(/[\\/]/);
}

/**
 * True when the path is `<...>/profiles/<profile>/score.db` (case-insensitive).
 * Only gates optional library.db inference; must never be used to reject a manually chosen score.db.
 */
export function isBmzScorePathInProfile(path) {
  const parts = splitPath(path);
  if (parts.length < 3) return false;
  return parts[parts.length - 1].toLowerCase() === "score.db" && parts[parts.length - 3].toLowerCase() === "profiles";
}

/** Infer `<data>/library.db` from `<data>/profiles/<profile>/score.db`; null when the path is too short. */
export function inferBmzLibraryPath(scorePath) {
  const parts = splitPath(scorePath);
  if (parts.length < 4) return null;
  const sep = scorePath.includes("\\") ? "\\" : "/";
  return [...parts.slice(0, -3), "library.db"].join(sep);
}

/** The first-run tutorial is for users with no source configured at all (LR2, beatoraja or BMZ). */
export function shouldShowFirstRunWizard(config) {
  return !config.lr2_db_path && !config.beatoraja_db_dir && !config.bmz_score_db_path;
}
