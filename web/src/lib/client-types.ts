/**
 * Shared client-type helpers (LR2 / Beatoraja / BMZ rules).
 * Pure logic lives in `client-types-core.mjs` so it can be unit-tested with node:test.
 */
import type { ClientFamily } from "./client-types-core.mjs";

export {
  bmzArrangementLabel,
  bmzDriverState,
  BMZ_RULE_LABEL,
  BMZ_RULE_TYPES,
  clientDisplayLabel,
  clientFamily,
  clientShortLabel,
  envSortIndex,
  firstSyncDatesFrom,
  firstSyncFamilyVisible,
  isBmzClient,
  isFirstSyncDate,
  visibleFirstSyncDates,
  isBmzRule,
  judgmentFamily,
  resolveCalculatorClientType,
  resolveDefaultBmzRule,
  shouldShowBmz,
  sourceBadgeInfo,
  visibilityKeyFor,
} from "./client-types-core.mjs";
export type { BmzRuleType, ClientFamily, VisibilityKey } from "./client-types-core.mjs";

/** First-sync dates (YYYY-MM-DD) per client family. */
export type FirstSyncDates = Partial<Record<ClientFamily, string>>;
