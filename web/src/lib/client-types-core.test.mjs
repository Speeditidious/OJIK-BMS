import assert from "node:assert/strict";
import test from "node:test";

import {
  BMZ_RULE_TYPES,
  compareEnvLabels,
  bmzDriverState,
  clientDisplayLabel,
  clientFamily,
  clientShortLabel,
  envSortIndex,
  firstSyncDatesFrom,
  isFirstSyncDate,
  visibleFirstSyncDates,
  firstSyncFamilyVisible,
  isBmzClient,
  isBmzRule,
  judgmentFamily,
  normalizeClearTypeVisibility,
  resolveCalculatorClientType,
  resolveDefaultBmzRule,
  shouldShowBmz,
  sourceBadgeInfo,
  visibilityKeyFor,
} from "./client-types-core.mjs";

test("BMZ rules keep the spec display order", () => {
  assert.deepEqual([...BMZ_RULE_TYPES], ["bmz_lr2oraja", "bmz_beatoraja", "bmz_lr2oraja_dx"]);
});

test("exact bmz_* values are rules; family value bmz is a client but not a rule", () => {
  assert.equal(isBmzRule("bmz_lr2oraja_dx"), true);
  assert.equal(isBmzRule("bmz"), false);
  assert.equal(isBmzRule("beatoraja"), false);
  assert.equal(isBmzClient("bmz"), true);
  assert.equal(isBmzClient("bmz_beatoraja"), true);
  assert.equal(isBmzClient("lr2"), false);
  assert.equal(isBmzClient(null), false);
});

test("family and judgment family map BMZ rules to the beatoraja encoding", () => {
  assert.equal(clientFamily("bmz_lr2oraja"), "bmz");
  assert.equal(clientFamily("bmz"), "bmz");
  assert.equal(clientFamily("lr2"), "lr2");
  assert.equal(clientFamily("all"), null);
  assert.equal(judgmentFamily("bmz_lr2oraja"), "beatoraja");
  assert.equal(judgmentFamily("lr2"), "lr2");
  assert.equal(judgmentFamily("beatoraja"), "beatoraja");
  assert.equal(judgmentFamily("all"), null);
});

test("display labels follow BMZ (Rule) and keep legacy labels", () => {
  assert.equal(clientDisplayLabel("lr2"), "LR2");
  assert.equal(clientDisplayLabel("beatoraja"), "Beatoraja");
  assert.equal(clientDisplayLabel("bmz_lr2oraja"), "BMZ (LR2oraja)");
  assert.equal(clientDisplayLabel("bmz_lr2oraja_dx"), "BMZ (LR2orajaDX)");
  assert.equal(clientDisplayLabel("bmz"), "BMZ");
  assert.equal(clientDisplayLabel("qwilight"), "QWILIGHT");
  assert.equal(clientShortLabel("lr2"), "LR");
  assert.equal(clientShortLabel("beatoraja"), "BR");
  assert.equal(clientShortLabel("bmz_beatoraja"), "BMZ");
});

test("visibility bucket maps every bmz rule to bmz", () => {
  assert.equal(visibilityKeyFor("bmz_beatoraja"), "bmz");
  assert.equal(visibilityKeyFor("bmz"), "bmz");
  assert.equal(visibilityKeyFor("lr2"), "lr2");
  assert.equal(visibilityKeyFor("beatoraja"), "beatoraja");
  assert.equal(visibilityKeyFor("all"), "all");
  assert.equal(visibilityKeyFor(undefined), "all");
});

