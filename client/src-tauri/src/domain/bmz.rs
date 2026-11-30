//! Read-only adapters for BMZ profiles and shared chart libraries.
#[cfg(test)]
mod tests {
    use super::*;

    fn example(name: &str) -> String {
        std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../documents/example_playdata/BMZ")
            .join(name)
            .to_string_lossy()
            .into_owned()
    }

    #[test]
    #[ignore = "Requires local example_playdata database fixtures"]
    fn example_snapshots_and_native_stats_match_reference() {
        let parsed = parse_scores(&example("score.db"), Some(&example("library.db"))).unwrap();
        // 89 local plays on 44 chart/rule lanes; imported-only lanes are absent.
        assert_eq!(parsed.scores.len(), 44);
        assert_eq!(
            parsed
                .scores
                .iter()
                .map(score_lane)
                .collect::<BTreeSet<_>>()
                .len(),
            44
        );
        assert!(parsed.scores.iter().all(|s| {
            let options = s.options.as_ref().unwrap();
            options["bmz_import_only"] == false && options.get("bmz_evidence").is_none()
        }));
        let lane = |hash: &str, client: &str| {
            parsed
                .scores
                .iter()
                .filter(|s| s.fumen_sha256.as_deref() == Some(hash) && s.client_type == client)
                .collect::<Vec<_>>()
        };
        // The imported EX 3516 is neither the accepted best nor the baseline.
        let eligible = lane(
            "23cf87ff3b6d0c188f7d09ff0e9937685af7a1ea21ff8efcfc8b76a14db20a4c",
            "bmz_lr2oraja",
        );
        assert_eq!(eligible.len(), 1);
        assert_eq!(
            (
                eligible[0].exscore,
                eligible[0].play_count,
                eligible[0].clear_type
            ),
            (Some(3493), Some(2), Some(1))
        );
        assert_eq!(option(eligible[0], "bmz_baseline"), &Value::Null);
        assert_eq!(option(eligible[0], "bmz_event_state"), &Value::Null);
        // Native failures with EX 0 inherit neither the imported Hard nor EX 290.
        let failed = "be97be171a98fe110e1cbcf4b1e22e3773b400cd26db4a78200c6d5289b5f465";
        let failures = lane(failed, "bmz_lr2oraja");
        assert!(!failures.is_empty());
        assert!(failures
            .iter()
            .all(|s| (s.clear_type, s.exscore, s.clear_count) == (Some(1), Some(0), Some(0))));
        assert_eq!(failures.last().unwrap().play_count, Some(4));
        assert!(lane(failed, "bmz_beatoraja").is_empty());
        // Every uploaded counter comes from the 89 local plays alone.
        assert_eq!(
            parsed
                .scores
                .iter()
                .map(|s| (score_lane(s), s.play_count.unwrap()))
                .collect::<BTreeMap<_, _>>()
                .values()
                .sum::<i64>(),
            89
        );
        assert_eq!(parsed.last_history_id, 7946);
        assert_eq!(parsed.player_uuid, "184a802aa2b7bf57e8edeadb44196813");
        let stats = parse_player_stats(&example("score.db"), Some(&example("library.db"))).unwrap();
        assert_eq!(stats.playcount, Some(89));
        assert_eq!(stats.clearcount, Some(33));
        assert_eq!(stats.playtime, Some(11820));
        assert_eq!(stats.judgments.as_ref().unwrap()["epg"], 47241);
        assert_eq!(stats.judgments.as_ref().unwrap()["lpg"], 34898);
        let again = parse_scores(&example("score.db"), None).unwrap();
        assert_eq!(
            parsed
                .scores
                .iter()
                .map(|s| &s.scorehash)
                .collect::<Vec<_>>(),
            again
                .scores
                .iter()
                .map(|s| &s.scorehash)
                .collect::<Vec<_>>()
        );
        assert!(parsed
            .incremental(
                parsed.last_history_id,
                parsed.last_course_id,
                time::OffsetDateTime::now_utc().unix_timestamp()
            )
            .is_empty());
    }

    #[test]
    #[ignore = "Exports local fixture data only when explicitly requested"]
    fn export_sample_payload() {
        let target = std::env::var("BMZ_EXPORT_PATH").expect("BMZ_EXPORT_PATH required");
        let parsed = parse_scores(&example("score.db"), Some(&example("library.db"))).unwrap();
        let stats = parse_player_stats(&example("score.db"), Some(&example("library.db"))).unwrap();
        let scores = parsed
            .scores
            .into_iter()
            .chain(parsed.courses)
            .collect::<Vec<_>>();
        std::fs::write(
            target,
            serde_json::to_vec(&serde_json::json!({"scores":scores,"player_stats":[stats]}))
                .unwrap(),
        )
        .unwrap();
        if let Ok(target) = std::env::var("BMZ_LIBRARY_EXPORT_PATH") {
            std::fs::write(
                target,
                serde_json::to_vec(
                    &json!({"items":parse_library(&example("library.db")).unwrap()}),
                )
                .unwrap(),
            )
            .unwrap();
        }
    }

    #[test]
    #[ignore = "Requires local example_playdata database fixtures"]
    fn example_course_imports_and_metadata_mapping() {
        // All six fixture courses are stage-less LR2 imports.
        assert!(parse_courses(&example("score.db"), None)
            .unwrap()
            .is_empty());
        let library = parse_library(&example("library.db")).unwrap();
        assert_eq!(library.len(), 46923);
        assert!(library
            .iter()
            .all(|s| s.bpm_min.is_none() && s.length.is_none() && s.client_type == "bmz"));
    }

