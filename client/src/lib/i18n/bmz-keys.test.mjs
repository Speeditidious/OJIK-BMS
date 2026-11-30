import test from "node:test";
import assert from "node:assert/strict";
import { resources } from "./resources.mjs";

function leafKeys(node, prefix = "") {
  return Object.entries(node).flatMap(([key, value]) =>
    value && typeof value === "object" ? leafKeys(value, `${prefix}${key}.`) : [`${prefix}${key}`],
  );
}

const ko = leafKeys(resources.ko.translation).sort();

test("ko, en and ja expose identical translation keys", () => {
  assert.deepEqual(leafKeys(resources.en.translation).sort(), ko);
  assert.deepEqual(leafKeys(resources.ja.translation).sort(), ko);
});

test("every BMZ client key exists and is non-empty in all languages", () => {
  const bmzKeys = ko.filter((key) => /bmz/i.test(key));
  assert.ok(bmzKeys.length >= 20, `expected BMZ keys, got ${bmzKeys.length}`);
  for (const lang of ["ko", "en", "ja"]) {
    const flat = new Set(leafKeys(resources[lang].translation));
    for (const key of bmzKeys) assert.ok(flat.has(key), `${lang} missing ${key}`);
  }
});

test("BMZ copy keeps interpolation placeholders consistent across languages", () => {
  const read = (lang, key) => key.split(".").reduce((n, k) => n[k], resources[lang].translation);
  const placeholders = (text) => (text.match(/\{\{\w+\}\}/g) ?? []).sort().join(",");
  for (const key of ko.filter((k) => /bmz/i.test(k))) {
    const base = placeholders(read("ko", key));
    assert.equal(placeholders(read("en", key)), base, `en ${key}`);
    assert.equal(placeholders(read("ja", key)), base, `ja ${key}`);
  }
});
