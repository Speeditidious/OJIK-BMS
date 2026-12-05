"use client";

import React, { useState, useMemo, useCallback } from "react";
import { useTranslation } from "react-i18next";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { cn } from "@/lib/utils";
import type {
  ScoreUpdatesResponse,
  ScoreUpdateBase,
  ClearTypeUpdateItem,
  ExscoreUpdateItem,
  MaxComboUpdateItem,
  MinBPUpdateItem,
} from "@/types";
import {
  TableLevelBadges,
  compareByTableLevels,
  type TableLevelRef,
} from "@/components/common/TableLevelBadges";
import { clearText } from "@/components/dashboard/RecentActivity";
import type { ClientTypeFilter } from "@/hooks/use-analysis";
import { useScoreUpdates } from "@/hooks/use-analysis";
import { CLEAR_ROW_CLASS, ARRANGEMENT_KANJI, parseArrangement, makeTableCopyHandler } from "@/lib/fumen-table-utils";
import { CourseRowDetail, FumenRowDetail } from "@/components/fumen/FumenRowDetail";
import { shouldToggleFumenRow } from "@/lib/fumen-row-toggle-core.mjs";
import { UnavailableValue } from "@/components/common/UnavailableValue";
import { fumenArtistText, fumenTitleText } from "@/lib/fumen-display";
import { compareTitles } from "@/lib/bms-sort";
import { formatRateDelta, formatRatePercent } from "@/lib/rate-format";
import { useScoreUpdatesPrefs, useUpdateScoreUpdatesPrefs, useDayStatSheetPrefs, useUpdateDayStatSheetPrefs } from "@/hooks/use-preferences";
import { useAuthStore } from "@/stores/auth";
import { UpdateSections } from "@/components/dashboard/UpdateSections";
import { songHref } from "@/lib/song-href";
import {
  RANK_SORT_ORDER,
  formatScoreRankLabel,
} from "@/lib/score-rank-display-core.mjs";
import { resolveCourseClearDisplay } from "@/lib/course-update-clear-core.mjs";
import { clearTdClass, rankTdClass } from "@/lib/score-cell-class";
import { GoalAchievementList } from "@/components/goals/GoalAchievementList";
import { envSortIndex } from "@/lib/client-types";

// ── Helpers ───────────────────────────────────────────────────────────────────

const CLEAR_TYPE_LABELS_SIMPLE: Record<number, string> = {
  0: "NO PLAY", 1: "FAILED", 2: "ASSIST", 3: "EASY", 4: "NORMAL",
  5: "HARD", 6: "EX HARD", 7: "FULL COMBO", 8: "PERFECT", 9: "MAX",
};

// Re-exported for existing external callers — the canonical definitions now
// live in @/lib/score-cell-class (GoalFilterBar / GoalCard need them without
// importing this module, to avoid a ScoreUpdates <-> goals circular import).
export { clearTdClass, rankTdClass };

function formatDate(ts: string | null): string {
  if (!ts) return "";
  const d = new Date(ts);
  return `${d.getMonth() + 1}/${d.getDate()}`;
}

function buildSongHref(
  fumen: {
    fumen_id?: string | null;
    fumen_sha256?: string | null;
    fumen_md5?: string | null;
    sha256?: string | null;
    md5?: string | null;
  },
  userId?: string,
): string {
  const sha256 = fumen.fumen_sha256 ?? fumen.sha256 ?? null;
  const md5 = fumen.fumen_md5 ?? fumen.md5 ?? null;
  if (!sha256 && !md5) return "#";
  return songHref({ fumen_id: fumen.fumen_id, sha256, md5 }, userId);
}

function FumenTitleCell({
  item,
  userId,
  className,
  artistClassName = "text-caption max-w-full truncate opacity-70",
}: {
  item: {
    title?: string | null;
    artist?: string | null;
    fumen_id?: string | null;
    fumen_sha256?: string | null;
    fumen_md5?: string | null;
    sha256?: string | null;
    md5?: string | null;
    source_client?: string | null;
    source_client_detail?: Record<string, string | null> | null;
    client_type?: string | null;
  };
  userId?: string;
  className?: string;
  artistClassName?: string;
}) {
  const displayTitle = fumenTitleText(item.title, "(Unknown)");
  const displayArtist = fumenArtistText(item.artist);
  const hasHash = Boolean(item.fumen_sha256 || item.fumen_md5 || item.sha256 || item.md5);

  return (
    <td className={className} data-title={displayTitle} data-artist={displayArtist}>
      <div className="max-w-full truncate">
        {hasHash ? (
          <a
            href={buildSongHref(item, userId)}
            className="text-label hover:text-primary transition-colors"
          >
            {displayTitle}
          </a>
        ) : (
          <span className="text-label">{displayTitle}</span>
        )}
      </div>
      {displayArtist && <div className={artistClassName}>{displayArtist}</div>}
    </td>
  );
}

// ── Merged course update (clear + score in one row) ────────────────────────────

interface MergedCourseUpdate {
  detail_score_id: string;
  course_hash: string | null;
  course_name: string | null;
  dan_title: string | null;
  client_type: string;
  recorded_at: string | null;
  previousState?: {
    clear_type: number | null;
    exscore: number | null;
    rate: number | null;
    rank: string | null;
    min_bp: number | null;
    max_combo: number | null;
  } | null;
  currentState?: {
    clear_type: number | null;
    exscore: number | null;
    rate: number | null;
    rank: string | null;
    min_bp: number | null;
    max_combo: number | null;
  } | null;
  options?: Record<string, unknown> | null;
  clear?: { prev: number | null; new: number | null };
  score?: {
    prev: number | null;
    new: number | null;
    prev_rank: string | null;
    new_rank: string | null;
    prev_max_minus_score: number | null;
    new_max_minus_score: number | null;
  };
  rate?: { prev: number | null; new: number | null };
  bp?: { prev: number | null; new: number | null };
  playCount?: { prev: number | null; new: number | null };
}

function isFirstClear(prevClear: number | null | undefined, newClear: number | null | undefined): boolean {
  // ASSIST EASY(2) is not a clear. EASY CLEAR(3) or above counts as a real clear.
  return (prevClear == null || prevClear < 3) && (newClear != null && newClear >= 3);
}

