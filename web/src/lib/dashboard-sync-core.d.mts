import type {
  ActivityBarResponse,
  ActivityHeatmapResponse,
  AggregatedRatingUpdatesResponse,
  RecentUpdatesResponse,
} from "@/hooks/use-analysis";
import type { MyRankData, RankingHistoryResponse } from "@/lib/ranking-types";

export const SYNC_IDLE_POLL_MS: number;
export const SYNC_FAST_POLL_MS: number;
export const SYNC_BACKOFF_POLL_MS: number;
export const SYNC_DELAYED_POLL_MS: number;
export const SYNC_FAST_WINDOW_MS: number;
export const SYNC_DELAYED_AFTER_MS: number;

export function isPendingResponse(data: unknown): boolean;
export function readGeneration(data: unknown): string | null;
export function readPublishedVersion(data: unknown): number | null;
export interface SyncSnapshot {
  pending: boolean;
  generation: string | null;
  lastSyncedAt: string | null;
  publishedVersion?: number | null;
}
export function retainPublishedVersion(
  previous: SyncSnapshot | null,
  next: SyncSnapshot,
): SyncSnapshot;
export function getSyncPollInterval(pending: boolean, pendingElapsedMs?: number): number;
export function shouldInvalidateOnSyncChange(
  previous: SyncSnapshot | null,
  next: SyncSnapshot | null,
): boolean;
export function isDashboardQueryForUser(
  queryKey: readonly unknown[],
  userId: string,
  isOwner?: boolean,
): boolean;
export function retainActivitySeries<T extends ActivityHeatmapResponse | ActivityBarResponse>(
  previous: T | undefined,
  next: T,
): T;
export function retainRankingHistory(
  previous: RankingHistoryResponse | undefined,
  next: RankingHistoryResponse,
): RankingHistoryResponse;
export function retainRecentUpdates(
  previous: RecentUpdatesResponse | undefined,
  next: RecentUpdatesResponse,
): RecentUpdatesResponse;
export function retainAggregatedRatingUpdates(
  previous: AggregatedRatingUpdatesResponse | undefined,
  next: AggregatedRatingUpdatesResponse,
): AggregatedRatingUpdatesResponse;
export function retainMyRank(previous: MyRankData | undefined, next: MyRankData): MyRankData;
export function resolveMyRankStatus(raw: {
  status: MyRankData["status"];
  pending?: boolean;
  calculated_at?: string | null;
}): MyRankData["status"];
export function findStaleSiblings(
  siblings: Array<{ generation: string | null; updatedAt: number }>,
): number[];
export function getSiblingRetryDelay(attempt: number): number;
