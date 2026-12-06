//! Opt-in headless check for the isolated Redball Compose stack.
use super::*;
use crate::domain::sync_api::{test_credentials::TokenStore, SyncResponse};
use std::cell::Cell;

const API: &str = "http://127.0.0.1:4180";
const PLAYER: &str = "0a5cc981-0cba-4fb4-8990-8f7f6ab36296";

struct Metered<'a> {
    api: &'a ApiClient,
    payload_bytes: Cell<usize>,
    approved: Cell<usize>,
}

impl SyncTransport for Metered<'_> {
    async fn capabilities(&self) -> anyhow::Result<Option<SyncCapabilities>> {
        self.api.fetch_sync_capabilities().await
    }

    async fn current_user_id(&self) -> anyhow::Result<String> {
        self.api.fetch_current_user_id().await
    }

    async fn sync_scores(
        &self,
        scores: &[ScoreItem],
        stats: &[PlayerStats],
        final_batch: bool,
        previous: bool,
        ack: bool,
    ) -> anyhow::Result<SyncResponse> {
        let bytes = serde_json::to_vec(&serde_json::json!({
            "scores": scores, "player_stats": stats, "is_final_batch": final_batch,
            "has_previous_score_changes": previous, "fingerprint_ack": ack,
        }))?
        .len();
        self.payload_bytes.set(self.payload_bytes.get() + bytes);
        let response = self
            .api
            .sync_scores(scores, stats, final_batch, previous, ack)
            .await?;
        self.approved
            .set(self.approved.get() + response.cacheable_indices.as_ref().map_or(0, Vec::len));
        Ok(response)
    }
}

#[test]
#[ignore = "Requires the isolated bmzsnap-test stack and a generated test token"]
fn bmz_live_snapshot_step() {
    tauri::async_runtime::block_on(async {
        let root = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../.superpowers/bmzsnap-test");
        let mode = std::env::var("BMZ_LIVE_MODE").expect("BMZ_LIVE_MODE");
        assert!(matches!(mode.as_str(), "quick" | "full" | "forced"));
        let token = std::fs::read_to_string(root.join("test.token")).unwrap();
        let credentials = TokenStore::logged_in(PLAYER, "isolated-live-test");
        credentials.set_raw_access(token.trim());
        let api = ApiClient::for_test(API, credentials);
        let transport = Metered {
            api: &api,
            payload_bytes: Cell::new(0),
            approved: Cell::new(0),
        };
        let started = std::time::Instant::now();
        let (lookup, account) = negotiate(&transport, std::time::Duration::from_secs(5)).await;
        assert_eq!(account.as_deref(), Some(PLAYER));
        let cache_dir = root.join("redball-config");
        let mut fingerprint = FingerprintSession::open(Some(cache_dir.clone()), lookup, account);
        assert!(fingerprint.active());
        let now = fingerprint
            .capability()
            .and_then(|caps| caps.server_now)
            .unwrap();
        let fixture = root.join("fixture/score.db");
        let source = fixture.to_str().unwrap();
        let parsing = std::time::Instant::now();
        let parsed = bmz::parse_scores(source, now).unwrap();
        let parse_ms = parsing.elapsed().as_secs_f64() * 1000.0;
        let scope = fingerprint
            .scope(API, "bmz", source, Some(&parsed.player_uuid))
            .unwrap();
        let mut metadata = serde_json::Value::Null;
        if mode == "full" {
            let library = root.join("fixture/library.db");
            let items = bmz::parse_library(library.to_str().unwrap()).unwrap();
            let total = items.len();
            let detail = fumen_detail::run_detail_sync(&api, items, Vec::new()).await;
            assert!(detail.errors.is_empty(), "{:?}", detail.errors);
            metadata = serde_json::json!({"candidates": total, "inserted": detail.inserted,
                                           "enriched": detail.enriched, "supplemented": detail.supplemented});
        }
        let upload_all = mode != "quick" || fingerprint.ignore_cache(&scope);
        let scopes = HashMap::from([("bmz".into(), ScopeState { scope, upload_all })]);
        let mut scores = parsed.scores;
        scores.extend(parsed.courses);
        let date = time::OffsetDateTime::from_unix_timestamp(now)
            .unwrap()
            .date();
        let (scores, _) = dedup_same_day_records(scores, date);
        let clients = parsed_client_types(&scores);
        let plan = upload_cache::plan_upload(scores, &scopes, &fingerprint.acknowledged(&scopes));
        let mut scores = plan.items;
        let totals = upload_play_data(
            &transport,
            &mut scores,
            &[parsed.stats.clone()],
            &mut fingerprint,
            &scopes,
            &clients,
            &AtomicBool::new(false),
            |_, _, _| {},
        )
        .await
        .unwrap();
        assert!(
            totals.server_errors.is_empty(),
            "{:?}",
            totals.server_errors
        );
        fingerprint.finish(&plan.scanned, &scopes, true);
        drop(fingerprint);
        println!(
            "BMZ_LIVE {}",
            serde_json::json!({
                "mode": mode, "sent": scores.len(), "approved": transport.approved.get(),
                "suppressed": plan.locally_unchanged, "payload_bytes": transport.payload_bytes.get(),
                "inserted": totals.inserted, "synced": totals.synced, "skipped": totals.skipped,
                "metadata_updated": totals.metadata_updated, "metadata": metadata, "parse_ms": parse_ms,
                "elapsed_ms": started.elapsed().as_secs_f64() * 1000.0, "stats": parsed.stats,
                "cache_bytes": std::fs::metadata(upload_cache::store_path(&cache_dir)).unwrap().len(),
                "sent_dates": scores.iter().map(|score| score.recorded_at.as_deref()).collect::<Vec<_>>(),
            })
        );
    });
}