export function buildMergedCourses(data: ScoreUpdatesResponse): MergedCourseUpdate[] {
  const map = new Map<string, MergedCourseUpdate>();

  function getOrCreateCourse(item: ScoreUpdateBase): MergedCourseUpdate {
    const key = `${item.detail_score_id}_${item.course_name}_${item.client_type}`;
    if (!map.has(key)) {
      map.set(key, {
        detail_score_id: item.detail_score_id,
        course_hash: item.course_hash,
        course_name: item.course_name,
        dan_title: item.dan_title,
        client_type: item.client_type,
        recorded_at: item.recorded_at,
        previousState: item.previous_state ?? null,
        currentState: item.current_state ?? null,
        options: item.options,
      });
    }
    return map.get(key)!;
  }

  for (const item of data.clear_type_updates) {
    if (!item.is_course) continue;
    getOrCreateCourse(item).clear = { prev: item.prev_clear_type, new: item.new_clear_type };
  }
  for (const item of data.exscore_updates) {
    if (!item.is_course) continue;
    const entry = getOrCreateCourse(item);
    entry.score = {
      prev: item.prev_exscore,
      new: item.new_exscore,
      prev_rank: item.prev_rank,
      new_rank: item.new_rank,
      prev_max_minus_score: item.prev_max_minus_score,
      new_max_minus_score: item.new_max_minus_score,
    };
    entry.rate = { prev: item.prev_rate, new: item.new_rate };
  }
  for (const item of data.min_bp_updates) {
    if (!item.is_course) continue;
    getOrCreateCourse(item).bp = { prev: item.prev_min_bp, new: item.new_min_bp };
  }
  for (const item of data.play_count_updates) {
    if (!item.is_course) continue;
    getOrCreateCourse(item).playCount = { prev: item.prev_play_count, new: item.new_play_count };
  }
  return Array.from(map.values());
}

export function CourseSectionTable({
  title,
  count,
  children,
}: {
  title: string;
  count: number;
  children: React.ReactNode;
}) {
  const { t } = useTranslation();
  const thCls = "px-2 py-2 font-medium whitespace-nowrap text-left";
  return (
    <div className="border border-border/40 rounded-lg overflow-hidden">
      <div
        data-day-sheet-split-block
        data-day-sheet-keep-with-next
        className="px-3 py-2 bg-muted/30 border-b border-border/40"
      >
        <p className="text-body font-semibold text-foreground">
          {title}{" "}
          <span className="text-muted-foreground font-normal text-label">({count})</span>
        </p>
      </div>
      <div className="overflow-auto">
        <table className="w-full text-label" style={{ minWidth: "730px" }}>
          <colgroup>
            <col style={{ width: "110px" }} />
            <col style={{ width: "130px" }} />
            <col />
            <col style={{ width: "80px" }} />
            <col style={{ width: "100px" }} />
            <col style={{ width: "75px" }} />
            <col style={{ width: "105px" }} />
            <col style={{ width: "75px" }} />
            <col style={{ width: "50px" }} />
          </colgroup>
          <thead className="sticky top-0 z-10 bg-background text-foreground border-b border-border/50">
            <tr>
              <th className={cn(thCls, "text-center")}>{t("dashboard.scoreUpdates.prev")}</th>
              <th className={cn(thCls, "text-center")}>{t("dashboard.scoreUpdates.current")}</th>
              <th className={thCls}>{t("dashboard.scoreUpdates.course")}</th>
              <th className={cn(thCls, "text-center")}>{t("dashboard.scoreUpdates.bp")}</th>
              <th className={cn(thCls, "text-center")}>{t("dashboard.scoreUpdates.rate")}</th>
              <th className={cn(thCls, "text-center")}>{t("dashboard.scoreUpdates.rank")}</th>
              <th className={cn(thCls, "text-center")}>{t("dashboard.scoreUpdates.score")}</th>
              <th className={cn(thCls, "text-center")}>{t("dashboard.scoreUpdates.plays")}</th>
              <th className={thCls}>{t("dashboard.scoreUpdates.option")}</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border/20">{children}</tbody>
        </table>
      </div>
    </div>
  );
}

