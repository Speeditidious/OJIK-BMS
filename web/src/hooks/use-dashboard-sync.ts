import { useCallback, useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient, type Query } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { RatingUpdateStatusResponse } from "@/hooks/use-analysis";
import {
  SYNC_DELAYED_AFTER_MS,
  SYNC_IDLE_POLL_MS,
  getSyncPollInterval,
  isDashboardQueryForUser,
  isPendingResponse,
  readGeneration,
  readPublishedVersion,
  retainPublishedVersion,
  shouldInvalidateOnSyncChange,
  type SyncSnapshot,
} from "@/lib/dashboard-sync-core.mjs";

function localToday(): string {
  const now = new Date();
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
}

async function fetchSyncSnapshot(userId: string): Promise<SyncSnapshot> {
  const today = localToday();
  const params = new URLSearchParams({ from: today, to: today, user_id: userId });
  const status = await api.get<RatingUpdateStatusResponse>(`/analysis/rating-update-status?${params}`);
  const generation = readGeneration(status);
  // Without a generation identity, a sync that starts and finishes between two
  // polls is only visible through the profile's last sync time.
  const lastSyncedAt = generation === null
    ? (await api.get<{ last_synced_at?: string | null }>(`/users/by-id/${userId}`)).last_synced_at ?? null
    : null;
  return {
    pending: status.pending,
    generation,
    lastSyncedAt,
    publishedVersion: readPublishedVersion(status),
  };
}

/**
 * The single status poll of a dashboard. It runs while the page is visible, even
 * when nothing is pending, so external client syncs are noticed. On a change it
 * invalidates this user's queries; React Query keeps their old data on screen.
 */
export function useDashboardSyncMonitor(userId: string, isOwner: boolean) {
  const queryClient = useQueryClient();
  const pendingSinceRef = useRef<{ userId: string; at: number } | null>(null);
  const previousRef = useRef<{ userId: string; snapshot: SyncSnapshot } | null>(null);
  const reconciledAtRef = useRef(new Map<string, number>());

  const isUserQuery = useCallback(
    (query: Query) => isDashboardQueryForUser(query.queryKey, userId, isOwner),
    [userId, isOwner],
  );

  const hasPendingView = () =>
    queryClient
      .getQueryCache()
      .findAll({ type: "active", predicate: isUserQuery })
      .some((query) => isPendingResponse(query.state.data));

  const trackPending = (pending: boolean): number => {
    if (!pending) {
      pendingSinceRef.current = null;
      return 0;
    }
    if (pendingSinceRef.current?.userId !== userId) {
      pendingSinceRef.current = { userId, at: Date.now() };
    }
    return Date.now() - pendingSinceRef.current.at;
  };

  const { data, dataUpdatedAt, errorUpdatedAt, isFetchedAfterMount, refetch } = useQuery({
    queryKey: ["analysis", "rating-update-status", userId],
    queryFn: () => fetchSyncSnapshot(userId),
    enabled: !!userId,
    refetchInterval: (query) => {
      const pending = Boolean(query.state.data?.pending) || hasPendingView();
      return getSyncPollInterval(pending, trackPending(pending));
    },
    refetchOnWindowFocus: "always",
    refetchOnReconnect: "always",
    staleTime: 0,
    // Outlives the data queries, so a remount can still compare with what they saw.
    gcTime: 30 * 60 * 1000,
  });

  // React Query only follows visibility changes. Switching back from the desktop
  // client can leave the page visible and only move window focus.
  useEffect(() => {
    const onFocus = () => void refetch({ cancelRefetch: false });
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [refetch]);

  useEffect(() => {
    if (!data) return;
    const previous = previousRef.current?.userId === userId ? previousRef.current.snapshot : null;
    previousRef.current = { userId, snapshot: retainPublishedVersion(previous, data) };

    if (shouldInvalidateOnSyncChange(previous, data)) {
      void queryClient.invalidateQueries({ predicate: isUserQuery });
      return;
    }
    if (data.pending) return;

    // A view can still hold a pending response when publication fell between
    // polls. Refetch it, at most once per idle interval.
    const now = Date.now();
    void queryClient.invalidateQueries({
      predicate: (query) => {
        if (!isUserQuery(query) || !isPendingResponse(query.state.data)) return false;
        if (query.state.dataUpdatedAt >= dataUpdatedAt) return false;
        if (now - (reconciledAtRef.current.get(query.queryHash) ?? 0) < SYNC_IDLE_POLL_MS) return false;
        reconciledAtRef.current.set(query.queryHash, now);
        return true;
      },
    });
  }, [data, dataUpdatedAt, isUserQuery, queryClient, userId]);

  const pending = Boolean(data?.pending);
  // Re-evaluated on every poll result or failure (both re-render this hook).
  const lastPolledAt = Math.max(dataUpdatedAt, errorUpdatedAt);
  const [pendingSince, setPendingSince] = useState<{ userId: string; at: number } | null>(null);
  if (!pending) {
    if (pendingSince) setPendingSince(null);
  } else if (isFetchedAfterMount && pendingSince?.userId !== userId) {
    // Cached results are skipped: their age is not time spent watching.
    setPendingSince({ userId, at: lastPolledAt });
  }
  const delayed = pending
    && pendingSince?.userId === userId
    && lastPolledAt - pendingSince.at >= SYNC_DELAYED_AFTER_MS;

  return { pending, delayed };
}
