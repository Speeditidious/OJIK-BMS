import assert from "node:assert/strict";
import test from "node:test";

import {
  SOURCE_DISCLOSURE_STORAGE_KEY,
  loadExpandedSources,
  parseExpandedSources,
  saveExpandedSources,
  toggleExpandedSource,
} from "./source-disclosure-core.js";

function memoryStorage(initial = {}) {
  const data = { ...initial };
  return {
    data,
    getItem: (k) => (k in data ? data[k] : null),
    setItem: (k, v) => {
      data[k] = String(v);
    },
  };
}

const throwingStorage = {
  getItem() {
    throw new Error("SecurityError");
  },
  setItem() {
    throw new Error("QuotaExceeded");
  },
};

test("missing key means every card is collapsed", () => {
  assert.deepEqual(loadExpandedSources(memoryStorage()), []);
});

test("storage key is versioned", () => {
  assert.match(SOURCE_DISCLOSURE_STORAGE_KEY, /\.v1$/);
});

test("malformed or wrongly typed stored values fall back to all collapsed", () => {
  for (const raw of ["{bad", "{}", "42", "null", '"lr2"', '{"lr2":true}', "", undefined, null]) {
    assert.deepEqual(parseExpandedSources(raw), [], String(raw));
  }
});

test("unknown ids and non-strings are dropped, duplicates removed, canonical order", () => {
  assert.deepEqual(parseExpandedSources('["bmz","x",1,"lr2","bmz"]'), ["lr2", "bmz"]);
});

test("toggle adds and removes independently", () => {
  let list = [];
  list = toggleExpandedSource(list, "bmz");
  list = toggleExpandedSource(list, "lr2");
  assert.deepEqual(list, ["lr2", "bmz"]);
  list = toggleExpandedSource(list, "lr2");
  assert.deepEqual(list, ["bmz"]);
});

test("saved set is restored by a later load (restart)", () => {
  const storage = memoryStorage();
  saveExpandedSources(["beatoraja", "bmz"], storage);
  assert.deepEqual(loadExpandedSources(storage), ["beatoraja", "bmz"]);
  saveExpandedSources([], storage);
  assert.deepEqual(loadExpandedSources(storage), []);
});

test("unavailable or throwing storage never throws and yields all collapsed", () => {
  assert.deepEqual(loadExpandedSources(throwingStorage), []);
  assert.doesNotThrow(() => saveExpandedSources(["lr2"], throwingStorage));
  assert.deepEqual(loadExpandedSources(null), []);
  assert.doesNotThrow(() => saveExpandedSources(["lr2"], null));
});