export function CourseTableRow({ item, userId, asOf }: { item: MergedCourseUpdate; userId?: string; asOf?: string }) {
  const [isExpanded, setIsExpanded] = useState(false);
  const clearDisplay = resolveCourseClearDisplay({
    clear: item.clear ?? null,
    previousState: item.previousState ?? null,
    currentState: item.currentState ?? null,
  });
  const hasClearDisplay = clearDisplay.previous != null || clearDisplay.current != null;
  const previousClearCls = hasClearDisplay ? clearTdClass(clearDisplay.previous, true) : "";
  const currentClearCls = clearDisplay.current != null ? clearTdClass(clearDisplay.current) : "";
  const rowColorCls = currentClearCls;

  const bp = item.bp ?? null;
  const bpCurrent = item.currentState?.min_bp ?? null;
  const bpDiff = bp?.prev != null && bp.new != null ? bp.prev - bp.new : null;

  // Rate — same pattern as FumenRow: prefer dedicated rate field, fall back to currentState
  const rateVal = item.currentState?.rate ?? null;
  const rateLabel = rateVal != null ? formatRatePercent(rateVal) : null;

  // Rank — same pattern as FumenRow
  const rankNew = item.score?.new_rank ?? item.currentState?.rank ?? null;
  const rankPrev = item.score?.prev_rank ?? null;
  const rankNewLabel = formatScoreRankLabel(rankNew, item.score?.new_max_minus_score);
  const rankPrevLabel = formatScoreRankLabel(rankPrev, item.score?.prev_max_minus_score);

  // Score — same pattern as FumenRow
  const scoreNew = item.score?.new ?? item.currentState?.exscore ?? null;
  const scorePrev = item.score?.prev ?? null;
  const scoreDiff = scoreNew != null && scorePrev != null ? scoreNew - scorePrev : null;

  // Plays
  const playsNew = item.playCount?.new ?? null;
  const playsPrev = item.playCount?.prev ?? null;
  const playsDiff = playsNew != null && playsPrev != null ? playsNew - playsPrev : null;

  const arrangementName = parseArrangement(item.options ?? null, item.client_type);
  const optionLabel = arrangementName ? (ARRANGEMENT_KANJI[arrangementName] ?? arrangementName) : null;
  const canExpand = !!item.course_hash;

  function handleRowClick(e: React.MouseEvent<HTMLTableRowElement>) {
    if (!canExpand || !shouldToggleFumenRow(e.target as HTMLElement)) return;
    setIsExpanded((prev) => !prev);
  }

  return (
    <>
    <tr
      data-day-sheet-split-block
      className={cn(canExpand && "cursor-pointer")}
      onClick={handleRowClick}
    >
      {/* Prev */}
      <td className={cn(
        "px-2 py-2 whitespace-nowrap text-center",
        previousClearCls,
      )}>
        {hasClearDisplay ? (
          <span className="text-label row-prev">
            {CLEAR_TYPE_LABELS_SIMPLE[clearDisplay.previous ?? 0] ?? "?"}
          </span>
        ) : (
          <span className="text-label row-muted">—</span>
        )}
      </td>

      {/* Current */}
      <td className={cn("px-2 py-2 whitespace-nowrap text-center", currentClearCls)}>
        {clearDisplay.current != null ? (
          <span className="text-label font-semibold">
            {clearText(clearDisplay.current, item.client_type)}
          </span>
        ) : (
          <span className="row-muted">—</span>
        )}
      </td>

      {/* Course name — immediately after Prev/Current */}
      <td className={cn("px-2 py-2", rowColorCls)}>
        <div className="flex items-center gap-1.5 flex-wrap min-w-0">
          {item.dan_title && (
            <span className="text-label font-bold text-accent shrink-0">{item.dan_title}</span>
          )}
          <span className="text-label font-medium truncate">
            {item.course_name ?? "(Unknown course)"}
          </span>
        </div>
      </td>

      {/* BP */}
      <td className={cn("px-2 py-2 whitespace-nowrap text-center", rowColorCls)}>
        {bp?.prev != null ? (
          <div className="flex items-baseline gap-1 justify-center">
            <span className="text-label row-prev">{bp.prev} →</span>
            <span className="text-label font-semibold">{bp.new ?? "?"}</span>
            {bpDiff != null && bpDiff > 0 && (
              <span className="text-label font-bold opacity-75">▼{bpDiff}</span>
            )}
          </div>
        ) : bp?.new != null ? (
          <span className="text-label">{bp.new}</span>
        ) : bpCurrent != null ? (
          <span className="text-label">{bpCurrent}</span>
        ) : <span className="row-muted">—</span>}
      </td>

      {/* Rate — same pattern as FumenRow */}
      <td className={cn("px-2 py-2 whitespace-nowrap text-center", rowColorCls)}>
        {item.rate?.prev != null ? (
          <div className="flex items-baseline gap-1 justify-center">
            <span className="text-label row-prev">{formatRatePercent(item.rate.prev)} →</span>
            <span className="text-label font-semibold">{item.rate.new != null ? formatRatePercent(item.rate.new) : "?"}</span>
            {item.rate.new != null && item.rate.prev != null && item.rate.new - item.rate.prev > 0 && (
              <span className="text-label font-bold opacity-75">{formatRateDelta(item.rate.new - item.rate.prev)}</span>
            )}
          </div>
        ) : item.rate?.new != null ? (
          <span className="text-label">{formatRatePercent(item.rate.new)}</span>
        ) : rateLabel ? (
          <span className="text-label">{rateLabel}</span>
        ) : <span className="row-muted">—</span>}
      </td>

      {/* Rank */}
      <td className={cn("px-2 py-2 whitespace-nowrap text-center", rowColorCls)}>
        {item.score?.new_rank ? (
          rankPrevLabel ? (
            <span className="text-label">
              <span className="row-prev">{rankPrevLabel} → </span>
              <span className="font-semibold">{rankNewLabel}</span>
            </span>
          ) : (
            <span className="text-label">{rankNewLabel}</span>
          )
        ) : rankNew ? (
          <span className="text-label">{rankNewLabel}</span>
        ) : <span className="row-muted">—</span>}
      </td>

      {/* Score */}
      <td className={cn("px-2 py-2 whitespace-nowrap text-center", rowColorCls)}>
        {item.score?.prev != null ? (
          <div className="flex items-baseline gap-1 justify-center">
            <span className="text-label row-prev">{item.score.prev} →</span>
            <span className="text-label font-semibold">{item.score.new ?? "–"}</span>
            {scoreDiff != null && scoreDiff > 0 && (
              <span className="text-label font-bold opacity-75">▲{scoreDiff}</span>
            )}
          </div>
        ) : item.score?.new != null ? (
          <span className="text-label">{item.score.new}</span>
        ) : scoreNew != null ? (
          <span className="text-label">{scoreNew}</span>
        ) : <span className="row-muted">—</span>}
      </td>

      {/* Plays */}
      <td className={cn("px-2 py-2 whitespace-nowrap text-center", rowColorCls)}>
        {item.playCount?.prev != null ? (
          <div className="flex items-baseline gap-1 justify-center">
            <span className="text-label row-prev">{item.playCount.prev} →</span>
            <span className="text-label font-semibold">{item.playCount.new ?? "–"}</span>
            {playsDiff != null && playsDiff > 0 && (
              <span className="text-label font-bold opacity-75">▲{playsDiff}</span>
            )}
          </div>
        ) : item.playCount?.new != null ? (
          <span className="text-label">{item.playCount.new}</span>
        ) : <span className="row-muted">—</span>}
      </td>

      {/* Option */}
      <td className={cn("px-2 py-2 text-label", rowColorCls)}>
        {optionLabel ?? <span className="row-muted">—</span>}
      </td>
    </tr>
    {isExpanded && (
      <tr>
        <td colSpan={9} className="p-0 border-b border-border/20">
          <div className="border-t border-primary/20 bg-primary/5">
              <CourseRowDetail courseHash={item.course_hash} clientType={item.client_type} scoreId={item.detail_score_id} userId={userId} asOf={asOf} />
          </div>
        </td>
      </tr>
    )}
    </>
  );
}

// ── Shared section table wrapper ───────────────────────────────────────────────

const handleSectionTableCopy = makeTableCopyHandler(3, "tbody tr"); // col 0=Prev, 1=Current, 2=Level, 3=Title/Artist
const handleSectionTableCopyHidePrev = makeTableCopyHandler(1, "tbody tr"); // col 0=Level, 1=Title/Artist
const handleFumenTableCopy = makeTableCopyHandler(1, "tbody tr");   // col 0=Level, 1=Title/Artist

/** Scales a "Npx" width string by 1.5x; other formats (e.g. undefined) pass through unchanged. */
function widenPxWidth(width: string | undefined): string | undefined {
  const match = width?.match(/^(\d+(?:\.\d+)?)px$/);
  return match ? `${parseFloat(match[1]) * 1.5}px` : width;
}

