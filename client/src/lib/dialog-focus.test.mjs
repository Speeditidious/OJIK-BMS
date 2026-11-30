import test from "node:test";
import assert from "node:assert/strict";

import { DEFAULT_FOCUS_SELECTOR, findInitialFocusTarget } from "./dialog-focus-core.js";

// Minimal stand-in for a dialog subtree: header Close comes first, Cancel/Confirm in the footer.
function fakeDialog() {
  const close = { name: "close" };
  const cancel = { name: "cancel" };
  const byName = { [DEFAULT_FOCUS_SELECTOR]: close, '[data-initial-focus="cancel"]': cancel };
  return { close, cancel, root: { querySelector: (sel) => byName[sel] ?? null } };
}

test("default behaviour focuses the first control (header Close)", () => {
  const { root, close } = fakeDialog();
  assert.equal(findInitialFocusTarget(root), close);
});

test("preferred selector focuses Cancel instead of Close", () => {
  const { root, cancel } = fakeDialog();
  assert.equal(findInitialFocusTarget(root, '[data-initial-focus="cancel"]'), cancel);
});

test("unmatched preferred selector falls back to the first control", () => {
  const { root, close } = fakeDialog();
  assert.equal(findInitialFocusTarget(root, "#missing"), close);
});

test("missing root yields null", () => {
  assert.equal(findInitialFocusTarget(null, "x"), null);
});
