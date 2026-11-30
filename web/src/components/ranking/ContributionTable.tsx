"use client";

import type { ReactNode } from "react";
import { useEffect, useMemo, useRef, useState, useCallback } from "react";
import { useTranslation } from "react-i18next";
import { useVirtualizer } from "@tanstack/react-virtual";
import { Calculator } from "lucide-react";
import { clearText } from "@/components/dashboard/RecentActivity";
import { RecordedAtCell } from "@/components/common/RecordedAtCell";
import { UnavailableValue } from "@/components/common/UnavailableValue";
import { FumenRowDetail } from "@/components/fumen/FumenRowDetail";
import { ARRANGEMENT_KANJI, parseArrangement } from "@/lib/fumen-table-utils";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { CLEAR_ROW_CLASS } from "@/lib/fumen-table-utils";
import { fumenArtistText, fumenTitleText } from "@/lib/fumen-display";
import type {
  RankingContributionEntry,
  RatingContributionMetric,
  RatingContributionSortBy,
} from "@/lib/ranking-types";
import { formatRateDelta, formatRatePercent } from "@/lib/rate-format";
import { songHref } from "@/lib/song-href";
import { formatTableLevelWithSymbolForDisplay } from "@/lib/table-level-display";
import { cn } from "@/lib/utils";
import { shouldToggleFumenRow } from "@/lib/fumen-row-toggle-core.mjs";
import { envSortIndex, sourceBadgeInfo } from "@/lib/client-types";

const ROW_HEIGHT = 44;
const MAX_TABLE_HEIGHT = 420;
const TITLE_COLLATOR = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
const RANK_GRADE_ORDER: Record<string, number> = {
  F: 0,
  E: 1,
  D: 2,
  C: 3,
  B: 4,
  A: 5,
  AA: 6,
  AAA: 7,
  "MAX-": 8,
  MAX: 9,
};

interface ContributionTableProps {
  entries: RankingContributionEntry[];
  metric: RatingContributionMetric;
  isLoading?: boolean;
  emptyMessage: string;
  totalEntries: number;
  previousTopKeys?: Set<string>;
  currentTopKeys?: Set<string>;
  topN?: number;
  allowSort?: boolean;
  sortBy?: RatingContributionSortBy;
  sortDir?: "asc" | "desc";
  onSortChange?: (sortBy: RatingContributionSortBy) => void;
  /**
   * "default"     — standard virtualized table (default)
   * "day-detail"  — comparison columns, center-aligned layout
   * "rating-detail" — no scroll/virtualization (for rating detail tab TOP view)
   */
  presentation?: "default" | "day-detail" | "rating-detail";
  userId?: string;
  asOf?: string | null;
  /**
   * When provided (and `metric === "rating"`), clicking the rating value
   * cell opens the what-if calculator for that entry instead of toggling
   * the row's expanded detail. Only wired in the plain (non-`SectionCard`)
   * row-rendering path — see `RatingDetailSection.tsx`.
   */
  onOpenCalculator?: (entry: RankingContributionEntry) => void;
}

type SectionKey = "kept" | "entered" | "dropped";

type SectionRow =
  | { kind: "ellipsis"; id: string }
  | { kind: "entry"; id: string; entry: RankingContributionEntry };

interface SectionModel {
  section: SectionKey;
  count: number;
  rows: SectionRow[];
}

interface TableColumn {
  key: ContributionColumnKey;
  width?: number;
  minWidth?: number;
  align: "left" | "center";
}

type ContributionColumnKey =
  | "rank"
  | "level"
  | "title"
  | "recorded_at"
  | "clear_type"
  | "min_bp"
  | "rate"
  | "rank_grade"
  | "arrangement"
  | "value";

const DEFAULT_COLUMNS: TableColumn[] = [
  { key: "rank", width: 72, align: "left" },
  { key: "level", width: 84, align: "left" },
  { key: "title", minWidth: 190, align: "left" },
  { key: "recorded_at", width: 100, align: "left" },
  { key: "clear_type", width: 110, align: "left" },
  { key: "min_bp", width: 84, align: "left" },
  { key: "rate", width: 100, align: "left" },
  { key: "rank_grade", width: 84, align: "left" },
  { key: "arrangement", width: 72, align: "left" },
  { key: "value", width: 200, align: "center" },
];

const DAY_DETAIL_COLUMNS: TableColumn[] = [
  { key: "rank", width: 120, align: "left" },
  { key: "level", width: 92, align: "left" },
  { key: "title", minWidth: 190, align: "left" },
  { key: "clear_type", width: 160, align: "center" },
  { key: "min_bp", width: 140, align: "center" },
  { key: "rate", width: 200, align: "center" },
  { key: "rank_grade", width: 116, align: "center" },
  { key: "arrangement", width: 72, align: "center" },
  { key: "value", width: 220, align: "center" },
];

