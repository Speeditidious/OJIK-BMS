// UI-only persistence of which dashboard source cards are expanded. Never part of ClientConfig or sync payloads.
export const SOURCE_DISCLOSURE_STORAGE_KEY = "ojikbms.client.sourceCards.expanded.v1";
export const SOURCE_ORDER = ["lr2", "beatoraja", "bmz"];

function canonical(list) {
  const set = new Set(Array.isArray(list) ? list : []);
  return SOURCE_ORDER.filter((id) => set.has(id));
}

function defaultStorage() {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}

/** Parses a stored value; anything malformed yields an empty list (all collapsed). */
export function parseExpandedSources(raw) {
  if (typeof raw !== "string") return [];
  try {
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? canonical(parsed) : [];
  } catch {
    return [];
  }
}

export function serializeExpandedSources(list) {
  return JSON.stringify(canonical(list));
}

/** Returns a new canonical list with `client` toggled. */
export function toggleExpandedSource(list, client) {
  const current = canonical(list);
  return canonical(current.includes(client) ? current.filter((c) => c !== client) : [...current, client]);
}

export function loadExpandedSources(storage = defaultStorage()) {
  try {
    return parseExpandedSources(storage?.getItem(SOURCE_DISCLOSURE_STORAGE_KEY));
  } catch {
    return [];
  }
}

/** Best-effort write; storage failures are swallowed. */
export function saveExpandedSources(list, storage = defaultStorage()) {
  try {
    storage?.setItem(SOURCE_DISCLOSURE_STORAGE_KEY, serializeExpandedSources(list));
  } catch {
    // Storage unavailable or full: the state simply is not remembered.
  }
}
