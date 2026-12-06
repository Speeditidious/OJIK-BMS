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
    pub server_now: Option<i64>,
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
/// the fingerprint filter.
pub fn upload_all(full_sync: bool, ignore_upload_cache: bool) -> bool {
    full_sync || ignore_upload_cache
}

/// Items eligible for fingerprint filtering at all.
pub fn is_fingerprintable(item: &ScoreItem) -> bool {
    item.fumen_hash_others.is_none()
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

/// Keep courses, items outside known scopes and unacknowledged charts;
/// drop acknowledged charts unless their scope uploads everything.
pub fn plan_upload(
    items: Vec<ScoreItem>,
    scopes: &HashMap<String, ScopeState>,
    acknowledged: &HashMap<String, HashSet<ItemHash>>,
) -> UploadPlan {
    let mut plan = UploadPlan::default();
    for item in items {
        let scope = scopes.get(source(&item.client_type));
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
/// Unacknowledged items remain eligible for a retry.
fn source(client_type: &str) -> &str {
    if client_type.starts_with("bmz_") {
        "bmz"
    } else {
        client_type
    }
}

pub fn batch_keys(
    batch: &[ScoreItem],
    scopes: &HashMap<String, ScopeState>,
) -> Vec<(String, ItemHash)> {
    batch
        .iter()
        .filter(|item| is_fingerprintable(item))
        .filter_map(|item| {
            scopes
                .get(source(&item.client_type))
                .map(|scope| (scope.scope.clone(), item_hash(item)))
        })
        .collect()
}

pub fn acknowledged_keys(
    batch: &[ScoreItem],
    response: &SyncResponse,
    scopes: &HashMap<String, ScopeState>,
) -> Vec<(String, ItemHash)> {
    let Some(indices) = response.cacheable_indices.as_ref() else {
        return Vec::new();
    };
    indices
        .iter()
        .filter_map(|&index| batch.get(index))
        .filter(|item| is_fingerprintable(item))
        .filter_map(|item| {
            scopes
                .get(source(&item.client_type))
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
}

const SCHEMA_VERSION: i64 = 2;

impl UploadCache {
    pub fn open(path: &Path) -> anyhow::Result<Self> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let mut conn = Connection::open(path)?;
        conn.execute_batch("PRAGMA foreign_keys = ON; PRAGMA journal_mode = WAL;")?;
        let version: i64 = conn.query_row("PRAGMA user_version", [], |row| row.get(0))?;
        if version != SCHEMA_VERSION {
            let tx = conn.transaction()?;
            tx.execute_batch(
                "DROP TABLE IF EXISTS sent_items;
                DROP TABLE IF EXISTS scopes;
                DROP TABLE IF EXISTS scope_meta;
                DROP TABLE IF EXISTS bmz_scope_meta;
                DROP TABLE IF EXISTS runs;
                CREATE TABLE scopes (
                    scope_id INTEGER PRIMARY KEY, scope_key TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL, account_key TEXT NOT NULL,
                    sync_cache_version TEXT, last_used_at INTEGER NOT NULL
                );
                CREATE TABLE sent_items (
                    scope_id INTEGER NOT NULL REFERENCES scopes(scope_id) ON DELETE CASCADE,
                    item_hash BLOB NOT NULL,
                    PRIMARY KEY (scope_id, item_hash)
                ) WITHOUT ROWID;",
            )?;
            tx.pragma_update(None, "user_version", SCHEMA_VERSION)?;
            tx.commit()?;
        }
        Ok(Self { conn })
    }

    pub fn stored_version(&self, scope: &str) -> anyhow::Result<Option<String>> {
        Ok(self
            .conn
            .query_row(
                "SELECT sync_cache_version FROM scopes WHERE scope_key = ?1",
                [scope],
                |row| row.get(0),
            )
            .optional()?
            .flatten())
    }

    pub fn prepare_scope(
        &mut self,
        scope: &str,
        kind: &str,
        account: &str,
        version: Option<&str>,
    ) -> anyhow::Result<()> {
        let tx = self.conn.transaction()?;
        tx.execute(
            "INSERT INTO scopes (scope_key, kind, account_key, sync_cache_version, last_used_at)
            VALUES (?1, ?2, ?3, ?4, unixepoch()) ON CONFLICT(scope_key) DO NOTHING",
            params![scope, kind, account, version],
        )?;
        tx.execute(
            "DELETE FROM sent_items WHERE scope_id IN
            (SELECT scope_id FROM scopes WHERE scope_key = ?1 AND sync_cache_version IS NOT ?2)",
            params![scope, version],
        )?;
        tx.execute("UPDATE scopes SET sync_cache_version = ?2 WHERE scope_key = ?1 AND sync_cache_version IS NOT ?2",
            params![scope, version])?;
        tx.commit()?;
        Ok(())
    }

    pub fn acknowledged(&self, scope: &str) -> anyhow::Result<HashSet<ItemHash>> {
        let mut statement = self.conn.prepare(
            "SELECT item_hash FROM sent_items JOIN scopes USING (scope_id) WHERE scope_key = ?1",
        )?;
        let rows = statement.query_map([scope], |row| row.get::<_, Vec<u8>>(0))?;
        let mut hashes = HashSet::new();
        for row in rows {
            let hash = ItemHash::try_from(row?.as_slice())
                .map_err(|_| anyhow::anyhow!("Invalid upload fingerprint length"))?;
            hashes.insert(hash);
        }
        Ok(hashes)
    }

    pub fn record_acknowledged(&mut self, keys: &[(String, ItemHash)]) -> anyhow::Result<()> {
        self.write_keys(
            keys,
            "INSERT OR IGNORE INTO sent_items
            SELECT scope_id, ?2 FROM scopes WHERE scope_key = ?1",
        )
    }

    fn write_keys(&mut self, keys: &[(String, ItemHash)], sql: &str) -> anyhow::Result<()> {
        if keys.is_empty() {
            return Ok(());
        }
        let tx = self.conn.transaction()?;
        {
            let mut statement = tx.prepare(sql)?;
            for (scope, hash) in keys {
                statement.execute(params![scope, hash.as_slice()])?;
            }
        }
        tx.commit()?;
        Ok(())
    }

    pub fn revoke(&mut self, keys: &[(String, ItemHash)]) -> anyhow::Result<()> {
        self.write_keys(
            keys,
            "DELETE FROM sent_items WHERE item_hash = ?2 AND scope_id =
            (SELECT scope_id FROM scopes WHERE scope_key = ?1)",
        )
    }

    pub fn invalidate(&self, scope: &str) -> anyhow::Result<()> {
        self.conn.execute(
            "DELETE FROM sent_items WHERE scope_id =
            (SELECT scope_id FROM scopes WHERE scope_key = ?1)",
            [scope],
        )?;
        Ok(())
    }

    pub fn prune(&mut self, scope: &str, scanned: &[ItemHash]) -> anyhow::Result<()> {
        let seen: HashSet<_> = scanned.iter().copied().collect();
        let stale: Vec<_> = self
            .acknowledged(scope)?
            .difference(&seen)
            .map(|hash| (scope.to_owned(), *hash))
            .collect();
        self.revoke(&stale)
    }

    pub fn finish_scopes<'a>(
        &mut self,
        active: impl Iterator<Item = &'a str>,
    ) -> anyhow::Result<()> {
        let active: HashSet<_> = active.collect();
        let tx = self.conn.transaction()?;
        for scope in &active {
            tx.execute(
                "UPDATE scopes SET last_used_at = unixepoch() WHERE scope_key = ?1",
                [scope],
            )?;
        }
        let inactive = {
            let mut stmt = tx.prepare(
                "SELECT scope_key FROM scopes ORDER BY last_used_at DESC, scope_id DESC",
            )?;
            let rows = stmt.query_map([], |row| row.get::<_, String>(0))?;
            rows.collect::<rusqlite::Result<Vec<_>>>()?
        };
        for scope in inactive
            .iter()
            .filter(|scope| !active.contains(scope.as_str()))
            .skip(32)
        {
            tx.execute("DELETE FROM scopes WHERE scope_key = ?1", [scope])?;
        }
        tx.commit()?;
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
    fn capability_gates_filtering_and_version_comparison_is_inequality() {
        let enabled = SyncCapabilities {
            sync_cache_version: "2.0".into(),
            server_now: None,
            fingerprint_enabled: true,
            fingerprint_protocol: 1,
            final_batch_finalization: true,
        };
        assert!(enabled.filtering_supported());
        assert!(!SyncCapabilities {
            server_now: None,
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
    #[test]
    fn resending_with_no_fresh_ack_revokes_the_previous_approval() {
        let path = temp_store();
        let key = ("scope".to_owned(), item_hash(&chart("lr2", "a", 100)));
        let mut cache = UploadCache::open(&path).unwrap();
        cache
            .prepare_scope("scope", "lr2", "user", Some("1"))
            .unwrap();
        cache
            .record_acknowledged(std::slice::from_ref(&key))
            .unwrap();
        cache.revoke(std::slice::from_ref(&key)).unwrap();
        drop(cache);
        let cache = UploadCache::open(&path).unwrap();
        assert!(cache.acknowledged("scope").unwrap().is_empty());
    }

    #[test]
    fn unchanged_bmz_snapshots_are_suppressed_without_sent_item_writes() {
        let path = temp_store();
        let mut cache = UploadCache::open(&path).unwrap();
        let scopes = HashMap::from([(
            "bmz".into(),
            ScopeState {
                scope: "bmz-scope".into(),
                upload_all: false,
            },
        )]);
        let items = vec![bmz("a"), bmz("b"), course("bmz_lr2oraja")];
        let keys = batch_keys(&items, &scopes);
        assert_eq!(keys.len(), 2);
        cache
            .prepare_scope("bmz-scope", "bmz", "user", Some("1"))
            .unwrap();
        cache.record_acknowledged(&keys).unwrap();
        let acknowledged =
            HashMap::from([("bmz-scope".into(), cache.acknowledged("bmz-scope").unwrap())]);
        let plan = plan_upload(items, &scopes, &acknowledged);
        assert_eq!(plan.locally_unchanged, 2);
        assert_eq!(plan.items.len(), 1);
        assert!(plan.items[0].fumen_hash_others.is_some());
        cache
            .conn
            .execute_batch(
                "CREATE TRIGGER forbid_item_deletion BEFORE DELETE ON sent_items
            BEGIN SELECT RAISE(ABORT, 'sent_items was written'); END;",
            )
            .unwrap();
        cache
            .prune("bmz-scope", &plan.scanned["bmz-scope"])
            .unwrap();
        assert_eq!(cache.acknowledged("bmz-scope").unwrap().len(), 2);
    }

    #[test]
    fn newer_version_clears_previous_acknowledgments_and_scope_cleanup_protects_active() {
        let path = temp_store();
        let mut cache = UploadCache::open(&path).unwrap();
        cache
            .prepare_scope("active", "bmz", "user", Some("1"))
            .unwrap();
        let key = ("active".into(), item_hash(&bmz("a")));
        cache.record_acknowledged(&[key]).unwrap();
        cache
            .prepare_scope("active", "bmz", "user", Some("2"))
            .unwrap();
        assert!(cache.acknowledged("active").unwrap().is_empty());
        assert_eq!(
            cache.stored_version("active").unwrap().as_deref(),
            Some("2")
        );
        for num in 0..34 {
            cache
                .prepare_scope(&format!("inactive-{num}"), "lr2", "user", Some("2"))
                .unwrap();
        }
        cache.finish_scopes(["active"].into_iter()).unwrap();
        let scope_count: i64 = cache
            .conn
            .query_row("SELECT count(*) FROM scopes", [], |row| row.get(0))
            .unwrap();
        assert_eq!(scope_count, 33);
        assert_eq!(
            cache.stored_version("active").unwrap().as_deref(),
            Some("2")
        );
        assert!(cache.stored_version("inactive-0").unwrap().is_none());
    }
}