function contributionKey(entry: RankingContributionEntry): string {
  return entry.sha256 ?? entry.md5 ?? `${entry.rank}-${entry.title}`;
}

function compareNullableString(left: string | null | undefined, right: string | null | undefined): number {
  if (!left && !right) return 0;
  if (!left) return 1;
  if (!right) return -1;
  return TITLE_COLLATOR.compare(left, right);
}

function compareSortValue(
  left: number | string | null | undefined,
  right: number | string | null | undefined,
  sortDir: "asc" | "desc",
  compare: (left: number | string, right: number | string) => number,
): number {
  if (left == null && right == null) return 0;
  if (left == null) return 1;
  if (right == null) return -1;
  const result = compare(left, right);
  return sortDir === "desc" ? result * -1 : result;
}

function compareSortNumber(left: number | null | undefined, right: number | null | undefined, sortDir: "asc" | "desc"): number {
  return compareSortValue(left, right, sortDir, (a, b) => (a as number) - (b as number));
}

function compareSortString(left: string | null | undefined, right: string | null | undefined, sortDir: "asc" | "desc"): number {
  return compareSortValue(left, right, sortDir, (a, b) => TITLE_COLLATOR.compare(String(a), String(b)));
}

function envLabelFromEntry(entry: RankingContributionEntry): string {
  return sourceBadgeInfo(entry.source_client, entry.client_types).label ?? "";
}

function cellAlignClass(align: TableColumn["align"]): string {
  return align === "center" ? "text-center" : "text-left";
}

function comparisonEnabled(
  presentation: "default" | "day-detail" | "rating-detail",
  section: SectionKey | undefined,
  hasPrevious: boolean,
): boolean {
  if (!hasPrevious) return false;
  if (presentation === "day-detail") return true;
  return section === "kept";
}

function sectionDisplayRank(entry: RankingContributionEntry, section: SectionKey): number {
  return section === "dropped" ? entry.previous_rank ?? entry.rank : entry.rank;
}

function sectionMeta(
  section: SectionKey,
  t: (key: string, opts?: Record<string, unknown>) => string,
  topN?: number,
): { label: string; badgeClass: string; helperText?: string } {
  if (section === "kept") {
    return {
      label: topN != null ? t("ranking.detail.topNUpdated", { n: topN }) : t("ranking.detail.topUpdated"),
      badgeClass: "border-primary/30 bg-primary/10 text-primary",
    };
  }
  if (section === "entered") {
    return {
      label: topN != null ? t("ranking.detail.topNEntered", { n: topN }) : t("ranking.detail.topEntered"),
      badgeClass: "border-accent/35 bg-accent/10 text-accent",
    };
  }
  return {
    label: topN != null ? t("ranking.detail.topNDropped", { n: topN }) : t("ranking.detail.topDropped"),
    badgeClass: "border-warning/35 bg-warning/10 text-warning",
  };
}

function levelSortValue(entry: RankingContributionEntry): number {
  const numeric = Number.parseFloat(entry.level.replace(/[^0-9.]/g, ""));
  if (Number.isFinite(numeric)) return numeric;
  return -1;
}

function compareEntries(
  left: RankingContributionEntry,
  right: RankingContributionEntry,
  sortBy: RatingContributionSortBy,
  sortDir: "asc" | "desc",
): number {
  let result = 0;

  if (sortBy === "value") {
    result = compareSortNumber(left.value, right.value, sortDir);
  } else if (sortBy === "rank") {
    result = compareSortNumber(left.rank, right.rank, sortDir);
  } else if (sortBy === "level") {
    result = compareSortNumber(levelSortValue(left), levelSortValue(right), sortDir);
  } else if (sortBy === "title") {
    result = compareSortString(fumenTitleText(left.title, ""), fumenTitleText(right.title, ""), sortDir);
  } else if (sortBy === "clear_type") {
    result = compareSortNumber(left.clear_type, right.clear_type, sortDir);
  } else if (sortBy === "min_bp") {
    result = compareSortNumber(left.min_bp, right.min_bp, sortDir);
  } else if (sortBy === "rate") {
    result = compareSortNumber(left.rate, right.rate, sortDir);
  } else if (sortBy === "rank_grade") {
    result = compareSortNumber(
      left.rank_grade ? RANK_GRADE_ORDER[left.rank_grade] ?? -1 : null,
      right.rank_grade ? RANK_GRADE_ORDER[right.rank_grade] ?? -1 : null,
      sortDir,
    );
  } else if (sortBy === "env") {
    // Mirrors the server env order: LR2 -> Beatoraja -> MIX -> BMZ -> empty.
    const leftEnv = envLabelFromEntry(left);
    const rightEnv = envLabelFromEntry(right);
    result = compareSortNumber(envSortIndex(leftEnv), envSortIndex(rightEnv), sortDir);
    if (result === 0) result = compareSortString(leftEnv, rightEnv, sortDir);
  } else if (sortBy === "recorded_at") {
    result = compareSortString(left.sort_recorded_at ?? left.recorded_at, right.sort_recorded_at ?? right.recorded_at, sortDir);
  }

  if (result === 0) {
    result = compareNullableString(left.title, right.title);
  }
  if (result === 0) {
    result = compareNullableString(left.sha256 ?? left.md5, right.sha256 ?? right.md5);
  }

  return result;
}

