export const DEFAULT_FOCUS_SELECTOR = 'button:not([tabindex="-1"]), [href], input, select, textarea';

/** Pick the element a dialog focuses on open: the preferred selector when it matches, else the first control. */
export function findInitialFocusTarget(root, preferredSelector) {
  if (!root) return null;
  const preferred = preferredSelector ? root.querySelector(preferredSelector) : null;
  return preferred ?? root.querySelector(DEFAULT_FOCUS_SELECTOR);
}
