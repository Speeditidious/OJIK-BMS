"use client";

import React, { memo, useState, useMemo, useCallback, useDeferredValue, useRef, useEffect } from "react";
import { useTranslation } from "react-i18next";
import { useVirtualizer, defaultRangeExtractor } from "@tanstack/react-virtual";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { X, Search, FileSpreadsheet, Settings2 } from "lucide-react";
import { useUserFavoriteTables, type DifficultyTableItem } from "@/hooks/use-tables";
import { useTableClearDistribution, useCalendarActivityDots, TableClearSong, type ClientTypeFilter, type TableClearLevel } from "@/hooks/use-analysis";
import { SnapshotDatePicker } from "@/components/dashboard/SnapshotDatePicker";
import { type ClientVisibilityKey } from "@/hooks/use-preferences";
import { useDashboardClearVisibility, type ClearVisibilitySource } from "@/hooks/use-dashboard-clear-visibility";
import {
  TableClearHistogram,
  ALL_CLEAR_TYPES,
  type LegendAction,
} from "@/components/charts/TableClearHistogram";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import {
  CLEAR_TYPE_COLORS,
  CLEAR_TYPE_LABELS,
  LR2_CLEAR_TYPE_LABELS,
  BEATORAJA_CLEAR_TYPE_LABELS,
} from "@/components/charts/ClearDistributionChart";
import { FumenRowDetail } from "@/components/fumen/FumenRowDetail";
import { RecordedAtCell } from "@/components/common/RecordedAtCell";
import { UnavailableValue } from "@/components/common/UnavailableValue";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";
import { buildDashboardUrl, mergeDashboardParams } from "@/lib/dashboard-url-state.mjs";
import { CLEAR_ROW_CLASS, ARRANGEMENT_KANJI, parseArrangement, levelSortIndex, exportToExcel, makeTableCopyHandler } from "@/lib/fumen-table-utils";
import { fumenArtistText, fumenTitleText } from "@/lib/fumen-display";
import { formatTableLevelWithSymbolForDisplay } from "@/lib/table-level-display";
import { formatRatePercent } from "@/lib/rate-format";
import { songHref } from "@/lib/song-href";
import { shouldToggleFumenRow } from "@/lib/fumen-row-toggle-core.mjs";
import { getInitialBrowserSearch } from "@/lib/static-route";
import { isBmzClient, judgmentFamily, visibilityKeyFor } from "@/lib/client-types";

function getClearLabel(clientType: string | null, clearType: number): string {
  const family = judgmentFamily(clientType);
  if (family === "lr2") return LR2_CLEAR_TYPE_LABELS[clearType] ?? String(clearType);
  if (family === "beatoraja") return BEATORAJA_CLEAR_TYPE_LABELS[clearType] ?? String(clearType);
  return CLEAR_TYPE_LABELS[clearType] ?? String(clearType);
}

/** Format a raw level string the same way as the histogram Y-axis. */
function formatLevel(level: string, tableSymbol?: string): string {
  return formatTableLevelWithSymbolForDisplay({ tableSymbol, level });
}

type SortKey = "level" | "title" | "recorded_at" | "ex_score" | "rate" | "rank" | "min_bp" | "clear_type" | "plays" | "option";
type SortDir = "asc" | "desc";
const RANK_ORDER: Record<string, number> = {
  MAX: 10, "MAX-": 9, AAA: 8, AA: 7, A: 6, B: 5, C: 4, D: 3, E: 2, F: 1,
};

// BMS title sort convention:
//   0: ASCII punctuation & digits  (!"#$%...0-9)
//   1: ASCII letters               (A-Z a-z)
//   2: non-ASCII symbols           (★ ☆ etc.)
//   3: Hiragana                    (U+3040–U+309F)
//   4: Katakana                    (U+30A0–U+30FF)
//   5: CJK / Kanji                 (U+4E00–U+9FFF + Ext-A)
function charSortGroup(ch: string): number {
  const code = ch.codePointAt(0) ?? 0;
  if (code >= 0x21 && code <= 0x7E) {
    if ((code >= 0x41 && code <= 0x5A) || (code >= 0x61 && code <= 0x7A)) return 1;
    return 0;
  }
  if (code >= 0x3040 && code <= 0x309F) return 3;
  if (code >= 0x30A0 && code <= 0x30FF) return 4;
  if ((code >= 0x4E00 && code <= 0x9FFF) || (code >= 0x3400 && code <= 0x4DBF)) return 5;
  return 2;
}

function compareTitles(a: string, b: string): number {
  const aFirst = [...a][0] ?? "";
  const bFirst = [...b][0] ?? "";
  const ga = charSortGroup(aFirst);
  const gb = charSortGroup(bFirst);
  if (ga !== gb) return ga - gb;
  return a.localeCompare(b);
}