function SortIcon({
  isActive,
  sortDir,
}: {
  isActive: boolean;
  sortDir?: "asc" | "desc";
}) {
  if (!isActive) {
    return <span className="ml-0.5 text-muted-foreground/35">⇅</span>;
  }
  return <span className="ml-0.5 text-foreground">{sortDir === "asc" ? "↑" : "↓"}</span>;
}

function SortableHeader({
  label,
  sortKey,
  activeSort,
  sortDir,
  allowSort,
  onSortChange,
  className,
  title,
  align = "left",
}: {
  label: string;
  sortKey: RatingContributionSortBy;
  activeSort?: RatingContributionSortBy;
  sortDir?: "asc" | "desc";
  allowSort?: boolean;
  onSortChange?: (sortBy: RatingContributionSortBy) => void;
  className?: string;
  title?: string;
  align?: TableColumn["align"];
}) {
  const isActive = activeSort === sortKey;
  return (
    <div
      role="columnheader"
      aria-sort={allowSort ? (isActive ? (sortDir === "asc" ? "ascending" : "descending") : "none") : undefined}
      className={className}
    >
      <button
        type="button"
        title={title}
        className={cn(
          "w-full text-label font-medium text-muted-foreground",
          align === "center" ? "text-center" : "text-left",
          allowSort ? "transition-colors hover:text-foreground" : "cursor-default",
        )}
        onClick={() => allowSort && onSortChange?.(sortKey)}
      >
        {label}
        {allowSort && <SortIcon isActive={isActive} sortDir={sortDir} />}
      </button>
    </div>
  );
}

function columnHeaderConfig(
  column: TableColumn,
  valueLabel: string,
  t: (key: string) => string,
): { label: string; sortKey: RatingContributionSortBy; title?: string } {
  if (column.key === "rank") return { label: t("ranking.rank"), sortKey: "rank" };
  if (column.key === "level") return { label: t("common.fields.level"), sortKey: "level" };
  if (column.key === "title") return { label: t("common.fields.titleArtist"), sortKey: "title" };
  if (column.key === "recorded_at") return { label: t("common.fields.recordedAt"), sortKey: "recorded_at" };
  if (column.key === "clear_type") return { label: t("common.fields.clear"), sortKey: "clear_type" };
  if (column.key === "min_bp") return { label: "BP", sortKey: "min_bp" };
  if (column.key === "rate") return { label: t("common.fields.rate"), sortKey: "rate" };
  if (column.key === "rank_grade") return { label: t("common.fields.rank"), sortKey: "rank_grade" };
  if (column.key === "arrangement") {
    return {
      label: t("common.fields.option"),
      sortKey: "env",
    };
  }
  return { label: valueLabel, sortKey: "value" };
}

function InlineComparison({
  previous,
  current,
  diff,
}: {
  previous: React.ReactNode;
  current: React.ReactNode;
  diff?: React.ReactNode | null;
}) {
  return (
    <div className="inline-flex flex-wrap items-center gap-1 whitespace-nowrap">
      <span className="opacity-70">{previous}</span>
      <span className="opacity-70">→</span>
      <span className="font-semibold">{current}</span>
      {diff ? <span className="font-bold opacity-75">{diff}</span> : null}
    </div>
  );
}

function ValueFallback() {
  return <span className="row-prev">--</span>;
}

