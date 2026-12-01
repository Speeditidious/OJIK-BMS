/**
 * Pure rules for dashboard freshness (sync_load_optimization_plan.md 3-4 / 3-5).
 *
 * Assumed optional API fields:
 * - `pending` (or the existing `rating_updates_pending`): the result is not final yet.
 * - `generation_identity`: the user's input generation. It must be comparable
 *   between the live responses of one user, including across ranking tables.
 * - `published_version` (status response only): a nonnegative integer that grows
 *   with every publication, including repeats for one input generation.
 */

export const SYNC_IDLE_POLL_MS = 30 * 1000;
export const SYNC_FAST_POLL_MS = 3 * 1000;
export const SYNC_BACKOFF_POLL_MS = 10 * 1000;
export const SYNC_DELAYED_POLL_MS = 60 * 1000;
export const SYNC_FAST_WINDOW_MS = 30 * 1000;
export const SYNC_DELAYED_AFTER_MS = 10 * 60 * 1000;

export function isPendingResponse(data) {
  return data?.pending === true || data?.rating_updates_pending === true;
}

export function readGeneration(data) {
  const value = data?.generation_identity;
  return value === undefined || value === null ? null : String(value);
}

export function readPublishedVersion(data) {
  const value = data?.published_version;
  return Number.isSafeInteger(value) && value >= 0 ? value : null;
}

/**
 * The snapshot to compare the next poll against. A response without a publication
 * version keeps the last known one, so a publication is still noticed when such a
 * response (e.g. from an older server) falls between two versioned ones.
 */
export function retainPublishedVersion(previous, next) {
  const known = previous?.publishedVersion ?? null;
  if ((next.publishedVersion ?? null) !== null || known === null) return next;
  return { ...next, publishedVersion: known };
}

export function getSyncPollInterval(pending, pendingElapsedMs = 0) {
  if (!pending) return SYNC_IDLE_POLL_MS;
  if (pendingElapsedMs >= SYNC_DELAYED_AFTER_MS) return SYNC_DELAYED_POLL_MS;
  return pendingElapsedMs >= SYNC_FAST_WINDOW_MS ? SYNC_BACKOFF_POLL_MS : SYNC_FAST_POLL_MS;
}

/**
 * Whether the user's dashboard data must be refetched. Invalidates when pending
 * starts or ends, on every new publication, and when a whole sync happened between
 * two polls. Input generation changes during one pending window are ignored to
 * avoid a refetch per batch.
 */
export function shouldInvalidateOnSyncChange(previous, next) {
  if (!previous || !next) return false;
  if (previous.pending !== next.pending) return true;
  // Compared only when both are known: first seeing a version is not a publication.
  const before = previous.publishedVersion ?? null;
  const after = next.publishedVersion ?? null;
  if (before !== null && after !== null && before !== after) return true;
  if (next.pending) return false;
  return previous.generation !== next.generation || previous.lastSyncedAt !== next.lastSyncedAt;
}

// Position of the user ID in each query key. `null` means the last element.
const ANALYSIS_USER_INDEX = {
  summary: 3,
  heatmap: 4,
  activity: null,
  "recent-updates": 6,
  "rating-updates": 8,
  "rating-updates-aggregated": 7,
  "rating-breakdown": 4,
  "course-activity": 6,
  "grade-distribution": 3,
  "table-clear-distribution": 4,
  "score-updates": 5,
};

const ROOT_USER_INDEX = {
  "my-rank": 2,
  "ranking-history": 4,
  "ranking-contributions": 9,
  "user-profile": 1,
  goals: 2,
  "goal-achievements": 2,
  scoreRowDetail: 3,
  courseRowDetail: 4,
  "fumen-scores": 2,
};

