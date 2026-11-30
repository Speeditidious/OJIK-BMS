/**
 * Wrap a config updater so patches are dropped while paths are locked (e.g. during sync).
 * The lock is read at call time, so late async results and stale event-listener closures are also blocked.
 */
export function guardUpdate(isLocked, update) {
  return (patch) => {
    if (isLocked()) return;
    update(patch);
  };
}