function RankCell({
  entry,
  section,
  presentation,
}: {
  entry: RankingContributionEntry;
  section?: SectionKey;
  presentation: "default" | "day-detail" | "rating-detail";
}) {
  const displayRank = section === "dropped" ? entry.previous_rank ?? entry.rank : entry.rank;
  const previousRank = entry.previous_rank ?? null;

  if (presentation === "day-detail") {
    if (previousRank != null && previousRank !== entry.rank) {
      return (
        <InlineComparison
          previous={previousRank}
          current={entry.rank}
        />
      );
    }
    return <span className="tabular-nums">{entry.rank}</span>;
  }

  if (section !== "kept" || previousRank == null || previousRank === entry.rank) {
    return <span className="tabular-nums">{displayRank}</span>;
  }

  const diff = previousRank - entry.rank;
  return (
    <div className="flex items-center gap-1 whitespace-nowrap tabular-nums">
      <span className="font-semibold">{entry.rank}</span>
      <span className="text-caption font-semibold text-muted-foreground">
        {diff > 0 ? `↑${diff}` : `↓${Math.abs(diff)}`}
      </span>
    </div>
  );
}

function ClearCell({
  entry,
  section,
  clientType,
  presentation,
}: {
  entry: RankingContributionEntry;
  section?: SectionKey;
  clientType: string;
  presentation: "default" | "day-detail" | "rating-detail";
}) {
  const previousClearType = entry.previous_clear_type ?? null;
  const effectivePresentation = presentation === "rating-detail" ? "default" : presentation;
  const showComparison = comparisonEnabled(effectivePresentation, section, previousClearType != null);
  const currentScore = { exscore: entry.exscore, rate: entry.rate };
  const previousScore = { exscore: entry.previous_exscore, rate: entry.previous_rate };

  if (!showComparison) {
    return clearText(entry.clear_type, clientType, currentScore);
  }
  if (previousClearType == null) {
    return clearText(entry.clear_type, clientType, currentScore);
  }
  if (previousClearType === entry.clear_type) {
    return clearText(entry.clear_type, clientType, currentScore);
  }

  return (
    <InlineComparison
      previous={clearText(previousClearType, clientType, previousScore)}
      current={clearText(entry.clear_type, clientType, currentScore)}
    />
  );
}

function BpCell({
  entry,
  section,
  presentation,
}: {
  entry: RankingContributionEntry;
  section?: SectionKey;
  presentation: "default" | "day-detail" | "rating-detail";
}) {
  const showComparison = comparisonEnabled(
    presentation,
    section,
    entry.previous_min_bp != null && entry.min_bp != null,
  );

  if (entry.min_bp == null) {
    return <ValueFallback />;
  }
  if (!showComparison || entry.previous_min_bp == null) {
    return <span className="tabular-nums">{entry.min_bp}</span>;
  }
  if (entry.previous_min_bp === entry.min_bp) {
    return <span className="tabular-nums">{entry.min_bp}</span>;
  }

  const diff = entry.previous_min_bp - entry.min_bp;
  return (
    <InlineComparison
      previous={entry.previous_min_bp}
      current={entry.min_bp}
      diff={diff === 0 ? null : `${diff > 0 ? "▼" : "▲"}${Math.abs(diff)}`}
    />
  );
}

function RateCell({
  entry,
  section,
  presentation,
}: {
  entry: RankingContributionEntry;
  section?: SectionKey;
  presentation: "default" | "day-detail" | "rating-detail";
}) {
  const showComparison = comparisonEnabled(
    presentation,
    section,
    entry.previous_rate != null && entry.rate != null,
  );

  if (entry.rate == null) {
    return <ValueFallback />;
  }
  if (!showComparison || entry.previous_rate == null) {
    return <span className="tabular-nums">{formatRatePercent(entry.rate)}</span>;
  }
  if (Math.abs(entry.rate - entry.previous_rate) < 1e-9) {
    return <span className="tabular-nums">{formatRatePercent(entry.rate)}</span>;
  }

  const diff = entry.rate - entry.previous_rate;
  return (
    <InlineComparison
      previous={formatRatePercent(entry.previous_rate)}
      current={formatRatePercent(entry.rate)}
      diff={diff === 0 ? null : formatRateDelta(diff)}
    />
  );
}

function RankGradeCell({
  entry,
  section,
  presentation,
}: {
  entry: RankingContributionEntry;
  section?: SectionKey;
  presentation: "default" | "day-detail" | "rating-detail";
}) {
  const showComparison = comparisonEnabled(
    presentation,
    section,
    !!entry.previous_rank_grade && !!entry.rank_grade,
  );

  if (!entry.rank_grade) {
    return <ValueFallback />;
  }
  if (!showComparison || !entry.previous_rank_grade) {
    return <span>{entry.rank_grade}</span>;
  }
  if (entry.previous_rank_grade === entry.rank_grade) {
    return <span>{entry.rank_grade}</span>;
  }

  return (
    <InlineComparison
      previous={entry.previous_rank_grade}
      current={entry.rank_grade}
    />
  );
}