export function SectionTable({
  title,
  count,
  showNewPlays,
  onToggleNewPlays,
  colWidths = ["110px", "120px", "100px", undefined],
  fullWidth,
  onToggleFullWidth,
  hidePrev,
  onToggleHidePrev,
  children,
}: {
  title: string;
  count: number;
  showNewPlays?: boolean;
  onToggleNewPlays?: () => void;
  /** [Prev, Current, Level, Title] — undefined = auto */
  colWidths?: [string?, string?, string?, string?];
  fullWidth?: boolean;
  onToggleFullWidth?: () => void;
  /** Hide the Prev/Current columns, showing just Level + Title/Artist. */
  hidePrev?: boolean;
  onToggleHidePrev?: () => void;
  children: React.ReactNode;
}) {
  const { t } = useTranslation();
  const thCls = "px-2 py-2 font-medium whitespace-nowrap text-left";
  const visibleColWidths = hidePrev ? [widenPxWidth(colWidths[2]), colWidths[3]] : colWidths;
  return (
    <div className="border border-border/40 rounded-lg overflow-hidden">
      <div
        data-day-sheet-split-block
        data-day-sheet-keep-with-next
        className="px-3 py-2 bg-muted/30 border-b border-border/40 flex items-center justify-between gap-2 flex-wrap"
      >
        <p className="text-body font-semibold text-foreground">
          {title}{" "}
          <span className="text-muted-foreground font-normal text-label">({count})</span>
        </p>
        <div className="flex items-center gap-3 flex-wrap" data-export-exclude>
          {onToggleFullWidth !== undefined && (
            <label className="flex items-center gap-1.5 cursor-pointer text-label text-muted-foreground select-none shrink-0">
              <input type="checkbox" checked={fullWidth ?? false} onChange={onToggleFullWidth} className="accent-primary" />
              {t("dashboard.daySheet.fullWidth")}
            </label>
          )}
          {onToggleNewPlays !== undefined && (
            <label className="flex items-center gap-1.5 cursor-pointer text-label text-muted-foreground select-none shrink-0">
              <input
                type="checkbox"
                checked={showNewPlays ?? true}
                onChange={onToggleNewPlays}
                className="accent-primary"
              />
              {t("dashboard.scoreUpdates.includeNewPlays")}
            </label>
          )}
          {onToggleHidePrev !== undefined && (
            <label className="flex items-center gap-1.5 cursor-pointer text-label text-muted-foreground select-none shrink-0">
              <input
                type="checkbox"
                checked={hidePrev ?? false}
                onChange={onToggleHidePrev}
                className="accent-primary"
              />
              {t("dashboard.scoreUpdates.hidePrev")}
            </label>
          )}
        </div>
      </div>
      <div className="overflow-auto">
        <table
          className="w-full table-fixed text-label"
          onCopy={hidePrev ? handleSectionTableCopyHidePrev : handleSectionTableCopy}
        >
          <colgroup>
            {visibleColWidths.map((w, i) => (
              <col key={i} style={w ? { width: w } : undefined} />
            ))}
          </colgroup>
          <thead className="sticky top-0 z-10 bg-background text-foreground border-b border-border/50">
            <tr>
              {!hidePrev && (
                <>
                  <th className={cn(thCls, "text-center")}>{t("dashboard.scoreUpdates.prev")}</th>
                  <th className={cn(thCls, "text-center")}>{t("dashboard.scoreUpdates.current")}</th>
                </>
              )}
              <th className={thCls}>{t("dashboard.scoreUpdates.level")}</th>
              <th className={thCls}>{t("common.fields.titleArtist")}</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border/20">{children}</tbody>
        </table>
      </div>
    </div>
  );
}

// ── Category tab row components ────────────────────────────────────────────────

function SummaryFumenRow({
  item,
  userId,
  asOf,
  children,
  className,
  colSpan = 4,
}: {
  item: ScoreUpdateBase;
  userId?: string;
  asOf?: string;
  children: React.ReactNode;
  className?: string;
  colSpan?: number;
}) {
  const [isExpanded, setIsExpanded] = useState(false);
  const canExpand = !!item.fumen_id;

  function handleRowClick(e: React.MouseEvent<HTMLTableRowElement>) {
    if (!canExpand || !shouldToggleFumenRow(e.target as HTMLElement)) return;
    setIsExpanded((prev) => !prev);
  }

  return (
    <>
      <tr
        data-day-sheet-split-block
        className={cn("transition-all", canExpand && "cursor-pointer hover:bg-secondary/30", className)}
        onClick={handleRowClick}
      >
        {children}
      </tr>
      {isExpanded && (
        <tr>
          <td colSpan={colSpan} className="p-0 border-b border-border/20">
            <div className="border-t border-primary/20 bg-primary/5">
              <FumenRowDetail fumenId={item.fumen_id} scoreId={item.detail_score_id} userId={userId} asOf={asOf} />
            </div>
          </td>
        </tr>
      )}
    </>
  );
}

export function LampUpgradeRow({
  item,
  userId,
  asOf,
  hidePrev,
}: {
  item: ClearTypeUpdateItem;
  userId?: string;
  asOf?: string;
  hidePrev?: boolean;
}) {
  const newCls = clearTdClass(item.new_clear_type);
  return (
    <SummaryFumenRow item={item} userId={userId} asOf={asOf} colSpan={hidePrev ? 2 : 4}>
      {!hidePrev && (
        <>
          <td className={cn("px-2 py-2 whitespace-nowrap text-center", clearTdClass(item.prev_clear_type, true))}>
            <span className="text-label row-prev">
              {CLEAR_TYPE_LABELS_SIMPLE[item.prev_clear_type ?? 0] ?? "?"}
            </span>
          </td>
          <td className={cn("px-2 py-2 whitespace-nowrap text-center font-semibold", newCls)}>
            {clearText(item.new_clear_type, item.client_type)}
          </td>
        </>
      )}
      <td className={cn("px-2 py-2", newCls)}>
        <TableLevelBadges levels={item.table_levels} className="font-bold" />
      </td>
      <FumenTitleCell item={item} userId={userId} className={cn("px-2 py-2", newCls)} />
    </SummaryFumenRow>
  );
}


export function ScoreUpgradeRow({
  item,
  userId,
  asOf,
  hidePrev,
}: {
  item: ExscoreUpdateItem;
  userId?: string;
  asOf?: string;
  hidePrev?: boolean;
}) {
  const scoreDiff =
    item.prev_exscore != null && item.new_exscore != null
      ? item.new_exscore - item.prev_exscore
      : null;
  const newCls = rankTdClass(item.new_rank);

  return (
    <SummaryFumenRow item={item} userId={userId} asOf={asOf} colSpan={hidePrev ? 2 : 4}>
      {!hidePrev && (
        <>
          <td className={cn("px-2 py-2 whitespace-nowrap text-center", rankTdClass(item.prev_rank, true))}>
            {item.prev_rank == null ? (
              <span className="text-label row-prev">NO PLAY</span>
            ) : (
              <div className="flex flex-col items-center gap-0.5">
                <span className="text-label row-prev">
                  {formatScoreRankLabel(item.prev_rank, item.prev_max_minus_score)}
                </span>
                <span className="text-label row-prev">{item.prev_exscore ?? "–"}</span>
              </div>
            )}
          </td>
          <td className={cn("px-2 py-2 whitespace-nowrap text-center", newCls)}>
            <div className="flex flex-col items-center gap-0.5">
              <span className="text-label font-semibold">
                {formatScoreRankLabel(item.new_rank, item.new_max_minus_score) ?? "–"}
              </span>
              <div className="flex items-baseline gap-1">
                <span className="text-label font-semibold">{item.new_exscore ?? "–"}</span>
                {scoreDiff != null && scoreDiff > 0 && (
                  <span className="text-label font-bold opacity-75">▲{scoreDiff}</span>
                )}
              </div>
            </div>
          </td>
        </>
      )}
      <td className={cn("px-2 py-2", newCls)}>
        <TableLevelBadges levels={item.table_levels} className="font-bold" />
      </td>
      <FumenTitleCell item={item} userId={userId} className={cn("px-2 py-2", newCls)} />
    </SummaryFumenRow>
  );
}