test("default BMZ rule: valid preference wins", () => {
  assert.equal(resolveDefaultBmzRule("bmz_lr2oraja_dx", { bmz_beatoraja: 99 }), "bmz_lr2oraja_dx");
});
test("default BMZ rule: invalid preference is ignored", () => {
  assert.equal(resolveDefaultBmzRule("bmz", { bmz_lr2oraja: 3 }), "bmz_lr2oraja");
  assert.equal(resolveDefaultBmzRule("foo", { bmz_lr2oraja_dx: 3 }), "bmz_lr2oraja_dx");
});
test("default BMZ rule: highest count, ties keep display order", () => {
  assert.equal(resolveDefaultBmzRule(null, { bmz_lr2oraja: 2, bmz_beatoraja: 9, bmz_lr2oraja_dx: 4 }), "bmz_beatoraja");
  assert.equal(resolveDefaultBmzRule(null, { bmz_lr2oraja: 5, bmz_beatoraja: 5 }), "bmz_lr2oraja");
});
test("default BMZ rule: zero or missing counts fall back to bmz_beatoraja", () => {
  assert.equal(resolveDefaultBmzRule(null, { bmz_lr2oraja: 0 }), "bmz_beatoraja");
  assert.equal(resolveDefaultBmzRule(undefined, null), "bmz_beatoraja");
});

test("BMZ pill is shown by first-sync marker or any positive rule count", () => {
  assert.equal(shouldShowBmz(undefined), false);
  assert.equal(shouldShowBmz({ first_synced_by_client: { lr2: "2026-01-01" } }), false);
  assert.equal(shouldShowBmz({ first_synced_by_client: { bmz: "2026-02-01T00:00:00Z" } }), true);
  assert.equal(shouldShowBmz({ bmz_rule_counts: { bmz_beatoraja: 0 } }), false);
  assert.equal(shouldShowBmz({ bmz_rule_counts: { bmz_lr2oraja_dx: 1 } }), true);
});

test("first-sync marker visibility never maps bmz_* to all", () => {
  assert.equal(firstSyncFamilyVisible("all", "bmz"), true);
  assert.equal(firstSyncFamilyVisible("bmz_beatoraja", "bmz"), true);
  assert.equal(firstSyncFamilyVisible("bmz_beatoraja", "lr2"), false);
  assert.equal(firstSyncFamilyVisible("bmz_beatoraja", "beatoraja"), false);
  assert.equal(firstSyncFamilyVisible("lr2", "bmz"), false);
  assert.equal(firstSyncFamilyVisible("lr2", "lr2"), true);
  assert.equal(firstSyncFamilyVisible("beatoraja", "lr2"), false);
});

test("source badge: families dedupe, BMZ rules collapse, server BMZ_* label normalises", () => {
  assert.deepEqual(sourceBadgeInfo(null, ["lr2"]), { label: "LR", bmzRules: [] });
  assert.deepEqual(sourceBadgeInfo(null, ["lr2", "beatoraja"]), { label: "MIX", bmzRules: [] });
  assert.deepEqual(sourceBadgeInfo(null, ["bmz_lr2oraja", "bmz_beatoraja"]), {
    label: "BMZ",
    bmzRules: ["bmz_lr2oraja", "bmz_beatoraja"],
  });
  assert.deepEqual(sourceBadgeInfo(null, ["beatoraja", "bmz_beatoraja"]), { label: "MIX", bmzRules: ["bmz_beatoraja"] });
  assert.deepEqual(sourceBadgeInfo("BMZ_LR2ORAJA", ["bmz_lr2oraja"]), { label: "BMZ", bmzRules: ["bmz_lr2oraja"] });
  assert.deepEqual(sourceBadgeInfo("BR", ["beatoraja"]), { label: "BR", bmzRules: [] });
  assert.deepEqual(sourceBadgeInfo(null, []), { label: null, bmzRules: [] });
});

test("env sort index mirrors server: LR2=0 Beatoraja=1 MIX=2 BMZ=3 empty=4", () => {
  assert.equal(envSortIndex("LR"), 0);
  assert.equal(envSortIndex("BR"), 1);
  assert.equal(envSortIndex("MIX"), 2);
  assert.equal(envSortIndex("BMZ"), 3);
  assert.equal(envSortIndex("BMZ_BEATORAJA"), 3);
  assert.equal(envSortIndex(""), 4);
  assert.equal(envSortIndex(null), 4);
});