function formatValueMetric(v: number): string {
  return Math.round(v).toLocaleString();
}

function ValueCell({
  entry,
  metric,
  section,
  presentation,
}: {
  entry: RankingContributionEntry;
  metric: RatingContributionMetric;
  section?: SectionKey;
  presentation: "default" | "day-detail" | "rating-detail";
}) {
  const previousValue = entry.previous_value ?? null;
  const effectivePresentation = presentation === "rating-detail" ? "default" : presentation;
  const showComparison = comparisonEnabled(effectivePresentation, section, previousValue != null);
  const currentDisplayValue = Math.round(entry.value);
  const previousDisplayValue = previousValue == null ? null : Math.round(previousValue);

  if (!showComparison || previousValue == null) {
    return <span className="tabular-nums">{formatValueMetric(entry.value)}</span>;
  }
  const previousDisplay = previousDisplayValue ?? 0;
  if (previousDisplay === currentDisplayValue) {
    return <span className="tabular-nums">{currentDisplayValue.toLocaleString()}</span>;
  }
  const displayDelta = currentDisplayValue - previousDisplay;

  return (
    <InlineComparison
      previous={previousDisplay.toLocaleString()}
      current={currentDisplayValue.toLocaleString()}
      diff={
        `${displayDelta > 0 ? "▲" : "▼"}${Math.abs(displayDelta).toLocaleString()}`
      }
    />
  );
}

function ArrangementCell({ entry }: { entry: RankingContributionEntry }) {
  const arrangement = parseArrangement(entry.options ?? null, entry.client_type ?? null);
  if (arrangement) {
    return <span className="text-label">{ARRANGEMENT_KANJI[arrangement] ?? arrangement}</span>;
  }
  if (!entry.options && entry.client_type === "beatoraja") {
    return <UnavailableValue reason="score_metadata_missing" />;
  }
  return <span className="row-muted">—</span>;
}

function ContributionRow({
  entry,
  metric,
  section,
  presentation,
  columns,
  userId,
  asOf,
  isExpanded,
  onToggle,
  onOpenCalculator,
}: {
  entry: RankingContributionEntry;
  metric: RatingContributionMetric;
  section?: SectionKey;
  presentation: "default" | "day-detail" | "rating-detail";
  columns: TableColumn[];
  userId?: string;
  asOf?: string | null;
  isExpanded?: boolean;
  onToggle?: () => void;
  onOpenCalculator?: (entry: RankingContributionEntry) => void;
}) {
  const { t } = useTranslation();
  const songUrl = entry.sha256 || entry.md5
    ? songHref({ fumen_id: entry.fumen_id, sha256: entry.sha256, md5: entry.md5 }, userId)
    : null;
  const rowClass = CLEAR_ROW_CLASS[entry.clear_type] ?? "";
  const clearClient = entry.client_types[0] ?? "beatoraja";
  const displayTitle = fumenTitleText(entry.title, "");
  const displayArtist = fumenArtistText(entry.artist);

  function renderCell(column: TableColumn): ReactNode {
    if (column.key === "rank") {
      return <RankCell entry={entry} section={section} presentation={presentation} />;
    }
    if (column.key === "level") {
      return <>{formatTableLevelWithSymbolForDisplay({ tableSymbol: entry.symbol, level: entry.level })}</>;
    }
    if (column.key === "title") {
      return (
        <div className="min-w-0 overflow-hidden">
          {songUrl ? (
            <a href={songUrl} className="block max-w-full truncate text-label leading-tight transition-colors hover:text-primary">
              {displayTitle}
            </a>
          ) : (
            <span className="block max-w-full truncate text-label leading-tight">{displayTitle}</span>
          )}
          {displayArtist && (
            <div className="max-w-full truncate text-caption text-muted-foreground/80 row-muted">{displayArtist}</div>
          )}
        </div>
      );
    }
    if (column.key === "recorded_at") {
      return <RecordedAtCell recordedAt={entry.recorded_at} sortRecordedAt={entry.sort_recorded_at} />;
    }
    if (column.key === "clear_type") {
      return <ClearCell entry={entry} section={section} clientType={clearClient} presentation={presentation} />;
    }
    if (column.key === "min_bp") {
      return <BpCell entry={entry} section={section} presentation={presentation} />;
    }
    if (column.key === "rate") {
      return <RateCell entry={entry} section={section} presentation={presentation} />;
    }
    if (column.key === "rank_grade") {
      return <RankGradeCell entry={entry} section={section} presentation={presentation} />;
    }
    if (column.key === "arrangement") {
      return <ArrangementCell entry={entry} />;
    }
    if (column.key === "value" && onOpenCalculator && metric === "rating") {
      return (
        <button
          type="button"
          data-rating-cell=""
          className="group relative flex min-h-11 w-full items-center justify-center transition-colors hover:bg-foreground/10 hover:ring-1 hover:ring-inset hover:ring-primary/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-primary/40"
          onClick={(e) => {
            e.stopPropagation();
            onOpenCalculator(entry);
          }}
          aria-label={t("ranking.detail.calculator.openAria", { title: displayTitle })}
        >
          {/* Absolutely positioned so the icon fading in on hover never shifts the centered rating number. */}
          <Calculator className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 opacity-0 transition-opacity group-hover:opacity-100" />
          <ValueCell entry={entry} metric={metric} section={section} presentation={presentation} />
        </button>
      );
    }
    return <ValueCell entry={entry} metric={metric} section={section} presentation={presentation} />;
  }

  function cellClassName(column: TableColumn): string {
    if (column.key === "title") return "px-2";
    if (column.key === "value") {
      const isInteractive = !!onOpenCalculator && metric === "rating";
      return cn(
        "rating-value-cell text-center w-32 font-bold tabular-nums text-base",
        isInteractive ? "p-0" : "px-3",
      );
    }
    return cn(
      "px-2 text-label",
      (column.key === "rank" || column.key === "recorded_at") && "tabular-nums",
      cellAlignClass(column.align),
    );
  }

  function handleRowClick(e: React.MouseEvent<HTMLTableRowElement>) {
    if (!shouldToggleFumenRow(e.target as HTMLElement)) return;
    onToggle?.();
  }

  return (
    <>
      <tr
        style={{ height: ROW_HEIGHT }}
        className={cn("border-b border-border/30 cursor-pointer", rowClass || "hover:bg-secondary/50")}
        onClick={handleRowClick}
      >
        {columns.map((column) => (
          <td key={column.key} className={cellClassName(column)}>
            {renderCell(column)}
          </td>
        ))}
      </tr>
      {isExpanded && (
        <tr>
          <td colSpan={columns.length} className="p-0 border-b border-border/20">
            <div className="border-t border-primary/20 bg-primary/5">
              <FumenRowDetail fumenId={entry.fumen_id} scoreId={entry.detail_score_id} userId={userId} asOf={asOf} />
            </div>
          </td>
        </tr>
      )}
    </>
  );
}