function compareSongs(a: TableClearSong, b: TableClearSong, key: SortKey, dir: SortDir, levelOrder: string[]): number {
  let result = 0;
  switch (key) {
    case "level": {
      const diff = levelSortIndex(a.level, levelOrder) - levelSortIndex(b.level, levelOrder);
      if (diff !== 0) { result = diff; break; }
      const levCmp = a.level.localeCompare(b.level);
      result = levCmp !== 0 ? levCmp : compareTitles(fumenTitleText(a.title, ""), fumenTitleText(b.title, ""));
      break;
    }
    case "title":
      result = compareTitles(fumenTitleText(a.title, ""), fumenTitleText(b.title, ""));
      break;
    case "recorded_at": {
      const aRecordedAt = a.sort_recorded_at ?? a.recorded_at;
      const bRecordedAt = b.sort_recorded_at ?? b.recorded_at;
      if (aRecordedAt == null && bRecordedAt == null) return 0;
      if (aRecordedAt == null) return 1;
      if (bRecordedAt == null) return -1;
      result = aRecordedAt.localeCompare(bRecordedAt);
      break;
    }
    case "ex_score":
      result = (a.ex_score ?? -1) - (b.ex_score ?? -1);
      break;
    case "rate":
      result = (a.rate ?? -1) - (b.rate ?? -1);
      break;
    case "rank":
      result = (RANK_ORDER[a.rank ?? ""] ?? 0) - (RANK_ORDER[b.rank ?? ""] ?? 0);
      break;
    case "min_bp":
      if (a.min_bp === null && b.min_bp === null) result = 0;
      else if (a.min_bp === null) result = 1;
      else if (b.min_bp === null) result = -1;
      else result = a.min_bp - b.min_bp;
      break;
    case "clear_type":
      result = a.clear_type - b.clear_type;
      break;
    case "plays":
      if (a.play_count === null && b.play_count === null) result = 0;
      else if (a.play_count === null) result = 1;
      else if (b.play_count === null) result = -1;
      else result = a.play_count - b.play_count;
      break;
    case "option":
      result = (parseArrangement(a.options, a.client_type) ?? "").localeCompare(
        parseArrangement(b.options, b.client_type) ?? ""
      );
      break;
  }
  return dir === "asc" ? result : -result;
}

const SortIcon = memo(function SortIcon({ colKey, sortKey, sortDir }: { colKey: SortKey; sortKey: SortKey; sortDir: SortDir }) {
  if (colKey !== sortKey) return <span className="ml-0.5 text-muted-foreground/35">⇅</span>;
  return <span className="ml-0.5">{sortDir === "asc" ? "↑" : "↓"}</span>;
});

const ROW_HEIGHT = 44;
const MAX_TABLE_HEIGHT = 420;

const handleTableCopy = makeTableCopyHandler(1); // col 0=Level, col 1=Title/Artist

const DETAIL_HEIGHT_ESTIMATE_TCS = 180;

const SongRow = React.memo(function SongRow({
  song,
  index,
  userId,
  tableSymbol,
  getDisplayClearType,
  isExpanded,
  onToggle,
  asOf,
}: {
  song: TableClearSong;
  index: number;
  userId: string;
  tableSymbol?: string;
  getDisplayClearType?: (ct: number) => number;
  isExpanded: boolean;
  onToggle: () => void;
  asOf?: string | null;
}) {
  const arrangementName = parseArrangement(song.options, song.client_type);
  const arrangementKanji = arrangementName ? (ARRANGEMENT_KANJI[arrangementName] ?? null) : null;
  const displayClearType = getDisplayClearType ? getDisplayClearType(song.clear_type) : song.clear_type;
  const rowClass = CLEAR_ROW_CLASS[displayClearType] ?? "";
  const displayTitle = fumenTitleText(song.title);
  const displayArtist = fumenArtistText(song.artist);

  function handleRowClick(e: React.MouseEvent<HTMLTableRowElement>) {
    if (!shouldToggleFumenRow(e.target as HTMLElement)) return;
    onToggle();
  }

  return (
    <>
      <tr
        data-index={index}
        style={{ height: ROW_HEIGHT }}
        className={cn("border-b border-border/30 cursor-pointer", rowClass || "hover:bg-secondary/50")}
        onClick={handleRowClick}
      >
        <td className="px-2 text-label">{formatLevel(song.level, tableSymbol)}</td>
        <td className="px-2" data-title={displayTitle} data-artist={displayArtist}>
          <div className="min-w-0 overflow-hidden">
            <div className="max-w-full truncate">
              {song.sha256 ? (
                <a href={songHref(song, userId)} className="text-label leading-tight hover:text-primary transition-colors">
                  {displayTitle}
                </a>
              ) : (
                <span className="text-label leading-tight">{displayTitle}</span>
              )}
            </div>
            {displayArtist && <div className="text-caption text-muted-foreground row-muted max-w-full truncate">{displayArtist}</div>}
          </div>
        </td>
        <td className="px-2 text-label tabular-nums">
          <RecordedAtCell recordedAt={song.recorded_at} sortRecordedAt={song.sort_recorded_at} />
        </td>
        <td className="px-2"><span className="text-label">{getClearLabel(song.client_type, displayClearType)}</span></td>
        <td className="px-2 text-label">{song.min_bp !== null ? song.min_bp : <span className="text-muted-foreground row-muted">--</span>}</td>
        <td className="px-2 text-label">{song.rate !== null ? formatRatePercent(song.rate) : <span className="text-muted-foreground row-muted">--</span>}</td>
        <td className="px-2 text-label">{song.rank !== null ? song.rank : <span className="text-muted-foreground row-muted">--</span>}</td>
        <td className="px-2 text-label">{song.ex_score !== null ? song.ex_score : <span className="text-muted-foreground row-muted">--</span>}</td>
        <td className="px-2 text-label">{song.play_count !== null ? song.play_count : <span className="text-muted-foreground row-muted">--</span>}</td>
        <td className="px-2 text-label">
          {arrangementKanji ? (
            <span>{arrangementKanji}</span>
          ) : !song.options && song.client_type === "beatoraja" ? (
            <UnavailableValue reason="score_metadata_missing" />
          ) : (
            <span className="text-muted-foreground row-muted">–</span>
          )}
        </td>
      </tr>
      {isExpanded && (
        <tr>
          <td colSpan={10} className="p-0 border-b border-border/20">
            <div className="border-t border-primary/20 bg-primary/5">
              <FumenRowDetail fumenId={song.fumen_id} userId={userId} asOf={asOf} />
            </div>
          </td>
        </tr>
      )}
    </>
  );
});

