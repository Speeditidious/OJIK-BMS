import { useEffect, useRef, useState } from "react";
import { useQueries } from "@tanstack/react-query";
import { ratingBreakdownQueryOptions } from "@/hooks/use-analysis";
import type { RatingBreakdownResponse } from "@/lib/ranking-types";
import {
  findStaleSiblings,
  getSiblingRetryDelay,
  readGeneration,
} from "@/lib/dashboard-sync-core.mjs";

export interface CoherentBreakdown {
  data: RatingBreakdownResponse | undefined;
  isLoading: boolean;
}

/**
 * Live per-table breakdowns shown together on one day. While their generation
 * identities differ, the last coherent set stays on screen and the outdated
 * tables are retried.
 */
export function useCoherentRatingBreakdowns(tableSlugs: string[], date: string, userId: string) {
  const results = useQueries({
    queries: tableSlugs.map((tableSlug) => ratingBreakdownQueryOptions(tableSlug, date, userId)),
  });

  const stale = findStaleSiblings(
    results.map((result) => ({
      generation: readGeneration(result.data),
      updatedAt: result.dataUpdatedAt,
    })),
  );
  const mismatched = stale.length > 0;

  const scope = `${userId}:${date}`;
  const [coherent, setCoherent] = useState(() => ({
    scope,
    bySlug: new Map<string, RatingBreakdownResponse>(),
  }));
  const keptBySlug = coherent.scope === scope
    ? coherent.bySlug
    : new Map<string, RatingBreakdownResponse>();
  const nextBySlug = new Map(keptBySlug);
  if (!mismatched) {
    results.forEach((result, index) => {
      if (result.data) nextBySlug.set(tableSlugs[index], result.data);
    });
  }
  // Adjusted during render so a new coherent set shows without a stale frame.
  // The change check is what stops the re-render loop.
  if (
    coherent.scope !== scope ||
    [...nextBySlug].some(([slug, data]) => keptBySlug.get(slug) !== data)
  ) {
    setCoherent({ scope, bySlug: nextBySlug });
  }

  const resultsRef = useRef(results);
  // Must stay above the retry effect, whose timer reads the latest results.
  useEffect(() => {
    resultsRef.current = results;
  });
  const staleKey = stale.join(",");
  const attemptRef = useRef(0);
  const [retryTick, setRetryTick] = useState(0);

  useEffect(() => {
    if (!staleKey) {
      attemptRef.current = 0;
      return;
    }
    const timer = setTimeout(() => {
      attemptRef.current += 1;
      for (const index of staleKey.split(",").map(Number)) {
        void resultsRef.current[index]?.refetch({ cancelRefetch: false });
      }
      setRetryTick((tick) => tick + 1);
    }, getSiblingRetryDelay(attemptRef.current));
    return () => clearTimeout(timer);
  }, [staleKey, retryTick, scope]);

  const bySlug: Record<string, CoherentBreakdown> = {};
  tableSlugs.forEach((slug, index) => {
    const data = nextBySlug.get(slug);
    bySlug[slug] = {
      data,
      isLoading: !data && (mismatched || results[index].isLoading),
    };
  });

  return { bySlug, mismatched };
}