test("clear visibility keeps and picks a bmz bucket", () => {
  const prefs = normalizeClearTypeVisibility({ mode: "per_client", bmz: { 7: false }, lr2: { 3: false } });
  assert.deepEqual(prefs.bmz, { 7: false });
  assert.deepEqual(prefs.lr2, { 3: false });
  assert.deepEqual(prefs.beatoraja, {});
  assert.equal(prefs.mode, "per_client");
  assert.deepEqual(normalizeClearTypeVisibility({ 5: false }).bmz, {});
  assert.deepEqual(normalizeClearTypeVisibility(null).bmz, {});
});

test("first sync dates include bmz and trim timestamps", () => {
  assert.equal(firstSyncDatesFrom(undefined), undefined);
  assert.deepEqual(firstSyncDatesFrom({ lr2: "2026-01-02T03:04:05Z", bmz: "2026-03-04T00:00:00Z", beatoraja: null }), {
    lr2: "2026-01-02",
    beatoraja: undefined,
    bmz: "2026-03-04",
  });
});

test("calculator initial client: incoming bmz rule wins over LR2/Beatoraja recency", () => {
  assert.equal(resolveCalculatorClientType("2026-01-01", "2026-02-01", "bmz_lr2oraja"), "bmz_lr2oraja");
  assert.equal(resolveCalculatorClientType(null, null, "bmz_beatoraja"), "bmz_beatoraja");
});
test("calculator initial client: legacy recency logic is unchanged", () => {
  assert.equal(resolveCalculatorClientType("2026-01-01", "2026-02-01", "lr2"), "beatoraja");
  assert.equal(resolveCalculatorClientType("2026-03-01", "2026-02-01", "beatoraja"), "lr2");
  assert.equal(resolveCalculatorClientType("2026-03-01", null, null), "lr2");
  assert.equal(resolveCalculatorClientType(null, "2026-03-01", null), "beatoraja");
  assert.equal(resolveCalculatorClientType(null, null, "beatoraja"), "beatoraja");
  assert.equal(resolveCalculatorClientType(null, null, "bmz"), "lr2");
});

test("calculator initial client: BMZ-only user gets saved rule, else most-used rule", () => {
  assert.equal(resolveCalculatorClientType(null, null, null, { pref: "bmz_lr2oraja_dx", counts: { bmz_beatoraja: 9 } }), "bmz_lr2oraja_dx");
  assert.equal(resolveCalculatorClientType(null, null, "lr2", { pref: null, counts: { bmz_lr2oraja: 2, bmz_beatoraja: 7 } }), "bmz_beatoraja");
  assert.equal(resolveCalculatorClientType(null, null, undefined, { pref: null, counts: {} }), "bmz_beatoraja");
});
test("calculator initial client: LR2/Beatoraja sync keeps legacy behaviour even when BMZ data exists", () => {
  const bmz = { pref: "bmz_lr2oraja", counts: { bmz_lr2oraja: 5 } };
  assert.equal(resolveCalculatorClientType("2026-01-01", null, null, bmz), "lr2");
  assert.equal(resolveCalculatorClientType(null, "2026-01-01", null, bmz), "beatoraja");
  assert.equal(resolveCalculatorClientType("2026-01-01", "2026-02-01", "lr2", bmz), "beatoraja");
});
test("calculator initial client: incoming rule still beats BMZ default", () => {
  assert.equal(resolveCalculatorClientType(null, null, "bmz_lr2oraja", { pref: "bmz_beatoraja", counts: {} }), "bmz_lr2oraja");
});
test("calculator initial client: no bmz info means legacy lr2 fallback", () => {
  assert.equal(resolveCalculatorClientType(null, null, null, null), "lr2");
});

const DATES = { lr2: "2026-01-01", beatoraja: "2026-02-01", bmz: "2026-03-01" };

