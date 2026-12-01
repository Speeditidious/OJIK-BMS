//! Local upload fingerprints for quick sync (server capability protocol 1).
//!
//! Quick sync skips chart items whose canonical content was already uploaded
//! *and explicitly acknowledged as cacheable* by the server for the same
//! scope (server URL, server account, source client and source DB path).
//! Courses and BMZ rows are never filtered. Every failure mode over-sends:
//! a missing/disabled/unknown capability, an unknown account, a busy or
//! corrupt store, a changed `sync_cache_version` or an unacknowledged item
//! all mean "upload as before". Full sync and forced re-uploads bypass the
//! filter but still rebuild the store from the server's acknowledgments.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};

use rusqlite::{params, Connection, OptionalExtension};
use serde::Deserialize;
use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::domain::sync_api::{ScoreItem, SyncResponse};

/// Server fingerprint protocol this client understands.
pub const FINGERPRINT_PROTOCOL: i64 = 1;
/// Changing the hash input invalidates every stored fingerprint automatically.
const HASH_FORMAT_PREFIX: &[u8] = b"ojik-upload-fingerprint-v1\n";
const STORE_FILE_NAME: &str = "sync_fingerprints.sqlite";

pub type ItemHash = [u8; 32];

#[derive(Debug, Clone, Deserialize, PartialEq, Eq)]
pub struct SyncCapabilities {
    pub sync_cache_version: String,
    #[serde(default)]
    pub fingerprint_enabled: bool,
    #[serde(default)]
    pub fingerprint_protocol: i64,
    #[serde(default)]
    pub final_batch_finalization: bool,
}

impl SyncCapabilities {
    /// Filtering needs explicit enablement, a known protocol and server-side
    /// finalization of earlier batches when the final request is empty.
    pub fn filtering_supported(&self) -> bool {
        self.fingerprint_enabled
            && self.fingerprint_protocol == FINGERPRINT_PROTOCOL
            && self.final_batch_finalization
    }
}

/// Whether metadata (song DB / detail) sync runs. Only an explicit full sync
/// does; a forced play-data re-upload never does.
pub fn metadata_sync_requested(full_sync: bool) -> bool {
    full_sync
}

/// `upload_all(scope) = full_sync || ignore_upload_cache(scope)`; used only by
/// the fingerprint filter and the BMZ incremental branch.
pub fn upload_all(full_sync: bool, ignore_upload_cache: bool) -> bool {
    full_sync || ignore_upload_cache
}

/// Items eligible for fingerprint filtering at all.
pub fn is_fingerprintable(item: &ScoreItem) -> bool {
    item.fumen_hash_others.is_none() && !item.client_type.starts_with("bmz_")
}

/// Write `value` as canonical JSON: object keys sorted recursively, array order
/// kept, `null` kept distinct from an absent key.
pub fn canonical_json(value: &Value, out: &mut String) {
    match value {
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            out.push('{');
            for (index, key) in keys.into_iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                out.push_str(&Value::String(key.clone()).to_string());
                out.push(':');
                canonical_json(&map[key], out);
            }
            out.push('}');
        }
        Value::Array(items) => {
            out.push('[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                canonical_json(item, out);
            }
            out.push(']');
        }
        other => out.push_str(&other.to_string()),
    }
}

/// SHA-256 of the item's canonical serialization (after same-day dedup).
pub fn item_hash(item: &ScoreItem) -> ItemHash {
    let value = serde_json::to_value(item).unwrap_or(Value::Null);
    let mut text = String::new();
    canonical_json(&value, &mut text);
    let mut hasher = Sha256::new();
    hasher.update(HASH_FORMAT_PREFIX);
    hasher.update(text.as_bytes());
    hasher.finalize().into()
}

/// Opaque scope identity; length-prefixed parts cannot collide by concatenation.
pub fn scope_key(
    server_url: &str,
    server_user_id: &str,
    source: &str,
    source_path: &str,
    profile: Option<&str>,
) -> String {
    let mut hasher = Sha256::new();
    for part in [
        server_url.trim_end_matches('/'),
        server_user_id,
        source,
        source_path,
        profile.unwrap_or(""),
    ] {
        hasher.update((part.len() as u64).to_be_bytes());
        hasher.update(part.as_bytes());
    }
    hasher
        .finalize()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

/// Scope of a score source within one run (one LR2 and one Beatoraja source).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScopeState {
    pub scope: String,
    pub upload_all: bool,
}