export function BPUpgradeRow({ item, userId, asOf }: { item: MinBPUpdateItem; userId?: string; asOf?: string }) {
  const prev = item.prev_min_bp;
  const next = item.new_min_bp;
  const diff = prev != null && next != null ? prev - next : null;

  return (
    <SummaryFumenRow item={item} userId={userId} asOf={asOf}>
      <td className="px-2 py-2 whitespace-nowrap text-center">
        <span className="text-label row-prev">
          {prev == null ? "NO PLAY" : prev}
        </span>
      </td>
      <td className="px-2 py-2 whitespace-nowrap text-center">
        <div className="inline-flex items-baseline gap-1.5">
          <span className="text-label font-semibold">{next ?? "–"}</span>
          {diff != null && diff > 0 && (
            <span className="text-label font-bold" style={{ color: "hsl(var(--clear-hard))" }}>
              ▼{diff}
            </span>
          )}
        </div>
      </td>
      <td className="px-2 py-2">
        <TableLevelBadges levels={item.table_levels} className="font-bold" />
      </td>
      <FumenTitleCell
        item={item}
        userId={userId}
        className="px-2 py-2"
        artistClassName="text-caption text-muted-foreground max-w-full truncate opacity-70"
      />
    </SummaryFumenRow>
  );
}

export function ComboUpgradeRow({ item, userId, asOf }: { item: MaxComboUpdateItem; userId?: string; asOf?: string }) {
  const prev = item.prev_max_combo;
  const next = item.new_max_combo;
  const diff = prev != null && next != null ? next - prev : null;

  return (
    <SummaryFumenRow item={item} userId={userId} asOf={asOf}>
      <td className="px-2 py-2 whitespace-nowrap text-center">
        <span className="text-label row-prev">
          {prev == null ? "NO PLAY" : prev}
        </span>
      </td>
      <td className="px-2 py-2 whitespace-nowrap text-center">
        <div className="inline-flex items-baseline gap-1.5">
          <span className="text-label font-semibold">{next ?? "–"}</span>
          {diff != null && diff > 0 && (
            <span className="text-label font-bold" style={{ color: "hsl(var(--clear-fc) / 0.85)" }}>
              ▲{diff}
            </span>
          )}
        </div>
      </td>
      <td className="px-2 py-2">
        <TableLevelBadges levels={item.table_levels} className="font-bold" />
      </td>
      <FumenTitleCell
        item={item}
        userId={userId}
        className="px-2 py-2"
        artistClassName="text-caption text-muted-foreground max-w-full truncate opacity-70"
      />
    </SummaryFumenRow>
  );
}

// ── Category tab ───────────────────────────────────────────────────────────────

function CategoryTab({ data, userId, asOf }: { data: ScoreUpdatesResponse; userId?: string; asOf?: string }) {
  const prefs = useDayStatSheetPrefs();
  const { mutate: updatePrefs } = useUpdateDayStatSheetPrefs();
  const { user, isInitialized } = useAuthStore();
  const canPersist = isInitialized && !!user;

  return (
    <UpdateSections
      data={data}
      userId={userId}
      asOf={asOf}
      prefs={prefs}
      onPrefsChange={canPersist ? (p) => updatePrefs(p) : undefined}
      variant="tab"
      goalSlot={<GoalAchievementList userId={userId} date={asOf} />}
    />
  );
}

// ── Fumen tab ──────────────────────────────────────────────────────────────────

interface MergedFumenUpdate {
  detail_score_id: string;
  fumen_id: string | null;
  sha256: string | null;
  md5: string | null;
  title: string | null;
  artist: string | null;
  table_levels: TableLevelRef[];
  client_type: string;
  source_client?: string | null;
  source_client_detail?: Record<string, string | null> | null;
  recorded_at: string | null;
  options: Record<string, unknown> | null;
  clear?: { prev: number | null; new: number | null };
  score?: {
    prev: number | null;
    new: number | null;
    prev_rank: string | null;
    new_rank: string | null;
    prev_max_minus_score: number | null;
    new_max_minus_score: number | null;
  };
  rate?: { prev: number | null; new: number | null };
  bp?: { prev: number | null; new: number | null };
  combo?: { prev: number | null; new: number | null };
  playCount?: { prev: number | null; new: number | null };
  currentState?: {
    clear_type: number | null;
    exscore: number | null;
    rate: number | null;
    rank: string | null;
    min_bp: number | null;
    max_combo: number | null;
  };
}

