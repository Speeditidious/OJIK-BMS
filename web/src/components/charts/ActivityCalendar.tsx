"use client";

import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { Button } from "@/components/ui/button";
import { RatingPendingNote } from "@/components/dashboard/RatingPendingNote";
import { HeatmapDay, CourseActivityItem } from "@/hooks/use-analysis";
import { localeFromLanguage } from "@/lib/i18n/locale";
import { isFirstSyncDate, visibleFirstSyncDates, type FirstSyncDates } from "@/lib/client-types";

interface ActivityCalendarProps {
  data: HeatmapDay[];
  year: number;
  month: number; // 1-based
  onDayClick: (date: string) => void;
  onMonthChange: (year: number, month: number) => void;
  firstSyncDates?: FirstSyncDates;
  /** Selected client filter; first-sync markers of other families are ignored. */
  clientType?: string;
  /** Per-client heatmap data — when both provided, dots are split by client */
  dataLr2?: HeatmapDay[];
  dataBeatoraja?: HeatmapDay[];
  /** BMZ series (client_type=bmz, all three rules combined) */
  dataBmz?: HeatmapDay[];
  courseData?: CourseActivityItem[];
  ratingUpdatesData?: Array<{ date: string; count: number }>;
  ratingUpdatesPending?: boolean;
  ratingUpdatesDelayed?: boolean;
  /** Set of dates (YYYY-MM-DD) that have a note — drives the note icon. */
  noteDates?: Set<string>;
  /** Render the note icon/popover for a given date. Called when noteDates has the date. */
  renderNoteIndicator?: (dateStr: string) => React.ReactNode;
}

function buildWeekdayLabels(locale: string): string[] {
  const formatter = new Intl.DateTimeFormat(locale, { weekday: "short" });
  // 2024-01-07 is a Sunday; use it as a stable reference for Sun..Sat.
  return Array.from({ length: 7 }, (_, i) => formatter.format(new Date(Date.UTC(2024, 0, 7 + i))));
}