function EllipsisRow({ colSpan }: { colSpan: number }) {
  return (
    <tr className="border-b border-border/20">
      <td
        colSpan={colSpan}
        aria-hidden="true"
        className="px-2 py-1 text-center text-label leading-none tracking-widest text-muted-foreground/80"
      >
        ⋮
      </td>
    </tr>
  );
}

function TableHeader({
  allowSort,
  sortBy,
  sortDir,
  onSortChange,
  valueLabel,
  columns,
  t,
}: {
  allowSort: boolean;
  sortBy: RatingContributionSortBy;
  sortDir: "asc" | "desc";
  onSortChange?: (sortBy: RatingContributionSortBy) => void;
  valueLabel: string;
  columns: TableColumn[];
  t: (key: string) => string;
}) {
  return (
    <thead className="sticky top-0 z-10 bg-background text-label text-foreground font-medium">
      <tr className="border-b border-border">
        {columns.map((column) => {
          const config = columnHeaderConfig(column, valueLabel, t);
          return (
            <th
              key={column.key}
              className={cn(
                "px-2 py-2 whitespace-nowrap",
                column.key === "value" ? "font-bold text-base" : "font-medium",
                cellAlignClass(column.align),
              )}
            >
              <SortableHeader
                label={config.label}
                sortKey={config.sortKey}
                activeSort={sortBy}
                sortDir={sortDir}
                allowSort={allowSort}
                onSortChange={onSortChange}
                title={config.title}
                align={column.align}
              />
            </th>
          );
        })}
      </tr>
    </thead>
  );
}

