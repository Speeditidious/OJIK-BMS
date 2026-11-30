"use client";

import { useId, useState } from "react";
import { useTranslation } from "react-i18next";
import { BMZ_RULE_LABEL, BMZ_RULE_TYPES, bmzDriverState, type BmzRuleType } from "@/lib/client-types";
import { cn } from "@/lib/utils";

interface ClientTypeButtonsProps {
  /** API client type: "lr2" | "beatoraja" | a BMZ rule. Never the family "bmz". */
  value: string;
  /** Always receives "lr2" | "beatoraja" | a BMZ rule. */
  onChange: (clientType: string) => void;
  /** Whether the BMZ driver button is offered (user has BMZ data or the current value is a BMZ rule). */
  showBmz: boolean;
  /** Rule selected when BMZ is pressed with no remembered rule (saved/prevalent); falls back to bmz_beatoraja. */
  defaultBmzRule?: BmzRuleType | null;
}

function pillClass(active: boolean) {
  return cn(
    "rounded-md border px-2 py-1 text-caption font-semibold transition-colors",
    active
      ? "border-primary bg-primary/10 text-primary"
      : "border-border bg-card text-muted-foreground hover:border-primary/50",
  );
}

/**
 * Client selector for the goal wizard and rating calculator: LR2, Beatoraja and BMZ driver buttons.
 * While BMZ is active, its three rule buttons appear to its right (wrapping on narrow widths);
 * BMZ and exactly one rule are active together. The last chosen rule is remembered for re-entry.
 */
export function ClientTypeButtons({ value, onChange, showBmz, defaultBmzRule = null }: ClientTypeButtonsProps) {
  const { t } = useTranslation();
  const ruleGroupId = useId();
  const [lastRule, setLastRule] = useState<string | null>(null);
  const { active: bmzActive, rule: bmzRule } = bmzDriverState(value, lastRule, defaultBmzRule);
  // Remember an incoming bmz_* value (render-time derived state, no parent state change).
  if (bmzActive && lastRule !== bmzRule) setLastRule(bmzRule);

  return (
    <div role="group" aria-label={t("fumenRowDetail.client")} className="ml-auto flex flex-wrap items-center justify-end gap-1">
      {(["lr2", "beatoraja"] as const).map((ct) => (
        <button key={ct} type="button" aria-pressed={value === ct} onClick={() => onChange(ct)} className={pillClass(value === ct)}>
          {ct === "lr2" ? "LR2" : "Beatoraja"}
        </button>
      ))}
      {showBmz && (
        <button
          type="button"
          aria-pressed={bmzActive}
          aria-expanded={bmzActive}
          aria-controls={ruleGroupId}
          onClick={() => {
            if (!bmzActive) onChange(bmzRule);
          }}
          className={pillClass(bmzActive)}
        >
          BMZ
        </button>
      )}
      {showBmz && bmzActive && (
        <div id={ruleGroupId} role="group" aria-label={t("goals.setup.bmzGroup")} className="flex flex-wrap items-center gap-1">
          <span className="mx-0.5 h-4 w-px bg-border" aria-hidden />
          {BMZ_RULE_TYPES.map((rule) => (
            <button key={rule} type="button" aria-pressed={value === rule} onClick={() => onChange(rule)} className={pillClass(value === rule)}>
              {BMZ_RULE_LABEL[rule]}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
