import test from "node:test";
import assert from "node:assert/strict";

import { guardUpdate } from "./path-lock-core.js";

test("guardUpdate forwards patches while unlocked", () => {
  const calls = [];
  const locked = { value: false };
  const update = guardUpdate(() => locked.value, (patch) => calls.push(patch));
  update({ lr2_db_path: "/a.db" });
  assert.deepEqual(calls, [{ lr2_db_path: "/a.db" }]);
});

test("guardUpdate drops a native drop that arrives after the lock engaged", () => {
  const calls = [];
  const locked = { value: false };
  const update = guardUpdate(() => locked.value, (patch) => calls.push(patch));
  locked.value = true; // sync started; the drag-drop listener still holds the old closure
  update({ bmz_score_db_path: "/x/profiles/p/score.db" });
  assert.deepEqual(calls, []);
});

test("guardUpdate evaluates the lock at call time so late async results are dropped", async () => {
  const calls = [];
  const locked = { value: false };
  const update = guardUpdate(() => locked.value, (patch) => calls.push(patch));
  const pending = new Promise((resolve) => setTimeout(resolve, 5)).then(() => update({ bmz_library_db_path: "/l.db" }));
  locked.value = true; // lock engages while detection/probe/picker is in flight
  await pending;
  assert.deepEqual(calls, []);
  locked.value = false;
  update({ bmz_library_db_path: "/l.db" });
  assert.equal(calls.length, 1);
});