const SongTable = React.memo(function SongTable({
  songs,
  levelOrder,
  userId,
  tableSymbol,
  getDisplayClearType,
  asOf,
}: {
  songs: TableClearSong[];
  levelOrder: string[];
  userId: string;
  tableSymbol?: string;
  getDisplayClearType?: (ct: number) => number;
  asOf?: string | null;
}) {
  const { t } = useTranslation();
  const [sortKey, setSortKey] = useState<SortKey>("level");
  const [sortDir, setSortDir] = useState<SortDir>("asc");
  const [expandedRows, setExpandedRows] = useState<Set<string>>(new Set());
  const parentRef = useRef<HTMLDivElement>(null);
  const pinnedRangeRef = useRef<[number, number] | null>(null);

  const toggleRow = useCallback((fumenId: string) => {
    setExpandedRows((prev) => {
      const next = new Set(prev);
      if (next.has(fumenId)) next.delete(fumenId); else next.add(fumenId);
      return next;
    });
  }, []);

  useEffect(() => {
    const toRowIndex = (node: Node | null): number | null => {
      let el = node as HTMLElement | null;
      while (el && el.tagName !== "TR") el = el.parentElement;
      const idx = el?.dataset?.index;
      return idx !== undefined ? Number(idx) : null;
    };
    const handleSelectionChange = () => {
      const sel = document.getSelection();
      if (!sel || sel.isCollapsed || sel.rangeCount === 0) { pinnedRangeRef.current = null; return; }
      if (!parentRef.current?.contains(sel.anchorNode as Node)) { pinnedRangeRef.current = null; return; }
      const anchorIdx = toRowIndex(sel.anchorNode);
      const focusIdx = toRowIndex(sel.focusNode);
      if (anchorIdx !== null && focusIdx !== null) {
        pinnedRangeRef.current = [Math.min(anchorIdx, focusIdx), Math.max(anchorIdx, focusIdx)];
      } else if (anchorIdx !== null) {
        const prev = pinnedRangeRef.current;
        const prevEnd = prev ? Math.max(prev[0], prev[1]) : anchorIdx;
        pinnedRangeRef.current = [Math.min(anchorIdx, prevEnd), Math.max(anchorIdx, prevEnd)];
      }
    };
    const handleMouseUp = () => { pinnedRangeRef.current = null; };
    document.addEventListener("selectionchange", handleSelectionChange);
    document.addEventListener("mouseup", handleMouseUp);
    return () => {
      document.removeEventListener("selectionchange", handleSelectionChange);
      document.removeEventListener("mouseup", handleMouseUp);
    };
  }, []);

  const handleSort = (key: SortKey) => {
    if (key === sortKey) {
      setSortDir((d) => (d === "asc" ? "desc" : "asc"));
    } else {
      setSortKey(key);
      setSortDir("asc");
    }
  };

  const sorted = useMemo(
    () => [...songs].sort((a, b) => compareSongs(a, b, sortKey, sortDir, levelOrder)),
    [songs, sortKey, sortDir, levelOrder]
  );

  // eslint-disable-next-line react-hooks/incompatible-library
  const rowVirtualizer = useVirtualizer({
    count: sorted.length,
    getScrollElement: () => parentRef.current,
    estimateSize: useCallback(
      (i: number) => expandedRows.has(sorted[i].fumen_id) ? ROW_HEIGHT + DETAIL_HEIGHT_ESTIMATE_TCS : ROW_HEIGHT,
      [expandedRows, sorted]
    ),
    overscan: 10,
    rangeExtractor: (range) => {
      const normal = defaultRangeExtractor(range);
      const pinned = pinnedRangeRef.current;
      if (!pinned) return normal;
      const [pinStart, pinEnd] = pinned;
      if (normal.length === 0) return Array.from({ length: pinEnd - pinStart + 1 }, (_, i) => pinStart + i);
      const mergedStart = Math.min(normal[0], pinStart);
      const mergedEnd = Math.max(normal[normal.length - 1], pinEnd);
      return Array.from({ length: mergedEnd - mergedStart + 1 }, (_, i) => mergedStart + i);
    },
  });

  if (songs.length === 0) {
    return (
      <div className="flex items-center justify-center h-24 text-muted-foreground text-body">
        {t("dashboard.tableClear.noSongsFiltered")}
      </div>
    );
  }

  const virtualItems = rowVirtualizer.getVirtualItems();
  const paddingTop = virtualItems.length > 0 ? virtualItems[0].start : 0;
  const paddingBottom = virtualItems.length > 0
    ? rowVirtualizer.getTotalSize() - virtualItems[virtualItems.length - 1].end
    : 0;

  const thSort = (label: string, key: SortKey, className?: string) => (
    <th
      className={cn(
        "px-2 py-2 text-left font-medium whitespace-nowrap cursor-pointer select-none hover:text-foreground transition-colors",
        className,
      )}
      onClick={() => handleSort(key)}
    >
      {label}
      <SortIcon colKey={key} sortKey={sortKey} sortDir={sortDir} />
    </th>
  );

  return (
    <div className="rounded-md border border-border overflow-hidden">
      {/* Export toolbar — above table */}
      <div className="flex items-center justify-end px-3 py-1 border-b border-border bg-card">
        <button
          className="flex items-center gap-1.5 text-label text-muted-foreground hover:text-foreground transition-colors px-3 py-1 rounded-md border border-border/50 hover:border-border hover:bg-secondary/30"
          title={t("tables.detail.excelExportTitle")}
          disabled={sorted.length === 0}
          onClick={() => {
            const columns = [
              { key: "level", header: t("dashboard.scoreUpdates.level") },
              { key: "title", header: t("dashboard.scoreUpdates.title") },
              { key: "artist", header: t("common.fields.artist") },
              { key: "recorded_at", header: t("common.fields.recordedAt") },
              { key: "lamp", header: t("dashboard.scoreUpdates.clear") },
              { key: "bp", header: t("dashboard.scoreUpdates.bp") },
              { key: "rate", header: t("dashboard.scoreUpdates.rate") },
              { key: "rank", header: t("dashboard.scoreUpdates.rank") },
              { key: "score", header: t("dashboard.scoreUpdates.score") },
              { key: "plays", header: t("dashboard.scoreUpdates.plays") },
              { key: "option", header: t("dashboard.scoreUpdates.option") },
              { key: "env", header: t("dashboard.scoreUpdates.env") },
            ];
            const data = sorted.map((song) => {
              const arrangementName = parseArrangement(song.options, song.client_type);
              return {
                level: formatLevel(song.level, tableSymbol),
                title: fumenTitleText(song.title, ""),
                artist: fumenArtistText(song.artist),
                recorded_at: song.recorded_at ?? "",
                lamp: getClearLabel(song.client_type, getDisplayClearType ? getDisplayClearType(song.clear_type) : song.clear_type),
                bp: song.min_bp ?? "",
                rate: song.rate != null ? formatRatePercent(song.rate) : "",
                rank: song.rank ?? "",
                score: song.ex_score ?? "",
                plays: song.play_count ?? "",
                option: arrangementName ? (ARRANGEMENT_KANJI[arrangementName] ?? arrangementName) : "",
                env: song.source_client ?? (isBmzClient(song.client_type) ? "BMZ" : song.client_type) ?? "",
              };
            });
            exportToExcel(data, columns, `table_clear_${new Date().toISOString().slice(0, 10)}`);
          }}
        >
          <FileSpreadsheet className="h-3.5 w-3.5" />
          {t("tables.detail.excelExportButton")}
        </button>
      </div>

      {/* Scrollable table */}
      <div
        ref={parentRef}
        className="overflow-auto"
        style={{ maxHeight: MAX_TABLE_HEIGHT }}
      >
        <table className="w-full border-collapse" style={{ tableLayout: "fixed", minWidth: 780 }} onCopy={handleTableCopy}>
          <colgroup>
            <col style={{ width: 56 }} />
            <col style={{ minWidth: 190 }} />
            <col style={{ width: 100 }} />
            <col style={{ width: 96 }} />
            <col style={{ width: 48 }} />
            <col style={{ width: 74 }} />
            <col style={{ width: 60 }} />
            <col style={{ width: 64 }} />
            <col style={{ width: 60 }} />
            <col style={{ width: 68 }} />
          </colgroup>

          <thead className="sticky top-0 z-10 bg-background text-label text-foreground font-medium">
            <tr className="border-b border-border">
              {thSort(t("dashboard.scoreUpdates.level"), "level")}
              {thSort(t("common.fields.titleArtist"), "title")}
              {thSort(t("common.fields.recordedAt"), "recorded_at")}
              {thSort(t("dashboard.scoreUpdates.clear"), "clear_type")}
              {thSort(t("dashboard.scoreUpdates.bp"), "min_bp")}
              {thSort(t("dashboard.scoreUpdates.rate"), "rate")}
              {thSort(t("dashboard.scoreUpdates.rank"), "rank")}
              {thSort(t("dashboard.scoreUpdates.score"), "ex_score")}
              {thSort(t("dashboard.scoreUpdates.plays"), "plays")}
              {thSort(t("dashboard.scoreUpdates.option"), "option")}
            </tr>
          </thead>

          {paddingTop > 0 && (
            <tbody>
              <tr><td colSpan={10} style={{ height: paddingTop, padding: 0, border: 0 }} /></tr>
            </tbody>
          )}
            {virtualItems.map((virtualRow) => (
              <tbody
                key={sorted[virtualRow.index].sha256 || virtualRow.index}
                data-index={virtualRow.index}
                ref={rowVirtualizer.measureElement}
              >
                <SongRow
                  song={sorted[virtualRow.index]}
                  index={virtualRow.index}
                  userId={userId}
                  tableSymbol={tableSymbol}
                  getDisplayClearType={getDisplayClearType}
                  isExpanded={expandedRows.has(sorted[virtualRow.index].fumen_id)}
                  onToggle={() => toggleRow(sorted[virtualRow.index].fumen_id)}
                  asOf={asOf}
                />
              </tbody>
            ))}
          {paddingBottom > 0 && (
            <tbody>
              <tr><td colSpan={10} style={{ height: paddingBottom, padding: 0, border: 0 }} /></tr>
            </tbody>
          )}
        </table>
      </div>
    </div>
  );
});

