export type OsFamily = "windows" | "linux" | "macos" | "unknown";
export type GuidanceKind = "windows" | "linux" | "macos" | "portable";

export type SyncStartErrorKind =
  | { kind: "profileChanged"; oldUuid: string; newUuid: string }
  | { kind: "bmzPathMissing" }
  | { kind: "other" };

export function parseBmzProfileChanged(message: string | null | undefined): { oldUuid: string; newUuid: string } | null;
export function classifySyncStartError(message: string | null | undefined): SyncStartErrorKind;
export function buildSyncRequest(
  clientFilter: "all" | "lr2" | "beatoraja" | "bmz",
  fullSync: boolean,
  confirmProfileChange: boolean,
): { client_filter: "all" | "lr2" | "beatoraja" | "bmz"; full_sync: boolean; bmz_confirm_profile_change?: boolean };
export function shortUuid(uuid: string): string;
export function detectOsFamily(os: string | null | undefined): OsFamily;
export function bmzGuidancePaths(family: OsFamily): Array<{ kind: GuidanceKind; path: string }>;
export function isBmzScorePathInProfile(path: string): boolean;
export function inferBmzLibraryPath(scorePath: string): string | null;
export function shouldShowFirstRunWizard(config: {
  lr2_db_path?: string | null;
  beatoraja_db_dir?: string | null;
  bmz_score_db_path?: string | null;
}): boolean;