/// Result of filtering parsed items for upload.
#[derive(Debug, Default)]
pub struct UploadPlan {
    pub items: Vec<ScoreItem>,
    /// Locally suppressed, previously acknowledged chart items.
    pub locally_unchanged: i64,
    /// Every fingerprint seen in this scan per scope (sent or suppressed).
    pub scanned: HashMap<String, Vec<ItemHash>>,
}

/// Keep courses, BMZ, items outside known scopes and unacknowledged charts;
/// drop acknowledged charts unless their scope uploads everything.
pub fn plan_upload(
    items: Vec<ScoreItem>,
    scopes: &HashMap<String, ScopeState>,
    acknowledged: &HashMap<String, HashSet<ItemHash>>,
) -> UploadPlan {
    let mut plan = UploadPlan::default();
    for item in items {
        let scope = scopes.get(item.client_type.as_str());
        let (Some(scope), true) = (scope, is_fingerprintable(&item)) else {
            plan.items.push(item);
            continue;
        };
        let hash = item_hash(&item);
        plan.scanned
            .entry(scope.scope.clone())
            .or_default()
            .push(hash);
        let cached = acknowledged
            .get(&scope.scope)
            .is_some_and(|hashes| hashes.contains(&hash));
        if cached && !scope.upload_all {
            plan.locally_unchanged += 1;
        } else {
            plan.items.push(item);
        }
    }
    plan
}

/// Fingerprints the server explicitly acknowledged in a successful batch.
/// A batch with any error records nothing, so it is retried next time.
pub fn acknowledged_keys(
    batch: &[ScoreItem],
    response: &SyncResponse,
    scopes: &HashMap<String, ScopeState>,
) -> Vec<(String, ItemHash)> {
    if !response.errors.is_empty() {
        return Vec::new();
    }
    let Some(indices) = response.cacheable_indices.as_ref() else {
        return Vec::new();
    };
    indices
        .iter()
        .filter_map(|&index| batch.get(index))
        .filter(|item| is_fingerprintable(item))
        .filter_map(|item| {
            scopes
                .get(item.client_type.as_str())
                .map(|scope| (scope.scope.clone(), item_hash(item)))
        })
        .collect()
}

static STORE_IN_USE: AtomicBool = AtomicBool::new(false);

/// Exclusive use of the store by one sync run; others fall back to legacy uploads.
pub struct StoreGuard {
    /// Whether this guard holds the process-wide flag (false only in tests).
    owns: bool,
}

impl StoreGuard {
    pub fn try_acquire() -> Option<Self> {
        STORE_IN_USE
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .ok()
            .map(|_| StoreGuard { owns: true })
    }

    /// A guard for tests using their own temporary store; it never touches the
    /// process-wide flag, so parallel tests cannot interfere with each other.
    #[cfg(test)]
    pub fn unowned_for_test() -> Self {
        StoreGuard { owns: false }
    }
}

impl Drop for StoreGuard {
    fn drop(&mut self) {
        if self.owns {
            STORE_IN_USE.store(false, Ordering::SeqCst);
        }
    }
}

pub fn store_path(app_data_dir: &Path) -> PathBuf {
    app_data_dir.join(STORE_FILE_NAME)
}

pub struct UploadCache {
    conn: Connection,
    run: i64,
}

impl UploadCache {
    /// Open the store and begin a run; a corrupt or unreadable store is deleted
    /// and recreated once (the run then simply uploads everything).
    pub fn open(path: &Path) -> anyhow::Result<Self> {
        match Self::open_once(path) {
            Ok(cache) => Ok(cache),
            Err(_) => {
                let _ = std::fs::remove_file(path);
                Self::open_once(path)
            }
        }
    }

