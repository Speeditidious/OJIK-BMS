"use client";

import { useMemo, useState, memo, useRef, useCallback } from "react";
import { useTranslation } from "react-i18next";
import Link from "next/link";
import { Eye, User, Users } from "lucide-react";
import type { ClearVisibilitySource } from "@/hooks/use-dashboard-clear-visibility";
import {
  Bar,
  BarChart,
  Customized,
  ReferenceLine,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { TableClearLevel } from "@/hooks/use-analysis";
import {
  CLEAR_TYPE_COLORS,
  CLEAR_TYPE_LABELS,
  LR2_CLEAR_TYPE_LABELS,
  BEATORAJA_CLEAR_TYPE_LABELS,
} from "@/components/charts/ClearDistributionChart";
import { useChartWidth } from "@/hooks/use-chart-size";
import { Tooltip as UITooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { formatTableLevelForDisplay, formatTableLevelWithSymbolForDisplay } from "@/lib/table-level-display";
import { judgmentFamily } from "@/lib/client-types";

// All internal clear types. Bars are declared highest → lowest so the
// highest tier (MAX/PERFECT/FC) renders on the left in stacked bars.
export const ALL_CLEAR_TYPES = [9, 8, 7, 6, 5, 4, 3, 2, 1, 0] as const;

export type LegendAction =
  | { kind: "settings_link" }
  | { kind: "view_toggle"; source: ClearVisibilitySource; targetUsername: string; onChange: (s: ClearVisibilitySource) => void }
  | { kind: "none" };

interface TableClearHistogramProps {
  levels: TableClearLevel[];
  clientType?: string;
  tableSymbol?: string;
  onSelect?: (level: string, clearType: number) => void;
  onLevelSelect?: (level: string) => void;
  getDisplayClearType?: (ct: number) => number;
  hiddenClearTypes?: Set<number>;
  legendAction?: LegendAction;
}

const cardStyles: React.CSSProperties = {
  backgroundColor: "hsl(var(--card))",
  border: "1px solid hsl(var(--border))",
  borderRadius: "6px",
  padding: "8px 12px",
  fontSize: 'var(--text-caption)',
  width: "max-content",
};

const SPACER_LEVEL_PREFIX = "__table_clear_spacer__";

function SpacerLineMask(props: any) {
  const { formattedGraphicalItems, offset, yAxisMap } = props;
  const yAxis = yAxisMap?.[0];
  const scale = yAxis?.scale;
  if (!scale || !offset) return null;

  const chartData = formattedGraphicalItems?.[0]?.props?.data ?? [];
  const spacerLevels = chartData
    .filter((row: Record<string, unknown>) => row._isSpacer)
    .map((row: Record<string, unknown>) => String(row.level));

  if (spacerLevels.length === 0) return null;

  const bandHeight =
    typeof scale.bandwidth === "function"
      ? scale.bandwidth()
      : Math.max(18, offset.height / Math.max(1, chartData.length));

  return (
    <g aria-hidden="true">
      {spacerLevels.map((level: string) => {
        const y = scale(level);
        if (typeof y !== "number") return null;
        return (
          <rect
            key={level}
            x={offset.left}
            y={y}
            width={offset.width}
            height={bandHeight}
            fill="hsl(var(--card))"
          />
        );
      })}
    </g>
  );
}

interface CustomTooltipProps {
  active?: boolean;
  payload?: any[];
  label?: string;
  tableSymbol?: string;
  clientType?: string;
  activeEntry?: { level: string; ct: number } | null;
  labelMap: Record<number, string>;
  getDisplayClearType?: (ct: number) => number;
}

const CustomTooltip = memo(function CustomTooltip({ active, payload, label, tableSymbol, clientType, activeEntry, labelMap, getDisplayClearType }: CustomTooltipProps) {
  const { t } = useTranslation();
  if (!active || !payload?.length) return null;
  const rowData = payload[0]?.payload as Record<string, number>;
  if (rowData?._isSpacer) return null;
  const total = rowData?._total ?? 0;

  return (
    <div style={cardStyles}>
      {(() => {
        const displayLevel =
          formatTableLevelForDisplay({ tableSymbol, level: String(label) });
        return (
          <div className="font-semibold text-foreground mb-1">
            {tableSymbol ? `${tableSymbol}${displayLevel}` : displayLevel}
          </div>
        );
      })()}
      {(() => {
        // Accumulate raw counts per display ct (hidden cts are merged into the next visible lower ct)
        const displayMap = new Map<number, number>();
        for (const ct of ALL_CLEAR_TYPES) {
          if (clientType === "lr2" && (ct === 2 || ct === 6)) continue;
          const rawCount = (rowData?.[`raw_ct_${ct}`] as number) ?? 0;
          if (rawCount <= 0) continue;
          const display = getDisplayClearType ? getDisplayClearType(ct) : ct;
          displayMap.set(display, (displayMap.get(display) ?? 0) + rawCount);
        }

        // Iterate display cts in ALL_CLEAR_TYPES order (highest → lowest)
        const visibleDisplayCts = ALL_CLEAR_TYPES.filter(
          (ct) => displayMap.has(ct) && (displayMap.get(ct) ?? 0) > 0,
        );

        return visibleDisplayCts.map((ct) => {
          const mergedCount = displayMap.get(ct) ?? 0;
          const ctLabel = labelMap[ct] ?? String(ct);
          const ownPct = total > 0 ? (mergedCount / total) * 100 : 0;

          let cumRaw = mergedCount;
          for (const o of ALL_CLEAR_TYPES) {
            if (o > ct && displayMap.has(o)) cumRaw += displayMap.get(o) ?? 0;
          }
          const cumPct = total > 0 ? (cumRaw / total) * 100 : 0;

          const activeDisplayCt = activeEntry
            ? getDisplayClearType
              ? getDisplayClearType(activeEntry.ct)
              : activeEntry.ct
            : null;
          const isActive = activeDisplayCt === ct;

          return (
            <div
              key={ct}
              style={{
                color: isActive ? CLEAR_TYPE_COLORS[ct] : "hsl(var(--muted-foreground))",
                fontWeight: isActive ? 700 : 400,
                transition: "color 0.15s, font-weight 0.15s",
                display: "flex",
                gap: "4px",
                alignItems: "baseline",
                whiteSpace: "nowrap",
              }}
            >
              <span style={{ width: 56 }}>{ctLabel}</span>
              <span style={{ width: 20, color: isActive ? CLEAR_TYPE_COLORS[ct] : "hsl(var(--foreground))", fontWeight: isActive ? 700 : 500 }}>
                {mergedCount.toLocaleString()}
              </span>
              <span style={{ width: 56, color: isActive ? CLEAR_TYPE_COLORS[ct] : "hsl(var(--foreground))", fontWeight: isActive ? 700 : 400 }}>
                ({ownPct.toFixed(1)}%)
              </span>
              <span style={{ width: 80, fontSize: 'var(--text-caption)', color: isActive ? CLEAR_TYPE_COLORS[ct] : "hsl(var(--muted-foreground))" }}>
                {t("charts.tableClearHistogram.cumulative")} {cumPct.toFixed(1)}%
              </span>
            </div>
          );
        });
      })()}
    </div>
  );
});

// Step 4: YAxisTick — useState removed; hover effect via CSS class
const YAxisTick = memo(function YAxisTick({
  x,
  y,
  payload,
  tableSymbol,
  onLevelSelect,
}: {
  x?: number;
  y?: number;
  payload?: { value: unknown };
  tableSymbol?: string;
  onLevelSelect?: (level: string) => void;
}) {
  const val = String(payload?.value ?? "");
  if (val.startsWith(SPACER_LEVEL_PREFIX)) return <g />;
  const displayLabel = formatTableLevelWithSymbolForDisplay({ tableSymbol, level: val });
  const isClickable = !!onLevelSelect;
  return (
    <g transform={`translate(${x},${y})`}>
      <text
        x={0}
        y={0}
        dy={4}
        textAnchor="end"
        fontSize='var(--text-caption)'
        fill="hsl(var(--foreground))"
        className={isClickable ? "hist-yaxis-tick" : undefined}
        style={{ cursor: isClickable ? "pointer" : "default" }}
        onClick={isClickable ? () => onLevelSelect(val) : undefined}
      >
        {displayLabel}
      </text>
    </g>
  );
});

export function TableClearHistogram({ levels, clientType, tableSymbol, onSelect, onLevelSelect, getDisplayClearType, hiddenClearTypes, legendAction }: TableClearHistogramProps) {
  // All hooks at top — no early returns before this block
  const { t } = useTranslation();
  const [activeEntry, setActiveEntry] = useState<{ level: string; ct: number } | null>(null);
  const highlightStyleRef = useRef<HTMLStyleElement>(null);
  const [chartRef, chartWidth] = useChartWidth(150);

  const labelMap = useMemo(
    () =>
      judgmentFamily(clientType) === "lr2"
        ? LR2_CLEAR_TYPE_LABELS
        : judgmentFamily(clientType) === "beatoraja"
        ? BEATORAJA_CLEAR_TYPE_LABELS
        : CLEAR_TYPE_LABELS,
    [clientType]
  );

  const chartData = useMemo(
    () =>
      levels.map((l) => {
        if (l.is_spacer) {
          const row: Record<string, string | number> = {
            level: l.level,
            _total: 0,
            _isSpacer: 1,
          };
          for (const ct of ALL_CLEAR_TYPES) {
            row[`ct_${ct}`] = 0;
            row[`raw_ct_${ct}`] = 0;
          }
          return row;
        }
        // Apply display remapping: hidden clear types count toward the next visible lower type
        const rawCounts: Record<string, number> = {};
        let total = 0;
        for (const ct of ALL_CLEAR_TYPES) {
          const raw = l.counts[String(ct)] ?? 0;
          rawCounts[`raw_${ct}`] = raw;
          total += raw;
        }
        // Remap counts if visibility function is provided
        const displayCounts: Record<string, number> = { ...rawCounts };
        if (getDisplayClearType) {
          const remapped: Record<string, number> = {};
          for (const ct of ALL_CLEAR_TYPES) remapped[`raw_${ct}`] = 0;
          for (const ct of ALL_CLEAR_TYPES) {
            const display = getDisplayClearType(ct);
            remapped[`raw_${display}`] = (remapped[`raw_${display}`] ?? 0) + (rawCounts[`raw_${ct}`] ?? 0);
          }
          Object.assign(displayCounts, remapped);
        }
        const row: Record<string, string | number> = { level: l.level, _total: total };
        for (const ct of ALL_CLEAR_TYPES) {
          row[`ct_${ct}`] = total > 0 ? (displayCounts[`raw_${ct}`] / total) * 100 : 0;
          row[`raw_ct_${ct}`] = rawCounts[`raw_${ct}`];
        }
        return row;
      }),
    [levels, getDisplayClearType]
  );

  const barHeight = useMemo(
    () => Math.max(12, Math.min(26, 360 / Math.max(1, levels.length))),
    [levels.length]
  );

  const chartHeight = useMemo(
    () => levels.length * (barHeight + 6) + 52,
    [levels.length, barHeight]
  );

  const clearTypeTotals = useMemo(() => {
    const totals: Record<number, number> = {};
    for (const l of levels) {
      if (l.is_spacer) continue;
      for (const [ctStr, count] of Object.entries(l.counts)) {
        const raw = Number(ctStr);
        const display = getDisplayClearType ? getDisplayClearType(raw) : raw;
        totals[display] = (totals[display] ?? 0) + count;
      }
    }
    return totals;
  }, [levels, getDisplayClearType]);

  // Step 5: Direct DOM manipulation for bar highlight — zero React re-renders
  const updateBarHighlight = useCallback((entry: { level: string; ct: number } | null) => {
    const el = highlightStyleRef.current;
    if (!el) return;

    if (!entry) {
      el.textContent = "";
      return;
    }

    // CSS.escape required: BMS levels may contain ★, +, spaces, etc.
    const lvl = CSS.escape(entry.level);
    const ct = entry.ct;

    el.textContent = `
      .hist-wrapper .hist-bar[data-level="${lvl}"]:not([data-ct="${ct}"]) { opacity: 0.5 !important; }
      .hist-wrapper .hist-bar[data-ct="${ct}"][data-level="${lvl}"] { opacity: 1 !important; transform: scaleY(1.4); }
    `;
  }, []);

  // Step 2: bar shapes — CSS transition removed; data-ct/data-level/className added
  // CRITICAL: NO activeEntry dependency — prevents shape recreation on every hover,
  // which would cause Recharts to re-render all 300+ bars each time.
  const barShapes = useMemo(() => {
    const shapes: Record<number, (props: any) => JSX.Element> = {};
    for (const ct of ALL_CLEAR_TYPES) {
      shapes[ct] = (barProps: any) => {
        const { x, y, width, height } = barProps;
        if (!height || height <= 0) return <rect width={0} height={0} />;
        const level = barProps.payload?.level ?? "";
        if (barProps.payload?._isSpacer) return <rect width={0} height={0} />;
        return (
          <rect
            x={x}
            y={y}
            width={width}
            height={height}
            fill={CLEAR_TYPE_COLORS[ct] ?? "hsl(var(--muted))"}
            opacity={0.9}
            className="hist-bar"
            data-ct={ct}
            data-level={level}
            style={{ cursor: onSelect ? "pointer" : "default" }}
          />
        );
      };
    }
    return shapes;
  }, [onSelect]);

  if (levels.length === 0) {
    return (
      <div className="flex items-center justify-center h-32 text-muted-foreground text-body">
        {t("charts.tableClearHistogram.noData")}
      </div>
    );
  }

  // Step 1: width=0 on first render → placeholder div for ResizeObserver to measure
  if (chartWidth === 0) {
    return <div ref={chartRef} style={{ width: "100%", height: chartHeight }} />;
  }

  return (
    <div ref={chartRef} className="hist-wrapper">
      {/* Step 5: empty <style> tag — JS writes CSS rules directly on hover */}
      <style ref={highlightStyleRef} />
      <BarChart
        width={chartWidth}
        height={chartHeight}
        data={chartData}
        layout="vertical"
        margin={{ top: 4, right: 12, left: 12, bottom: 4 }}
        barCategoryGap="12%"
      >
        <XAxis
          type="number"
          domain={[0, 100]}
          ticks={[0, 25, 50, 75, 100]}
          tickFormatter={(v) => `${v}%`}
          tick={{ fontSize: 'var(--text-caption)', fill: "hsl(var(--muted-foreground))" }}
          tickLine={false}
          axisLine={false}
        />
        <YAxis
          type="category"
          dataKey="level"
          tick={<YAxisTick tableSymbol={tableSymbol} onLevelSelect={onLevelSelect} />}
          tickLine={false}
          axisLine={false}
          interval={0}
          width={tableSymbol ? Math.max(88, tableSymbol.length * 12 + 48) : 80}
        />
        <Tooltip
          content={
            <CustomTooltip
              tableSymbol={tableSymbol}
              clientType={clientType}
              activeEntry={activeEntry}
              labelMap={labelMap}
              getDisplayClearType={getDisplayClearType}
            />
          }
          cursor={{ fill: "hsl(var(--accent)/0.08)" }}
          wrapperStyle={{ width: "max-content" }}
        />
        {[25, 50, 75].map((v) => (
          <ReferenceLine
            key={v}
            x={v}
            stroke="hsl(var(--muted-foreground))"
            strokeOpacity={0.45}
            strokeWidth={1}
            strokeDasharray="3 3"
          />
        ))}
        <Customized component={SpacerLineMask} />
        {ALL_CLEAR_TYPES.map((ct) => (
          <Bar
            key={ct}
            dataKey={`ct_${ct}`}
            stackId="stack"
            maxBarSize={barHeight}
            shape={barShapes[ct]}
            onClick={(data) => {
              if (data._isSpacer) return;
              onSelect?.(data.level as string, ct);
            }}
            onMouseEnter={(data) => {
              if (data._isSpacer) return;
              const entry = { level: data.level as string, ct };
              setActiveEntry(entry);        // for tooltip (React state)
              updateBarHighlight(entry);    // bar highlight (direct DOM manipulation)
            }}
            onMouseLeave={() => {
              setActiveEntry(null);
              updateBarHighlight(null);
            }}
          />
        ))}
      </BarChart>
      <ClearTypeLegend clientType={clientType} className="mb-8" hiddenClearTypes={hiddenClearTypes} legendAction={legendAction} clearTypeTotals={clearTypeTotals} />
    </div>
  );
}

// Legend items per client type
const COMBINED_ITEMS = [9, 8, 7, 6, 5, 4, 3, 2, 1, 0] as const;
const LR2_ITEMS = [9, 8, 7, 5, 4, 3, 1, 0] as const;
const BEATORAJA_ITEMS = [9, 8, 7, 6, 5, 4, 3, 2, 1, 0] as const;

interface ClearTypeLegendProps {
  clientType?: string;
  className?: string;
  hiddenClearTypes?: Set<number>;
  legendAction?: LegendAction;
  clearTypeTotals?: Record<number, number>;
}

export function ClearTypeLegend({ clientType, className, hiddenClearTypes, legendAction = { kind: "settings_link" }, clearTypeTotals }: ClearTypeLegendProps) {
  const { t } = useTranslation();
  const labelMap =
    judgmentFamily(clientType) === "lr2"
      ? LR2_CLEAR_TYPE_LABELS
      : judgmentFamily(clientType) === "beatoraja"
      ? BEATORAJA_CLEAR_TYPE_LABELS
      : CLEAR_TYPE_LABELS;

  const baseItems =
    judgmentFamily(clientType) === "lr2"
      ? LR2_ITEMS
      : judgmentFamily(clientType) === "beatoraja"
      ? BEATORAJA_ITEMS
      : COMBINED_ITEMS;

  // Hide clear types that the user has hidden in preferences — keeps legend
  // consistent with the histogram bars and filter panel.
  const items = hiddenClearTypes
    ? baseItems.filter((ct) => !hiddenClearTypes.has(ct))
    : baseItems;

  const actionNode = (() => {
    if (legendAction.kind === "none") return null;
    if (legendAction.kind === "settings_link") {
      return (
        <UITooltip>
          <TooltipTrigger asChild>
            <Link
              href="/settings?tab=preferences#clear-visibility"
              className="text-muted-foreground hover:text-foreground transition-colors"
              aria-label={t("settings.display.clearDistribution")}
            >
              <Eye className="h-4 w-4" />
            </Link>
          </TooltipTrigger>
          <TooltipContent>
            {t("settings.display.title")}
          </TooltipContent>
        </UITooltip>
      );
    }
    // view_toggle
    const { source, targetUsername, onChange } = legendAction;
    const isViewerActive = source === "viewer";
    const tooltipText = isViewerActive
      ? `Switch clear distribution view to ${targetUsername}'s settings.`
      : "Switch clear distribution view to my settings.";
    return (
      <UITooltip>
        <TooltipTrigger asChild>
          <button
            onClick={() => onChange(isViewerActive ? "target" : "viewer")}
            className={isViewerActive ? "text-primary transition-colors" : "text-muted-foreground hover:text-foreground transition-colors"}
            aria-label={tooltipText}
          >
            {isViewerActive ? <Users className="h-4 w-4" /> : <User className="h-4 w-4" />}
          </button>
        </TooltipTrigger>
        <TooltipContent>{tooltipText}</TooltipContent>
      </UITooltip>
    );
  })();

  return (
    <div className={`flex flex-wrap justify-center items-center gap-x-4 gap-y-1 mt-1 ${className ?? ""}`}>
      {items.map((ct) => (
        <div key={ct} className="flex items-center gap-1.5">
          <div
            className="w-3 h-3 rounded-sm flex-shrink-0"
            style={{ background: CLEAR_TYPE_COLORS[ct] }}
          />
          <span className="text-caption text-muted-foreground">{labelMap[ct] ?? String(ct)}</span>
          {clearTypeTotals !== undefined && (
            <span
              className="text-caption"
              style={{ color: "hsl(var(--muted-foreground) / 0.6)" }}
            >
              {(clearTypeTotals[ct] ?? 0).toLocaleString()}
            </span>
          )}
        </div>
      ))}
      {actionNode && (
        <TooltipProvider delayDuration={150}>
          {actionNode}
        </TooltipProvider>
      )}
    </div>
  );
}
