import assert from "node:assert/strict";
import test from "node:test";

import { SONG_ENUM_OPTIONS, buildFumensListParams } from "./songs-search-core.mjs";

test("env search offers LR, BR and BMZ", () => {
  assert.deepEqual([...SONG_ENUM_OPTIONS.env], ["LR", "BR", "BMZ"]);
});

test("selecting BMZ sends the exact env filter to /fumens/", () => {
  const params = buildFumensListParams({ field: "env", q: " BMZ ", searchMode: "basic", page: 1, sortBy: "title", sortDir: "asc", limit: 50 });
  assert.equal(params.get("field"), "env");
  assert.equal(params.get("q"), "BMZ");
  assert.equal(params.toString(), "field=env&page=1&limit=50&sort_by=title&sort_dir=asc&search_mode=basic&q=BMZ");
});

test("empty query omits q", () => {
  const params = buildFumensListParams({ field: "env", q: "  ", searchMode: "basic", page: 2, sortBy: "title", sortDir: "desc", limit: 50 });
  assert.equal(params.has("q"), false);
});