    fn open_once(path: &Path) -> anyhow::Result<Self> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let conn = Connection::open(path)?;
        conn.execute_batch(
            "PRAGMA journal_mode=WAL;
             CREATE TABLE IF NOT EXISTS sent_items (
                 scope TEXT NOT NULL, item_hash BLOB NOT NULL, last_seen_run INTEGER NOT NULL,
                 PRIMARY KEY (scope, item_hash));
             CREATE TABLE IF NOT EXISTS scope_meta (scope TEXT PRIMARY KEY, sync_cache_version TEXT NOT NULL);
             CREATE TABLE IF NOT EXISTS bmz_scope_meta (scope TEXT PRIMARY KEY, sync_cache_version TEXT NOT NULL);
             CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL);",
        )?;
        // Integrity probe: fail now (and recreate) rather than mid-sync.
        conn.query_row("SELECT COUNT(*) FROM scope_meta", [], |row| {
            row.get::<_, i64>(0)
        })?;
        conn.execute("INSERT INTO runs (started_at) VALUES (datetime('now'))", [])?;
        let run = conn.last_insert_rowid();
        Ok(Self { conn, run })
    }

    #[cfg(test)]
    pub fn run_id(&self) -> i64 {
        self.run
    }

    pub fn stored_version(&self, scope: &str) -> anyhow::Result<Option<String>> {
        Ok(self
            .conn
            .query_row(
                "SELECT sync_cache_version FROM scope_meta WHERE scope = ?1",
                params![scope],
                |row| row.get(0),
            )
            .optional()?)
    }

    pub fn stored_bmz_version(&self, scope: &str) -> anyhow::Result<Option<String>> {
        Ok(self
            .conn
            .query_row(
                "SELECT sync_cache_version FROM bmz_scope_meta WHERE scope = ?1",
                params![scope],
                |row| row.get(0),
            )
            .optional()?)
    }

    pub fn acknowledged(&self, scope: &str) -> anyhow::Result<HashSet<ItemHash>> {
        let mut statement = self
            .conn
            .prepare("SELECT item_hash FROM sent_items WHERE scope = ?1")?;
        let rows = statement.query_map(params![scope], |row| row.get::<_, Vec<u8>>(0))?;
        let mut hashes = HashSet::new();
        for row in rows {
            if let Ok(hash) = <ItemHash>::try_from(row?.as_slice()) {
                hashes.insert(hash);
            }
        }
        Ok(hashes)
    }

    /// Persist acknowledged fingerprints right after their batch succeeded.
    pub fn record_acknowledged(&mut self, keys: &[(String, ItemHash)]) -> anyhow::Result<()> {
        let transaction = self.conn.transaction()?;
        {
            let mut statement = transaction.prepare(
                "INSERT INTO sent_items (scope, item_hash, last_seen_run) VALUES (?1, ?2, ?3)
                 ON CONFLICT (scope, item_hash) DO UPDATE SET last_seen_run = excluded.last_seen_run",
            )?;
            for (scope, hash) in keys {
                statement.execute(params![scope, hash.as_slice(), self.run])?;
            }
        }
        transaction.commit()?;
        Ok(())
    }

    /// Mark every fingerprint present in this scan as seen by this run.
    pub fn touch_seen(&mut self, scanned: &HashMap<String, Vec<ItemHash>>) -> anyhow::Result<()> {
        let transaction = self.conn.transaction()?;
        {
            let mut statement = transaction.prepare(
                "UPDATE sent_items SET last_seen_run = ?3 WHERE scope = ?1 AND item_hash = ?2 AND last_seen_run < ?3",
            )?;
            for (scope, hashes) in scanned {
                for hash in hashes {
                    statement.execute(params![scope, hash.as_slice(), self.run])?;
                }
            }
        }
        transaction.commit()?;
        Ok(())
    }

    /// Drop fingerprints not seen by this run, only within one completely
    /// scanned scope. Rows touched by a later run are never removed.
    pub fn prune(&mut self, scope: &str) -> anyhow::Result<usize> {
        Ok(self.conn.execute(
            "DELETE FROM sent_items WHERE scope = ?1 AND last_seen_run < ?2",
            params![scope, self.run],
        )?)
    }

    pub fn set_version(&mut self, scope: &str, version: &str) -> anyhow::Result<()> {
        self.conn.execute(
            "INSERT INTO scope_meta (scope, sync_cache_version) VALUES (?1, ?2)
             ON CONFLICT (scope) DO UPDATE SET sync_cache_version = excluded.sync_cache_version",
            params![scope, version],
        )?;
        Ok(())
    }

    pub fn set_bmz_version(&mut self, scope: &str, version: &str) -> anyhow::Result<()> {
        self.conn.execute(
            "INSERT INTO bmz_scope_meta (scope, sync_cache_version) VALUES (?1, ?2)
             ON CONFLICT (scope) DO UPDATE SET sync_cache_version = excluded.sync_cache_version",
            params![scope, version],
        )?;
        Ok(())
    }
}