function toDateString(year: number, month: number, day: number): string {
  return `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

interface DotItem {
  label: string;
  color: "primary" | "accent" | "play" | "new-play" | "rating" | "goal";
}

/** Per-client counts for one day, used to split calendar dots by client. */
interface ClientDayCounts {
  updates?: number;
  newPlays?: number;
  plays?: number;
}

function getDotItems(
  dateStr: string,
  updates: number,
  newPlays: number,
  plays: number,
  ratingUpdates: number,
  t: (key: string, opts?: Record<string, unknown>) => string,
  firstSyncDates?: FirstSyncDates,
  lr2?: ClientDayCounts,
  beatoraja?: ClientDayCounts,
  bmz?: ClientDayCounts,
  courseInfo?: { count: number; hasFirstClear: boolean },
  goalsAchieved?: number,
): DotItem[] {
  const dots: DotItem[] = [];
  if (firstSyncDates?.lr2 === dateStr)
    dots.push({ label: `LR2 ${t("dashboard.activity.firstSync")}`, color: "accent" });
  if (firstSyncDates?.beatoraja === dateStr)
    dots.push({ label: `Beatoraja ${t("dashboard.activity.firstSync")}`, color: "accent" });
  if (firstSyncDates?.bmz === dateStr)
    dots.push({ label: `BMZ ${t("dashboard.activity.firstSync")}`, color: "accent" });
  if (courseInfo) {
    const prefix = courseInfo.hasFirstClear ? "★ " : "";
    dots.push({ label: `${prefix}${t("dashboard.activity.courseClear", { count: courseInfo.count })}`, color: "accent" });
  }
  if (lr2?.updates !== undefined && beatoraja?.updates !== undefined) {
    // Per-client split: within each category the order is LR2 -> Beatoraja -> BMZ.
    const clients: Array<[string, ClientDayCounts | undefined]> = [
      ["LR2", lr2],
      ["Beatoraja", beatoraja],
      ...(bmz?.updates !== undefined ? ([["BMZ", bmz]] as Array<[string, ClientDayCounts]>) : []),
    ];
    for (const [name, c] of clients) {
      if ((c?.updates ?? 0) > 0) dots.push({ label: `${t("dashboard.activity.scoreUpdates", { count: c?.updates })} (${name})`, color: "primary" });
    }
    for (const [name, c] of clients) {
      if ((c?.newPlays ?? 0) > 0) dots.push({ label: `${t("dashboard.activity.newPlays", { count: c?.newPlays })} (${name})`, color: "new-play" });
    }
    for (const [name, c] of clients) {
      if ((c?.plays ?? 0) > 0) dots.push({ label: `${t("dashboard.activity.plays", { count: c?.plays })} (${name})`, color: "play" });
    }
  } else {
    if (updates > 0) dots.push({ label: t("dashboard.activity.scoreUpdates", { count: updates }), color: "primary" });
    if (newPlays > 0) dots.push({ label: t("dashboard.activity.newPlays", { count: newPlays }), color: "new-play" });
    if (plays > 0) dots.push({ label: t("dashboard.activity.plays", { count: plays }), color: "play" });
  }
  const isFirstSync = isFirstSyncDate(firstSyncDates, dateStr);
  if (!isFirstSync && ratingUpdates > 0) {
    dots.push({ label: t("dashboard.activity.ratingUpdates", { count: ratingUpdates }), color: "rating" });
  }
  if ((goalsAchieved ?? 0) > 0) {
    dots.push({ label: t("dashboard.activity.goalsAchieved", { count: goalsAchieved }), color: "goal" });
  }
  return dots;
}

export function ActivityCalendar({
  data,
  year,
  month,
  onDayClick,
  onMonthChange,
  firstSyncDates: allFirstSyncDates,
  clientType,
  dataLr2,
  dataBeatoraja,
  dataBmz,
  courseData,
  ratingUpdatesData,
  ratingUpdatesPending = false,
  ratingUpdatesDelayed = false,
  noteDates,
  renderNoteIndicator,
}: ActivityCalendarProps) {
  const { t, i18n } = useTranslation();
  const firstSyncDates = useMemo(
    () => visibleFirstSyncDates(clientType, allFirstSyncDates),
    [clientType, allFirstSyncDates],
  );
  const dateLocale = localeFromLanguage(i18n.language);
  const weekdayLabels = useMemo(() => buildWeekdayLabels(dateLocale), [dateLocale]);
  const monthYearLabel = useMemo(
    () => new Date(year, month - 1, 1).toLocaleDateString(dateLocale, { year: "numeric", month: "long" }),
    [year, month, dateLocale],
  );
  const today = new Date();
  const todayStr = toDateString(today.getFullYear(), today.getMonth() + 1, today.getDate());

  const updatesMap = useMemo(() => {
    const map: Record<string, number> = {};
    for (const d of data) map[d.date] = d.updates;
    return map;
  }, [data]);

  const newPlaysMap = useMemo(() => {
    const map: Record<string, number> = {};
    for (const d of data) map[d.date] = d.new_plays ?? 0;
    return map;
  }, [data]);

  const playsMap = useMemo(() => {
    const map: Record<string, number> = {};
    for (const d of data) map[d.date] = d.plays;
    return map;
  }, [data]);

  const ratingUpdatesMap = useMemo(() => {
    const map: Record<string, number> = {};
    for (const item of ratingUpdatesData ?? []) {
      map[item.date] = item.count;
    }
    return map;
  }, [ratingUpdatesData]);

  const goalsAchievedMap = useMemo(() => {
    const map: Record<string, number> = {};
    for (const d of data) map[d.date] = d.goals_achieved ?? 0;
    return map;
  }, [data]);

  const lr2UpdatesMap = useMemo(() => {
    if (!dataLr2) return undefined;
    const map: Record<string, number> = {};
    for (const d of dataLr2) map[d.date] = d.updates;
    return map;
  }, [dataLr2]);

  const lr2NewPlaysMap = useMemo(() => {
    if (!dataLr2) return undefined;
    const map: Record<string, number> = {};
    for (const d of dataLr2) map[d.date] = d.new_plays ?? 0;
    return map;
  }, [dataLr2]);

  const lr2PlaysMap = useMemo(() => {
    if (!dataLr2) return undefined;
    const map: Record<string, number> = {};
    for (const d of dataLr2) map[d.date] = d.plays;
    return map;
  }, [dataLr2]);

  const beatorajaUpdatesMap = useMemo(() => {
    if (!dataBeatoraja) return undefined;
    const map: Record<string, number> = {};
    for (const d of dataBeatoraja) map[d.date] = d.updates;
    return map;
  }, [dataBeatoraja]);

  const beatorajaNewPlaysMap = useMemo(() => {
    if (!dataBeatoraja) return undefined;
    const map: Record<string, number> = {};
    for (const d of dataBeatoraja) map[d.date] = d.new_plays ?? 0;
    return map;
  }, [dataBeatoraja]);

  const beatorajaPlaysMap = useMemo(() => {
    if (!dataBeatoraja) return undefined;
    const map: Record<string, number> = {};
    for (const d of dataBeatoraja) map[d.date] = d.plays;
    return map;
  }, [dataBeatoraja]);

  const bmzMaps = useMemo(() => {
    if (!dataBmz) return undefined;
    const maps = { updates: {} as Record<string, number>, newPlays: {} as Record<string, number>, plays: {} as Record<string, number> };
    for (const d of dataBmz) {
      maps.updates[d.date] = d.updates;
      maps.newPlays[d.date] = d.new_plays ?? 0;
      maps.plays[d.date] = d.plays;
    }
    return maps;
  }, [dataBmz]);

  const courseMap = useMemo(() => {
    if (!courseData?.length) return {} as Record<string, { count: number; hasFirstClear: boolean }>;
    const map: Record<string, { count: number; hasFirstClear: boolean }> = {};
    for (const c of courseData) {
      if (!c.date) continue;
      const existing = map[c.date] ?? { count: 0, hasFirstClear: false };
      existing.count++;
      existing.hasFirstClear = true; // backend only returns first clears
      map[c.date] = existing;
    }
    return map;
  }, [courseData]);

  // Build 6×7 grid
  const cells = useMemo(() => {
    const firstDay = new Date(year, month - 1, 1).getDay(); // 0=Sun
    const daysInMonth = new Date(year, month, 0).getDate();
    const grid: Array<{ day: number | null; dateStr: string | null }> = [];

    for (let i = 0; i < firstDay; i++) grid.push({ day: null, dateStr: null });
    for (let d = 1; d <= daysInMonth; d++) {
      grid.push({ day: d, dateStr: toDateString(year, month, d) });
    }
    while (grid.length < 42) grid.push({ day: null, dateStr: null });

    return grid;
  }, [year, month]);

  function prevMonth() {
    if (month === 1) onMonthChange(year - 1, 12);
    else onMonthChange(year, month - 1);
  }

  function nextMonth() {
    if (month === 12) onMonthChange(year + 1, 1);
    else onMonthChange(year, month + 1);
  }

  return (
    <div className="space-y-3">
      {/* Month navigation header */}
      <div className="flex items-center justify-between">
        <Button variant="ghost" size="icon" onClick={prevMonth}>
          <ChevronLeft className="h-4 w-4" />
        </Button>
        <span className="text-body font-semibold">
          {monthYearLabel}
        </span>
        <Button variant="ghost" size="icon" onClick={nextMonth}>
          <ChevronRight className="h-4 w-4" />
        </Button>
      </div>

      {/* Weekday labels */}
      <div className="grid grid-cols-7 gap-1">
        {weekdayLabels.map((label, i) => (
          <div key={i} className="text-center text-label text-muted-foreground font-medium py-1">
            {label}
          </div>
        ))}
      </div>

      {ratingUpdatesPending && <RatingPendingNote delayed={ratingUpdatesDelayed} />}

      {/* Date grid */}
      <div className="grid grid-cols-7 gap-1">
        {cells.map((cell, i) => {
          if (!cell.day || !cell.dateStr) {
            return <div key={i} />;
          }

          const dateStr = cell.dateStr;
          const updates = updatesMap[dateStr] ?? 0;
          const newPlays = newPlaysMap[dateStr] ?? 0;
          const plays = playsMap[dateStr] ?? 0;
          const ratingUpdates = ratingUpdatesMap[dateStr] ?? 0;
          const goalsAchieved = goalsAchievedMap[dateStr] ?? 0;
          const isToday = dateStr === todayStr;
          const cellIsFirstSync = isFirstSyncDate(firstSyncDates, dateStr);
          const dots = getDotItems(
            dateStr,
            updates,
            newPlays,
            plays,
            ratingUpdates,
            t,
            firstSyncDates,
            {
              updates: lr2UpdatesMap?.[dateStr] ?? (lr2UpdatesMap ? 0 : undefined),
              newPlays: lr2NewPlaysMap?.[dateStr] ?? (lr2NewPlaysMap ? 0 : undefined),
              plays: lr2PlaysMap?.[dateStr] ?? (lr2PlaysMap ? 0 : undefined),
            },
            {
              updates: beatorajaUpdatesMap?.[dateStr] ?? (beatorajaUpdatesMap ? 0 : undefined),
              newPlays: beatorajaNewPlaysMap?.[dateStr] ?? (beatorajaNewPlaysMap ? 0 : undefined),
              plays: beatorajaPlaysMap?.[dateStr] ?? (beatorajaPlaysMap ? 0 : undefined),
            },
            bmzMaps
              ? {
                  updates: bmzMaps.updates[dateStr] ?? 0,
                  newPlays: bmzMaps.newPlays[dateStr] ?? 0,
                  plays: bmzMaps.plays[dateStr] ?? 0,
                }
              : undefined,
            courseMap[dateStr],
            goalsAchieved,
          );

          const hasNote = noteDates?.has(dateStr) ?? false;

          return (
            <div key={dateStr} className="relative">
              <button
                className={[
                  "min-h-[88px] w-full rounded-md flex flex-col items-center p-2 relative text-label transition-colors",
                  "hover:bg-accent/20",
                  updates > 0 || plays > 0 || ratingUpdates > 0 || dots.length > 0 ? "font-medium" : "text-muted-foreground",
                ]
                  .filter(Boolean)
                  .join(" ")}
                onClick={() => onDayClick(dateStr)}
                title={updates > 0 || newPlays > 0 || (!cellIsFirstSync && ratingUpdates > 0) ? `${cell.day} — ${t("dashboard.activity.scoreUpdates", { count: updates })} / ${t("dashboard.activity.newPlays", { count: newPlays })}${!cellIsFirstSync && ratingUpdates > 0 ? ` / ${t("dashboard.activity.ratingUpdates", { count: ratingUpdates })}` : ""}` : plays > 0 ? `${cell.day} — ${t("dashboard.activity.plays", { count: plays })}` : String(cell.day)}
              >
                {/* Date number top-left — badge on today */}
                {isToday ? (
                  <span className="w-6 h-6 rounded-full bg-primary text-primary-foreground flex items-center justify-center text-body font-bold leading-none mb-1">
                    {cell.day}
                  </span>
                ) : (
                  <span className="leading-none mb-1">{cell.day}</span>
                )}

                {/* Dot items */}
                {dots.length > 0 && (
                  <div className="flex flex-col gap-0.5 w-full">
                    {dots.map((dot, di) => (
                      <div key={di} className="flex items-center gap-0.5 min-w-0">
                        <span
                          className="shrink-0 text-label leading-none"
                          style={{ color: dot.color === "play" ? "hsl(var(--chart-play))" : dot.color === "new-play" ? "hsl(var(--chart-new-play))" : dot.color === "rating" ? "hsl(var(--chart-rating))" : dot.color === "goal" ? "hsl(var(--chart-goal))" : `hsl(var(--${dot.color}))` }}
                        >
                          ●
                        </span>
                        <span
                          className="text-label leading-tight truncate"
                          style={{ color: dot.color === "play" ? "hsl(var(--chart-play))" : dot.color === "new-play" ? "hsl(var(--chart-new-play))" : dot.color === "rating" ? "hsl(var(--chart-rating))" : dot.color === "goal" ? "hsl(var(--chart-goal))" : `hsl(var(--${dot.color}))` }}
                        >
                          {dot.label}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </button>

              {/* Note icon — sibling of button to avoid nested-interactive-element issue */}
              {hasNote && renderNoteIndicator && (
                <div className="absolute top-1 right-1 z-10">
                  {renderNoteIndicator(dateStr)}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
