// Pure client-type helpers shared by the dashboard, ranking and goal UI.
// Kept as .mjs so node:test can exercise them without a TypeScript toolchain.

/** BMZ score rules in display order (LR2oraja -> Beatoraja -> LR2orajaDX). */
export const BMZ_RULE_TYPES = ["bmz_lr2oraja", "bmz_beatoraja", "bmz_lr2oraja_dx"];

/** BMZ rule names are proper nouns and are never translated. */
export const BMZ_RULE_LABEL = {
  bmz_lr2oraja: "LR2oraja",
  bmz_beatoraja: "Beatoraja",
  bmz_lr2oraja_dx: "LR2orajaDX",
};

/** Whether the value is exactly one of the three `bmz_*` score rules. */
export function isBmzRule(clientType) {
  return typeof clientType === "string" && BMZ_RULE_TYPES.includes(clientType);
}

/** Whether the value belongs to the BMZ family (`bmz` or any `bmz_*`). */
export function isBmzClient(clientType) {
  return typeof clientType === "string" && (clientType === "bmz" || clientType.startsWith("bmz_"));
}

/** Client family: lr2 / beatoraja / bmz, or null for "all" and unknown values. */
export function clientFamily(clientType) {
  if (clientType === "lr2" || clientType === "beatoraja") return clientType;
  return isBmzClient(clientType) ? "bmz" : null;
}

/** Judgment encoding family. BMZ rules share the Beatoraja 12-key encoding. */
export function judgmentFamily(clientType) {
  if (clientType === "lr2") return "lr2";
  if (clientType === "beatoraja" || isBmzClient(clientType)) return "beatoraja";
  return null;
}

/** Full display label, e.g. "BMZ (LR2oraja)". Legacy values keep their old label. */
export function clientDisplayLabel(clientType) {
  if (!clientType) return "";
  if (clientType === "lr2") return "LR2";
  if (clientType === "beatoraja") return "Beatoraja";
  if (clientType === "bmz") return "BMZ";
  if (isBmzRule(clientType)) return `BMZ (${BMZ_RULE_LABEL[clientType]})`;
  return clientType.toUpperCase();
}

/** Short badge label for a single client: LR / BR / BMZ. */
export function clientShortLabel(clientType) {
  if (clientType === "lr2") return "LR";
  if (clientType === "beatoraja") return "BR";
  if (isBmzClient(clientType)) return "BMZ";
  return (clientType ?? "").toUpperCase();
}

/** Clear-type visibility bucket. All BMZ rules share the "bmz" bucket. */
export function visibilityKeyFor(clientType) {
  if (clientType === "lr2" || clientType === "beatoraja") return clientType;
  return isBmzClient(clientType) ? "bmz" : "all";
}

/**
 * Pick the rule selected when the BMZ pill is clicked:
 * saved preference -> rule with the most records (ties keep display order) -> bmz_beatoraja.
 */
export function resolveDefaultBmzRule(pref, counts) {
  if (isBmzRule(pref)) return pref;
  let best = null;
  let bestCount = 0;
  for (const rule of BMZ_RULE_TYPES) {
    const n = counts?.[rule] ?? 0;
    if (n > bestCount) {
      best = rule;
      bestCount = n;
    }
  }
  return best ?? "bmz_beatoraja";
}

/** Whether the BMZ pill should be offered, from the "all" play summary. */
export function shouldShowBmz(summary) {
  if (!summary) return false;
  if (summary.first_synced_by_client?.bmz) return true;
  return Object.values(summary.bmz_rule_counts ?? {}).some((n) => (n ?? 0) > 0);
}

/**
 * Whether the first-sync marker of `family` is shown for the selected filter.
 * Exact bmz_* filters only show the BMZ marker; they are never treated as "all".
 */
export function firstSyncFamilyVisible(clientType, family) {
  return clientType === "all" || clientFamily(clientType) === family;
}

/**
 * Resolve the source badge label and the distinct BMZ rules involved.
 * A server label beginning with "BMZ_" (server fallback) is normalised to "BMZ".
 */
export function sourceBadgeInfo(sourceClient, clientTypes) {
  const unique = Array.from(new Set((clientTypes ?? []).filter(Boolean)));
  const bmzRules = unique.filter(isBmzRule);
  let label = sourceClient ?? null;
  if (label && label.toUpperCase().startsWith("BMZ_")) label = "BMZ";
  if (!label) {
    const families = Array.from(new Set(unique.map((c) => clientFamily(c) ?? c)));
    if (families.length === 0) label = null;
    else if (families.length > 1) label = "MIX";
    else label = clientShortLabel(unique[0]);
  }
  return { label, bmzRules };
}

/** Env sort index mirroring the server: LR2=0, Beatoraja=1, MIX=2, BMZ=3, empty=4. */
export function envSortIndex(label) {
  const v = (label ?? "").toUpperCase();
  if (v === "LR" || v === "LR2") return 0;
  if (v === "BR" || v === "BEATORAJA") return 1;
  if (v === "MIX") return 2;
  if (v.startsWith("BMZ")) return 3;
  return 4;
}