function buildMergedFumens(data: ScoreUpdatesResponse): MergedFumenUpdate[] {
  const map = new Map<string, MergedFumenUpdate>();

  function getOrCreate(
    detail_score_id: string,
    fumen_id: string | null,
    sha256: string | null,
    md5: string | null,
    title: string | null,
    artist: string | null,
    table_levels: TableLevelRef[],
    client_type: string,
    recorded_at: string | null,
    options: Record<string, unknown> | null,
    source_client?: string | null,
    source_client_detail?: Record<string, string | null> | null,
    currentState?: MergedFumenUpdate["currentState"],
  ): MergedFumenUpdate {
    const key = detail_score_id;
    if (!map.has(key)) {
      map.set(key, {
        detail_score_id,
        fumen_id,
        sha256,
        md5,
        title,
        artist,
        table_levels,
        client_type,
        source_client,
        source_client_detail,
        recorded_at,
        options,
        currentState,
      });
    }
    return map.get(key)!;
  }

  for (const item of data.clear_type_updates) {
    if (item.is_course) continue;
    const entry = getOrCreate(item.detail_score_id, item.fumen_id, item.fumen_sha256, item.fumen_md5, item.title, item.artist, item.table_levels, item.client_type, item.recorded_at, item.options, item.source_client, item.source_client_detail, item.current_state);
    entry.clear = { prev: item.prev_clear_type, new: item.new_clear_type };
    if (entry.bp == null && item.best_min_bp != null) {
      entry.bp = { prev: null, new: item.best_min_bp };
    }
  }

  for (const item of data.exscore_updates) {
    if (item.is_course) continue;
    const entry = getOrCreate(item.detail_score_id, item.fumen_id, item.fumen_sha256, item.fumen_md5, item.title, item.artist, item.table_levels, item.client_type, item.recorded_at, item.options, item.source_client, item.source_client_detail, item.current_state);
    entry.score = {
      prev: item.prev_exscore,
      new: item.new_exscore,
      prev_rank: item.prev_rank,
      new_rank: item.new_rank,
      prev_max_minus_score: item.prev_max_minus_score,
      new_max_minus_score: item.new_max_minus_score,
    };
    entry.rate = { prev: item.prev_rate, new: item.new_rate };
    if (entry.bp == null && item.best_min_bp != null) {
      entry.bp = { prev: null, new: item.best_min_bp };
    }
  }

  for (const item of data.min_bp_updates) {
    const entry = getOrCreate(item.detail_score_id, item.fumen_id, item.fumen_sha256, item.fumen_md5, item.title, item.artist, item.table_levels, item.client_type, item.recorded_at, item.options, item.source_client, item.source_client_detail, item.current_state);
    entry.bp = { prev: item.prev_min_bp, new: item.new_min_bp };
  }

  for (const item of data.max_combo_updates) {
    const entry = getOrCreate(item.detail_score_id, item.fumen_id, item.fumen_sha256, item.fumen_md5, item.title, item.artist, item.table_levels, item.client_type, item.recorded_at, item.options, item.source_client, item.source_client_detail, item.current_state);
    entry.combo = { prev: item.prev_max_combo, new: item.new_max_combo };
  }

  for (const item of data.play_count_updates) {
    if (item.is_course) continue;
    const entry = getOrCreate(item.detail_score_id, item.fumen_id, item.fumen_sha256, item.fumen_md5, item.title, item.artist, item.table_levels, item.client_type, item.recorded_at, item.options, item.source_client, item.source_client_detail, item.current_state);
    entry.playCount = { prev: item.prev_play_count, new: item.new_play_count };
  }

  return Array.from(map.values()).filter((f) => f.clear || f.score || f.bp || f.combo || f.playCount);
}

function FumenRow({
  fumen,
  userId,
  asOf,
  isExpanded,
  onToggle,
}: {
  fumen: MergedFumenUpdate;
  userId?: string;
  asOf?: string;
  isExpanded: boolean;
  onToggle: () => void;
}) {
  const displayClearType = fumen.clear?.new ?? fumen.currentState?.clear_type ?? null;
  const rowClass = displayClearType != null ? (CLEAR_ROW_CLASS[displayClearType] ?? "") : "";

  const scoreDiff =
    fumen.score?.prev != null && fumen.score?.new != null
      ? fumen.score.new - fumen.score.prev
      : null;

  const arrangementName = parseArrangement(fumen.options, fumen.client_type);
  const optionLabel = arrangementName ? (ARRANGEMENT_KANJI[arrangementName] ?? arrangementName) : null;

  const rate = fumen.currentState?.rate;
  const rateLabel = rate != null ? formatRatePercent(rate) : null;

  function handleRowClick(e: React.MouseEvent<HTMLTableRowElement>) {
    if (!shouldToggleFumenRow(e.target as HTMLElement)) return;
    onToggle();
  }

  return (
    <>
      <tr className={cn("transition-all cursor-pointer", rowClass || "hover:bg-secondary/50")} onClick={handleRowClick}>
        {/* Level */}
        <td className="px-2 py-2 align-top">
          <TableLevelBadges levels={fumen.table_levels} className="font-bold" />
        </td>

        {/* Title + Artist */}
        <FumenTitleCell
          item={fumen}
          userId={userId}
          className="px-2 py-2 align-top max-w-[220px]"
          artistClassName="text-caption row-muted max-w-full truncate"
        />

        {/* Lamp */}
        <td className="px-2 py-2 align-top text-label whitespace-nowrap text-center">
          {fumen.clear ? (
            <span>
              <span className="opacity-70">{CLEAR_TYPE_LABELS_SIMPLE[fumen.clear.prev ?? 0] ?? "?"}</span>
              <span className="opacity-70"> → </span>
              <span className="font-semibold">{clearText(fumen.clear.new, fumen.client_type)}</span>
            </span>
          ) : fumen.currentState?.clear_type != null ? (
            clearText(fumen.currentState.clear_type, fumen.client_type)
          ) : (
            <span className="row-muted">—</span>
          )}
        </td>

        {/* BP */}
        <td className="px-2 py-2 align-top text-label whitespace-nowrap text-center">
          {fumen.bp?.prev != null ? (
            <span>
              <span className="opacity-70">{fumen.bp.prev} →</span>
              <span className="font-semibold">{fumen.bp.new ?? "?"}</span>
              {fumen.bp.new != null && fumen.bp.prev - fumen.bp.new > 0 && (
                <span className="text-label font-bold opacity-75"> ▼{fumen.bp.prev - fumen.bp.new}</span>
              )}
            </span>
          ) : fumen.bp?.new != null ? (
            <span>{fumen.bp.new}</span>
          ) : fumen.currentState?.min_bp != null ? (
            <span>{fumen.currentState.min_bp}</span>
          ) : (
            <span className="row-muted">—</span>
          )}
        </td>

        {/* Rate */}
        <td className="px-2 py-2 align-top text-label whitespace-nowrap text-center">
          {fumen.rate?.prev != null ? (
            <span>
              <span className="opacity-70">{formatRatePercent(fumen.rate.prev)} →</span>
              <span className="font-semibold">{fumen.rate.new != null ? formatRatePercent(fumen.rate.new) : "?"}</span>
              {fumen.rate.new != null && fumen.rate.new - fumen.rate.prev > 0 && (
                <span className="text-label font-bold opacity-75"> {formatRateDelta(fumen.rate.new - fumen.rate.prev)}</span>
              )}
            </span>
          ) : fumen.rate?.new != null ? (
            <span>{formatRatePercent(fumen.rate.new)}</span>
          ) : rateLabel ? (
            <span>{rateLabel}</span>
          ) : (
            <span className="row-muted">—</span>
          )}
        </td>

        {/* Rank */}
        <td className="px-2 py-2 align-top text-label whitespace-nowrap text-center">
          {fumen.score?.new_rank ? (
            fumen.score.prev_rank ? (
              <span>
                <span className="opacity-70">{fumen.score.prev_rank} → </span>
                <span className="font-semibold">{fumen.score.new_rank}</span>
              </span>
            ) : (
              <span>{fumen.score.new_rank}</span>
            )
          ) : fumen.currentState?.rank ? (
            <span>{fumen.currentState.rank}</span>
          ) : (
            <span className="row-muted">—</span>
          )}
        </td>

        {/* Score */}
        <td className="px-2 py-2 align-top text-label whitespace-nowrap text-center">
          {fumen.score?.prev != null ? (
            <span>
              <span className="opacity-70">{fumen.score.prev} →</span>
              <span className="font-semibold">{fumen.score.new ?? "–"}</span>
              {scoreDiff != null && scoreDiff > 0 && (
                <span className="text-label font-bold opacity-75"> ▲{scoreDiff}</span>
              )}
            </span>
          ) : fumen.score?.new != null ? (
            <span>{fumen.score.new}</span>
          ) : fumen.currentState?.exscore != null ? (
            <span>{fumen.currentState.exscore}</span>
          ) : (
            <span className="row-muted">—</span>
          )}
        </td>

        {/* Plays */}
        <td className="px-2 py-2 align-top text-label whitespace-nowrap text-center">
          {fumen.playCount?.prev != null ? (
            <span>
              <span className="opacity-70">{fumen.playCount.prev} →</span>
              <span className="font-semibold">{fumen.playCount.new ?? "–"}</span>
              {fumen.playCount.new != null && fumen.playCount.new - fumen.playCount.prev > 0 && (
                <span className="text-label font-bold opacity-75"> ▲{fumen.playCount.new - fumen.playCount.prev}</span>
              )}
            </span>
          ) : fumen.playCount?.new != null ? (
            <span>{fumen.playCount.new}</span>
          ) : (
            <span className="row-muted">—</span>
          )}
        </td>

        {/* Option */}
        <td className="px-2 py-2 align-top text-label">
          {optionLabel ? (
            <span>{optionLabel}</span>
          ) : !fumen.options && fumen.client_type === "beatoraja" ? (
            <UnavailableValue reason="score_metadata_missing" />
          ) : (
            <span className="row-muted">—</span>
          )}
        </td>
      </tr>
      {isExpanded && (
        <tr>
          <td colSpan={9} className="p-0 border-b border-border/20">
            <div className="border-t border-primary/20 bg-primary/5">
              <FumenRowDetail fumenId={fumen.fumen_id} scoreId={fumen.detail_score_id} userId={userId} asOf={asOf} />
            </div>
          </td>
        </tr>
      )}
    </>
  );
}