/// Inequality only: any difference (including a lower value) forces a resend.
pub fn ignore_upload_cache(stored: Option<&str>, server: &str) -> bool {
    stored != Some(server)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn chart(client: &str, md5: &str, exscore: i64) -> ScoreItem {
        ScoreItem {
            scorehash: None,
            fumen_sha256: None,
            fumen_md5: Some(md5.to_string()),
            fumen_hash_others: None,
            client_type: client.to_string(),
            clear_type: Some(5),
            notes: Some(100),
            exscore: Some(exscore),
            max_combo: None,
            min_bp: Some(3),
            judgments: Some(serde_json::json!({"perfect": 1, "great": 2})),
            options: None,
            play_count: Some(1),
            clear_count: None,
            recorded_at: None,
            song_hashes: Vec::new(),
        }
    }

    fn course(client: &str) -> ScoreItem {
        ScoreItem {
            fumen_md5: None,
            fumen_hash_others: Some("c".repeat(64)),
            ..chart(client, "x", 1)
        }
    }

    fn bmz(id: &str) -> ScoreItem {
        ScoreItem {
            scorehash: Some(id.to_string()),
            ..chart("bmz_beatoraja", id, 1)
        }
    }

    fn temp_store() -> PathBuf {
        std::env::temp_dir().join(format!("ojik-fp-test-{}.sqlite", uuid::Uuid::new_v4()))
    }

    fn scopes(upload_all: bool) -> HashMap<String, ScopeState> {
        HashMap::from([
            (
                "lr2".to_string(),
                ScopeState {
                    scope: "S-lr2".to_string(),
                    upload_all,
                },
            ),
            (
                "beatoraja".to_string(),
                ScopeState {
                    scope: "S-bea".to_string(),
                    upload_all,
                },
            ),
        ])
    }

    fn response(errors: Vec<&str>, indices: Option<Vec<usize>>) -> SyncResponse {
        SyncResponse {
            synced_scores: 0,
            inserted_scores: 0,
            skipped_scores: 0,
            metadata_updated: 0,
            has_event_metadata_changes: false,
            errors: errors.into_iter().map(String::from).collect(),
            debug_updates: Vec::new(),
            cacheable_indices: indices,
        }
    }

    #[test]
    fn canonical_hash_is_key_order_independent_recursive_and_content_sensitive() {
        let mut a = chart("lr2", "m", 10);
        a.options = Some(serde_json::json!({"b": {"y": 1, "x": [1, 2]}, "a": null}));
        let mut b = a.clone();
        b.options =
            Some(serde_json::from_str(r#"{"a": null, "b": {"x": [1, 2], "y": 1}}"#).unwrap());
        assert_eq!(item_hash(&a), item_hash(&b));
        let mut reordered = a.clone();
        reordered.options = Some(serde_json::json!({"a": null, "b": {"y": 1, "x": [2, 1]}}));
        assert_ne!(
            item_hash(&a),
            item_hash(&reordered),
            "array order is meaningful"
        );
        let mut absent = a.clone();
        absent.options = Some(serde_json::json!({"b": {"y": 1, "x": [1, 2]}}));
        assert_ne!(
            item_hash(&a),
            item_hash(&absent),
            "null differs from absent"
        );
        let mut older_row_changed = a.clone();
        older_row_changed.min_bp = Some(2);
        assert_ne!(item_hash(&a), item_hash(&older_row_changed));
    }

    #[test]
    fn scopes_separate_server_account_source_path_and_profile() {
        let base = scope_key("https://s/", "u1", "lr2", "/a.db", None);
        assert_eq!(base, scope_key("https://s", "u1", "lr2", "/a.db", None));
        assert_ne!(base, scope_key("https://t", "u1", "lr2", "/a.db", None));
        assert_ne!(base, scope_key("https://s", "u2", "lr2", "/a.db", None));
        assert_ne!(
            base,
            scope_key("https://s", "u1", "beatoraja", "/a.db", None)
        );
        assert_ne!(base, scope_key("https://s", "u1", "lr2", "/b.db", None));
        assert_ne!(
            scope_key("https://s", "u1", "bmz", "/a.db", Some("p1")),
            scope_key("https://s", "u1", "bmz", "/a.db", Some("p2"))
        );
        assert_ne!(
            scope_key("ab", "c", "lr2", "", None),
            scope_key("a", "bc", "lr2", "", None)
        );
    }

    #[test]
    fn quick_plan_filters_only_acknowledged_charts_and_counts_them() {
        let items = vec![
            chart("lr2", "a", 1),
            chart("lr2", "b", 2),
            course("lr2"),
            bmz("z"),
            chart("beatoraja", "a", 1),
        ];
        let acknowledged = HashMap::from([(
            "S-lr2".to_string(),
            HashSet::from([
                item_hash(&items[0]),
                item_hash(&items[2]),
                item_hash(&items[3]),
            ]),
        )]);
        let plan = plan_upload(items.clone(), &scopes(false), &acknowledged);
        let kept: Vec<_> = plan
            .items
            .iter()
            .map(|item| {
                (
                    item.client_type.clone(),
                    item.fumen_md5.clone(),
                    item.fumen_hash_others.is_some(),
                )
            })
            .collect();
        assert_eq!(plan.locally_unchanged, 1);
        assert_eq!(
            kept.len(),
            4,
            "courses, BMZ and other scopes always upload: {kept:?}"
        );
        assert!(!plan
            .items
            .iter()
            .any(|item| item_hash(item) == item_hash(&items[0])));
        assert_eq!(plan.scanned["S-lr2"].len(), 2);
        assert_eq!(plan.scanned["S-bea"].len(), 1);
    }

    #[test]
    fn upload_all_and_full_sync_send_identical_items_and_skip_metadata() {
        let items = vec![
            chart("lr2", "a", 1),
            course("lr2"),
            chart("beatoraja", "b", 2),
        ];
        let acknowledged =
            HashMap::from([("S-lr2".to_string(), HashSet::from([item_hash(&items[0])]))]);
        let forced = plan_upload(
            items.clone(),
            &scopes(upload_all(false, true)),
            &acknowledged,
        );
        let full = plan_upload(
            items.clone(),
            &scopes(upload_all(true, false)),
            &acknowledged,
        );
        let quick_empty_store = plan_upload(items.clone(), &scopes(false), &HashMap::new());
        let hashes = |plan: &UploadPlan| plan.items.iter().map(item_hash).collect::<Vec<_>>();
        assert_eq!(
            hashes(&forced),
            items.iter().map(item_hash).collect::<Vec<_>>()
        );
        assert_eq!(hashes(&forced), hashes(&full));
        assert_eq!(hashes(&full), hashes(&quick_empty_store));
        assert_eq!(forced.locally_unchanged, 0);
        // A forced re-upload never turns on song metadata (songdata.db) sync.
        assert!(!metadata_sync_requested(false));
        assert!(metadata_sync_requested(true));
    }

    #[test]
    fn acknowledgments_require_success_explicit_indices_and_cacheable_items() {
        let batch = vec![
            chart("lr2", "a", 1),
            course("lr2"),
            bmz("z"),
            chart("lr2", "b", 2),
        ];
        let scopes = scopes(false);
        assert!(
            acknowledged_keys(&batch, &response(vec!["boom"], Some(vec![0, 3])), &scopes)
                .is_empty()
        );
        assert!(
            acknowledged_keys(&batch, &response(vec![], None), &scopes).is_empty(),
            "missing ack means resend"
        );
        let keys = acknowledged_keys(&batch, &response(vec![], Some(vec![0, 1, 2, 9])), &scopes);
        assert_eq!(keys, vec![("S-lr2".to_string(), item_hash(&batch[0]))]);
    }

    #[test]
    fn capability_gates_filtering_and_version_comparison_is_inequality() {
        let enabled = SyncCapabilities {
            sync_cache_version: "2.0".into(),
            fingerprint_enabled: true,
            fingerprint_protocol: 1,
            final_batch_finalization: true,
        };
        assert!(enabled.filtering_supported());
        assert!(!SyncCapabilities {
            fingerprint_enabled: false,
            ..enabled.clone()
        }
        .filtering_supported());
        assert!(!SyncCapabilities {
            fingerprint_protocol: 2,
            ..enabled.clone()
        }
        .filtering_supported());
        assert!(!SyncCapabilities {
            final_batch_finalization: false,
            ..enabled.clone()
        }
        .filtering_supported());
        let legacy: SyncCapabilities =
            serde_json::from_str(r#"{"sync_cache_version": "1.0"}"#).unwrap();
        assert!(
            !legacy.filtering_supported(),
            "older capability shape means resend"
        );
        assert!(ignore_upload_cache(None, "2.0"));
        assert!(
            ignore_upload_cache(Some("3.0"), "2.0"),
            "a lower server value still forces a resend"
        );
        assert!(!ignore_upload_cache(Some("2.0"), "2.0"));
    }

    #[test]
    fn store_records_versions_per_scope_and_prunes_only_complete_scopes() {
        let path = temp_store();
        let a = chart("lr2", "a", 1);
        let b = chart("beatoraja", "b", 2);
        {
            let mut cache = UploadCache::open(&path).unwrap();
            cache
                .record_acknowledged(&[
                    ("S-lr2".into(), item_hash(&a)),
                    ("S-bea".into(), item_hash(&b)),
                ])
                .unwrap();
            cache.set_version("S-lr2", "2.0").unwrap();
            cache.set_bmz_version("S-bmz", "2.0").unwrap();
            assert_eq!(
                cache.stored_version("S-lr2").unwrap().as_deref(),
                Some("2.0")
            );
            assert_eq!(
                cache.stored_version("S-bea").unwrap(),
                None,
                "LR2 never acknowledges Beatoraja"
            );
            assert_eq!(
                cache.stored_bmz_version("S-bmz").unwrap().as_deref(),
                Some("2.0")
            );
            assert_eq!(cache.stored_bmz_version("S-lr2").unwrap(), None);
        }
        let mut next = UploadCache::open(&path).unwrap();
        // Only the LR2 scope was scanned completely; Beatoraja (unselected) keeps its rows.
        next.touch_seen(&HashMap::new()).unwrap();
        assert_eq!(next.prune("S-lr2").unwrap(), 1);
        assert!(next.acknowledged("S-lr2").unwrap().is_empty());
        assert!(next.acknowledged("S-bea").unwrap().contains(&item_hash(&b)));
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn overlapping_runs_never_prune_rows_seen_by_a_later_run() {
        let path = temp_store();
        let item = chart("lr2", "a", 1);
        let key = vec![("S-lr2".to_string(), item_hash(&item))];
        let mut older = UploadCache::open(&path).unwrap();
        let mut newer = UploadCache::open(&path).unwrap();
        assert!(newer.run_id() > older.run_id());
        newer.record_acknowledged(&key).unwrap();
        older.touch_seen(&HashMap::new()).unwrap();
        assert_eq!(older.prune("S-lr2").unwrap(), 0);
        assert!(newer
            .acknowledged("S-lr2")
            .unwrap()
            .contains(&item_hash(&item)));
        // The newer run saw the item; its own prune keeps it.
        newer
            .touch_seen(&HashMap::from([(
                "S-lr2".to_string(),
                vec![item_hash(&item)],
            )]))
            .unwrap();
        assert_eq!(newer.prune("S-lr2").unwrap(), 0);
        drop(older);
        drop(newer);
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn corrupt_store_is_recreated_and_starts_cold() {
        let path = temp_store();
        std::fs::write(&path, b"this is not a sqlite database at all").unwrap();
        let cache = UploadCache::open(&path).unwrap();
        assert!(cache.acknowledged("S-lr2").unwrap().is_empty());
        drop(cache);
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn failed_batch_restart_and_empty_final_resend_unacknowledged_items() {
        let path = temp_store();
        let items = vec![chart("lr2", "a", 1), chart("lr2", "b", 2)];
        {
            let mut cache = UploadCache::open(&path).unwrap();
            // Batch 1 acknowledged item a; batch 2 failed (errors) and recorded nothing.
            cache
                .record_acknowledged(&acknowledged_keys(
                    &items[..1],
                    &response(vec![], Some(vec![0])),
                    &scopes(false),
                ))
                .unwrap();
            cache
                .record_acknowledged(&acknowledged_keys(
                    &items[1..],
                    &response(vec!["boom"], Some(vec![0])),
                    &scopes(false),
                ))
                .unwrap();
        }
        let cache = UploadCache::open(&path).unwrap();
        let acknowledged =
            HashMap::from([("S-lr2".to_string(), cache.acknowledged("S-lr2").unwrap())]);
        let plan = plan_upload(items.clone(), &scopes(false), &acknowledged);
        assert_eq!(plan.items.len(), 1);
        assert_eq!(item_hash(&plan.items[0]), item_hash(&items[1]));
        // When everything is acknowledged the plan is empty; the run still sends
        // one final request (with stats) so the server finalizes earlier batches.
        let all = HashMap::from([(
            "S-lr2".to_string(),
            items.iter().map(item_hash).collect::<HashSet<_>>(),
        )]);
        assert!(plan_upload(items.clone(), &scopes(false), &all)
            .items
            .is_empty());
        drop(cache);
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn store_guard_is_exclusive() {
        let first = StoreGuard::try_acquire();
        assert!(first.is_some());
        assert!(
            StoreGuard::try_acquire().is_none(),
            "a concurrent run uses legacy uploads"
        );
        drop(first);
        assert!(StoreGuard::try_acquire().is_some());
    }
}
