"use client";

import { useTranslation } from "react-i18next";
import { cn } from "@/lib/utils";

export function RatingPendingNote({ delayed = false, className }: { delayed?: boolean; className?: string }) {
  const { t } = useTranslation();
  return (
    <p role="status" className={cn("text-label text-muted-foreground", className)}>
      {t(delayed ? "dashboard.activity.ratingUpdatesDelayed" : "dashboard.activity.ratingUpdatesPending")}
    </p>
  );
}