/** The status poll itself is intentionally not matched. */
export function isDashboardQueryForUser(queryKey, userId, isOwner = false) {
  const [root, kind] = queryKey;
  const table = root === "analysis" ? ANALYSIS_USER_INDEX : ROOT_USER_INDEX;
  const name = root === "analysis" ? kind : root;
  if (!Object.prototype.hasOwnProperty.call(table, name)) return false;
  const index = table[name] ?? queryKey.length - 1;
  const owner = queryKey[index];
  // null / "me" keys address the signed-in viewer.
  return owner === userId || (isOwner && (owner === null || owner === "me"));
}

// ── Keep usable results while a pending response has nothing to show ─────────

const hasRatingUpdates = (rows) => rows.some((row) => (row.rating_updates ?? 0) > 0);

/** Heatmap / activity: play values are live, `rating_updates` is a stored derivative. */
export function retainActivitySeries(previous, next) {
  if (!previous || !isPendingResponse(next)) return next;
  if (next.data.length === 0) {
    return previous.data.length > 0 ? { ...next, data: previous.data } : next;
  }
  if (hasRatingUpdates(next.data) || !hasRatingUpdates(previous.data)) return next;

  const carried = new Map(
    previous.data
      .filter((row) => (row.rating_updates ?? 0) > 0)
      .map((row) => [row.date, row]),
  );
  const data = next.data.map((row) => {
    const old = carried.get(row.date);
    if (!old) return row;
    carried.delete(row.date);
    return { ...row, rating_updates: old.rating_updates };
  });
  // Rating-only days that the pending response left out entirely.
  data.push(...carried.values());
  data.sort((left, right) => left.date.localeCompare(right.date));
  return { ...next, data };
}

export function retainRankingHistory(previous, next) {
  if (!isPendingResponse(next) || next.points.length > 0 || !previous?.points.length) return next;
  return { ...next, points: previous.points };
}

export function retainRecentUpdates(previous, next) {
  if (!previous || !isPendingResponse(next)) return next;
  if ((next.rating_update_tables?.length ?? 0) > 0 || (next.day_summary?.rating_updates ?? 0) > 0) {
    return next;
  }
  const oldCount = previous.day_summary?.rating_updates;
  return {
    ...next,
    rating_update_tables: previous.rating_update_tables ?? next.rating_update_tables,
    day_summary: next.day_summary && oldCount
      ? { ...next.day_summary, rating_updates: oldCount }
      : next.day_summary,
  };
}

export function retainAggregatedRatingUpdates(previous, next) {
  const hasContent = (value) =>
    Boolean(value?.count) || Boolean(value?.dates?.length) || Boolean(value?.tables?.length);
  if (!isPendingResponse(next) || hasContent(next) || !hasContent(previous)) return next;
  return { ...next, count: previous.count, dates: previous.dates, tables: previous.tables };
}

export function retainMyRank(previous, next) {
  const unavailable = next.status === "pending" || (isPendingResponse(next) && next.status !== "ok");
  if (!unavailable || previous?.status !== "ok") return next;
  return { ...previous, pending: true };
}

/** A pending response without any completed calculation must not read as a final value. */
export function resolveMyRankStatus(raw) {
  return isPendingResponse(raw) && !raw.calculated_at ? "pending" : raw.status;
}

// ── Live sibling consistency ───────────────────────────────────────────────

/**
 * Indexes to refetch so that all siblings share the most recently received
 * generation. Empty means coherent. Responses without an identity are ignored.
 */
export function findStaleSiblings(siblings) {
  let latest = null;
  for (const sibling of siblings) {
    if (sibling.generation === null) continue;
    if (!latest || sibling.updatedAt > latest.updatedAt) latest = sibling;
  }
  if (!latest) return [];
  return siblings.flatMap((sibling, index) =>
    sibling.generation !== null && sibling.generation !== latest.generation ? [index] : [],
  );
}

/** Quick retries first, then a slow recovery cadence that never stops. */
export function getSiblingRetryDelay(attempt) {
  if (attempt === 0) return 500;
  return attempt < 4 ? SYNC_FAST_POLL_MS : SYNC_BACKOFF_POLL_MS;
}
