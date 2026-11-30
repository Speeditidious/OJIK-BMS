// Pure helpers for the songs search page.

/** Enum choices offered by the songs search for fixed-value fields. */
export const SONG_ENUM_OPTIONS = {
  clear: ["MAX", "PERFECT", "FC", "EXHARD", "HARD", "NORMAL", "EASY", "ASSIST", "FAILED", "NO PLAY"],
  rank: ["MAX", "MAX-", "AAA", "AA", "A", "B", "C", "D", "E", "F"],
  option: ["正", "鏡", "乱", "R乱", "S乱", "螺", "H乱", "全皿", "EX乱", "EXS乱"],
  env: ["LR", "BR", "BMZ"],
};

/** Build the exact query string parameters sent to GET /fumens/. */
export function buildFumensListParams({ field, q, searchMode = "basic", page, sortBy = "title", sortDir = "asc", limit = 50 }) {
  const params = new URLSearchParams({
    field,
    page: String(page),
    limit: String(limit),
    sort_by: sortBy,
    sort_dir: sortDir,
    search_mode: searchMode,
  });
  if (q.trim()) params.set("q", q.trim());
  return params;
}