    fn fixture() -> (PathBuf, Connection) {
        let path = std::env::temp_dir().join(format!("ojik-bmz-{}.db", uuid::Uuid::new_v4()));
        let conn = Connection::open(&path).unwrap();
        conn.execute_batch("CREATE TABLE player_info(id INTEGER, player_uuid TEXT);
            INSERT INTO player_info VALUES(1,'test-profile');
            CREATE TABLE score_history(id INTEGER PRIMARY KEY, chart_sha256 TEXT, rule_mode TEXT DEFAULT 'Lr2Oraja', ln_policy TEXT DEFAULT 'ForceLn', played_at INTEGER, clear_type TEXT, ex_score INTEGER, total_notes INTEGER DEFAULT 100, bp INTEGER DEFAULT 20, max_combo INTEGER DEFAULT 10, source_kind TEXT DEFAULT 'Local', double_option TEXT DEFAULT 'Off', normal_best_eligible INTEGER DEFAULT 1, replay_path TEXT DEFAULT 'replay', fast_pgreat INTEGER DEFAULT 0, slow_pgreat INTEGER DEFAULT 0, fast_poor INTEGER DEFAULT 0, fast_empty_poor INTEGER DEFAULT 0, course_score_id INTEGER);
            CREATE TABLE score_best(chart_sha256 TEXT, rule_mode TEXT DEFAULT 'Lr2Oraja', ln_policy TEXT DEFAULT 'ForceLn', double_option TEXT DEFAULT 'Off', played_at INTEGER, clear_type TEXT, play_count INTEGER, clear_count INTEGER, best_score_history_id INTEGER);
            CREATE TABLE score_unrecorded_plays(chart_sha256 TEXT, rule_mode TEXT DEFAULT 'Lr2Oraja', ln_policy TEXT DEFAULT 'ForceLn', double_option TEXT DEFAULT 'Off', played_at INTEGER);
            CREATE TABLE player_stats(id INTEGER, play_count INTEGER, clear_count INTEGER, playtime_seconds INTEGER, fast_pgreat INTEGER, fast_poor INTEGER, fast_empty_poor INTEGER);
            INSERT INTO player_stats VALUES(1,4,3,200,100,30,0);").unwrap();
        (path, conn)
    }

    fn add(conn: &Connection, id: i64, hash: &str, at: i64, clear: &str, ex: i64, source: &str) {
        conn.execute("INSERT INTO score_history(id,chart_sha256,played_at,clear_type,ex_score,source_kind) VALUES(?1,?2,?3,?4,?5,?6)", rusqlite::params![id, hash, at, clear, ex, source]).unwrap();
    }

    fn option<'a>(item: &'a ScoreItem, key: &str) -> &'a Value {
        &item.options.as_ref().unwrap()[key]
    }

    /// Everything a full synchronization would upload.
    fn payload(parsed: &ParsedScores) -> Value {
        json!([parsed.scores, parsed.courses])
    }

    #[test]
    fn import_only_lanes_are_never_synchronized_even_through_corrections() {
        let (path, conn) = fixture();
        let imported = "a".repeat(64);
        let downloaded = "b".repeat(64);
        let best_only = "c".repeat(64);
        add(&conn, 1, &imported, 86400, "Hard", 150, "Lr2");
        add(&conn, 2, &downloaded, 86400, "Hard", 150, "Local");
        conn.execute_batch(
            "UPDATE score_history SET replay_path='' WHERE id=2;
            CREATE TABLE score_history_sources(score_history_id INTEGER, source TEXT);
            INSERT INTO score_history_sources VALUES(2,'bmz_ir');",
        )
        .unwrap();
        for hash in [&imported, &downloaded, &best_only] {
            conn.execute("INSERT INTO score_best(chart_sha256,played_at,clear_type,play_count,clear_count) VALUES(?1,172800,'Max',9,9)", [hash]).unwrap();
        }
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert!(parsed.scores.is_empty());
        assert_eq!(
            parsed.last_history_id, 2,
            "Checkpoints pass skipped imports"
        );
        assert!(parsed.incremental(0, 0, 0).is_empty());
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn eligible_lane_excludes_imported_rows_from_the_native_play() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        add(&conn, 1, &hash, 86400, "Hard", 150, "Lr2");
        add(&conn, 2, &hash, 172800, "Failed", 50, "Local");
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.scores.len(), 1);
        let item = &parsed.scores[0];
        assert_eq!(
            (
                item.clear_type,
                item.exscore,
                item.play_count,
                item.clear_count
            ),
            (Some(1), Some(50), Some(1), Some(0))
        );
        assert_eq!(item.recorded_at, unix_to_rfc3339(172800));
        assert!(!item
            .options
            .as_ref()
            .unwrap()
            .as_object()
            .unwrap()
            .contains_key("bmz_evidence"));
        assert_eq!(option(item, "bmz_baseline"), &Value::Null);
        assert_eq!(option(item, "bmz_native_best")["exscore"], 50);
        assert_eq!(option(item, "bmz_event_state"), &Value::Null);
        assert_eq!(option(item, "source_kind"), "Local");
        assert_eq!(option(item, "imported_play_count"), &Value::Null);
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn later_imports_change_nothing_and_checkpoints_pass_them() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        add(&conn, 1, &hash, 86400, "Failed", 50, "Local");
        let before = parse_scores(path.to_str().unwrap(), None).unwrap();
        add(&conn, 2, &hash, 86500, "Hard", 150, "Lr2");
        add(&conn, 3, &hash, 259200, "ExHard", 170, "Beatoraja");
        let after = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(payload(&after), payload(&before));
        assert_eq!(after.last_history_id, 3);
        assert!(after.incremental(1, 0, 300000).is_empty());
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn backdated_first_play_enables_a_previously_import_only_lane() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        add(&conn, 1, &hash, 259200, "Hard", 150, "Lr2");
        let before = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert!(before.scores.is_empty());
        add(&conn, 2, &hash, 86400, "Easy", 90, "Local");
        let after = parse_scores(path.to_str().unwrap(), None).unwrap();
        let incremental = after.incremental(before.last_history_id, 0, 300000);
        assert_eq!(incremental.len(), 1);
        assert_eq!(incremental[0].scorehash, after.scores[0].scorehash);
        assert_eq!(incremental[0].exscore, Some(90));
        assert_eq!(incremental[0].clear_type, Some(3));
        assert_eq!(option(&incremental[0], "bmz_event_state"), &Value::Null);
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn eligibility_is_per_rule_and_unrecorded_plays_count_as_native() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        conn.execute("INSERT INTO score_history(id,chart_sha256,rule_mode,played_at,clear_type,ex_score,source_kind) VALUES(1,?1,'Beatoraja',86400,'Max',200,'Beatoraja'),(2,?1,'Lr2Oraja',86400,'Easy',80,'Local'),(3,?1,'Dx',259200,'Hard',150,'Lr2')", [&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.scores.len(), 1);
        assert_eq!(parsed.scores[0].client_type, "bmz_lr2oraja");
        assert_eq!(parsed.scores[0].exscore, Some(80));
        // An import-free clear-only bucket proves its aggregate is native.
        conn.execute("INSERT INTO score_unrecorded_plays(chart_sha256,rule_mode,ln_policy,played_at) VALUES(?1,'Dx','AutoLn',172800)", [&hash]).unwrap();
        conn.execute("INSERT INTO score_best(chart_sha256,rule_mode,ln_policy,played_at,clear_type,play_count,clear_count) VALUES(?1,'Dx','AutoLn',172800,'LightAssistEasy',1,1),(?1,'Dx','ForceLn',259200,'Hard',1,1)", [&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.scores.len(), 2);
        let dx = parsed
            .scores
            .iter()
            .find(|s| s.client_type == "bmz_lr2oraja_dx")
            .unwrap();
        assert_eq!(dx.recorded_at, unix_to_rfc3339(172800));
        assert_eq!(
            (dx.clear_type, dx.exscore, dx.play_count, dx.clear_count),
            (Some(2), None, Some(1), Some(1))
        );
        assert_eq!(option(dx, "bmz_native_best"), &Value::Null);
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn courses_need_stage_evidence_from_a_local_play() {
        let (path, conn) = fixture();
        conn.execute_batch("CREATE TABLE course_scores(id INTEGER PRIMARY KEY, played_at INTEGER, chart_sha256s_json TEXT, clear_type TEXT, ex_score INTEGER, max_ex_score INTEGER, bp INTEGER, max_combo INTEGER, rule_mode TEXT);
            CREATE TABLE course_score_charts(course_score_id INTEGER);").unwrap();
        let imported = json!(["a".repeat(64)]).to_string();
        let played = json!(["b".repeat(64)]).to_string();
        conn.execute("INSERT INTO course_scores VALUES(1,86400,?1,'Hard',150,200,5,80,'Lr2Oraja'),(2,86400,?1,'Failed',0,200,0,0,'Lr2Oraja'),(3,86400,?2,'Hard',150,200,5,80,'Lr2Oraja'),(4,172800,?2,'Failed',60,200,30,20,'Lr2Oraja'),(5,259200,?2,'ExHard',180,200,2,90,'Lr2Oraja')", [&imported, &played]).unwrap();
        // Attempt 4 has a local stage row; attempt 5 only links a downloaded stage.
        add(&conn, 1, &"b".repeat(64), 172800, "Failed", 60, "Local");
        add(
            &conn,
            2,
            &"b".repeat(64),
            259200,
            "ExHard",
            180,
            "Beatoraja",
        );
        conn.execute_batch(
            "UPDATE score_history SET course_score_id=4 WHERE id=1;
            UPDATE score_history SET course_score_id=5 WHERE id=2;
            INSERT INTO course_score_charts VALUES(4),(5);",
        )
        .unwrap();
        let courses = parse_courses(path.to_str().unwrap(), None).unwrap();
        assert_eq!(courses.len(), 1);
        let course = &courses[0];
        assert_eq!(
            course.fumen_hash_others.as_deref(),
            Some("b".repeat(64).as_str())
        );
        assert_eq!(course.recorded_at, unix_to_rfc3339(172800));
        assert_eq!(
            (
                course.clear_type,
                course.exscore,
                course.play_count,
                course.clear_count
            ),
            (Some(1), Some(60), Some(1), Some(0))
        );
        assert_eq!((course.min_bp, course.max_combo), (Some(30), Some(20)));
        assert_eq!(option(course, "bmz_baseline"), &Value::Null);
        assert_eq!(option(course, "bmz_native_best")["exscore"], 60);
        assert_eq!(option(course, "bmz_event_state"), &Value::Null);
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    #[ignore = "Requires local example_playdata database fixtures"]
    fn library_hashes_are_resolved_for_synchronized_charts() {
        let parsed = parse_scores(&example("score.db"), Some(&example("library.db"))).unwrap();
        assert!(parsed.scores.iter().all(|s| s.fumen_md5.is_some()));
    }

    #[test]
    fn same_day_play_extends_its_segment_without_changing_identity() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        add(&conn, 1, &hash, 345600, "Failed", 50, "Local");
        let first = parse_scores(path.to_str().unwrap(), None).unwrap();
        // An import between two same-day plays does not split them.
        add(&conn, 2, &hash, 345650, "Hard", 150, "Lr2");
        add(&conn, 3, &hash, 345700, "Normal", 95, "Local");
        let extended = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(extended.scores.len(), 1);
        assert_eq!(extended.scores[0].scorehash, first.scores[0].scorehash);
        assert_eq!(
            (extended.scores[0].exscore, extended.scores[0].play_count),
            (Some(95), Some(2))
        );
        assert_eq!(option(&extended.scores[0], "bmz_revision"), &json!([3, 2]));
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn parsing_equals_a_source_without_its_imported_rows() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        add(&conn, 1, &hash, 86400, "Failed", 50, "Local");
        add(&conn, 2, &hash, 86500, "Hard", 200, "Lr2");
        add(&conn, 3, &hash, 86600, "Easy", 60, "Local");
        add(&conn, 4, &hash, 432000, "Failed", 70, "Local");
        let before = parse_scores(path.to_str().unwrap(), None).unwrap();
        // Backdated native and imported records arrive after the checkpoint.
        add(&conn, 5, &hash, 259200, "Normal", 90, "Local");
        add(&conn, 6, &hash, 259100, "Max", 200, "Beatoraja");
        let mixed = parse_scores(path.to_str().unwrap(), None).unwrap();
        let incremental = mixed.incremental(before.last_history_id, 0, 500000);
        // The preceding play, the backdated play and every later one are resent.
        assert_eq!(
            serde_json::to_value(&incremental).unwrap(),
            serde_json::to_value(&mixed.scores).unwrap()
        );
        assert_eq!(
            payload(&mixed),
            payload(&parse_scores(path.to_str().unwrap(), None).unwrap())
        );
        conn.execute("DELETE FROM score_history WHERE source_kind <> 'Local'", [])
            .unwrap();
        let native = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(payload(&mixed), payload(&native));
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn aggregate_correction_is_never_part_of_the_last_play() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        add(&conn, 1, &hash, 86400, "Failed", 50, "Local");
        conn.execute("INSERT INTO score_best(chart_sha256,played_at,clear_type,play_count,clear_count) VALUES(?1,172800,'Hard',1,0)", [&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.scores.len(), 1);
        let item = &parsed.scores[0];
        assert_eq!(item.clear_type, Some(5));
        assert_eq!(item.recorded_at, unix_to_rfc3339(86400));
        assert_eq!(option(item, "bmz_event_state")["clear_type"], 1);
        assert_eq!(option(item, "bmz_native_best")["clear_type"], 1);
        assert_eq!(option(item, "bmz_state_history")[0]["at"], 172800);
        assert_eq!(option(item, "bmz_state_history")[0]["clear_type"], 5);
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn mixed_buckets_never_apply_their_aggregate() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        add(&conn, 1, &hash, 86400, "Failed", 0, "Local");
        add(&conn, 2, &hash, 86300, "Hard", 290, "Lr2");
        // A native representative row does not prove lamp or counters native.
        conn.execute("INSERT INTO score_best(chart_sha256,played_at,clear_type,play_count,clear_count,best_score_history_id) VALUES(?1,86400,'Hard',5,1,1)", [&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.scores.len(), 1);
        let item = &parsed.scores[0];
        assert_eq!(
            (
                item.clear_type,
                item.exscore,
                item.play_count,
                item.clear_count
            ),
            (Some(1), Some(0), Some(1), Some(0))
        );
        assert_eq!(option(item, "bmz_event_state"), &Value::Null);
        // An IR download taints a bucket like any other import.
        conn.execute_batch(
            "UPDATE score_history SET source_kind='Local', replay_path='' WHERE id=2;
            CREATE TABLE score_history_sources(score_history_id INTEGER, source TEXT);
            INSERT INTO score_history_sources VALUES(2,'bmz_ir');",
        )
        .unwrap();
        let downloaded = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(payload(&downloaded), payload(&parsed));
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn import_free_bucket_keeps_its_aggregate_beside_a_mixed_one() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        add(&conn, 1, &hash, 86400, "Failed", 50, "Local");
        add(&conn, 2, &hash, 86500, "Failed", 40, "Local");
        add(&conn, 3, &hash, 86600, "Max", 200, "Lr2");
        conn.execute(
            "UPDATE score_history SET ln_policy='AutoLn' WHERE id > 1",
            [],
        )
        .unwrap();
        conn.execute("INSERT INTO score_best(chart_sha256,ln_policy,played_at,clear_type,play_count,clear_count) VALUES(?1,'ForceLn',86400,'Hard',3,2),(?1,'AutoLn',86600,'Max',9,9)", [&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.scores.len(), 1);
        let item = &parsed.scores[0];
        // Three plays from the proven bucket plus the other bucket's local row.
        assert_eq!(
            (
                item.clear_type,
                item.exscore,
                item.play_count,
                item.clear_count
            ),
            (Some(5), Some(50), Some(4), Some(2))
        );
        assert_eq!(option(item, "bmz_event_state")["clear_type"], 1);
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn mixed_bucket_clear_only_play_survives_without_a_lamp() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        add(&conn, 1, &hash, 86400, "Hard", 150, "Lr2");
        let before = parse_scores(path.to_str().unwrap(), None).unwrap();
        conn.execute(
            "INSERT INTO score_unrecorded_plays(chart_sha256,played_at) VALUES(?1,172800)",
            [&hash],
        )
        .unwrap();
        conn.execute("INSERT INTO score_best(chart_sha256,played_at,clear_type,play_count,clear_count) VALUES(?1,172800,'Hard',2,2)", [&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.scores.len(), 1);
        let item = &parsed.scores[0];
        assert_eq!(
            (item.clear_type, item.exscore, item.min_bp, item.max_combo),
            (None, None, None, None)
        );
        assert_eq!((item.play_count, item.clear_count), (Some(1), Some(0)));
        assert_eq!(item.recorded_at, unix_to_rfc3339(172800));
        assert_eq!(option(item, "bmz_baseline"), &Value::Null);
        assert_eq!(option(item, "bmz_native_best"), &Value::Null);
        assert_eq!(option(item, "bmz_event_state"), &Value::Null);
        assert_eq!(
            parsed.incremental(before.last_history_id, 0, 100000).len(),
            1
        );
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn excluded_buckets_still_count_their_clear_only_plays() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        add(&conn, 1, &hash, 86400, "Failed", 50, "Local");
        add(&conn, 2, &hash, 86500, "Hard", 200, "Lr2");
        conn.execute("UPDATE score_history SET ln_policy='AutoLn'", [])
            .unwrap();
        conn.execute("INSERT INTO score_unrecorded_plays(chart_sha256,ln_policy,played_at) VALUES(?1,'AutoLn',172800),(?1,'ForceLn',172700)", [&hash]).unwrap();
        // Without any proven aggregate: one local row and two clear-only buckets.
        conn.execute("INSERT INTO score_history(id,chart_sha256,ln_policy,played_at,clear_type,ex_score,source_kind) VALUES(3,?1,'ForceLn',86300,'Hard',200,'Lr2')", [&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.scores.last().unwrap().play_count, Some(3));
        // A proven aggregate of three adds the other bucket's two known plays once.
        conn.execute("DELETE FROM score_history WHERE id=3", [])
            .unwrap();
        conn.execute("INSERT INTO score_best(chart_sha256,ln_policy,played_at,clear_type,play_count,clear_count) VALUES(?1,'ForceLn',172700,'LightAssistEasy',3,2),(?1,'AutoLn',172800,'Hard',9,9)", [&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        let last = parsed.scores.last().unwrap();
        assert_eq!(
            (last.play_count, last.clear_count, last.clear_type),
            (Some(5), Some(2), Some(2))
        );
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn aggregate_naming_an_unknown_representative_is_not_proven() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        add(&conn, 1, &hash, 86400, "Failed", 50, "Local");
        conn.execute("INSERT INTO score_best(chart_sha256,played_at,clear_type,play_count,clear_count,best_score_history_id) VALUES(?1,86400,'Hard',4,2,99)", [&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(
            (parsed.scores[0].clear_type, parsed.scores[0].play_count),
            (Some(1), Some(1))
        );
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn backdated_clear_only_split_advances_the_source_revision() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        add(&conn, 1, &hash, 86400, "Failed", 100, "Local");
        add(&conn, 2, &hash, 86600, "Hard", 200, "Local");
        let grouped = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(grouped.scores.len(), 1);
        assert_eq!(option(&grouped.scores[0], "bmz_revision"), &json!([2, 2]));
        conn.execute(
            "INSERT INTO score_unrecorded_plays(chart_sha256,played_at) VALUES(?1,86500)",
            [&hash],
        )
        .unwrap();
        let split = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(split.scores.len(), 3);
        assert_eq!(split.scores[0].scorehash, grouped.scores[0].scorehash);
        assert!(split.scores[0].play_count < grouped.scores[0].play_count);
        assert!(split
            .scores
            .iter()
            .all(|s| option(s, "bmz_revision") == &json!([2, 3])));
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn only_local_replays_are_uploaded_and_counted() {
        let (path, conn) = fixture();
        let hash = "a".repeat(64);
        conn.execute_batch("CREATE TABLE score_history_sources(score_history_id INTEGER, source TEXT); INSERT INTO score_history_sources VALUES(2,'bmz_ir'),(3,'bmz_ir');").unwrap();
        conn.execute("INSERT INTO score_history(id,chart_sha256,played_at,clear_type,ex_score,source_kind,replay_path) VALUES(1,?1,86400,'Hard',180,'Lr2',''),(2,?1,172800,'Failed',100,'Local','replay'),(3,?1,259200,'Hard',150,'Local',''),(4,?1,345600,'Hard',160,'Beatoraja',''),(5,?1,345601,'Failed',110,'Local','replay')", [&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.scores.len(), 2);
        for (item, (plays, ex)) in parsed.scores.iter().zip([(1, 100), (2, 110)]) {
            assert_eq!(item.play_count, Some(plays));
            assert_eq!((item.exscore, item.clear_type), (Some(ex), Some(1)));
            assert_eq!(option(item, "bmz_import_only"), false);
            assert_eq!(option(item, "source_kind"), "Local");
            assert_eq!(option(item, "source_kinds"), &json!(["Local"]));
        }
        assert_eq!(option(&parsed.scores[1], "bmz_baseline")["exscore"], 100);
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn same_day_plays_keep_order_and_baselines_across_imports() {
        let (path, conn) = fixture();
        let hash = "f".repeat(64);
        conn.execute("INSERT INTO score_history(id,chart_sha256,played_at,clear_type,ex_score,source_kind) VALUES(1,?1,86400,'Normal',100,'Local'),(2,?1,172800,'Hard',110,'Lr2'),(3,?1,172800,'Failed',100,'Local'),(4,?1,259200,'Normal',120,'Local'),(5,?1,259201,'Hard',150,'Beatoraja'),(6,?1,259202,'Failed',100,'Local')", [&hash]).unwrap();
        conn.execute("INSERT INTO score_best(chart_sha256,played_at,clear_type,play_count,clear_count) VALUES(?1,259201,'Hard',6,4)", [&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        let items = &parsed.scores;
        assert_eq!(items.len(), 3);
        let collect =
            |f: &dyn Fn(&ScoreItem) -> Option<i64>| items.iter().map(f).collect::<Vec<_>>();
        assert_eq!(collect(&|s| s.exscore), [Some(100), Some(100), Some(120)]);
        assert_eq!(collect(&|s| s.play_count), [Some(1), Some(2), Some(4)]);
        assert_eq!(collect(&|s| s.clear_type), [Some(4), Some(4), Some(4)]);
        assert_eq!(
            collect(&|s| option(s, "bmz_event_order").as_i64()),
            [Some(2), Some(6), Some(12)]
        );
        assert_eq!(
            collect(&|s| option(s, "bmz_baseline")["exscore"].as_i64()),
            [None, Some(100), Some(100)]
        );
        assert_eq!(option(&items[1], "bmz_native_best")["clear_type"], 1);
        assert_eq!(option(&items[1], "bmz_native_best")["exscore"], 100);
        assert_eq!(option(&items[1], "bmz_native_best")["notes"], 100);
        assert_eq!(parsed.incremental(1, 0, 300000).len(), 3);
        assert!(items
            .iter()
            .all(|s| option(s, "bmz_event_state") == &Value::Null));
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn clear_only_play_after_an_import_starts_from_the_native_state() {
        let (path, conn) = fixture();
        let hash = "e".repeat(64);
        conn.execute("INSERT INTO score_history(id,chart_sha256,played_at,clear_type,ex_score,source_kind) VALUES(1,?1,86400,'Normal',100,'Local'),(2,?1,86401,'Hard',110,'Lr2')", [&hash]).unwrap();
        conn.execute(
            "INSERT INTO score_unrecorded_plays(chart_sha256,played_at) VALUES(?1,86401)",
            [&hash],
        )
        .unwrap();
        conn.execute("INSERT INTO score_best(chart_sha256,played_at,clear_type,play_count,clear_count) VALUES(?1,86401,'Hard',3,3)", [&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.scores.len(), 2);
        let clear_only = &parsed.scores[1];
        // The recorded time proves one more play, but no lamp.
        assert_eq!(
            (
                clear_only.clear_type,
                clear_only.exscore,
                clear_only.play_count,
                clear_only.clear_count
            ),
            (Some(4), Some(100), Some(2), Some(1))
        );
        assert_eq!(clear_only.recorded_at, unix_to_rfc3339(86401));
        assert_eq!(option(clear_only, "bmz_baseline")["clear_type"], 4);
        assert_eq!(option(clear_only, "bmz_native_best"), &Value::Null);
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn best_corrections_require_native_evidence_for_activity() {
        let (path, conn) = fixture();
        let hash = "b".repeat(64);
        conn.execute("INSERT INTO score_best(chart_sha256,played_at,clear_type,play_count,clear_count) VALUES(?1,86400,'Hard',1,1)", [&hash]).unwrap();
        assert!(parse_scores(path.to_str().unwrap(), None)
            .unwrap()
            .scores
            .is_empty());
        conn.execute("INSERT INTO score_history(id,chart_sha256,played_at,clear_type,ex_score,source_kind) VALUES(1,?1,86400,'Hard',180,'Lr2')", [&hash]).unwrap();
        assert!(parse_scores(path.to_str().unwrap(), None)
            .unwrap()
            .scores
            .is_empty());
        conn.execute(
            "INSERT INTO score_unrecorded_plays(chart_sha256,played_at) VALUES(?1,172800)",
            [&hash],
        )
        .unwrap();
        // A mixed bucket keeps the proven play but cannot show its lamp.
        let mixed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(mixed.scores.len(), 1);
        assert_eq!(
            (
                mixed.scores[0].clear_type,
                mixed.scores[0].exscore,
                mixed.scores[0].play_count
            ),
            (None, None, Some(1))
        );
        conn.execute("DELETE FROM score_history", []).unwrap();
        let clear_only = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(clear_only.scores.len(), 1);
        let item = &clear_only.scores[0];
        assert_eq!(
            (item.clear_type, item.exscore, item.play_count),
            (Some(5), None, Some(1))
        );
        assert_eq!(option(item, "source_kinds"), &json!(["Local"]));
        assert_eq!(option(item, "bmz_baseline"), &Value::Null);
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn battle_and_ineligible_scores_cannot_inflate_normal_best() {
        let (path, conn) = fixture();
        let hash = "b".repeat(64);
        conn.execute("INSERT INTO score_history(id,chart_sha256,played_at,clear_type,ex_score,fast_pgreat,double_option,normal_best_eligible) VALUES(1,?1,86400,'Easy',100,50,'Off',1),(2,?1,172800,'Hard',4000,2000,'Battle',1),(3,?1,259200,'Max',5000,2500,'Battle',0)",[&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        let last = parsed.scores.last().unwrap();
        assert_eq!(last.clear_type, Some(5));
        assert_eq!(last.exscore, Some(100));
        assert_eq!(last.notes, Some(100));
        assert_eq!(last.judgments.as_ref().unwrap()["epg"], 50);
        assert_eq!(
            last.options.as_ref().unwrap()["battle_best"]["Battle"]["ex_score"],
            4000
        );
        assert_eq!(
            last.options.as_ref().unwrap()["battle_best"]["Battle"]["play_count"],
            2
        );
        conn.execute("DELETE FROM score_history WHERE id=1", [])
            .unwrap();
        let battle_only = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert!(battle_only
            .scores
            .iter()
            .all(|s| s.judgments.is_none() && s.notes.is_none() && s.exscore.is_none()));
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn clear_only_play_adds_snapshot_and_incremental_lane() {
        let (path, conn) = fixture();
        let hash = "c".repeat(64);
        conn.execute("INSERT INTO score_history(id,chart_sha256,played_at,clear_type,ex_score,fast_pgreat) VALUES(1,?1,86400,'Failed',100,50)",[&hash]).unwrap();
        conn.execute("INSERT INTO score_best(chart_sha256,played_at,clear_type,play_count,clear_count) VALUES(?1,86400,'LightAssistEasy',3,2)",[&hash]).unwrap();
        conn.execute(
            "INSERT INTO score_unrecorded_plays(chart_sha256,played_at) VALUES(?1,259200)",
            [&hash],
        )
        .unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.scores.len(), 2);
        let last = parsed.scores.last().unwrap();
        assert_eq!(last.play_count, Some(3));
        assert_eq!(last.clear_type, Some(2));
        assert_eq!(last.exscore, Some(100));
        assert_eq!(option(last, "bmz_event_state")["clear_type"], 1);
        assert_eq!(option(last, "bmz_event_state")["play_count"], 3);
        // The preceding play is resent because its state history may change.
        assert_eq!(parsed.incremental(1, 0, 172800).len(), 2);
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn clear_only_play_in_checkpoint_second_is_not_lost_by_quick_sync() {
        let (path, conn) = fixture();
        let hash = "c".repeat(64);
        conn.execute("INSERT INTO score_history(id,chart_sha256,played_at,clear_type,ex_score,fast_pgreat) VALUES(1,?1,90,'Failed',100,50)", [&hash]).unwrap();
        conn.execute("INSERT INTO score_best(chart_sha256,played_at,clear_type,play_count,clear_count) VALUES(?1,90,'Failed',1,0)", [&hash]).unwrap();
        // A clear-only play lands after this read, within checkpoint second 100.
        let before = parse_scores(path.to_str().unwrap(), None).unwrap();
        conn.execute(
            "UPDATE score_best SET clear_type='LightAssistEasy',play_count=2,clear_count=1",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO score_unrecorded_plays(chart_sha256,played_at) VALUES(?1,100)",
            [&hash],
        )
        .unwrap();
        let after = parse_scores(path.to_str().unwrap(), None).unwrap();
        let changed = after.incremental(before.last_history_id, before.last_course_id, 100);
        assert_eq!(
            changed.len(),
            2,
            "Clear-only changes in the checkpoint second must be resent"
        );
        assert_eq!(changed[0].scorehash, before.scores[0].scorehash);
        assert_eq!(changed[1].clear_type, Some(2));
        assert_eq!(changed[1].play_count, Some(2));
        assert_ne!(changed[1].scorehash, before.scores[0].scorehash);
        assert_eq!(
            changed[1].scorehash,
            after.incremental(1, 0, 100)[1].scorehash,
            "Conservative overlap must retain deterministic hashes for server deduplication"
        );
        assert!(
            after.incremental(1, 0, 101).is_empty(),
            "Only the checkpoint second overlaps; history IDs remain strict"
        );
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn ir_source_on_local_replay_keeps_native_stats_and_download_is_subtracted() {
        let (path, conn) = fixture();
        let hash = "d".repeat(64);
        conn.execute_batch("CREATE TABLE score_history_sources(score_history_id INTEGER, source TEXT); INSERT INTO score_history_sources VALUES(1,'bmz_ir'),(2,'bmz_ir');").unwrap();
        conn.execute("INSERT INTO score_history(id,chart_sha256,played_at,clear_type,ex_score,fast_pgreat,replay_path,fast_poor,fast_empty_poor) VALUES(1,?1,86400,'Normal',100,50,'replay',0,0),(2,?1,172800,'Hard',100,50,'',0,30)",[&hash]).unwrap();
        let stats = parse_player_stats(path.to_str().unwrap(), None).unwrap();
        assert_eq!(stats.playcount, Some(3));
        assert_eq!(stats.clearcount, Some(2));
        let values = stats.judgments.unwrap();
        assert_eq!(values["epg"], 50);
        assert_eq!(values["epr"], 0);
        assert_eq!(values["ems"], 0);
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn active_profile_paths_and_library_inference_are_platform_native() {
        let root = std::env::temp_dir().join(format!("ojik-bmz-paths-{}", uuid::Uuid::new_v4()));
        for profile in ["first", "active"] {
            std::fs::create_dir_all(root.join("profiles").join(profile)).unwrap();
            std::fs::write(root.join("profiles").join(profile).join("score.db"), b"").unwrap();
        }
        std::fs::write(root.join("library.db"), b"").unwrap();
        assert!(paths_from_data_dir(&root).score_db_path.is_none());
        std::fs::write(root.join("config.toml"), "active_profile = 'active'\n").unwrap();
        let paths = paths_from_data_dir(&root);
        assert_eq!(
            paths.score_db_path.as_deref(),
            root.join("profiles/active/score.db").to_str()
        );
        assert_eq!(
            inferred_library_path(paths.score_db_path.as_deref().unwrap()),
            paths.library_db_path
        );
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn rule_modes_stay_separate_and_invalid_timestamps_are_not_uploaded() {
        let (path, conn) = fixture();
        let hash = "e".repeat(64);
        conn.execute("INSERT INTO score_history(id,chart_sha256,rule_mode,played_at,clear_type,ex_score) VALUES(1,?1,'Lr2Oraja',86400,'Hard',100),(2,?1,'Beatoraja',86400,'Normal',90),(3,?1,'Dx',86400,'Easy',80),(4,?1,'Dx',0,'Max',200),(5,?1,'Dx',9223372036854775807,'Max',200)",[&hash]).unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.scores.len(), 3);
        let values = parsed
            .scores
            .iter()
            .map(|s| (s.client_type.as_str(), s.exscore.unwrap()))
            .collect::<BTreeMap<_, _>>();
        assert_eq!(values["bmz_lr2oraja"], 100);
        assert_eq!(values["bmz_beatoraja"], 90);
        assert_eq!(values["bmz_lr2oraja_dx"], 80);
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn stage_less_assist_course_keeps_lamp_and_counts_without_numeric_bests() {
        let (path, conn) = fixture();
        conn.execute_batch("CREATE TABLE course_scores(id INTEGER PRIMARY KEY, played_at INTEGER, chart_sha256s_json TEXT, clear_type TEXT, ex_score INTEGER, max_ex_score INTEGER, bp INTEGER, max_combo INTEGER, rule_mode TEXT);").unwrap();
        let charts = json!(["a".repeat(64), "b".repeat(64)]).to_string();
        conn.execute("INSERT INTO course_scores VALUES(1,86400,?1,'AssistEasy',0,0,0,0,'Beatoraja'),(2,172800,?1,'LightAssistEasy',0,0,0,0,'Beatoraja')",[&charts]).unwrap();
        let courses = parse_courses(path.to_str().unwrap(), None).unwrap();
        assert_eq!(courses.len(), 2);
        assert_eq!(courses[1].clear_type, Some(2));
        assert_eq!(courses[1].play_count, Some(2));
        assert_eq!(courses[1].clear_count, Some(2));
        assert!(courses.iter().all(|s| s.exscore.is_none()
            && s.notes.is_none()
            && s.min_bp.is_none()
            && s.max_combo.is_none()
            && s.judgments.is_none()));
        assert!(courses
            .iter()
            .all(|s| s.options.as_ref().unwrap()["bmz_import_only"] == false));
        conn.execute(
            "INSERT INTO course_scores VALUES(3,259200,?1,'Hard',100,400,12,80,'Beatoraja')",
            [&charts],
        )
        .unwrap();
        // A stage-less positive score is an import; stage evidence makes it local.
        assert_eq!(
            parse_courses(path.to_str().unwrap(), None).unwrap().len(),
            2
        );
        conn.execute_batch(
            "CREATE TABLE course_score_charts(course_score_id INTEGER);
            INSERT INTO course_score_charts VALUES(3);",
        )
        .unwrap();
        let courses = parse_courses(path.to_str().unwrap(), None).unwrap();
        assert_eq!(courses[2].exscore, Some(100));
        assert_eq!(courses[2].min_bp, Some(12));
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn imported_course_attempts_and_stages_never_accumulate() {
        let (path, conn) = fixture();
        conn.execute_batch("CREATE TABLE course_scores(id INTEGER PRIMARY KEY, played_at INTEGER, chart_sha256s_json TEXT, clear_type TEXT, ex_score INTEGER, max_ex_score INTEGER, bp INTEGER, max_combo INTEGER, rule_mode TEXT);
            CREATE TABLE course_score_charts(course_score_id INTEGER);
            INSERT INTO course_score_charts VALUES(2);").unwrap();
        let charts = json!(["a".repeat(64)]).to_string();
        conn.execute("INSERT INTO course_scores VALUES(1,86400,?1,'Hard',180,200,5,80,'Lr2Oraja'),(2,172800,?1,'Failed',100,200,10,50,'Lr2Oraja'),(3,172801,?1,'Hard',160,200,7,70,'Lr2Oraja')", [&charts]).unwrap();
        add(&conn, 1, &"a".repeat(64), 172800, "Failed", 100, "Local");
        conn.execute_batch("UPDATE score_history SET course_score_id=2, fast_pgreat=ex_score/2;")
            .unwrap();
        // Attempts with an imported stage, alone or beside a local one, are not proven local.
        conn.execute("INSERT INTO course_scores VALUES(4,259200,?1,'AssistEasy',0,200,0,0,'Lr2Oraja'),(5,345600,?1,'ExHard',190,200,1,99,'Lr2Oraja')", [&charts]).unwrap();
        add(&conn, 2, &"a".repeat(64), 259200, "AssistEasy", 0, "Lr2");
        add(&conn, 3, &"a".repeat(64), 345600, "ExHard", 190, "Local");
        add(
            &conn,
            4,
            &"a".repeat(64),
            345600,
            "ExHard",
            190,
            "Beatoraja",
        );
        conn.execute_batch(
            "UPDATE score_history SET course_score_id=4 WHERE id=2;
            UPDATE score_history SET course_score_id=5 WHERE id IN (3,4);",
        )
        .unwrap();
        let parsed = parse_scores(path.to_str().unwrap(), None).unwrap();
        assert_eq!(parsed.courses.len(), 1);
        let course = &parsed.courses[0];
        assert_eq!(course.recorded_at, unix_to_rfc3339(172800));
        assert_eq!(option(course, "source_kind"), "Local");
        assert_eq!(option(course, "source_kinds"), &json!(["Local"]));
        assert_eq!(
            (
                course.clear_type,
                course.exscore,
                course.play_count,
                course.min_bp
            ),
            (Some(1), Some(100), Some(1), Some(10))
        );
        assert_eq!(course.judgments.as_ref().unwrap()["epg"], 50);
        assert_eq!(option(course, "bmz_baseline"), &Value::Null);
        assert_eq!(option(course, "bmz_event_state"), &Value::Null);
        assert_eq!(parsed.last_course_id, 5);
        assert!(parsed.incremental(4, 2, 500000).is_empty());
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn library_corrects_cn_hcn_counts_and_excludes_unreliable_fields() {
        let path =
            std::env::temp_dir().join(format!("ojik-bmz-library-{}.db", uuid::Uuid::new_v4()));
        let conn = Connection::open(&path).unwrap();
        conn.execute_batch("CREATE TABLE charts(id INTEGER PRIMARY KEY, sha256 TEXT, md5 TEXT, title TEXT, subtitle TEXT, artist TEXT, subartist TEXT, total_notes INTEGER, defined_cn_pairs INTEGER, defined_hcn_pairs INTEGER, mode TEXT, initial_bpm REAL, max_bpm REAL, min_bpm REAL, gauge_total REAL, length_ms INTEGER);
            CREATE TABLE chart_analysis(chart_id INTEGER, normal_notes INTEGER, long_notes INTEGER, scratch_notes INTEGER, long_scratch_notes INTEGER, main_bpm REAL);").unwrap();
        conn.execute("INSERT INTO charts VALUES(1,?1,?2,'Title','[A]','Artist','',1000,40,20,'14K',150,NULL,20,249.6,80000),(2,?1,?2,'Title','[A]','Artist','',1000,40,20,'14K',150,NULL,20,249.6,80000)", [&"f".repeat(64),&"a".repeat(32)]).unwrap();
        conn.execute_batch("INSERT INTO chart_analysis VALUES(1,800,100,80,20,160)")
            .unwrap();
        let library = parse_library(path.to_str().unwrap()).unwrap();
        assert_eq!(library.len(), 1);
        let item = &library[0];
        assert_eq!(item.notes_total, Some(1060));
        assert_eq!(item.notes_n, Some(720));
        assert_eq!(item.notes_ln, Some(80));
        assert_eq!(item.notes_s, Some(80));
        assert_eq!(item.notes_ls, Some(20));
        assert_eq!(item.keymode, Some(14));
        assert_eq!(item.bpm_max, Some(150.0));
        assert_eq!(item.bpm_main, Some(160.0));
        assert_eq!(item.total, Some(250));
        assert!(item.bpm_min.is_none() && item.length.is_none());
        drop(conn);
        std::fs::remove_file(path).unwrap();
    }
}

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::path::{Path, PathBuf};

use anyhow::{anyhow, Context};
use rusqlite::{Connection, Row};
use serde::Serialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::domain::fumen_detail::FumenDetailItem;
use crate::domain::lr2::{
    get_columns, get_f64, get_i64, get_string, join_text, open_readonly, table_exists,
    unix_to_rfc3339,
};
use crate::domain::sync_api::{PlayerStats, ScoreItem, SongHash};

const JUDGMENTS: [(&str, &str); 12] = [
    ("epg", "fast_pgreat"),
    ("lpg", "slow_pgreat"),
    ("egr", "fast_great"),
    ("lgr", "slow_great"),
    ("egd", "fast_good"),
    ("lgd", "slow_good"),
    ("ebd", "fast_bad"),
    ("lbd", "slow_bad"),
    ("epr", "fast_poor"),
    ("lpr", "slow_poor"),
    ("ems", "fast_empty_poor"),
    ("lms", "slow_empty_poor"),
];
type Lane = (String, String);

/// A parsed profile plus the immutable high-water marks from that read.
pub struct ParsedScores {
    pub scores: Vec<ScoreItem>,
    pub courses: Vec<ScoreItem>,
    pub player_uuid: String,
    pub last_history_id: i64,
    pub last_course_id: i64,
    history_changes: Vec<(i64, Lane, i64)>,
    course_changes: Vec<(i64, Lane, i64)>,
    unrecorded_changes: Vec<(Lane, i64)>,
}

impl ParsedScores {
    /// Return every snapshot on or after the earliest changed date in each lane.
    ///
    /// A changed lane always resends its latest play, whose accepted state also
    /// carries any proven aggregate correction. Imported records are no changes.
    pub fn incremental(&self, history_id: i64, course_id: i64, synced_at: i64) -> Vec<ScoreItem> {
        let mut changed: HashMap<Lane, i64> = HashMap::new();
        for (_, lane, at) in self
            .history_changes
            .iter()
            .filter(|(id, _, _)| *id > history_id)
            .chain(
                self.course_changes
                    .iter()
                    .filter(|(id, _, _)| *id > course_id),
            )
        {
            changed
                .entry(lane.clone())
                .and_modify(|day| *day = (*day).min(at / 86400))
                .or_insert(at / 86400);
        }
        for (lane, at) in self
            .unrecorded_changes
            .iter()
            // SQLite timestamps are whole seconds. Include the checkpoint second
            // to catch clear-only plays committed after the preceding read;
            // deterministic score hashes deduplicate unchanged overlapping rows.
            .filter(|(_, at)| *at >= synced_at)
        {
            changed
                .entry(lane.clone())
                .and_modify(|day| *day = (*day).min(at / 86400))
                .or_insert(at / 86400);
        }
        let all = self.scores.iter().chain(&self.courses).collect::<Vec<_>>();
        // Snapshots of one lane are contiguous and chronological.
        let mut latest = HashMap::new();
        let mut preceding = HashMap::new();
        for (index, score) in all.iter().enumerate() {
            let lane = score_lane(score);
            if changed
                .get(&lane)
                .is_some_and(|earliest| snapshot_day(score).is_some_and(|day| day < *earliest))
            {
                preceding.insert(lane.clone(), index);
            }
            latest.insert(lane, index);
        }
        all.into_iter()
            .enumerate()
            .filter(|(index, score)| {
                let lane = score_lane(score);
                changed.get(&lane).is_some_and(|earliest| {
                    latest.get(&lane) == Some(index)
                        || preceding.get(&lane) == Some(index)
                        || snapshot_day(score).is_some_and(|day| day >= *earliest)
                })
            })
            .map(|(_, score)| score.clone())
            .collect()
    }
}

fn snapshot_day(score: &ScoreItem) -> Option<i64> {
    let value = score.recorded_at.as_deref()?;
    time::OffsetDateTime::parse(value, &time::format_description::well_known::Rfc3339)
        .ok()
        .map(|dt| dt.unix_timestamp() / 86400)
}

fn score_lane(score: &ScoreItem) -> Lane {
    (
        score
            .fumen_sha256
            .clone()
            .or_else(|| score.fumen_hash_others.clone())
            .unwrap_or_default(),
        score.client_type.clone(),
    )
}

#[derive(Clone)]
struct History {
    id: i64,
    hash: String,
    client: String,
    at: i64,
    clear: i64,
    raw_clear: String,
    ex: i64,
    notes: i64,
    bp: i64,
    combo: i64,
    judgments: Value,
    options: Value,
    eligible: bool,
    numeric_eligible: bool,
    imported: bool,
    battle: Option<String>,
    course: Option<i64>,
    ir_download: bool,
}

fn number(row: &Row<'_>, key: &str) -> i64 {
    get_i64(row, Some(key)).unwrap_or(0)
}
fn text(row: &Row<'_>, key: &str, fallback: &str) -> String {
    get_string(row, key).unwrap_or_else(|| fallback.to_string())
}
fn judgments(row: &Row<'_>) -> Value {
    Value::Object(
        JUDGMENTS
            .iter()
            .map(|(key, col)| (key.to_string(), json!(number(row, col))))
            .collect(),
    )
}
fn valid_hash(value: &str, len: usize) -> Option<String> {
    let value = value.trim();
    (value.len() == len && value.bytes().all(|v| v.is_ascii_hexdigit()))
        .then(|| value.to_ascii_lowercase())
}
fn rule_client(rule: &str) -> String {
    match rule {
        "Lr2Oraja" => "bmz_lr2oraja",
        "Dx" => "bmz_lr2oraja_dx",
        _ => "bmz_beatoraja",
    }
    .to_string()
}
fn clear_type(raw: &str) -> i64 {
    match raw {
        "Failed" | "AssistEasy" => 1,
        "LightAssistEasy" => 2,
        "Easy" => 3,
        "Normal" => 4,
        "Hard" => 5,
        "ExHard" => 6,
        "FullCombo" => 7,
        "Perfect" => 8,
        "Max" => 9,
        _ => 0,
    }
}
fn cleared(raw: &str) -> bool {
    raw != "NoPlay" && raw != "Failed"
}
fn valid_time(at: i64, now: i64) -> bool {
    if at <= 0 || at > now {
        log::warn!(target: "bmz", "Skipping invalid BMZ played_at={at}");
        return false;
    }
    true
}
fn profile_connection(path: &str) -> anyhow::Result<Connection> {
    let conn = open_readonly(Path::new(path))?;
    let version: i64 = conn.query_row("PRAGMA user_version", [], |r| r.get(0))?;
    log::info!(target: "bmz", "Opened BMZ profile schema v{version}: {path}");
    if !table_exists(&conn, "score_history")? || !table_exists(&conn, "player_info")? {
        return Err(anyhow!("Not a BMZ score database: {path}"));
    }
    Ok(conn)
}

/// Read the stable BMZ profile identity without modifying its database.
pub fn player_uuid(path: &str) -> anyhow::Result<String> {
    let conn = profile_connection(path)?;
    uuid_from_connection(&conn)
}
fn uuid_from_connection(conn: &Connection) -> anyhow::Result<String> {
    let value: String = conn.query_row(
        "SELECT player_uuid FROM player_info WHERE id = 1",
        [],
        |r| r.get(0),
    )?;
    if value.trim().is_empty() {
        return Err(anyhow!("BMZ profile has an empty player_uuid"));
    }
    Ok(value)
}

/// Which history rows a reader needs.
#[derive(Clone, Copy)]
enum HistoryScope {
    /// Every row; native player statistics subtract all imported rows.
    All,
    /// Every row of charts that have local play evidence in any rule.
    PlayedCharts,
    /// Course stage rows only.
    CourseStages,
}

fn has_column(conn: &Connection, table: &str, column: &str) -> anyhow::Result<bool> {
    Ok(get_columns(conn, table)?.contains(column))
}

/// SQL selecting charts with a possible local play, served by BMZ's own
/// `(source_kind, chart_sha256)` index. Rule eligibility is decided per lane.
fn played_charts_sql(conn: &Connection) -> anyhow::Result<Option<String>> {
    if !has_column(conn, "score_history", "source_kind")? {
        return Ok(None);
    }
    let mut sql = "SELECT chart_sha256 FROM score_history WHERE source_kind = 'Local'".to_string();
    if table_exists(conn, "score_unrecorded_plays")? {
        sql.push_str(" UNION SELECT chart_sha256 FROM score_unrecorded_plays");
    }
    Ok(Some(sql))
}

fn read_history(conn: &Connection, scope: HistoryScope) -> anyhow::Result<Vec<History>> {
    let filter = match scope {
        HistoryScope::All => String::new(),
        HistoryScope::PlayedCharts => played_charts_sql(conn)?
            .map(|sql| format!("WHERE chart_sha256 IN ({sql})"))
            .unwrap_or_default(),
        HistoryScope::CourseStages => {
            if !has_column(conn, "score_history", "course_score_id")? {
                return Ok(Vec::new());
            }
            "WHERE course_score_id IS NOT NULL".to_string()
        }
    };
    let mut ir_ids = BTreeSet::new();
    if table_exists(conn, "score_history_sources")? {
        let mut stmt = conn.prepare(
            "SELECT score_history_id FROM score_history_sources WHERE source = 'bmz_ir'",
        )?;
        for id in stmt.query_map([], |row| row.get::<_, i64>(0))? {
            ir_ids.insert(id?);
        }
    }
    // Sorting here keeps SQLite free to use the filtering index instead of a
    // whole-table walk in `played_at` order.
    let mut stmt = conn.prepare(&format!("SELECT * FROM score_history {filter}"))?;
    let mut rows = stmt.query([])?;
    let mut history = Vec::new();
    while let Some(row) = rows.next()? {
        let id = number(row, "id");
        let source = text(row, "source_kind", "Local");
        let raw_clear = text(row, "clear_type", "NoPlay");
        let double = text(row, "double_option", "Off");
        let ir_download = text(row, "replay_path", "").is_empty() && ir_ids.contains(&id);
        let mut options = json!({
            "rule_mode": text(row, "rule_mode", "Beatoraja"),
            "ln_policy": text(row, "ln_policy", "ForceLn"),
            "double_option": double,
            "applied_double_option": text(row, "applied_double_option", &double),
            "arrange": text(row, "arrange", "Normal"),
            "arrange_2p": text(row, "arrange_2p", "Normal"),
            "seed_scheme": text(row, "seed_scheme", "legacy_shared_v3"),
            "gauge_type": text(row, "gauge_type", ""),
            "source_kind": source,
        });
        if let Some(seed) = get_i64(row, Some("random_seed")) {
            options["random_seed"] = json!(seed);
        }
        history.push(History {
            id,
            hash: text(row, "chart_sha256", ""),
            client: rule_client(&text(row, "rule_mode", "Beatoraja")),
            at: number(row, "played_at"),
            clear: clear_type(&raw_clear),
            raw_clear,
            ex: number(row, "ex_score"),
            notes: number(row, "total_notes"),
            bp: number(row, "bp"),
            combo: number(row, "max_combo"),
            judgments: judgments(row),
            options,
            eligible: get_i64(row, Some("normal_best_eligible")).unwrap_or(1) != 0,
            numeric_eligible: true,
            imported: source != "Local" || ir_download,
            battle: matches!(
                double.as_str(),
                "Battle" | "BattleAutoScratch" | "BattleAssist"
            )
            .then(|| {
                if double == "BattleAssist" {
                    "BattleAutoScratch".to_string()
                } else {
                    double
                }
            }),
            course: get_i64(row, Some("course_score_id")),
            ir_download,
        });
    }
    history.sort_by_key(|row| (row.at, row.id));
    Ok(history)
}

#[derive(Default, Clone)]
struct Running {
    clear: i64,
    bp: Option<i64>,
    combo: Option<i64>,
    best: Option<History>,
    plays: i64,
    clears: i64,
    battle: BTreeMap<String, Value>,
}
impl Running {
    fn apply(&mut self, row: &History) {
        self.plays += 1;
        self.clears += i64::from(cleared(&row.raw_clear));
        if row.eligible {
            self.clear = self.clear.max(row.clear);
        }
        if let Some(battle) = &row.battle {
            let entry = self
                .battle
                .entry(battle.clone())
                .or_insert_with(|| json!({"clear_type":"NoPlay", "play_count":0, "clear_count":0}));
            entry["play_count"] = json!(entry["play_count"].as_i64().unwrap_or(0) + 1);
            entry["clear_count"] = json!(
                entry["clear_count"].as_i64().unwrap_or(0) + i64::from(cleared(&row.raw_clear))
            );
            if row.eligible {
                if clear_type(entry["clear_type"].as_str().unwrap_or("NoPlay")) <= row.clear {
                    entry["clear_type"] = json!(row.raw_clear);
                }
                entry["min_bp"] = json!(entry["min_bp"].as_i64().map_or(row.bp, |v| v.min(row.bp)));
                entry["max_combo"] = json!(entry["max_combo"].as_i64().unwrap_or(0).max(row.combo));
                if row.ex >= entry["ex_score"].as_i64().unwrap_or(-1) {
                    entry["ex_score"] = json!(row.ex);
                    entry["total_notes"] = json!(row.notes);
                    entry["judgments"] = row.judgments.clone();
                    entry["played_at"] = json!(row.at);
                }
            }
        } else if row.eligible && row.numeric_eligible {
            self.bp = Some(self.bp.map_or(row.bp, |v| v.min(row.bp)));
            self.combo = Some(self.combo.unwrap_or(0).max(row.combo));
            if self.best.as_ref().is_none_or(|best| row.ex >= best.ex) {
                self.best = Some(row.clone());
            }
        }
    }
    fn snapshot(
        &self,
        lane: &Lane,
        uuid: &str,
        play: &Play,
        native_best: Option<Value>,
        event_state: Option<Value>,
        history: &[Value],
    ) -> ScoreItem {
        let mut options = self
            .best
            .as_ref()
            .map(|row| row.options.clone())
            .unwrap_or_else(|| play.fallback_options.clone());
        options["source_kinds"] = json!(play.sources);
        // Only genuine local plays are accumulated and uploaded.
        options["bmz_import_only"] = json!(false);
        options["bmz_event_order"] = json!(play.order);
        options["bmz_baseline"] = play.baseline.clone();
        if let Some(native_best) = native_best {
            options["bmz_native_best"] = native_best;
        }
        if let Some(state) = event_state {
            options["bmz_event_state"] = state;
            options["bmz_state_history"] = json!(history);
        }
        if !self.battle.is_empty() {
            options["battle_best"] = json!(self.battle);
        }
        let mut item = ScoreItem {
            scorehash: None,
            fumen_sha256: Some(lane.0.clone()),
            fumen_md5: None,
            fumen_hash_others: None,
            client_type: lane.1.clone(),
            clear_type: Some(self.clear),
            notes: self.best.as_ref().map(|r| r.notes),
            exscore: self.best.as_ref().map(|r| r.ex),
            max_combo: self.combo,
            min_bp: self.bp,
            judgments: self
                .best
                .as_ref()
                .and_then(|r| (!r.judgments.is_null()).then(|| r.judgments.clone())),
            options: Some(options),
            play_count: Some(self.plays),
            clear_count: Some(self.clears),
            recorded_at: unix_to_rfc3339(play.at),
            song_hashes: Vec::new(),
        };
        item.scorehash = Some(play_hash(uuid, lane, play));
        item
    }

    /// The accepted cumulative state, or null before the lane's first record.
    fn state(&self) -> Value {
        if self.plays == 0 {
            return Value::Null;
        }
        json!({
            "clear_type": self.clear,
            "exscore": self.best.as_ref().map(|row| row.ex),
            "min_bp": self.bp,
            "max_combo": self.combo,
            "notes": self.best.as_ref().map(|row| row.notes),
            "play_count": self.plays,
            "clear_count": self.clears,
        })
    }

    /// Raise counters and lamp to BMZ's accepted `score_best` aggregate.
    fn accept(&mut self, best: &BestCorrection) {
        self.plays = self.plays.max(best.plays);
        self.clears = self.clears.max(best.clears);
        self.clear = self.clear.max(best.clear);
    }

    fn native_best(&self) -> Value {
        json!({
            "clear_type": self.clear,
            "exscore": self.best.as_ref().map(|row| row.ex),
            "min_bp": self.bp,
            "max_combo": self.combo,
            "notes": self.best.as_ref().map(|row| row.notes),
            "judgments": self.best.as_ref().map(|row| row.judgments.clone()),
        })
    }
}
/// Identify a play independently of the cumulative values it currently carries,
/// so later corrections refresh the same server row instead of adding another play.
fn play_hash(uuid: &str, lane: &Lane, play: &Play) -> String {
    let identity = json!([
        uuid,
        lane.1,
        lane.0,
        PLAY_HASH_REVISION,
        play.kind,
        play.at / 86400,
        play.anchor
    ]);
    let digest = format!("{:x}", Sha256::digest(identity.to_string().as_bytes()));
    format!("bmz:{}", &digest[..40])
}

/// Fixed input of `play_hash`, never uploaded. Changing it gives every play a new
/// identity, so synchronized plays would be inserted again.
const PLAY_HASH_REVISION: i64 = 3;

const CLEAR_ONLY: &str = "clear_only";

/// One genuine local play: its identity, time and what preceded it.
struct Play {
    kind: &'static str,
    /// Lowest source row ID in the segment, or the clear-only play's timestamp.
    anchor: i64,
    at: i64,
    order: i64,
    sources: BTreeSet<String>,
    /// Accumulated native state before this play.
    baseline: Value,
    fallback_options: Value,
}

/// A contiguous same-day run of local plays and what the lane learned after it.
struct Segment {
    play: Play,
    /// Performance actually produced by this segment; absent for clear-only plays.
    native: Option<Running>,
    /// Accepted state right after the play.
    after: Running,
    /// Accepted state right before the next play.
    accepted: Running,
    /// Later accepted states with the time each one became known.
    history: Vec<Value>,
}

impl Segment {
    fn new(play: Play, native: Option<Running>, state: &Running) -> Self {
        Self {
            play,
            native,
            after: state.clone(),
            accepted: state.clone(),
            history: Vec::new(),
        }
    }

    /// Record a state reached without a play, at the time and source order it
    /// became known. Same-second entries stay separate so that other charts'
    /// plays can be ordered between them.
    fn follow(&mut self, at: i64, order: i64, state: &Running) {
        let mut entry = state.state();
        if entry == self.accepted.state() {
            return;
        }
        entry["at"] = json!(at);
        entry["order"] = json!(order);
        self.history.push(entry);
        self.accepted = state.clone();
    }

    fn snapshot(self, lane: &Lane, uuid: &str) -> ScoreItem {
        let event_state = (!self.history.is_empty()).then(|| match self.after.state() {
            Value::Null => json!({"clear_type": 0}),
            state => state,
        });
        let native_best = self.native.as_ref().map(Running::native_best);
        let mut item = self.accepted.snapshot(
            lane,
            uuid,
            &self.play,
            native_best,
            event_state,
            &self.history,
        );
        // Without a proven lamp a clear-only play is unknown, not NO PLAY, which
        // the server would discard together with the play.
        if self.play.kind == CLEAR_ONLY && item.clear_type == Some(0) {
            item.clear_type = None;
        }
        item
    }
}

/// One chart or course lane replayed in time order.
#[derive(Default)]
struct Timeline {
    running: Running,
    segments: Vec<Segment>,
    /// Whether the previous event was a local play that a same-day one extends.
    open: bool,
    last_id: i64,
    /// Highest source ID applied; backdated records raise it too.
    max_id: i64,
    last_at: i64,
}

impl Timeline {
    /// Apply one local record, creating or extending a play. Imported records
    /// must be excluded by the caller.
    fn record(&mut self, row: &History) {
        let baseline = self.running.state();
        self.running.apply(row);
        self.max_id = self.max_id.max(row.id);
        self.last_id = row.id;
        self.last_at = row.at;
        let extends = self.open
            && self
                .segments
                .last()
                .is_some_and(|segment| segment.play.at / 86400 == row.at / 86400);
        if !extends {
            let play = Play {
                kind: "play",
                anchor: row.id,
                at: row.at,
                order: 0,
                sources: BTreeSet::new(),
                baseline,
                fallback_options: Value::Null,
            };
            self.segments
                .push(Segment::new(play, Some(Running::default()), &self.running));
        }
        let segment = self.segments.last_mut().expect("a local segment exists");
        segment.play.anchor = segment.play.anchor.min(row.id);
        segment.play.at = row.at;
        segment.play.order = row.id.saturating_mul(2);
        segment.play.fallback_options = row.options.clone();
        segment.play.sources.insert(
            row.options["source_kind"]
                .as_str()
                .unwrap_or("Local")
                .to_string(),
        );
        if let Some(native) = segment.native.as_mut() {
            if row.eligible && row.battle.is_none() {
                native.apply(row);
            }
        }
        segment.after = self.running.clone();
        segment.accepted = self.running.clone();
        self.open = true;
    }

    /// Add the plays BMZ remembers only by time, as one event at the latest one.
    /// It claims no lamp or score; `plays` is the known minimum, one per bucket.
    fn clear_only(&mut self, at: i64, plays: i64) {
        let baseline = self.running.state();
        self.running.plays += plays;
        let play = Play {
            kind: CLEAR_ONLY,
            anchor: at,
            at,
            // Order directly after the record preceding it, including same-second ones.
            order: self.last_id.saturating_mul(2).saturating_add(1),
            sources: BTreeSet::from(["Local".to_string()]),
            baseline,
            fallback_options: json!({}),
        };
        self.segments.push(Segment::new(play, None, &self.running));
        self.last_at = at;
        self.open = false;
    }

    /// Raise the final state to the proven native `score_best` aggregate without
    /// crediting a play.
    fn correct(&mut self, correction: &BestCorrection) {
        let mut accepted = self.running.clone();
        accepted.accept(correction);
        let Some(segment) = self.segments.last_mut() else {
            return;
        };
        // A final clear-only play is counted only by the aggregate.
        if segment.play.kind == CLEAR_ONLY && segment.play.at == self.last_at {
            segment.after.plays = accepted.plays;
            segment.after.clears = accepted.clears;
            if segment.history.is_empty() {
                segment.accepted = segment.after.clone();
            }
            segment.play.fallback_options = correction.options.clone();
        }
        // The aggregate has no source ID; order it after the last known record.
        let order = self.last_id.saturating_mul(2).saturating_add(1);
        segment.follow(self.last_at.max(correction.at), order, &accepted);
    }

    fn snapshots(self, lane: &Lane, uuid: &str) -> Vec<ScoreItem> {
        // A lane-wide revision only grows as BMZ gains records, unlike the
        // values of one play group, which a backdated import can split.
        let plays = self
            .segments
            .last()
            .map_or(0, |segment| segment.accepted.plays);
        let revision = json!([self.max_id, plays]);
        self.segments
            .into_iter()
            .map(|segment| {
                let mut item = segment.snapshot(lane, uuid);
                item.options.as_mut().expect("snapshot options")["bmz_revision"] = revision.clone();
                item
            })
            .collect()
    }
}

/// BMZ's shared key of history, `score_best` and clear-only rows:
/// chart, rule, LN policy and double option.
type Bucket = (String, String, String, String);

/// What the history of one bucket shows about its origin.
#[derive(Default)]
struct BucketHistory {
    native_ids: BTreeSet<i64>,
    clears: i64,
    imported: bool,
    unrecorded: bool,
}

impl BucketHistory {
    /// `score_best` has no source marker and mixes every record of its bucket.
    /// Its representative ID covers only EX score, so the whole bucket must be
    /// import-free and show local evidence.
    fn proves_native(&self, representative: Option<i64>) -> bool {
        !self.imported
            && (self.unrecorded || !self.native_ids.is_empty())
            && representative.is_none_or(|id| self.native_ids.contains(&id))
    }
}

fn bucket(hash: &str, row: &Row<'_>) -> Bucket {
    (
        hash.to_string(),
        text(row, "rule_mode", "Beatoraja"),
        text(row, "ln_policy", "ForceLn"),
        text(row, "double_option", "Off"),
    )
}

fn history_bucket(row: &History) -> Bucket {
    let option = |key: &str| row.options[key].as_str().unwrap_or_default().to_string();
    (
        row.hash.clone(),
        option("rule_mode"),
        option("ln_policy"),
        option("double_option"),
    )
}

/// Proven native counters and lamp of one lane. Numeric bests are never copied.
#[derive(Default)]
struct BestCorrection {
    plays: i64,
    clears: i64,
    clear: i64,
    at: i64,
    options: Value,
}

/// Read `score_best` for the buckets whose history proves them native.
fn corrections(
    conn: &Connection,
    now: i64,
    buckets: &BTreeMap<Bucket, BucketHistory>,
) -> anyhow::Result<BTreeMap<Lane, BestCorrection>> {
    let mut result: BTreeMap<Lane, BestCorrection> = BTreeMap::new();
    let mut proven = BTreeSet::new();
    if table_exists(conn, "score_best")? {
        let filter = played_charts_sql(conn)?
            .map(|sql| format!("WHERE chart_sha256 IN ({sql})"))
            .unwrap_or_default();
        let mut stmt = conn.prepare(&format!("SELECT * FROM score_best {filter}"))?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            let Some(hash) = valid_hash(&text(row, "chart_sha256", ""), 64) else {
                continue;
            };
            let key = bucket(&hash, row);
            let representative = get_i64(row, Some("best_score_history_id"));
            if !buckets
                .get(&key)
                .is_some_and(|history| history.proves_native(representative))
            {
                continue;
            }
            let lane = (hash, rule_client(&key.1));
            let best = result.entry(lane).or_default();
            best.plays += number(row, "play_count");
            best.clears += number(row, "clear_count");
            best.clear = best
                .clear
                .max(clear_type(&text(row, "clear_type", "NoPlay")));
            let at = number(row, "played_at");
            if at > best.at && valid_time(at, now) {
                best.at = at;
                best.options =
                    json!({"rule_mode": key.1, "ln_policy": key.2, "double_option": key.3});
            }
            proven.insert(key);
        }
    }
    // Lane totals still include the known plays of the buckets left out above.
    for (key, history) in buckets.iter().filter(|(key, _)| !proven.contains(*key)) {
        if let Some(best) = result.get_mut(&(key.0.clone(), rule_client(&key.1))) {
            best.plays += history.native_ids.len() as i64 + i64::from(history.unrecorded);
            best.clears += history.clears;
        }
    }
    Ok(result)
}
/// Resolve MD5s for the given charts through the library's SHA-256 index.
fn library_hashes(path: Option<&str>, wanted: &BTreeSet<String>) -> HashMap<String, String> {
    let mut result = HashMap::new();
    let Some(path) = path.filter(|p| Path::new(p).is_file()) else {
        return result;
    };
    let Ok(conn) = open_readonly(Path::new(path)) else {
        return result;
    };
    let wanted = wanted.iter().collect::<Vec<_>>();
    for chunk in wanted.chunks(500) {
        let marks = vec!["?"; chunk.len()].join(",");
        let sql =
            format!("SELECT sha256, md5 FROM charts WHERE sha256 IN ({marks}) GROUP BY sha256");
        let Ok(mut stmt) = conn.prepare(&sql) else {
            return result;
        };
        let Ok(rows) = stmt.query_map(rusqlite::params_from_iter(chunk), |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        }) else {
            return result;
        };
        result.extend(
            rows.filter_map(Result::ok)
                .filter_map(|(sha, md5)| Some((valid_hash(&sha, 64)?, valid_hash(&md5, 32)?))),
        );
    }
    result
}

/// Fill chart and course-stage MD5s after the synchronized set is known.
fn attach_md5s(items: &mut [ScoreItem], library: Option<&str>) {
    let wanted = items
        .iter()
        .flat_map(|item| {
            item.fumen_sha256.iter().cloned().chain(
                item.song_hashes
                    .iter()
                    .filter_map(|song| song.song_sha256.clone()),
            )
        })
        .collect::<BTreeSet<_>>();
    let hashes = library_hashes(library, &wanted);
    for item in items {
        if let Some(sha) = &item.fumen_sha256 {
            item.fumen_md5 = hashes.get(sha).cloned();
        }
        for song in &mut item.song_hashes {
            song.song_md5 = song
                .song_sha256
                .as_ref()
                .and_then(|sha| hashes.get(sha).cloned());
        }
    }
}

/// Split the local records of one chart lane into uploadable plays.
///
/// A lane without local evidence yields nothing.
fn lane_snapshots(
    lane: &Lane,
    uuid: &str,
    rows: &[History],
    correction: Option<BestCorrection>,
    unrecorded: Option<(i64, i64)>,
) -> Vec<ScoreItem> {
    let mut timeline = Timeline::default();
    let mut pending = unrecorded;
    for row in rows {
        if let Some((at, plays)) = pending.filter(|(at, _)| *at < row.at) {
            timeline.clear_only(at, plays);
            pending = None;
        }
        timeline.record(row);
    }
    if let Some((at, plays)) = pending {
        timeline.clear_only(at, plays);
    }
    if let Some(correction) = &correction {
        timeline.correct(correction);
    }
    timeline.snapshots(lane, uuid)
}

/// Rebuild per-rule snapshots from local plays. Imported and IR-downloaded
/// records are excluded before anything is accumulated.
pub fn parse_scores(path: &str, library: Option<&str>) -> anyhow::Result<ParsedScores> {
    let conn = profile_connection(path)?;
    // One read transaction keeps checkpoints consistent with the filtered rows.
    conn.execute_batch("BEGIN")?;
    let uuid = uuid_from_connection(&conn)?;
    // Checkpoints advance past imports that are never accumulated or uploaded.
    let last_history_id: i64 = conn.query_row(
        "SELECT COALESCE(MAX(id), 0) FROM score_history",
        [],
        |row| row.get(0),
    )?;
    let history = read_history(&conn, HistoryScope::PlayedCharts)?;
    let now = time::OffsetDateTime::now_utc().unix_timestamp();
    let mut lanes: BTreeMap<Lane, Vec<History>> = BTreeMap::new();
    let mut history_changes = Vec::new();
    let mut buckets = BTreeMap::<Bucket, BucketHistory>::new();
    for mut row in history {
        let Some(hash) = valid_hash(&row.hash, 64) else {
            log::warn!(target:"bmz", "Skipping invalid chart hash in BMZ history {}", row.id);
            continue;
        };
        row.hash = hash;
        // An import taints its aggregate bucket whatever its timestamp.
        if row.imported {
            buckets.entry(history_bucket(&row)).or_default().imported = true;
            continue;
        }
        if !valid_time(row.at, now) {
            continue;
        }
        let evidence = buckets.entry(history_bucket(&row)).or_default();
        evidence.native_ids.insert(row.id);
        evidence.clears += i64::from(cleared(&row.raw_clear));
        let lane = (row.hash.clone(), row.client.clone());
        history_changes.push((row.id, lane.clone(), row.at));
        lanes.entry(lane).or_default().push(row);
    }
    // Latest clear-only time and number of clear-only buckets of each lane.
    let mut unrecorded = BTreeMap::<Lane, (i64, i64)>::new();
    if table_exists(&conn, "score_unrecorded_plays")? {
        let mut stmt = conn.prepare("SELECT * FROM score_unrecorded_plays")?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            let Some(hash) = valid_hash(&text(row, "chart_sha256", ""), 64) else {
                continue;
            };
            let at = number(row, "played_at");
            if !valid_time(at, now) {
                continue;
            }
            buckets.entry(bucket(&hash, row)).or_default().unrecorded = true;
            let lane = (hash, rule_client(&text(row, "rule_mode", "Beatoraja")));
            let (latest, plays) = unrecorded.entry(lane).or_insert((at, 0));
            *latest = (*latest).max(at);
            *plays += 1;
        }
    }
    let mut bests = corrections(&conn, now, &buckets)?;
    for lane in unrecorded.keys() {
        lanes.entry(lane.clone()).or_default();
    }
    let mut scores = Vec::new();
    for (lane, rows) in lanes {
        scores.extend(lane_snapshots(
            &lane,
            &uuid,
            &rows,
            bests.remove(&lane),
            unrecorded.get(&lane).copied(),
        ));
    }
    let (mut courses, course_changes, last_course_id) = courses_from_connection(&conn, &uuid, now)?;
    attach_md5s(&mut scores, library);
    attach_md5s(&mut courses, library);
    Ok(ParsedScores {
        scores,
        courses,
        player_uuid: uuid,
        last_history_id,
        last_course_id,
        history_changes,
        course_changes,
        unrecorded_changes: unrecorded
            .into_iter()
            .map(|(lane, (at, _))| (lane, at))
            .collect(),
    })
}

/// Read cumulative course snapshots built from local attempts only.
pub fn parse_courses(path: &str, library: Option<&str>) -> anyhow::Result<Vec<ScoreItem>> {
    let conn = profile_connection(path)?;
    let (mut courses, _, _) = courses_from_connection(
        &conn,
        &uuid_from_connection(&conn)?,
        time::OffsetDateTime::now_utc().unix_timestamp(),
    )?;
    attach_md5s(&mut courses, library);
    Ok(courses)
}
fn courses_from_connection(
    conn: &Connection,
    uuid: &str,
    now: i64,
) -> anyhow::Result<(Vec<ScoreItem>, Vec<(i64, Lane, i64)>, i64)> {
    if !table_exists(conn, "course_scores")? {
        return Ok((Vec::new(), Vec::new(), 0));
    }
    let mut stage_judgments = HashMap::<i64, Value>::new();
    // Courses with a local stage row, and courses with an imported stage row.
    // Only local stage rows contribute judgments.
    let mut played_stages = BTreeSet::new();
    let mut imported_stages = BTreeSet::new();
    for row in read_history(conn, HistoryScope::CourseStages)? {
        if let Some(course) = row.course {
            if row.imported {
                imported_stages.insert(course);
                continue;
            }
            played_stages.insert(course);
            let total = stage_judgments.entry(course).or_insert_with(|| json!({}));
            for (key, _) in JUDGMENTS {
                total[key] = json!(
                    total[key].as_i64().unwrap_or(0) + row.judgments[key].as_i64().unwrap_or(0)
                );
            }
        }
    }
    let mut staged = BTreeSet::new();
    if table_exists(conn, "course_score_charts")? {
        let mut stmt = conn.prepare("SELECT DISTINCT course_score_id FROM course_score_charts")?;
        for id in stmt.query_map([], |r| r.get::<_, i64>(0))? {
            staged.insert(id?);
        }
    }
    let mut stmt = conn.prepare("SELECT * FROM course_scores ORDER BY played_at, id")?;
    let mut rows = stmt.query([])?;
    let mut changes = Vec::new();
    let mut last_id = 0;
    let mut lanes = BTreeMap::<Lane, (Timeline, Vec<String>)>::new();
    while let Some(row) = rows.next()? {
        let id = number(row, "id");
        last_id = last_id.max(id);
        let at = number(row, "played_at");
        if number(row, "replay_only") != 0 || !valid_time(at, now) {
            continue;
        }
        let chart_list: Vec<String> = serde_json::from_str(&text(row, "chart_sha256s_json", "[]"))
            .context("Invalid BMZ course chart list")?;
        let Some(charts) = chart_list
            .iter()
            .map(|v| valid_hash(v, 64))
            .collect::<Option<Vec<_>>>()
        else {
            continue;
        };
        if charts.is_empty() {
            continue;
        }
        let hash = charts.join("");
        let client = rule_client(&text(row, "rule_mode", "Beatoraja"));
        let lane = (hash.clone(), client.clone());
        let stage = stage_judgments.get(&id).cloned();
        let ex = number(row, "ex_score");
        let clear = text(row, "clear_type", "NoPlay");
        let constraints: Value = serde_json::from_str(&text(row, "constraints_json", "{}"))
            .context("Invalid BMZ course constraints")?;
        let assist_only = stage.is_none()
            && ex == 0
            && matches!(clear.as_str(), "AssistEasy" | "LightAssistEasy");
        // A local attempt needs stage evidence that no import produced; any imported
        // stage leaves its course values unproven. BMZ writes local assist attempts
        // without stages, which imports never produce.
        let played = text(&row, "replay_source_kind", "Local") == "Local"
            && !imported_stages.contains(&id)
            && (assist_only || played_stages.contains(&id) || staged.contains(&id));
        if !played {
            continue;
        }
        changes.push((id, lane.clone(), at));
        let history = History {
            id,
            hash: hash.clone(),
            client: client.clone(),
            at,
            clear: clear_type(&clear),
            raw_clear: clear,
            ex,
            notes: number(row, "max_ex_score") / 2,
            bp: number(row, "bp"),
            combo: number(row, "max_combo"),
            judgments: stage.clone().unwrap_or(Value::Null),
            options: json!({"rule_mode":text(row,"rule_mode","Beatoraja"),"ln_policy":text(row,"ln_policy","ForceLn"),"arrange":text(row,"arrange","Normal"),"constraints":constraints,"course_key":text(row,"course_key",""),"source_kind":"Local"}),
            eligible: true,
            numeric_eligible: !assist_only,
            imported: false,
            battle: None,
            course: None,
            ir_download: false,
        };
        let (timeline, stage_charts) = lanes.entry(lane).or_default();
        timeline.record(&history);
        *stage_charts = charts;
    }
    let mut items = Vec::new();
    for (lane, (timeline, charts)) in lanes {
        // The hash identity is the same joined course hash under either field.
        for mut item in timeline.snapshots(&lane, uuid) {
            item.fumen_sha256 = None;
            item.fumen_hash_others = Some(lane.0.clone());
            item.song_hashes = charts
                .iter()
                .map(|sha| SongHash {
                    song_md5: None,
                    song_sha256: Some(sha.clone()),
                })
                .collect();
            items.push(item);
        }
    }
    Ok((items, changes, last_id))
}

/// Subtract imported and IR-downloaded plays from BMZ's cumulative counters.
pub fn parse_player_stats(path: &str, library: Option<&str>) -> anyhow::Result<PlayerStats> {
    let conn = profile_connection(path)?;
    // Subtracting imports from BMZ's totals inherently reads every history row.
    let imported = read_history(&conn, HistoryScope::All)?
        .into_iter()
        .filter(|r| r.imported)
        .collect::<Vec<_>>();
    let mut lengths = HashMap::new();
    // Chart lengths are only needed to subtract IR-download playtime.
    let needs_lengths = imported.iter().any(|row| row.ir_download);
    if let Some(path) = library.filter(|p| needs_lengths && Path::new(p).is_file()) {
        let library_conn = open_readonly(Path::new(path))?;
        let mut stmt =
            library_conn.prepare("SELECT sha256, MAX(length_ms) FROM charts GROUP BY sha256")?;
        for pair in stmt.query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, Option<i64>>(1)?.unwrap_or(0),
            ))
        })? {
            let (hash, length) = pair?;
            lengths.insert(hash, length);
        }
    }
    let mut stmt = conn.prepare("SELECT * FROM player_stats WHERE id = 1")?;
    let row = stmt.query_row([], |row| {
        let mut values = judgments(row);
        for (key, _) in JUDGMENTS {
            values[key] = json!(
                values[key].as_i64().unwrap_or(0)
                    - imported
                        .iter()
                        .map(|r| r.judgments[key].as_i64().unwrap_or(0))
                        .sum::<i64>()
            );
        }
        for (poor, empty) in [("epr", "ems"), ("lpr", "lms")] {
            let correction = values[empty].as_i64().unwrap_or(0).min(0);
            values[poor] = json!((values[poor].as_i64().unwrap_or(0) + correction).max(0));
            values[empty] = json!(values[empty].as_i64().unwrap_or(0).max(0));
        }
        for (key, _) in JUDGMENTS {
            values[key] = json!(values[key].as_i64().unwrap_or(0).max(0));
        }
        let ir_time = imported
            .iter()
            .filter(|r| r.ir_download)
            .map(|r| lengths.get(&r.hash).copied().unwrap_or(0))
            .sum::<i64>()
            / 1000;
        Ok(PlayerStats {
            client_type: "bmz".to_string(),
            playcount: Some((number(row, "play_count") - imported.len() as i64).max(0)),
            clearcount: Some(
                (number(row, "clear_count")
                    - imported.iter().filter(|r| cleared(&r.raw_clear)).count() as i64)
                    .max(0),
            ),
            playtime: Some((number(row, "playtime_seconds") - ir_time).max(0)),
            judgments: Some(values),
        })
    })?;
    Ok(row)
}

/// Read deduplicated chart metadata, correcting CN/HCN notes to Beatoraja units.
pub fn parse_library(path: &str) -> anyhow::Result<Vec<FumenDetailItem>> {
    let conn = open_readonly(Path::new(path))?;
    let version: i64 = conn.query_row("PRAGMA user_version", [], |r| r.get(0))?;
    log::info!(target:"bmz","Opened BMZ library schema v{version}: {path}");
    let analysis = table_exists(&conn, "chart_analysis")?;
    let analysis_cols = if analysis {
        get_columns(&conn, "chart_analysis")?
    } else {
        Default::default()
    };
    let extra = [
        "normal_notes",
        "long_notes",
        "scratch_notes",
        "long_scratch_notes",
        "main_bpm",
    ]
    .into_iter()
    .map(|col| {
        if analysis_cols.contains(col) {
            format!("a.{col} AS analysis_{col}")
        } else {
            format!("NULL AS analysis_{col}")
        }
    })
    .collect::<Vec<_>>()
    .join(",");
    let sql = format!("SELECT c.*, {extra} FROM charts c {} WHERE c.id IN (SELECT MIN(id) FROM charts GROUP BY sha256)",if analysis {"LEFT JOIN chart_analysis a ON a.chart_id = c.id"}else{""});
    let mut stmt = conn.prepare(&sql)?;
    let mut rows = stmt.query([])?;
    let mut result = Vec::new();
    while let Some(row) = rows.next()? {
        let Some(sha256) = valid_hash(&text(row, "sha256", ""), 64) else {
            continue;
        };
        let scratch = get_i64(row, Some("analysis_scratch_notes"));
        let ls = get_i64(row, Some("analysis_long_scratch_notes"));
        result.push(FumenDetailItem {
            md5: valid_hash(&text(row, "md5", ""), 32),
            sha256: Some(sha256),
            title: join_text(get_string(row, "title"), get_string(row, "subtitle")),
            artist: join_text(get_string(row, "artist"), get_string(row, "subartist")),
            bpm_max: get_f64(row, Some("max_bpm")).or_else(|| get_f64(row, Some("initial_bpm"))),
            bpm_main: get_f64(row, Some("analysis_main_bpm")),
            notes_total: Some(
                number(row, "total_notes")
                    + number(row, "defined_cn_pairs")
                    + number(row, "defined_hcn_pairs"),
            ),
            notes_n: get_i64(row, Some("analysis_normal_notes"))
                .zip(scratch)
                .map(|(n, s)| (n - s).max(0)),
            notes_ln: get_i64(row, Some("analysis_long_notes"))
                .zip(ls)
                .map(|(n, s)| (n - s).max(0)),
            notes_s: scratch,
            notes_ls: ls,
            total: get_f64(row, Some("gauge_total")).map(|v| v.round() as i64),
            keymode: text(row, "mode", "").trim_end_matches('K').parse().ok(),
            client_type: "bmz".to_string(),
            ..Default::default()
        });
    }
    Ok(result)
}

/// Paths discovered from BMZ's active profile and platform data directory.
#[derive(Debug, Default, Serialize)]
pub struct BmzPaths {
    pub score_db_path: Option<String>,
    pub library_db_path: Option<String>,
    pub data_dir: Option<String>,
}

/// Resolve an explicitly selected BMZ data directory using its active profile.
pub fn paths_from_data_dir(data: &Path) -> BmzPaths {
    let active = std::fs::read_to_string(data.join("config.toml"))
        .ok()
        .and_then(|raw| toml::from_str::<toml::Value>(&raw).ok())
        .and_then(|value| {
            value
                .get("active_profile")
                .and_then(toml::Value::as_str)
                .map(str::to_string)
        });
    let profiles = data.join("profiles");
    let active_path = active
        .filter(|name| !name.is_empty() && !name.contains(['/', '\\']) && name != "..")
        .map(|name| profiles.join(name).join("score.db"))
        .filter(|p| p.is_file());
    // A sole profile is unambiguous; multiple profiles require an explicit choice.
    let score = active_path.or_else(|| {
        let candidates = std::fs::read_dir(&profiles)
            .ok()?
            .filter_map(Result::ok)
            .map(|e| e.path().join("score.db"))
            .filter(|p| p.is_file())
            .collect::<Vec<_>>();
        (candidates.len() == 1).then(|| candidates[0].clone())
    });
    BmzPaths {
        score_db_path: score.map(|p| p.to_string_lossy().into_owned()),
        library_db_path: data
            .join("library.db")
            .is_file()
            .then(|| data.join("library.db").to_string_lossy().into_owned()),
        data_dir: data.is_dir().then(|| data.to_string_lossy().into_owned()),
    }
}
/// Find an installed or portable BMZ profile without assuming Windows paths on Linux.
pub fn detect_paths(data_dir: Option<&str>) -> BmzPaths {
    if let Some(path) = data_dir {
        return paths_from_data_dir(Path::new(path));
    }
    let mut roots = Vec::<PathBuf>::new();
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            roots.push(parent.join("data"));
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        roots.push(cwd.join("data"));
    }
    #[cfg(target_os = "windows")]
    if let Some(appdata) = std::env::var_os("APPDATA") {
        roots.push(PathBuf::from(appdata).join("BMZ Player"));
    }
    #[cfg(target_os = "macos")]
    if let Some(home) = std::env::var_os("HOME") {
        roots.push(PathBuf::from(home).join("Library/Application Support/BMZ Player"));
    }
    #[cfg(target_os = "linux")]
    {
        if let Some(data) = std::env::var_os("XDG_DATA_HOME").filter(|v| !v.is_empty()) {
            roots.push(PathBuf::from(data).join("bmz-player"));
        } else if let Some(home) = std::env::var_os("HOME") {
            roots.push(PathBuf::from(home).join(".local/share/bmz-player"));
        }
    }
    roots
        .iter()
        .map(|r| paths_from_data_dir(r))
        .find(|p| p.score_db_path.is_some())
        .unwrap_or_default()
}
/// Infer the shared library path from `<data>/profiles/<profile>/score.db`.
pub fn inferred_library_path(score: &str) -> Option<String> {
    Some(
        Path::new(score)
            .parent()?
            .parent()?
            .parent()?
            .join("library.db")
            .to_string_lossy()
            .into_owned(),
    )
}
