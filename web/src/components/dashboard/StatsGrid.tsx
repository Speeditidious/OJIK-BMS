"use client";

import { Info, Music2, Clock, Hammer } from "lucide-react";
import { useTranslation } from "react-i18next";
import { formatDuration } from "@/lib/time";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { usePlaySummary, ClientTypeFilter, PlaySummary } from "@/hooks/use-analysis";
import { BMZ_RULE_LABEL, BMZ_RULE_TYPES, isBmzRule, type BmzRuleType } from "@/lib/client-types";
import { cn } from "@/lib/utils";

const CLIENT_OPTIONS: { value: "all" | "lr2" | "beatoraja" }[] = [
  { value: "all" },
  { value: "lr2" },
  { value: "beatoraja" },
];

const PILL_BASE = "h-7 px-3 text-label rounded-full";
const PILL_ACTIVE = "bg-primary/15 text-primary font-semibold";

function StatCard({
  title,
  value,
  sub,
  icon: Icon,
  tooltip,
}: {
  title: string;
  value: string | number;
  sub: string;
  icon: React.ElementType;
  tooltip?: string;
}) {
  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
        <div className="flex items-center gap-1">
          <CardTitle className="text-body font-medium">{title}</CardTitle>
          {tooltip && (
            <Tooltip>
              <TooltipTrigger asChild>
                <Info className="h-3 w-3 text-muted-foreground cursor-help" />
              </TooltipTrigger>
              <TooltipContent className="max-w-xs text-label">
                {tooltip}
              </TooltipContent>
            </Tooltip>
          )}
        </div>
        <Icon className="h-4 w-4 text-muted-foreground" />
      </CardHeader>
      <CardContent>
        <div className="text-stat font-bold">{value}</div>
        <p className="text-label text-muted-foreground">{sub}</p>
      </CardContent>
    </Card>
  );
}

interface StatsGridProps {
  clientType: ClientTypeFilter;
  onClientTypeChange: (ct: ClientTypeFilter) => void;
  userId?: string;
  /** Whether the viewed user has BMZ data (BMZ pill is hidden otherwise). */
  showBmz?: boolean;
  /** Per-rule BMZ record counts from the "all" summary; empty rules are dimmed. */
  bmzRuleCounts?: PlaySummary["bmz_rule_counts"];
  /** Called when the BMZ driver pill is clicked (parent resolves the default rule). */
  onBmzSelect?: () => void;
  /** Called when a BMZ rule pill is clicked. */
  onBmzRuleSelect?: (rule: BmzRuleType) => void;
}

/** Dashboard driver selector (all / LR2 / Beatoraja / BMZ) with the BMZ rule sub-row, plus the play stat cards. */
export function StatsGrid({
  clientType,
  onClientTypeChange,
  userId,
  showBmz = false,
  bmzRuleCounts,
  onBmzSelect,
  onBmzRuleSelect,
}: StatsGridProps) {
  const { t } = useTranslation();
  const { data, isLoading } = usePlaySummary(clientType, userId);

  return (
    <div className="mb-8">
      {/* Client type selector */}
      <div
        role="group"
        aria-label={t("dashboard.stats.clientGroupAria")}
        className="flex flex-wrap items-center gap-1 mb-3"
      >
        {CLIENT_OPTIONS.map((opt) => (
          <Button
            key={opt.value}
            variant="ghost"
            size="sm"
            aria-pressed={clientType === opt.value}
            className={cn(PILL_BASE, clientType === opt.value ? PILL_ACTIVE : "text-muted-foreground")}
            onClick={() => onClientTypeChange(opt.value)}
          >
            {opt.value === "all" ? t("dashboard.stats.allClients") : opt.value === "lr2" ? "LR2" : "Beatoraja"}
          </Button>
        ))}
        {showBmz && (
          <Button
            variant="ghost"
            size="sm"
            aria-pressed={isBmzRule(clientType)}
            className={cn(PILL_BASE, isBmzRule(clientType) ? PILL_ACTIVE : "text-muted-foreground")}
            onClick={() => onBmzSelect?.()}
          >
            BMZ
          </Button>
        )}
      </div>

      {/* BMZ rule sub-selector */}
      {showBmz && isBmzRule(clientType) && (
        <div
          role="group"
          aria-label={t("dashboard.stats.bmzRuleGroupAria")}
          className="flex flex-wrap items-center gap-1 mb-3 -mt-1 pl-3 ml-1 border-l border-border/60"
        >
          {BMZ_RULE_TYPES.map((rule) => {
            const empty = (bmzRuleCounts?.[rule] ?? 0) <= 0;
            return (
              <Button
                key={rule}
                variant="ghost"
                size="sm"
                aria-pressed={clientType === rule}
                title={empty ? t("dashboard.stats.bmzRuleNoRecords") : undefined}
                className={cn(
                  PILL_BASE,
                  clientType === rule
                    ? PILL_ACTIVE
                    : empty
                      ? "text-muted-foreground/60"
                      : "text-muted-foreground",
                )}
                onClick={() => onBmzRuleSelect?.(rule)}
              >
                {BMZ_RULE_LABEL[rule]}
              </Button>
            );
          })}
        </div>
      )}

      {/* Stat cards */}
      <TooltipProvider>
      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        {isLoading ? (
          [0, 1, 2].map((i) => (
            <Card key={i}>
              <CardHeader className="pb-2">
                <div className="h-4 w-24 bg-muted rounded animate-pulse" />
              </CardHeader>
              <CardContent>
                <div className="h-8 w-16 bg-muted rounded animate-pulse mb-1" />
                <div className="h-3 w-32 bg-muted rounded animate-pulse" />
              </CardContent>
            </Card>
          ))
        ) : !data ? (
          <div className="col-span-3 flex items-center justify-center h-24 text-body text-muted-foreground">
            {t("common.states.loadFailed")}
          </div>
        ) : (
          <>
            <StatCard
              title={t("dashboard.stats.totalPlays")}
              value={data.total_play_count.toLocaleString()}
              sub=""
              icon={Music2}
              tooltip={!data.has_player_stats ? t("dashboard.stats.noPlayerStats") : undefined}
            />
            <StatCard
              title={t("dashboard.stats.totalPlayTime")}
              value={formatDuration(data.total_playtime, t)}
              sub=""
              icon={Clock}
              tooltip={!data.has_player_stats ? t("dashboard.stats.noPlayerStats") : undefined}
            />
            <StatCard
              title={t("dashboard.stats.totalNotes")}
              value={data.total_notes_hit.toLocaleString()}
              sub=""
              icon={Hammer}
              tooltip={!data.has_player_stats ? t("dashboard.stats.noPlayerStats") : undefined}
            />
          </>
        )}
      </div>
      </TooltipProvider>

      {/* BMZ player stats are shared by all rules, so say so next to the totals. */}
      {isBmzRule(clientType) && data && (
        <p className="mt-2 text-label text-muted-foreground">
          {t("dashboard.stats.bmzStatsRuleAgnostic")}
        </p>
      )}
    </div>
  );
}
