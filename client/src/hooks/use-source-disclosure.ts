import { useCallback, useState } from "react";

import { loadExpandedSources, saveExpandedSources, toggleExpandedSource } from "../lib/source-disclosure-core.js";
import type { ClientType } from "../types";

/** Expanded-set state for dashboard source cards, persisted to localStorage on every toggle. */
export function useSourceDisclosure() {
  const [expanded, setExpanded] = useState<ClientType[]>(() => loadExpandedSources());
  const toggle = useCallback((client: ClientType) => {
    setExpanded((prev) => {
      const next = toggleExpandedSource(prev, client);
      saveExpandedSources(next);
      return next;
    });
  }, []);
  const isExpanded = useCallback((client: ClientType) => expanded.includes(client), [expanded]);
  return { isExpanded, toggle };
}
