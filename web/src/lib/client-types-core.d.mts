export type BmzRuleType = "bmz_lr2oraja" | "bmz_beatoraja" | "bmz_lr2oraja_dx";
export type ClientFamily = "lr2" | "beatoraja" | "bmz";
export type VisibilityKey = "all" | "lr2" | "beatoraja" | "bmz";

export const BMZ_RULE_TYPES: readonly BmzRuleType[];
export const BMZ_RULE_LABEL: Record<BmzRuleType, string>;
export function isBmzRule(clientType: string | null | undefined): clientType is BmzRuleType;
export function isBmzClient(clientType: string | null | undefined): boolean;
export function clientFamily(clientType: string | null | undefined): ClientFamily | null;
export function judgmentFamily(clientType: string | null | undefined): "lr2" | "beatoraja" | null;
export function clientDisplayLabel(clientType: string | null | undefined): string;
export function clientShortLabel(clientType: string | null | undefined): string;
export function visibilityKeyFor(clientType: string | null | undefined): VisibilityKey;
export function resolveDefaultBmzRule(
  pref: string | null | undefined,
  counts: Partial<Record<BmzRuleType, number>> | null | undefined,
): BmzRuleType;
export function shouldShowBmz(
  summary:
    | {
        first_synced_by_client?: Record<string, string | null | undefined> | null;
        bmz_rule_counts?: Partial<Record<BmzRuleType, number>> | null;
      }
    | null
    | undefined,
): boolean;
export function firstSyncFamilyVisible(clientType: string | null | undefined, family: ClientFamily): boolean;
export function sourceBadgeInfo(
  sourceClient: string | null | undefined,
  clientTypes: string[] | null | undefined,
): { label: string | null; bmzRules: BmzRuleType[] };
export function envSortIndex(label: string | null | undefined): number;

export type VisibilityMap = Record<string, boolean>;
export interface ClearTypeVisibilityPrefs {
  mode: "global" | "per_client";
  global: VisibilityMap;
  all: VisibilityMap;
  lr2: VisibilityMap;
  beatoraja: VisibilityMap;
  bmz: VisibilityMap;
}
export function normalizeClearTypeVisibility(raw: unknown): ClearTypeVisibilityPrefs;
export function firstSyncDatesFrom(
  map: Record<string, string | null | undefined> | null | undefined,
): Partial<Record<ClientFamily, string>> | undefined;
export function compareEnvLabels(
  a: string | null | undefined,
  b: string | null | undefined,
  compareText?: (left: string, right: string) => number,
): number;
export function resolveCalculatorClientType(
  lr2SyncedAt: string | null | undefined,
  beatorajaSyncedAt: string | null | undefined,
  fallback: string | null | undefined,
  bmz?: { pref: string | null | undefined; counts: Partial<Record<BmzRuleType, number>> | null | undefined } | null,
): string;
export function visibleFirstSyncDates(
  clientType: string | null | undefined,
  dates: Partial<Record<ClientFamily, string>> | null | undefined,
): Partial<Record<ClientFamily, string>> | undefined;
export function isFirstSyncDate(
  dates: Partial<Record<ClientFamily, string>> | null | undefined,
  date: string,
): boolean;
export function bmzDriverState(
  value: string | null | undefined,
  lastRule: string | null | undefined,
  defaultRule: string | null | undefined,
): { active: boolean; rule: BmzRuleType };
