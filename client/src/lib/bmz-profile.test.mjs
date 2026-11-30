import test from "node:test";
import assert from "node:assert/strict";

import {
  bmzGuidancePaths,
  buildSyncRequest,
  classifySyncStartError,
  detectOsFamily,
  inferBmzLibraryPath,
  isBmzScorePathInProfile,
  parseBmzProfileChanged,
  shortUuid,
  shouldShowFirstRunWizard,
} from "./bmz-profile-core.js";

const OLD = "184a802aa2b7bf57e8edeadb44196813";
const NEW = "9f1c0e77d2a54b1a8e3f6b2c0d4e5f60";

test("parseBmzProfileChanged extracts both UUIDs from the Rust preflight rejection", () => {
  assert.deepEqual(parseBmzProfileChanged(`BMZ_PROFILE_CHANGED:${OLD}:${NEW}`), {
    oldUuid: OLD,
    newUuid: NEW,
  });
});

test("parseBmzProfileChanged tolerates wrapper text and dashed UUIDs", () => {
  const a = "184a802a-a2b7-bf57-e8ed-eadb44196813";
  const b = "9f1c0e77-d2a5-4b1a-8e3f-6b2c0d4e5f60";
  assert.deepEqual(parseBmzProfileChanged(`Error: BMZ_PROFILE_CHANGED:${a}:${b} (preflight)`), {
    oldUuid: a,
    newUuid: b,
  });
});

test("parseBmzProfileChanged returns null for unrelated or malformed messages", () => {
  assert.equal(parseBmzProfileChanged("BMZ score.db path is not configured"), null);
  assert.equal(parseBmzProfileChanged(`BMZ_PROFILE_CHANGED:${OLD}`), null);
  assert.equal(parseBmzProfileChanged(""), null);
});

test("classifySyncStartError separates confirmation, missing path and other failures", () => {
  assert.deepEqual(classifySyncStartError(`BMZ_PROFILE_CHANGED:${OLD}:${NEW}`), {
    kind: "profileChanged",
    oldUuid: OLD,
    newUuid: NEW,
  });
  assert.deepEqual(classifySyncStartError("BMZ score.db path is not configured"), {
    kind: "bmzPathMissing",
  });
  assert.deepEqual(classifySyncStartError("boom"), { kind: "other" });
});

test("buildSyncRequest only carries the confirmation flag when the user confirmed", () => {
  assert.deepEqual(buildSyncRequest("bmz", true, false), { client_filter: "bmz", full_sync: true });
  assert.deepEqual(buildSyncRequest("all", false, true), {
    client_filter: "all",
    full_sync: false,
    bmz_confirm_profile_change: true,
  });
});

test("shortUuid shortens long ids and keeps short ones", () => {
  assert.equal(shortUuid(OLD), "184a802a…6813");
  assert.equal(shortUuid("default"), "default");
});

test("detectOsFamily resolves Tauri and browser platform strings", () => {
  assert.equal(detectOsFamily("windows x86_64"), "windows");
  assert.equal(detectOsFamily("Win32"), "windows");
  assert.equal(detectOsFamily("linux x86_64"), "linux");
  assert.equal(detectOsFamily("Linux x86_64"), "linux");
  assert.equal(detectOsFamily("macos aarch64"), "macos");
  assert.equal(detectOsFamily("MacIntel"), "macos");
  assert.equal(detectOsFamily("darwin"), "macos");
  assert.equal(detectOsFamily(null), "unknown");
  assert.equal(detectOsFamily("freebsd x86_64"), "unknown");
});

test("bmzGuidancePaths shows only the detected OS plus portable, all OSes when unknown", () => {
  assert.deepEqual(bmzGuidancePaths("windows").map((p) => p.kind), ["windows", "portable"]);
  assert.deepEqual(bmzGuidancePaths("linux").map((p) => p.kind), ["linux", "portable"]);
  assert.deepEqual(bmzGuidancePaths("macos").map((p) => p.kind), ["macos", "portable"]);
  assert.deepEqual(bmzGuidancePaths("unknown").map((p) => p.kind), ["windows", "linux", "macos", "portable"]);
  const win = bmzGuidancePaths("windows")[0].path;
  assert.equal(win, "%APPDATA%\\BMZ Player\\profiles\\<ID>\\score.db");
  assert.equal(bmzGuidancePaths("linux")[0].path, "$XDG_DATA_HOME/bmz-player/profiles/<ID>/score.db");
  assert.equal(
    bmzGuidancePaths("macos")[0].path,
    "~/Library/Application Support/BMZ Player/profiles/<ID>/score.db",
  );
  assert.equal(bmzGuidancePaths("linux")[1].path, "<BMZ folder>/data/profiles/<ID>/score.db");
});

test("isBmzScorePathInProfile rejects beatoraja-style score.db and accepts profile layouts", () => {
  assert.equal(isBmzScorePathInProfile("C:\\Users\\a\\AppData\\Roaming\\BMZ Player\\profiles\\default\\score.db"), true);
  assert.equal(isBmzScorePathInProfile("/home/a/.local/share/bmz-player/Profiles/p1/score.db"), true);
  assert.equal(isBmzScorePathInProfile("/games/beatoraja/player/player1/score.db"), false);
  assert.equal(isBmzScorePathInProfile("/home/a/profiles/score.db"), false);
});

test("inferBmzLibraryPath derives library.db beside the profiles folder", () => {
  assert.equal(
    inferBmzLibraryPath("/data/bmz/profiles/default/score.db"),
    "/data/bmz/library.db",
  );
  assert.equal(
    inferBmzLibraryPath("C:\\BMZ\\data\\profiles\\default\\score.db"),
    "C:\\BMZ\\data\\library.db",
  );
  assert.equal(inferBmzLibraryPath("/score.db"), null);
});

test("shouldShowFirstRunWizard treats any configured source, including BMZ only, as set up", () => {
  const none = { lr2_db_path: null, beatoraja_db_dir: null, bmz_score_db_path: null };
  assert.equal(shouldShowFirstRunWizard(none), true);
  assert.equal(shouldShowFirstRunWizard({ ...none, bmz_score_db_path: "/x/profiles/a/score.db" }), false);
  assert.equal(shouldShowFirstRunWizard({ ...none, lr2_db_path: "/x.db" }), false);
  assert.equal(shouldShowFirstRunWizard({ ...none, beatoraja_db_dir: "/b" }), false);
  // Config files written before BMZ support omit the field entirely.
  assert.equal(shouldShowFirstRunWizard({ lr2_db_path: null, beatoraja_db_dir: null }), true);
});