/**
 * Client-side env comparator. Labels that are not BMZ compare exactly as before BMZ support
 * (plain localeCompare unless the caller passes its own `compareText`); BMZ labels sort after every non-BMZ label (including empty).
 */
export function compareEnvLabels(a, b, compareText = (x, y) => x.localeCompare(y)) {
  const left = a ?? "";
  const right = b ?? "";
  const leftBmz = left.toUpperCase().startsWith("BMZ");
  const rightBmz = right.toUpperCase().startsWith("BMZ");
  if (leftBmz !== rightBmz) return leftBmz ? 1 : -1;
  return compareText(left, right);
}

/** Normalise raw clear_type_visibility preferences, including the per-client bmz bucket. */
export function normalizeClearTypeVisibility(raw) {
  const empty = { mode: "global", global: {}, all: {}, lr2: {}, beatoraja: {}, bmz: {} };
  if (!raw || typeof raw !== "object") return empty;
  const isLegacy = !("mode" in raw) && Object.values(raw).every((v) => typeof v === "boolean");
  if (isLegacy) return { ...empty, global: { ...raw } };
  const pick = (k) => (raw[k] && typeof raw[k] === "object" ? raw[k] : {});
  return {
    mode: raw.mode === "per_client" ? "per_client" : "global",
    global: pick("global"),
    all: pick("all"),
    lr2: pick("lr2"),
    beatoraja: pick("beatoraja"),
    bmz: pick("bmz"),
  };
}

/** Build per-family first-sync dates (YYYY-MM-DD) from the summary's first_synced_by_client map. */
export function firstSyncDatesFrom(map) {
  if (!map) return undefined;
  const day = (v) => (v ? String(v).slice(0, 10) : undefined);
  return { lr2: day(map.lr2), beatoraja: day(map.beatoraja), bmz: day(map.bmz) };
}

/**
 * Initial client for the rating calculator / goal editor. An incoming exact bmz_* rule wins;
 * otherwise the most recently synced of LR2/Beatoraja. A BMZ-only user (no LR2/Beatoraja sync,
 * `bmz` = { pref, counts } supplied only when BMZ data exists) gets the saved/most-used BMZ rule.
 * Then the fallback, then "lr2".
 */
export function resolveCalculatorClientType(lr2SyncedAt, beatorajaSyncedAt, fallback, bmz = null) {
  if (isBmzRule(fallback)) return fallback;
  if (!lr2SyncedAt && !beatorajaSyncedAt && bmz) return resolveDefaultBmzRule(bmz.pref, bmz.counts);
  if (lr2SyncedAt && beatorajaSyncedAt) {
    const lr2Time = new Date(lr2SyncedAt).getTime();
    const beatorajaTime = new Date(beatorajaSyncedAt).getTime();
    if (Number.isFinite(lr2Time) && Number.isFinite(beatorajaTime) && beatorajaTime > lr2Time) return "beatoraja";
    return "lr2";
  }
  if (lr2SyncedAt) return "lr2";
  if (beatorajaSyncedAt) return "beatoraja";
  return fallback === "lr2" || fallback === "beatoraja" ? fallback : "lr2";
}

/**
 * First-sync dates for the calendar / recent-activity views.
 * "all" keeps everything; an exact bmz_* rule keeps only the BMZ date; LR2 / Beatoraja views keep
 * the pre-BMZ behaviour (both legacy dates, from the "all" summary) and never show BMZ.
 */
export function visibleFirstSyncDates(clientType, dates) {
  if (!dates) return undefined;
  const filter = clientType ?? "all";
  const out = {};
  for (const family of ["lr2", "beatoraja", "bmz"]) {
    if (!dates[family]) continue;
    const visible = isBmzClient(filter)
      ? family === "bmz"
      : filter === "all" || family !== "bmz";
    if (visible) out[family] = dates[family];
  }
  return out;
}

/** Whether `date` (YYYY-MM-DD) is a first-sync date in the (already visibility-filtered) map. */
export function isFirstSyncDate(dates, date) {
  return !!dates && (dates.lr2 === date || dates.beatoraja === date || dates.bmz === date);
}

/**
 * Selector state for the BMZ driver button: BMZ is active whenever `value` is a BMZ rule.
 * `rule` is the rule to show/select: the incoming rule, else the remembered one, else the caller
 * default, else bmz_beatoraja. The API value is always a concrete rule, never the family "bmz".
 */
export function bmzDriverState(value, lastRule, defaultRule) {
  if (isBmzRule(value)) return { active: true, rule: value };
  if (isBmzRule(lastRule)) return { active: false, rule: lastRule };
  if (isBmzRule(defaultRule)) return { active: false, rule: defaultRule };
  return { active: false, rule: "bmz_beatoraja" };
}
