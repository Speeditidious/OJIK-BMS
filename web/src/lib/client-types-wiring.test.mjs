import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { resources } from "./i18n/resources.mjs";

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), "utf8");

test("exact bmz_* filter is never narrowed to all in the dashboard", () => {
  const table = read("components/dashboard/TableClearSection.tsx");
  assert.doesNotMatch(table, /clientType === "lr2" \|\| clientType === "beatoraja" \?/);
  assert.match(table, /visibilityKeyFor\(clientType\)/);
  const dashboard = read("components/dashboard/UserDashboardContent.tsx");
  assert.match(dashboard, /useActivityHeatmap\(calYear, "bmz"/);
  assert.match(dashboard, /resolveDefaultBmzRule\(bmzPref, bmzRuleCounts\)/);
  assert.match(dashboard, /if \(isOwner\) updateBmzPref\.mutate\(rule\)/);
});

test("BMZ preference is only read for the owner and stored under dashboard_bmz_rule", () => {
  const prefs = read("hooks/use-preferences.ts");
  assert.match(prefs, /dashboard_bmz_rule/);
  assert.match(prefs, /useDashboardBmzRulePref\(enabled = true\)/);
});

const KEYS = [
  ["dashboard", "stats", "bmzRuleGroupAria"],
  ["dashboard", "stats", "clientGroupAria"],
  ["dashboard", "stats", "bmzRuleNoRecords"],
  ["fumenRowDetail", "clientLabel", "bmz_lr2oraja"],
  ["fumenRowDetail", "clientLabel", "bmz_beatoraja"],
  ["fumenRowDetail", "clientLabel", "bmz_lr2oraja_dx"],
  ["home", "activity", "recent", "client", "bmz"],
  ["settings", "display", "clientBmz"],
  ["goals", "setup", "bmzGroup"],
];

test("BMZ i18n keys exist in ko, en and ja", () => {
  for (const lang of ["ko", "en", "ja"]) {
    for (const path of KEYS) {
      let node = resources[lang].translation;
      for (const part of path) node = node?.[part];
      assert.equal(typeof node, "string", `${lang}:${path.join(".")}`);
    }
  }
});

test("calendar and recent activity filter first-sync dates by selected client before use", () => {
  const calendar = read("components/charts/ActivityCalendar.tsx");
  const recent = read("components/dashboard/RecentActivity.tsx");
  for (const src of [calendar, recent]) {
    assert.match(src, /visibleFirstSyncDates\(clientType, allFirstSyncDates\)/);
    assert.doesNotMatch(src, /firstSyncDates\?\.lr2 === (dateStr|d\.date|day\.date) \|\|/);
  }
  assert.match(read("components/dashboard/UserDashboardContent.tsx"), /firstSyncDates=\{firstSyncDates\}\s+clientType=\{activityClientType\}\s+dataLr2/);
});

test("BMZ group label is rule-specific in every language", () => {
  assert.equal(resources.ko.translation.goals.setup.bmzGroup, "BMZ 룰");
  assert.equal(resources.en.translation.goals.setup.bmzGroup, "BMZ rule");
  assert.equal(resources.ja.translation.goals.setup.bmzGroup, "BMZルール");
});

test("row artist lines are plain text again and the chip component is gone", () => {
  for (const file of [
    "components/dashboard/TableClearSection.tsx",
    "components/dashboard/ScoreUpdates.tsx",
    "components/tables/TableDetail.tsx",
    "components/songs/SongListTable.tsx",
    "components/ranking/ContributionTable.tsx",
  ]) {
    const src = read(file);
    assert.doesNotMatch(src, /ArtistLine|bmzSourceInfo|BmzSourceChip/, file);
    assert.match(src, /\{displayArtist && /, file);
  }
  assert.throws(() => read("components/common/BmzSourceChip.tsx"));
  assert.throws(() => read("components/common/SourceClientBadge.tsx"));
});

test("no BMZ-specific first-sync colour remains", () => {
  for (const file of [
    "components/charts/ActivityCalendar.tsx",
    "components/charts/ActivityHeatmap.tsx",
    "components/charts/ActivityBarChart.tsx",
    "app/globals.css",
  ]) {
    assert.doesNotMatch(read(file), /client-bmz/, file);
  }
  assert.doesNotMatch(read("components/charts/ActivityBarChart.tsx"), /bmzOnly/);
});

test("shared selector keeps a BMZ driver button and never emits the family value", () => {
  const src = read("components/common/ClientTypeButtons.tsx");
  assert.match(src, /bmzDriverState\(/);
  assert.doesNotMatch(src, /onChange\(\s*"bmz"\s*\)/);
  assert.match(read("components/ranking/RatingCalculatorDialog.tsx"), /defaultBmzRule=\{isBmzRule\(preferredClientType\)/);
});

test("song list keeps global total plays and adds a personal play-count column", () => {
  const src = read("components/songs/SongListTable.tsx");
  assert.match(src, /col="plays"/);
  assert.match(src, /col="personal_plays"/);
  assert.match(src, /item\.user_score\?\.play_count/);
  assert.match(src, /songs\.columns\.personalPlays/);
  assert.match(src, /isLoggedIn \? 16 : 10/);
  for (const lang of ["ko", "en", "ja"]) {
    assert.equal(typeof resources[lang].translation.songs.columns.personalPlays, "string", lang);
  }
});

test("env sorts use envSortIndex", () => {
  for (const file of ["components/tables/TableDetail.tsx", "components/dashboard/ScoreUpdates.tsx", "components/ranking/ContributionTable.tsx"]) {
    const src = read(file);
    assert.match(src, /envSortIndex/, file);
    assert.doesNotMatch(src, /compareEnvLabels/, file);
  }
});

test("activity summary and calendar ignore the dashboard client filter", () => {
  const dashboard = read("components/dashboard/UserDashboardContent.tsx");
  assert.match(dashboard, /const activityClientType: ClientTypeFilter = "all";/);
  assert.match(dashboard, /useActivityHeatmap\(calYear, activityClientType,/);
  assert.match(dashboard, /dataLr2=\{calLr2Data\?\.data\}/);
  // Clear distribution still follows the selected client.
  assert.match(dashboard, /clientType=\{clientType !== "all" \? clientType : undefined\}/);
});