test("LR2 view keeps the pre-BMZ calendar dates (LR2 + Beatoraja) and drops BMZ", () => {
  const v = visibleFirstSyncDates("lr2", DATES);
  assert.deepEqual(v, { lr2: "2026-01-01", beatoraja: "2026-02-01" });
  assert.equal(isFirstSyncDate(v, "2026-03-01"), false);
  assert.equal(isFirstSyncDate(v, "2026-02-01"), true);
  assert.equal(isFirstSyncDate(v, "2026-01-01"), true);
});
test("Beatoraja view keeps the pre-BMZ calendar dates and drops BMZ", () => {
  const v = visibleFirstSyncDates("beatoraja", DATES);
  assert.deepEqual(v, { lr2: "2026-01-01", beatoraja: "2026-02-01" });
  assert.equal(isFirstSyncDate(v, "2026-03-01"), false);
  assert.equal(isFirstSyncDate(v, "2026-02-01"), true);
});
test("BMZ rule view ignores legacy first-sync dates", () => {
  for (const rule of BMZ_RULE_TYPES) {
    const v = visibleFirstSyncDates(rule, DATES);
    assert.deepEqual(v, { bmz: "2026-03-01" });
    assert.equal(isFirstSyncDate(v, "2026-01-01"), false);
    assert.equal(isFirstSyncDate(v, "2026-03-01"), true);
  }
});
test("all view (and undefined) includes every first-sync date", () => {
  assert.deepEqual(visibleFirstSyncDates("all", DATES), DATES);
  assert.deepEqual(visibleFirstSyncDates(undefined, DATES), DATES);
  assert.equal(isFirstSyncDate(DATES, "2026-03-01"), true);
  assert.equal(visibleFirstSyncDates("lr2", undefined), undefined);
  assert.equal(isFirstSyncDate(undefined, "2026-01-01"), false);
});

test("bmzDriverState: incoming bmz_* value activates BMZ with that rule", () => {
  assert.deepEqual(bmzDriverState("bmz_lr2oraja_dx", "bmz_beatoraja", null), { active: true, rule: "bmz_lr2oraja_dx" });
});

test("bmzDriverState: LR2/Beatoraja keep the remembered rule for re-entry", () => {
  assert.deepEqual(bmzDriverState("lr2", "bmz_lr2oraja", null), { active: false, rule: "bmz_lr2oraja" });
  assert.deepEqual(bmzDriverState("beatoraja", "bmz_lr2oraja_dx", "bmz_lr2oraja"), { active: false, rule: "bmz_lr2oraja_dx" });
});

test("bmzDriverState: with nothing remembered, uses the caller default then bmz_beatoraja", () => {
  assert.deepEqual(bmzDriverState("lr2", null, "bmz_lr2oraja_dx"), { active: false, rule: "bmz_lr2oraja_dx" });
  assert.deepEqual(bmzDriverState("lr2", null, null), { active: false, rule: "bmz_beatoraja" });
  assert.deepEqual(bmzDriverState("beatoraja", undefined, "lr2"), { active: false, rule: "bmz_beatoraja" });
});

test("env label compare: legacy pairs keep the production localeCompare order", () => {
  const sorted = ["MIX", "LR", "", "BR"].sort(compareEnvLabels);
  assert.deepEqual(sorted, ["", "BR", "LR", "MIX"]);
  assert.equal(compareEnvLabels("LR", "BR"), "LR".localeCompare("BR"));
});

test("env label compare: BMZ labels sort after every non-BMZ label, consistently", () => {
  assert.deepEqual(["BMZ", "MIX", "", "LR", "BR"].sort(compareEnvLabels), ["", "BR", "LR", "MIX", "BMZ"]);
  assert.ok(compareEnvLabels("BMZ", "MIX") > 0);
  assert.ok(compareEnvLabels("MIX", "BMZ") < 0);
  assert.equal(compareEnvLabels("BMZ", "BMZ"), 0);
  assert.equal(compareEnvLabels(null, undefined), 0);
});