function SectionCard({
  section,
  rows,
  count,
  colSpan,
  topN,
  valueLabel,
  presentation,
  userId,
  asOf,
  expandedKeys,
  onToggle,
}: {
  section: SectionKey;
  rows: SectionRow[];
  count: number;
  colSpan: number;
  topN?: number;
  valueLabel: string;
  presentation: "default" | "day-detail" | "rating-detail";
  userId?: string;
  asOf?: string | null;
  expandedKeys?: Set<string>;
  onToggle?: (key: string) => void;
}) {
  const { t } = useTranslation();
  const meta = sectionMeta(section, t, topN);
  const columns = presentation === "day-detail" ? DAY_DETAIL_COLUMNS : DEFAULT_COLUMNS;

  return (
    <div className="overflow-hidden rounded-xl border border-border bg-card/60">
      <div className="border-b border-border/50 bg-secondary/25 px-4 py-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <span className={cn("inline-flex rounded-full border px-2 py-0.5 text-caption font-medium", meta.badgeClass)}>
              {meta.label}
            </span>
            <span className="text-caption text-muted-foreground">{count}</span>
          </div>
        </div>
        {meta.helperText && (
          <p className="mt-2 text-caption text-muted-foreground">{meta.helperText}</p>
        )}
      </div>

      <div className="overflow-auto">
        <table className="w-full border-collapse" style={{ tableLayout: "fixed", minWidth: 960 }}>
          <colgroup>
            {columns.map((column, index) => (
              <col key={index} style={{ ...(column.width ? { width: column.width } : {}), ...(column.minWidth ? { minWidth: column.minWidth } : {}) }} />
            ))}
          </colgroup>
          <TableHeader allowSort={false} sortBy="value" sortDir="desc" valueLabel={valueLabel} columns={columns} t={t} />
          <tbody>
            {rows.map((row) => (
              row.kind === "ellipsis"
                ? <EllipsisRow key={row.id} colSpan={colSpan} />
                : <ContributionRow
                    key={row.id}
                    entry={row.entry}
                    metric="rating"
                    section={section}
                    presentation={presentation === "rating-detail" ? "default" : presentation}
                    columns={columns}
                    userId={userId}
                    asOf={asOf}
                    isExpanded={expandedKeys?.has(row.id) ?? false}
                    onToggle={onToggle ? () => onToggle(row.id) : undefined}
                  />
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export function ContributionTable({
  entries,
  metric,
  isLoading = false,
  emptyMessage,
  totalEntries,
  previousTopKeys,
  currentTopKeys,
  topN,
  allowSort = false,
  sortBy = "value",
  sortDir = "desc",
  onSortChange,
  presentation = "default",
  userId,
  asOf,
  onOpenCalculator,
}: ContributionTableProps) {
  const { t } = useTranslation();
  const parentRef = useRef<HTMLDivElement | null>(null);
  const [expandedKeys, setExpandedKeys] = useState<Set<string>>(new Set());

  const toggleEntry = useCallback((key: string) => {
    setExpandedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key); else next.add(key);
      return next;
    });
  }, []);
  const shouldRenderSections = metric === "rating" && !!previousTopKeys && !!currentTopKeys;
  // rating-detail: no virtualization (render all, no scroll container)
  const shouldVirtualize = !shouldRenderSections && presentation !== "rating-detail" && entries.length >= 50;
  const valueLabel = metric === "exp" ? t("ranking.exp") : t("ranking.rating");
  // rating-detail uses same column layout as default
  const columns = presentation === "day-detail" ? DAY_DETAIL_COLUMNS : DEFAULT_COLUMNS;
  const colSpan = columns.length;

  const sortedEntries = useMemo(() => {
    if (!allowSort || entries.length <= 1) return entries;
    return [...entries].sort((left, right) => compareEntries(left, right, sortBy, sortDir));
  }, [allowSort, entries, sortBy, sortDir]);

  const sectionModels = useMemo<SectionModel[] | null>(() => {
    if (!shouldRenderSections || !previousTopKeys || !currentTopKeys) return null;

    const buckets: Record<SectionKey, RankingContributionEntry[]> = {
      kept: [],
      entered: [],
      dropped: [],
    };

    for (const entry of entries) {
      const key = contributionKey(entry);
      const wasInTop = previousTopKeys.has(key);
      const isInTop = currentTopKeys.has(key);
      const section: SectionKey | null = wasInTop && isInTop
        ? "kept"
        : (!wasInTop && isInTop)
          ? "entered"
          : (wasInTop && !isInTop)
            ? "dropped"
            : null;

      if (!section) continue;
      buckets[section].push(entry);
    }

    const orderedSections: SectionKey[] = ["entered", "kept", "dropped"];
    return orderedSections
      .map<SectionModel | null>((section) => {
        const bucket = [...buckets[section]].sort(
          (left, right) => sectionDisplayRank(left, section) - sectionDisplayRank(right, section),
        );
        if (bucket.length === 0) return null;

        const rows: SectionRow[] = [];
        let lastRank: number | null = null;
        for (const entry of bucket) {
          const displayRank = sectionDisplayRank(entry, section);
          const key = contributionKey(entry);
          if (lastRank == null) {
            if (displayRank > 1) {
              rows.push({ kind: "ellipsis", id: `${section}-top-gap` });
            }
          } else if (displayRank - lastRank > 1) {
            rows.push({ kind: "ellipsis", id: `${section}-${lastRank}-${displayRank}-gap` });
          }
          rows.push({ kind: "entry", id: key, entry });
          lastRank = displayRank;
        }
        if (lastRank != null && lastRank < totalEntries) {
          rows.push({ kind: "ellipsis", id: `${section}-bottom-gap` });
        }
        return {
          section,
          count: bucket.length,
          rows,
        };
      })
      .filter((model): model is SectionModel => model !== null);
  }, [currentTopKeys, entries, previousTopKeys, shouldRenderSections, totalEntries]);

  // eslint-disable-next-line react-hooks/incompatible-library
  const rowVirtualizer = useVirtualizer({
    count: shouldVirtualize ? sortedEntries.length : 0,
    getScrollElement: () => parentRef.current,
    estimateSize: () => ROW_HEIGHT,
    overscan: 10,
  });

  useEffect(() => {
    parentRef.current?.scrollTo({ top: 0 });
  }, [metric, sortBy, sortDir, entries, sectionModels]);

  if (isLoading) {
    return (
      <div className="space-y-2">
        {Array.from({ length: 8 }).map((_, index) => (
          <div key={index} className="h-14 animate-pulse rounded-lg bg-secondary/50" />
        ))}
      </div>
    );
  }

  if (entries.length === 0) {
    return (
      <div className="rounded-xl border border-border bg-card/50 px-6 py-12 text-center text-body text-muted-foreground">
        {emptyMessage}
      </div>
    );
  }

  if (sectionModels) {
    const sectionMaxHeight = presentation === "rating-detail" ? undefined : MAX_TABLE_HEIGHT;
    return (
      <div
        ref={parentRef}
        className="space-y-3 overflow-auto pr-1"
        style={sectionMaxHeight !== undefined ? { maxHeight: sectionMaxHeight } : undefined}
      >
        {sectionModels.map((section) => (
          <SectionCard
            key={section.section}
            section={section.section}
            rows={section.rows}
            count={section.count}
            colSpan={colSpan}
            topN={topN}
            valueLabel={valueLabel}
            presentation={presentation}
            userId={userId}
            asOf={asOf}
            expandedKeys={expandedKeys}
            onToggle={toggleEntry}
          />
        ))}
      </div>
    );
  }

  const virtualRows = rowVirtualizer.getVirtualItems();
  const totalSize = rowVirtualizer.getTotalSize();
  const paddingTop = shouldVirtualize && virtualRows.length > 0 ? virtualRows[0]?.start ?? 0 : 0;
  const paddingBottom = shouldVirtualize && virtualRows.length > 0
    ? totalSize - (virtualRows[virtualRows.length - 1]?.end ?? 0)
    : 0;
  const renderedEntries = shouldVirtualize
    ? virtualRows.map((virtualRow) => sortedEntries[virtualRow.index])
    : sortedEntries;

  // rating-detail: no max height — render all rows without scroll
  const tableMaxHeight = presentation === "rating-detail" ? undefined : MAX_TABLE_HEIGHT;

  return (
    <div className="overflow-hidden rounded-xl border border-border bg-card/60">
      <div
        ref={parentRef}
        className="overflow-auto"
        style={tableMaxHeight !== undefined ? { maxHeight: tableMaxHeight } : undefined}
      >
        <table className="w-full border-collapse" style={{ tableLayout: "fixed", minWidth: 960 }}>
          <colgroup>
            {columns.map((column, index) => (
              <col key={index} style={{ ...(column.width ? { width: column.width } : {}), ...(column.minWidth ? { minWidth: column.minWidth } : {}) }} />
            ))}
          </colgroup>
          <TableHeader
            allowSort={allowSort}
            sortBy={sortBy}
            sortDir={sortDir}
            onSortChange={onSortChange}
            valueLabel={valueLabel}
            columns={columns}
            t={t}
          />
          <tbody>
            {shouldVirtualize && paddingTop > 0 && (
              <tr><td colSpan={colSpan} style={{ height: paddingTop, padding: 0, border: 0 }} /></tr>
            )}
            {renderedEntries.map((entry) => {
              const entryKey = contributionKey(entry);
              return <ContributionRow
                key={entryKey}
                entry={entry}
                metric={metric}
                presentation={presentation}
                columns={columns}
                userId={userId}
                asOf={asOf}
                isExpanded={expandedKeys.has(entryKey)}
                onToggle={() => toggleEntry(entryKey)}
                onOpenCalculator={onOpenCalculator}
              />
            })}
            {shouldVirtualize && paddingBottom > 0 && (
              <tr><td colSpan={colSpan} style={{ height: paddingBottom, padding: 0, border: 0 }} /></tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
