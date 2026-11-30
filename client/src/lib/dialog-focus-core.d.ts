export const DEFAULT_FOCUS_SELECTOR: string;
export function findInitialFocusTarget(
  root: { querySelector<T extends HTMLElement = HTMLElement>(selector: string): T | null } | null | undefined,
  preferredSelector?: string,
): HTMLElement | null;