// ---------------------------------------------------------------------------
// FilterPanel
// ---------------------------------------------------------------------------

interface FilterPanelProps {
  levels: string[];
  tableSymbol?: string;
  clientType?: string;
  filterLevels: Set<string>;
  filterClearTypes: Set<number>;
  filterTitle: string;
  hiddenClearTypes?: Set<number>;
  onToggleLevel: (level: string) => void;
  onToggleClearType: (ct: number) => void;
  onTitleChange: (v: string) => void;
}

const FilterPanel = memo(function FilterPanel({
  levels,
  tableSymbol,
  clientType,
  filterLevels,
  filterClearTypes,
  filterTitle,
  hiddenClearTypes,
  onToggleLevel,
  onToggleClearType,
  onTitleChange,
}: FilterPanelProps) {
  const { t } = useTranslation();
  // Which clear types are relevant for this client
  const clearTypes = useMemo(() => {
    return (ALL_CLEAR_TYPES as readonly number[]).filter((ct) => {
      if (clientType === "lr2" && (ct === 2 || ct === 6)) return false;
      if (hiddenClearTypes?.has(ct)) return false; // exclude types hidden in settings from filter buttons too
      return true;
    });
  }, [clientType, hiddenClearTypes]);

  // Pre-compute button styles for all clear types
  const clearTypeButtonStyles = useMemo(() => {
    const styles: Record<number, Record<string, React.CSSProperties>> = {};
    for (const ct of clearTypes) {
      const color = CLEAR_TYPE_COLORS[ct];
      styles[ct] = {
        active: {
          background: `${color}25`,
          color,
          borderColor: `${color}80`,
        },
        inactive: { color },
      };
    }
    return styles;
  }, [clearTypes]);

  return (
    <div className="rounded-lg border border-border/50 bg-card/50 p-3 space-y-3">
      {/* Clear type toggles */}
      <div className="flex gap-2 items-start">
        <span className="text-caption text-muted-foreground pt-[3px] w-14 shrink-0">{t("dashboard.scoreUpdates.clear")}</span>
        <div className="flex flex-wrap gap-1 flex-1">
          {clearTypes.map((ct) => {
            const active = filterClearTypes.has(ct);
            const label = getClearLabel(clientType ?? null, ct);
            return (
              <button
                key={ct}
                onClick={() => onToggleClearType(ct)}
                className={cn(
                  "inline-flex items-center rounded-full px-2.5 py-0.5 text-caption font-medium transition-all border",
                  active ? "opacity-100" : "opacity-50 hover:opacity-75 border-border/40"
                )}
                style={active ? clearTypeButtonStyles[ct]?.active : clearTypeButtonStyles[ct]?.inactive}
                title={label}
              >
                {label}
              </button>
            );
          })}
        </div>
      </div>

      {/* Level toggles */}
      <div className="flex gap-2 items-start">
        <span className="text-caption text-muted-foreground pt-[3px] w-14 shrink-0">{t("dashboard.scoreUpdates.level")}</span>
        <div className="flex flex-wrap gap-1 max-h-[72px] overflow-y-auto pr-1">
          {levels.map((lv) => {
            const active = filterLevels.has(lv);
            return (
              <button
                key={lv}
                onClick={() => onToggleLevel(lv)}
                className={cn(
                  "inline-flex items-center rounded px-2 py-0.5 text-caption font-medium transition-all border",
                  active
                    ? "bg-primary/15 text-primary border-primary/50"
                    : "text-muted-foreground border-border/40 hover:border-border hover:text-foreground"
                )}
              >
                {formatLevel(lv, tableSymbol)}
              </button>
            );
          })}
        </div>
      </div>

      {/* Title search */}
      <div className="flex gap-2 items-center">
        <span className="text-caption text-muted-foreground w-14 shrink-0">{t("common.actions.search")}</span>
        <div className="relative flex-1 max-w-xs">
          <Search className="absolute left-2 top-1/2 -translate-y-1/2 h-3 w-3 text-muted-foreground pointer-events-none" />
          <Input
            value={filterTitle}
            onChange={(e) => onTitleChange(e.target.value)}
            placeholder={t("common.fields.titleArtist")}
            className="h-7 pl-6 pr-6 text-label"
          />
          {filterTitle && (
            <button
              onClick={() => onTitleChange("")}
              className="absolute right-2 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
            >
              <X className="h-3 w-3" />
            </button>
          )}
        </div>
      </div>
    </div>
  );
});