type FumenSortKey = "recorded_at" | "level" | "title" | "lamp" | "score" | "bp" | "rate" | "rank" | "plays" | "option" | "env";

function FumenTab({
  data,
  userId,
  asOf,
  goalSlot,
}: {
  data: ScoreUpdatesResponse;
  userId?: string;
  asOf?: string;
  goalSlot?: React.ReactNode;
}) {
  const { t } = useTranslation();
  const [sortKey, setSortKey] = useState<FumenSortKey>("level");
  const [sortAsc, setSortAsc] = useState(true);
  const [expandedIds, setExpandedIds] = useState<Set<string>>(new Set());

  const toggleFumen = useCallback((id: string) => {
    setExpandedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, []);

  const baseFumens = useMemo(() => buildMergedFumens(data), [data]);
  const mergedCourses = useMemo(() => buildMergedCourses(data), [data]);

  const fumens = useMemo(() => {
    const sorted = [...baseFumens].sort((a, b) => {
      let cmp = 0;
      switch (sortKey) {
        case "recorded_at":
          cmp = (a.recorded_at ?? "").localeCompare(b.recorded_at ?? "");
          break;
        case "level":
          cmp = compareByTableLevels(a.table_levels, b.table_levels);
          break;
        case "title":
          cmp = compareTitles(fumenTitleText(a.title, ""), fumenTitleText(b.title, ""));
          break;
        case "lamp":
          cmp = ((a.clear?.new ?? a.currentState?.clear_type ?? -1)) - ((b.clear?.new ?? b.currentState?.clear_type ?? -1));
          break;
        case "score":
          cmp = ((a.score?.new ?? a.currentState?.exscore ?? -1)) - ((b.score?.new ?? b.currentState?.exscore ?? -1));
          break;
        case "bp":
          cmp = ((a.currentState?.min_bp ?? 99999)) - ((b.currentState?.min_bp ?? 99999));
          break;
        case "rank": {
          const ra = RANK_SORT_ORDER[a.score?.new_rank ?? a.currentState?.rank ?? "F"] ?? 99;
          const rb = RANK_SORT_ORDER[b.score?.new_rank ?? b.currentState?.rank ?? "F"] ?? 99;
          cmp = ra - rb;
          break;
        }
        case "rate":
          cmp = (a.currentState?.rate ?? -1) - (b.currentState?.rate ?? -1);
          break;
        case "plays":
          cmp = (a.playCount?.new ?? -1) - (b.playCount?.new ?? -1);
          break;
        case "option":
          cmp = (parseArrangement(a.options, a.client_type) ?? "").localeCompare(
            parseArrangement(b.options, b.client_type) ?? ""
          );
          break;
        case "env":
          cmp =
            envSortIndex(a.source_client ?? a.client_type) - envSortIndex(b.source_client ?? b.client_type) ||
            (a.source_client ?? a.client_type).localeCompare(b.source_client ?? b.client_type);
          break;
      }
      return sortAsc ? cmp : -cmp;
    });
    return sorted;
  }, [baseFumens, sortKey, sortAsc]);

  const toggleSort = (key: FumenSortKey) => {
    if (sortKey === key) setSortAsc((v: boolean) => !v);
    else { setSortKey(key); setSortAsc(false); }
  };

  const thClass = (key: FumenSortKey, center = false) =>
    cn(
      "px-2 py-2 font-medium select-none whitespace-nowrap cursor-pointer hover:text-foreground transition-colors",
      center ? "text-center" : "text-left",
    );

  const sortIcon = (colKey: FumenSortKey) => {
    if (sortKey === colKey) {
      return <span className="ml-1">{sortAsc ? "↑" : "↓"}</span>;
    }
    return <span className="ml-1 text-muted-foreground/35">⇅</span>;
  };

  const empty = mergedCourses.length === 0 && fumens.length === 0;

  if (empty) {
    return (
      <p className="text-body text-muted-foreground text-center py-8">
        {t("dashboard.scoreUpdates.noUpdates")}
      </p>
    );
  }

  return (
    <div className="space-y-4">
      {goalSlot}
      {mergedCourses.length > 0 && (
        <CourseSectionTable title={t("dashboard.scoreUpdates.courseRecords")} count={mergedCourses.length}>
          {mergedCourses.map((c, i) => (
            <CourseTableRow key={i} item={c} userId={userId} asOf={asOf} />
          ))}
        </CourseSectionTable>
      )}

      {fumens.length > 0 && (
        <div className="border border-border/40 rounded-lg overflow-hidden">
          <div className="overflow-auto max-h-[480px]">
            <table className="w-full text-label min-w-[680px]" onCopy={handleFumenTableCopy}>
              <colgroup>
                <col style={{ width: "100px" }} />
                <col />
                <col style={{ width: "140px" }} />
                <col style={{ width: "100px" }} />
                <col style={{ width: "120px" }} />
                <col style={{ width: "90px" }} />
                <col style={{ width: "120px" }} />
                <col style={{ width: "90px" }} />
                <col style={{ width: "50px" }} />
              </colgroup>
              <thead className="sticky top-0 z-10 bg-background text-foreground border-b border-border/50">
                <tr>
                  <th className={thClass("level")} onClick={() => toggleSort("level")}>{t("dashboard.scoreUpdates.level")}{sortIcon("level")}</th>
                  <th className={thClass("title")} onClick={() => toggleSort("title")}>{t("common.fields.titleArtist")}{sortIcon("title")}</th>
                  <th className={thClass("lamp", true)} onClick={() => toggleSort("lamp")}>{t("dashboard.scoreUpdates.clear")}{sortIcon("lamp")}</th>
                  <th className={thClass("bp", true)} onClick={() => toggleSort("bp")}>{t("dashboard.scoreUpdates.bp")}{sortIcon("bp")}</th>
                  <th className={thClass("rate", true)} onClick={() => toggleSort("rate")}>{t("dashboard.scoreUpdates.rate")}{sortIcon("rate")}</th>
                  <th className={thClass("rank", true)} onClick={() => toggleSort("rank")}>{t("dashboard.scoreUpdates.rank")}{sortIcon("rank")}</th>
                  <th className={thClass("score", true)} onClick={() => toggleSort("score")}>{t("dashboard.scoreUpdates.score")}{sortIcon("score")}</th>
                  <th className={thClass("plays", true)} onClick={() => toggleSort("plays")}>{t("dashboard.scoreUpdates.plays")}{sortIcon("plays")}</th>
                  <th className={thClass("option")} onClick={() => toggleSort("option")}>{t("dashboard.scoreUpdates.option")}{sortIcon("option")}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/30">
                {fumens.map((fumen, i) => {
                  const fumenKey = fumen.detail_score_id ?? fumen.fumen_id ?? fumen.sha256 ?? fumen.md5 ?? String(i);
                  return (
                    <FumenRow
                      key={fumenKey}
                      fumen={fumen}
                      userId={userId}
                      asOf={asOf}
                      isExpanded={expandedIds.has(fumenKey)}
                      onToggle={() => toggleFumen(fumenKey)}
                    />
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}

// ── Main component ─────────────────────────────────────────────────────────────

export type ScoreUpdatesViewMode = "daySheet" | "summary" | "rating" | "all";

interface ScoreUpdatesProps {
  clientType?: ClientTypeFilter;
  date?: string;
  limit?: number;
  ratingSlot?: React.ReactNode;
  ratingBadgeCount?: number;
  userId?: string;
  /** Controlled view mode. If provided, internal useState is not used. */
  viewMode?: ScoreUpdatesViewMode;
  /** Called when user changes view mode. Required when `viewMode` prop is provided. */
  onViewModeChange?: (v: ScoreUpdatesViewMode) => void;
  /** Rendered in the card header right side — used for the day-note popover icon. */
  noteSlot?: React.ReactNode;
  /** Rendered in the daySheet tab — pass <DayStatSheet /> from parent. */
  daySheetSlot?: React.ReactNode;
}

export function ScoreUpdates({
  clientType,
  date,
  limit = 50,
  ratingSlot,
  ratingBadgeCount = 0,
  userId,
  viewMode: viewModeProp,
  onViewModeChange,
  noteSlot,
  daySheetSlot,
}: ScoreUpdatesProps) {
  const { t } = useTranslation();
  const { data, isLoading } = useScoreUpdates(clientType, date, limit, userId);
  const [viewModeLocal, setViewModeLocal] = useState<ScoreUpdatesViewMode>("summary");
  // Controlled: use prop when provided; otherwise use local state
  const viewMode = viewModeProp !== undefined ? viewModeProp : viewModeLocal;
  function setViewMode(v: ScoreUpdatesViewMode) {
    if (onViewModeChange) onViewModeChange(v);
    else setViewModeLocal(v);
  }

  return (
    <Card>
      <CardHeader className="pb-2 flex flex-row items-center justify-between space-y-0">
        <CardTitle>{t("dashboard.scoreUpdates.cardTitle")}</CardTitle>
        {noteSlot}
      </CardHeader>
      <CardContent>
        {isLoading && (
          <div className="space-y-3">
            {[0, 1, 2].map((i) => (
              <div key={i} className="flex items-center gap-3">
                <div className="h-4 w-32 bg-muted rounded animate-pulse" />
                <div className="h-4 w-16 bg-muted rounded animate-pulse" />
              </div>
            ))}
          </div>
        )}

        {!isLoading && data && (
          <Tabs
            value={viewMode}
            onValueChange={(v) => setViewMode(v as ScoreUpdatesViewMode)}
          >
            <div className="flex justify-center mb-4">
              <TabsList>
                {daySheetSlot !== undefined && (
                  <TabsTrigger value="daySheet">{t("dashboard.scoreUpdates.dayStatSheetTab")}</TabsTrigger>
                )}
                <TabsTrigger value="summary">{t("dashboard.scoreUpdates.summaryTab")}</TabsTrigger>
                {ratingSlot !== undefined && (
                  <TabsTrigger value="rating">
                    {t("dashboard.scoreUpdates.ratingTab")}
                    {ratingBadgeCount > 0 && (
                      <span className="ml-1.5 inline-flex h-4 min-w-[16px] items-center justify-center rounded-full bg-primary/20 px-1.5 text-caption font-semibold text-primary">
                        {ratingBadgeCount}
                      </span>
                    )}
                  </TabsTrigger>
                )}
                <TabsTrigger value="all">{t("dashboard.scoreUpdates.allTab")}</TabsTrigger>
              </TabsList>
            </div>
            {daySheetSlot !== undefined && (
              <TabsContent value="daySheet">{daySheetSlot}</TabsContent>
            )}
            <TabsContent value="summary">
              <CategoryTab data={data} userId={userId} asOf={date} />
            </TabsContent>
            {ratingSlot !== undefined && (
              <TabsContent value="rating">{ratingSlot}</TabsContent>
            )}
            <TabsContent value="all">
              <FumenTab
                data={data}
                userId={userId}
                asOf={date}
                goalSlot={<GoalAchievementList userId={userId} date={date} />}
              />
            </TabsContent>
          </Tabs>
        )}
      </CardContent>
    </Card>
  );
}
