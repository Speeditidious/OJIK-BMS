import assert from "node:assert/strict";
import test from "node:test";

import {
  SYNC_DELAYED_AFTER_MS,
  findStaleSiblings,
  getSiblingRetryDelay,
  getSyncPollInterval,
  isDashboardQueryForUser,
  readPublishedVersion,
  resolveMyRankStatus,
  retainActivitySeries,
  retainAggregatedRatingUpdates,
  retainMyRank,
  retainPublishedVersion,
  retainRankingHistory,
  retainRecentUpdates,
  shouldInvalidateOnSyncChange,
} from "./dashboard-sync-core.mjs";

const snapshot = (pending, generation = null, lastSyncedAt = null) => ({ pending, generation, lastSyncedAt });

test("poll cadence backs off and never stops", () => {
  assert.equal(getSyncPollInterval(false), 30000);
  assert.equal(getSyncPollInterval(true, 0), 3000);
  assert.equal(getSyncPollInterval(true, 30000), 10000);
  assert.equal(getSyncPollInterval(true, SYNC_DELAYED_AFTER_MS), 60000);
});

test("sync start, publication and a sync between two polls all invalidate", () => {
  assert.equal(shouldInvalidateOnSyncChange(null, snapshot(false, "1")), false);
  assert.equal(shouldInvalidateOnSyncChange(snapshot(false, "1"), snapshot(true, "2")), true);
  assert.equal(shouldInvalidateOnSyncChange(snapshot(true, "2"), snapshot(false, "2")), true);
  assert.equal(shouldInvalidateOnSyncChange(snapshot(false, "2"), snapshot(false, "3")), true);
  assert.equal(
    shouldInvalidateOnSyncChange(snapshot(false, null, "a"), snapshot(false, null, "b")),
    true,
  );
  assert.equal(shouldInvalidateOnSyncChange(snapshot(false, "3"), snapshot(false, "3")), false);
  // No refetch per batch while one pending window continues.
  assert.equal(shouldInvalidateOnSyncChange(snapshot(true, "3"), snapshot(true, "4")), false);
});

const published = (pending, publishedVersion, generation = "7") => ({
  ...snapshot(pending, generation),
  publishedVersion,
});

/** Mirrors the monitor: one decision per poll against the retained baseline. */
const replayPolls = (polls) => {
  let previous = null;
  return polls.map((next) => {
    const invalidated = shouldInvalidateOnSyncChange(previous, next);
    previous = retainPublishedVersion(previous, next);
    return invalidated;
  });
};

test("only nonnegative integers are publication versions", () => {
  assert.equal(readPublishedVersion({ published_version: 0 }), 0);
  assert.equal(readPublishedVersion({ published_version: 12 }), 12);
  for (const value of [undefined, null, -1, 1.5, NaN, Infinity, "3"]) {
    assert.equal(readPublishedVersion({ published_version: value }), null);
  }
  assert.equal(readPublishedVersion({}), null);
  assert.equal(readPublishedVersion(undefined), null);
});

test("a publication for the same input generation invalidates once", () => {
  assert.deepEqual(
    replayPolls([published(false, 0), published(false, 1), published(false, 1), published(false, 2)]),
    [false, true, false, true],
  );
  // Also while more work is still pending.
  assert.deepEqual(
    replayPolls([published(true, 4), published(true, 5), published(true, 5, "8")]),
    [false, true, false],
  );
});

test("servers omitting the publication version keep the previous rules", () => {
  const legacy = (pending, generation, lastSyncedAt) => ({
    ...snapshot(pending, generation, lastSyncedAt),
    publishedVersion: readPublishedVersion({}),
  });
  assert.deepEqual(
    replayPolls([legacy(false, "7"), legacy(false, "7"), legacy(true, "8"), legacy(true, "9"), legacy(false, "9")]),
    [false, false, true, false, true],
  );
  assert.deepEqual(replayPolls([legacy(false, "7"), legacy(false, "8")]), [false, true]);
  assert.deepEqual(
    replayPolls([legacy(false, null, "a"), legacy(false, null, "a"), legacy(false, null, "b")]),
    [false, false, true],
  );
});

test("mixed old and new servers neither flap nor hide a publication", () => {
  // First seeing a version, or losing it, is not a publication.
  assert.deepEqual(
    replayPolls([published(false, null), published(false, 5), published(false, null), published(false, 5)]),
    [false, false, false, false],
  );
  assert.deepEqual(
    replayPolls([published(false, 5), published(false, null), published(false, null), published(false, 6)]),
    [false, false, false, true],
  );
});