// ---------------------------------------------------------------------------
// FavTableList — internal helper component
// ---------------------------------------------------------------------------

function FavoritesSettingsLinkButton() {
  const { t } = useTranslation();
  return (
    <TooltipProvider delayDuration={150}>
      <Tooltip>
        <TooltipTrigger asChild>
          <Link
            href="/tables"
            className="text-muted-foreground hover:text-foreground transition-colors"
            aria-label={t("dashboard.tableClear.settingsAria")}
            onClick={(e) => e.stopPropagation()}
          >
            <Settings2 className="h-3.5 w-3.5" />
          </Link>
        </TooltipTrigger>
        <TooltipContent className="max-w-xs text-label">
          {t("dashboard.tableClear.settingsDescription")}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

function FavTableList({
  tables,
  title,
  selectedId,
  onSelect,
  headerAction,
  emptyMessage,
}: {
  tables: DifficultyTableItem[];
  title: string;
  selectedId: string | null;
  onSelect: (id: string) => void;
  headerAction?: React.ReactNode;
  emptyMessage: string;
}) {
  return (
    <div className="space-y-2">
      <div className="flex items-center gap-2">
        <h3 className="text-label font-medium text-muted-foreground">{title}</h3>
        {headerAction}
      </div>
      {tables.length === 0 ? (
        <p className="text-label text-muted-foreground">{emptyMessage}</p>
      ) : (
        <div className="flex flex-row flex-wrap gap-1.5">
          {tables.map((t) => (
            <button
              key={t.id}
              onClick={() => onSelect(t.id)}
              className={cn(
                "flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-center transition-colors border",
                t.id === selectedId
                  ? "border-primary bg-primary/10 text-primary"
                  : "border-border/40 text-muted-foreground hover:border-border hover:text-foreground",
              )}
              title={t.name}
            >
              <span className="text-body font-bold leading-tight">
                {t.symbol ?? t.name.slice(0, 2)}
              </span>
              <span className="text-label leading-tight">{t.name}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// TableClearSection
// ---------------------------------------------------------------------------

interface TableClearSectionProps {
  clientType?: string;
  userId: string;
  isOwner: boolean;
  viewerUserId: string | null;
  authInitialized: boolean;
  targetUsername: string;
  clearVisibilitySource: ClearVisibilitySource;
  onClearVisibilitySourceChange: (next: ClearVisibilitySource) => void;
}

// URL param keys (prefixed with d_ to avoid collision with dashboard's existing tab/date params)
const P_TBL   = "d_tbl";
const P_LV    = "d_lv";
const P_CT    = "d_ct";
const P_Q     = "d_q";
const P_AS_OF = "d_asof";
const HISTOGRAM_SPACER_LEVEL = "__table_clear_spacer__non_regular";

export function TableClearSection({
  clientType,
  userId,
  isOwner,
  viewerUserId,
  authInitialized,
  targetUsername,
  clearVisibilitySource,
  onClearVisibilitySourceChange,
}: TableClearSectionProps) {
  const { t } = useTranslation();
  // clientType undefined = combined view → visibility bucket is "all"
  const clientKey: ClientVisibilityKey = visibilityKeyFor(clientType);
  const { hiddenTypes, getDisplayClearType } = useDashboardClearVisibility(
    userId,
    clientKey,
    clearVisibilitySource,
    isOwner,
  );

  const { data: targetFavTables, isLoading: targetTablesLoading } = useUserFavoriteTables(userId);
  const { data: viewerFavTables, isLoading: viewerTablesLoading } = useUserFavoriteTables(
    authInitialized && viewerUserId ? viewerUserId : undefined,
  );

  const routeSearchParams = useSearchParams();
  const [searchParams, setSearchParams] = useState(
    () => new URLSearchParams(getInitialBrowserSearch() || routeSearchParams.toString()),
  );

  useEffect(() => {
    setSearchParams(new URLSearchParams(window.location.search));
  }, [routeSearchParams]);

  useEffect(() => {
    const syncSearchParams = () => {
      setSearchParams(new URLSearchParams(window.location.search));
    };
    window.addEventListener("popstate", syncSearchParams);
    return () => window.removeEventListener("popstate", syncSearchParams);
  }, []);

  // Read state from URL
  const selectedTableId = searchParams.get(P_TBL);
  const filterLevels = useMemo(
    () => new Set(searchParams.get(P_LV)?.split(",").filter(Boolean) ?? []),
    [searchParams]
  );
  const filterClearTypes = useMemo(
    () => {
      const raw = (searchParams.get(P_CT)?.split(",").filter(Boolean) ?? []).map(Number);
      // Normalize stale ct values to display ct when hidden settings change (prevent orphan filters)
      return new Set(raw.map((ct) => getDisplayClearType(ct)));
    },
    [searchParams, getDisplayClearType]
  );
  const filterTitle = searchParams.get(P_Q) ?? "";
  const deferredTitle = useDeferredValue(filterTitle);
  const asOf = searchParams.get(P_AS_OF);

  // URL update helper (preserves existing params)
  const updateParams = useCallback((updates: Record<string, string | null>) => {
    const nextParams = mergeDashboardParams(searchParams, updates);
    const nextUrl = buildDashboardUrl(window.location.pathname, searchParams, updates);
    window.history.replaceState(window.history.state, "", nextUrl);
    setSearchParams(nextParams);
  }, [searchParams]);

  // Calendar state for snapshot date picker
  const [visibleCalendarFrom, setVisibleCalendarFrom] = useState<string | null>(null);
  const [visibleCalendarTo, setVisibleCalendarTo] = useState<string | null>(null);

  const activityDotsQuery = useCalendarActivityDots(
    visibleCalendarFrom,
    visibleCalendarTo,
    (clientType ?? "all") as ClientTypeFilter,
    userId,
    !!visibleCalendarFrom && !!visibleCalendarTo,
  );

  const playRecordDates = useMemo(
    () =>
      new Set(
        (activityDotsQuery.data?.data ?? [])
          .filter((day) => day.plays > 0)
          .map((day) => day.date),
      ),
    [activityDotsQuery.data],
  );

  const handleDateSelect = useCallback(
    (date: string | null) => {
      updateParams({ [P_AS_OF]: date });
    },
    [updateParams],
  );

  const handleMonthChange = useCallback((from: string, to: string) => {
    setVisibleCalendarFrom(from);
    setVisibleCalendarTo(to);
  }, []);

  // Build visible favorite id set (union of both lists)
  const visibleFavoriteIds = useMemo(() => new Set([
    ...(targetFavTables ?? []).map((t) => t.id),
    ...(viewerFavTables ?? []).map((t) => t.id),
  ]), [targetFavTables, viewerFavTables]);

  const validSelectedTableId =
    selectedTableId && visibleFavoriteIds.has(selectedTableId) ? selectedTableId : null;

  const effectiveTableId =
    validSelectedTableId
    ?? targetFavTables?.[0]?.id
    ?? viewerFavTables?.[0]?.id
    ?? null;

  // Sync stale d_tbl out of URL
  useEffect(() => {
    if (!authInitialized) return;
    if (selectedTableId && !visibleFavoriteIds.has(selectedTableId) && visibleFavoriteIds.size > 0) {
      updateParams({ [P_TBL]: effectiveTableId });
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authInitialized, selectedTableId, visibleFavoriteIds.size, effectiveTableId]);

  const { data: dist, isLoading: distLoading } = useTableClearDistribution(effectiveTableId, clientType, userId, asOf);

  // Ordered levels list (backend applies display_level_order/non_regular_level_order).
  const orderedLevels = useMemo(() => {
    if (!dist) return [];
    return dist.levels.map((l) => l.level);
  }, [dist]);

  const histogramLevels = useMemo(() => {
    if (!dist || !dist.non_regular_level_order?.length) return dist?.levels ?? [];
    const byLevel = new Map(dist.levels.map((level) => [level.level, level]));
    const regular = (dist.regular_level_order ?? [])
      .map((level) => byLevel.get(level))
      .filter((level): level is TableClearLevel => !!level);
    const nonRegularSet = new Set(dist.non_regular_level_order);
    const orderedSet = new Set([
      ...(dist.regular_level_order ?? []),
      ...dist.non_regular_level_order,
    ]);
    const unknown = dist.levels.filter((level) => !orderedSet.has(level.level));
    const nonRegular = dist.non_regular_level_order
      .map((level) => byLevel.get(level))
      .filter((level): level is TableClearLevel => !!level);

    if (nonRegular.length === 0) return dist.levels;
    return [
      ...regular,
      ...unknown.filter((level) => !nonRegularSet.has(level.level)),
      { level: HISTOGRAM_SPACER_LEVEL, counts: {}, is_spacer: true },
      ...nonRegular,
    ];
  }, [dist]);

  const filteredSongs = useMemo(() => {
    if (!dist) return [];
    const titleLower = deferredTitle.toLowerCase();
    return dist.songs.filter((s) => {
      if (filterLevels.size > 0 && !filterLevels.has(s.level)) return false;
      if (filterClearTypes.size > 0 && !filterClearTypes.has(getDisplayClearType(s.clear_type))) return false;
      if (
        titleLower
        && !fumenTitleText(s.title, "").toLowerCase().includes(titleLower)
        && !fumenArtistText(s.artist).toLowerCase().includes(titleLower)
      ) return false;
      return true;
    });
  }, [dist, filterLevels, filterClearTypes, deferredTitle, getDisplayClearType]);

  const isFiltered = filterLevels.size > 0 || filterClearTypes.size > 0 || deferredTitle !== "";

  // Histogram click: exclusive toggle
  const handleHistogramSelect = useCallback((level: string, clearType: number) => {
    const isExclusive =
      filterLevels.size === 1 &&
      filterLevels.has(level) &&
      filterClearTypes.size === 1 &&
      filterClearTypes.has(clearType);

    if (isExclusive) {
      updateParams({ [P_LV]: null, [P_CT]: null });
    } else {
      updateParams({ [P_LV]: level, [P_CT]: String(clearType) });
    }
  }, [filterLevels, filterClearTypes, updateParams]);

  const toggleLevel = useCallback((lv: string) => {
    const next = new Set(filterLevels);
    if (next.has(lv)) next.delete(lv); else next.add(lv);
    updateParams({ [P_LV]: next.size > 0 ? [...next].join(",") : null });
  }, [filterLevels, updateParams]);

  const toggleClearType = useCallback((ct: number) => {
    const next = new Set(filterClearTypes);
    if (next.has(ct)) next.delete(ct); else next.add(ct);
    updateParams({ [P_CT]: next.size > 0 ? [...next].join(",") : null });
  }, [filterClearTypes, updateParams]);

  const clearFilters = useCallback(() => {
    updateParams({ [P_LV]: null, [P_CT]: null, [P_Q]: null });
  }, [updateParams]);

  const handleTableSelect = useCallback((id: string) => {
    updateParams({ [P_TBL]: id, [P_LV]: null, [P_CT]: null, [P_Q]: null });
  }, [updateParams]);

  const bothLoading = targetTablesLoading && (viewerUserId ? viewerTablesLoading : false);
  if (bothLoading) {
    return <div className="h-48 bg-muted rounded animate-pulse" />;
  }

  const legendAction: LegendAction = (() => {
    if (isOwner) return { kind: "settings_link" };
    if (authInitialized && viewerUserId) {
      return {
        kind: "view_toggle",
        source: clearVisibilitySource,
        targetUsername,
        onChange: onClearVisibilitySourceChange,
      };
    }
    return { kind: "none" };
  })();

  const tableSymbol = dist?.table_symbol || undefined;

  // Determine whether viewer list should be shown
  const showViewerList = isOwner || (authInitialized && !!viewerUserId);
  const showTargetList = !isOwner && authInitialized && !!viewerUserId;
  const showGuestList = !isOwner && authInitialized && !viewerUserId;

  return (
    <div className="flex flex-col gap-4 min-h-0">
      {/* Snapshot date picker — above favorite table section */}
      <div className="flex items-center gap-3 flex-wrap">
        <SnapshotDatePicker
          selectedDate={asOf}
          onSelect={handleDateSelect}
          playRecordDates={playRecordDates}
          onMonthChange={handleMonthChange}
        />
        {asOf && (
          <span className="text-label text-muted-foreground">
            {t("dashboard.tableClear.snapshotLabel")}:{" "}
            <span className="text-foreground font-medium">{asOf.replace(/-/g, ".")}</span>
          </span>
        )}
      </div>

      {/* Top panel: favorite table selectors (1 or 2 lists) */}

      {/* Case A: Logged-in visitor → target list above viewer list */}
      {showTargetList && (
        <FavTableList
          tables={targetFavTables ?? []}
          title={t("dashboard.tableClear.userFavoriteTables", { name: targetUsername })}
          selectedId={effectiveTableId}
          onSelect={handleTableSelect}
          emptyMessage={t("dashboard.tableClear.userEmpty", { name: targetUsername })}
        />
      )}

      {/* Viewer list (shown for owner and logged-in visitors) */}
      {showViewerList && (
        <FavTableList
          tables={viewerFavTables ?? []}
          title={t("dashboard.tableClear.myFavoriteTables")}
          selectedId={effectiveTableId}
          onSelect={handleTableSelect}
          headerAction={<FavoritesSettingsLinkButton />}
          emptyMessage={t("dashboard.tableClear.myEmpty")}
        />
      )}

      {/* Case B: Guest visitor → target list only */}
      {showGuestList && (
        <FavTableList
          tables={targetFavTables ?? []}
          title={t("dashboard.tableClear.userFavoriteTables", { name: targetUsername })}
          selectedId={effectiveTableId}
          onSelect={handleTableSelect}
          emptyMessage={t("dashboard.tableClear.userEmpty", { name: targetUsername })}
        />
      )}

      {/* Bottom panel: histogram + filters + song table */}
      {effectiveTableId === null ? (
        <div className="flex items-center justify-center h-48 text-muted-foreground text-body">
          {t("dashboard.tableClear.noTableData")}
        </div>
      ) : null}
      {effectiveTableId !== null && (
      <div className="min-w-0 space-y-3">
        {distLoading ? (
          <div className="h-48 bg-muted rounded animate-pulse" />
        ) : !dist || dist.levels.length === 0 ? (
          <div className="flex items-center justify-center h-48 text-muted-foreground text-body">
            {t("charts.tableClearHistogram.noData")}
          </div>
        ) : (
          <>
            {/* Stacked histogram */}
            <TableClearHistogram
              levels={histogramLevels}
              clientType={clientType}
              tableSymbol={tableSymbol}
              onSelect={handleHistogramSelect}
              onLevelSelect={toggleLevel}
              getDisplayClearType={getDisplayClearType}
              hiddenClearTypes={hiddenTypes}
              legendAction={legendAction}
            />

            {/* Filter panel */}
            <FilterPanel
              levels={orderedLevels}
              tableSymbol={tableSymbol}
              clientType={clientType}
              filterLevels={filterLevels}
              filterClearTypes={filterClearTypes}
              filterTitle={filterTitle}
              hiddenClearTypes={hiddenTypes}
              onToggleLevel={toggleLevel}
              onToggleClearType={toggleClearType}
              onTitleChange={(v) => updateParams({ [P_Q]: v || null })}
            />

            {/* Active filters display */}
            {isFiltered && (
              <div className="flex items-center gap-2 flex-wrap">
                <span className="text-label text-muted-foreground">{t("dashboard.tableClear.filterLabel")}</span>
                {[...filterLevels].map((lv) => (
                  <Badge key={lv} variant="secondary" className="text-label gap-1 h-5">
                    {formatLevel(lv, tableSymbol)}
                    <button onClick={() => toggleLevel(lv)} className="hover:text-foreground">
                      <X className="h-3 w-3" />
                    </button>
                  </Badge>
                ))}
                {[...filterClearTypes].map((ct) => (
                  <Badge key={ct} variant="secondary" className="text-label gap-1 h-5">
                    {getClearLabel(clientType ?? null, ct)}
                    <button onClick={() => toggleClearType(ct)} className="hover:text-foreground">
                      <X className="h-3 w-3" />
                    </button>
                  </Badge>
                ))}
                {filterTitle && (
                  <Badge variant="secondary" className="text-label gap-1 h-5">
                    &quot;{filterTitle}&quot;
                    <button onClick={() => updateParams({ [P_Q]: null })} className="hover:text-foreground">
                      <X className="h-3 w-3" />
                    </button>
                  </Badge>
                )}
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-5 text-label px-2"
                  onClick={clearFilters}
                >
                  {t("dashboard.tableClear.reset")}
                </Button>
              </div>
            )}

            {/* Song count */}
            <div className="text-label text-muted-foreground">
              {t("dashboard.tableClear.chartCount", { count: filteredSongs.length })}
              {dist.songs.length !== filteredSongs.length && (
                <span>{t("dashboard.tableClear.chartCountTotal", { count: dist.songs.length })}</span>
              )}
            </div>

            {/* Song table */}
            <SongTable songs={filteredSongs} levelOrder={orderedLevels} userId={userId} tableSymbol={tableSymbol} getDisplayClearType={getDisplayClearType} asOf={asOf} />
          </>
        )}
      </div>
      )}
    </div>
  );
}