test("invalidation is limited to the dashboard user", () => {
  const matches = (key, isOwner = false) => isDashboardQueryForUser(key, "u1", isOwner);
  assert.equal(matches(["analysis", "heatmap", 2026, "all", "u1"]), true);
  assert.equal(matches(["analysis", "heatmap", 2026, "all", "u2"]), false);
  assert.equal(matches(["analysis", "activity", "range", "a", "b", "all", "u1"]), true);
  assert.equal(matches(["analysis", "table-clear-distribution", "t", undefined, "u1", null]), true);
  assert.equal(matches(["ranking-history", "slug", "a", "b", "u1"]), true);
  assert.equal(matches(["my-rank", "slug", "u1"]), true);
  assert.equal(
    matches(["ranking-contributions", "slug", "rating", "top", "value", "desc", 1, 100, "", "u1", null]),
    true,
  );
  assert.equal(matches(["analysis", "summary", "all", null]), false);
  assert.equal(matches(["analysis", "summary", "all", null], true), true);
  assert.equal(matches(["goals", "active", "me"], true), true);
  assert.equal(matches(["analysis", "rating-update-status", "u1"]), false);
  assert.equal(matches(["activity", "recent", 10, 1]), false);
});

test("a pending empty response keeps the usable chart", () => {
  const history = { points: [{ date: "2026-01-01", exp: 1 }] };
  assert.deepEqual(retainRankingHistory(history, { points: [], pending: true }).points, history.points);
  // A completed empty result is valid.
  assert.deepEqual(retainRankingHistory(history, { points: [], pending: false }).points, []);
  assert.deepEqual(retainRankingHistory(undefined, { points: [], pending: true }).points, []);

  const aggregated = { count: 2, dates: [{ date: "2026-01-01", count: 2 }] };
  assert.equal(retainAggregatedRatingUpdates(aggregated, { dates: [], pending: true }).count, 2);
});

test("pending activity keeps stored rating counts and takes live play values", () => {
  const previous = {
    data: [
      { date: "2026-01-01", plays: 1, rating_updates: 3 },
      { date: "2026-01-02", plays: 0, rating_updates: 2 },
    ],
  };
  const result = retainActivitySeries(previous, {
    rating_updates_pending: true,
    data: [{ date: "2026-01-01", plays: 5, rating_updates: 0 }],
  });
  assert.deepEqual(result.data, [
    { date: "2026-01-01", plays: 5, rating_updates: 3 },
    { date: "2026-01-02", plays: 0, rating_updates: 2 },
  ]);
  assert.deepEqual(
    retainActivitySeries(previous, { rating_updates_pending: true, data: [] }).data,
    previous.data,
  );
  const final = { rating_updates_pending: false, data: [] };
  assert.equal(retainActivitySeries(previous, final), final);
});

test("pending day summary and rank keep their last completed values", () => {
  const result = retainRecentUpdates(
    { day_summary: { total_updates: 1, rating_updates: 4 }, rating_update_tables: [{ count: 4 }] },
    { rating_updates_pending: true, day_summary: { total_updates: 7 }, rating_update_tables: [] },
  );
  assert.equal(result.day_summary.total_updates, 7);
  assert.equal(result.day_summary.rating_updates, 4);
  assert.deepEqual(result.rating_update_tables, [{ count: 4 }]);

  assert.deepEqual(
    retainMyRank({ status: "ok", exp: 10 }, { status: "pending", exp: 0 }),
    { status: "ok", exp: 10, pending: true },
  );
  assert.equal(retainMyRank({ status: "ok" }, { status: "no_scores" }).status, "no_scores");
  assert.equal(resolveMyRankStatus({ status: "ok", pending: true, calculated_at: null }), "pending");
  assert.equal(resolveMyRankStatus({ status: "ok", pending: true, calculated_at: "x" }), "ok");
  assert.equal(resolveMyRankStatus({ status: "no_scores" }), "no_scores");
});

test("live siblings with different generations are retried against the latest one", () => {
  assert.deepEqual(
    findStaleSiblings([
      { generation: "4", updatedAt: 1 },
      { generation: "5", updatedAt: 2 },
      { generation: null, updatedAt: 3 },
    ]),
    [0],
  );
  assert.deepEqual(findStaleSiblings([{ generation: "5", updatedAt: 1 }, { generation: "5", updatedAt: 2 }]), []);
  assert.deepEqual(findStaleSiblings([{ generation: null, updatedAt: 1 }]), []);
  assert.equal(getSiblingRetryDelay(0), 500);
  assert.equal(getSiblingRetryDelay(100), 10000);
});
