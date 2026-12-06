//! Read-only daily snapshots from BMZ profiles.
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use anyhow::Context;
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
use super::beatoraja::{beatoraja_clear_type, normalize_max_clear_type};

pub struct ParsedScores {
    pub scores: Vec<ScoreItem>,
    pub courses: Vec<ScoreItem>,
    pub player_uuid: String,
    pub stats: PlayerStats,
    pub missing_optional: Vec<String>,
}

#[derive(Debug)]
pub struct MissingColumns(pub Vec<String>);

impl std::fmt::Display for MissingColumns {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(formatter, "Missing BMZ fields: {}", self.0.join(", "))
    }
}

impl std::error::Error for MissingColumns {}

fn lamp(raw: &str, ex: i64, notes: i64) -> i64 {
    let value = match raw {
        "Failed" => 1,
        "AssistEasy" => 2,
        "LightAssistEasy" => 3,
        "Easy" => 4,
        "Normal" => 5,
        "Hard" => 6,
        "ExHard" => 7,
        "FullCombo" => 8,
        "Perfect" => 9,
        "Max" => 10,
        _ => 0,
    };
    normalize_max_clear_type(beatoraja_clear_type(value), Some(ex), Some(notes))
}

pub fn player_uuid(path: &str) -> anyhow::Result<String> {
    uuid_from_connection(&open_readonly(Path::new(path))?)
}

fn uuid_from_connection(conn: &Connection) -> anyhow::Result<String> {
    if !get_columns(conn, "player_info")?.contains("player_uuid") {
        return Ok(String::new());
    }
    use rusqlite::OptionalExtension;
    Ok(conn
        .query_row(
            "SELECT player_uuid FROM player_info WHERE id = 1",
            [],
            |r| r.get(0),
        )
        .optional()?
        .unwrap_or_default())
}

#[derive(Default)]
struct Cumulative {
    plays: i64,
    clears: i64,
    lamp: Option<i64>,
    ex: Option<i64>,
    bp: Option<i64>,
    combo: Option<i64>,
    notes: Option<i64>,
    judgments: Option<Value>,
}

impl Cumulative {
    fn record(
        &mut self,
        clear: bool,
        lamp: Option<i64>,
        performance: Option<(i64, i64, i64, i64, Option<Value>)>,
    ) {
        self.plays += 1;
        self.clears += i64::from(clear);
        self.lamp = self.lamp.max(lamp);
        if let Some((ex, bp, combo, notes, judgments)) = performance {
            self.bp = Some(self.bp.map_or(bp, |old| old.min(bp)));
            self.combo = self.combo.max(Some(combo));
            if Some(ex) > self.ex {
                self.ex = Some(ex);
                self.notes = Some(notes);
                self.judgments = judgments;
            }
        }
    }

    fn snapshot(
        &self,
        hash: &str,
        client: &str,
        at: i64,
        charts: &[String],
    ) -> anyhow::Result<ScoreItem> {
        let course = !charts.is_empty();
        let date = time::OffsetDateTime::from_unix_timestamp(at)?.date();
        Ok(ScoreItem {
            scorehash: course.then(|| {
                format!(
                    "bmz:course:{:x}",
                    Sha256::digest(format!("{hash}\n{client}\n{date}"))
                )
            }),
            fumen_sha256: (!course).then(|| hash.to_owned()),
            fumen_md5: None,
            fumen_hash_others: course.then(|| hash.to_owned()),
            client_type: client.to_owned(),
            clear_type: self.lamp,
            notes: self.notes,
            exscore: self.ex,
            max_combo: self.combo,
            min_bp: self.bp,
            judgments: self.judgments.clone(),
            options: None,
            play_count: Some(self.plays),
            clear_count: Some(self.clears),
            recorded_at: unix_to_rfc3339(at),
            song_hashes: charts
                .iter()
                .map(|sha| SongHash {
                    song_md5: None,
                    song_sha256: Some(sha.clone()),
                })
                .collect(),
        })
    }
}

type Daily = BTreeMap<(String, String), (Cumulative, Vec<ScoreItem>)>;

fn add_snapshot(
    lanes: &mut Daily,
    hash: String,
    client: String,
    at: i64,
    charts: &[String],
    update: impl FnOnce(&mut Cumulative),
) -> anyhow::Result<()> {
    let (running, days) = lanes.entry((hash.clone(), client.clone())).or_default();
    update(running);
    let item = running.snapshot(&hash, &client, at, charts)?;
    if let Some(last) = days.last_mut().filter(|last| {
        last.recorded_at.as_deref().map(|s| &s[..10])
            == item.recorded_at.as_deref().map(|s| &s[..10])
    }) {
        *last = item;
    } else {
        days.push(item);
    }
    Ok(())
}

fn sorted_snapshots(lanes: Daily) -> Vec<ScoreItem> {
    let mut items: Vec<_> = lanes.into_values().flat_map(|(_, days)| days).collect();
    items.sort_by(|a, b| a.recorded_at.cmp(&b.recorded_at));
    items
}

fn optional_columns(
    conn: &Connection,
    table: &str,
    defaults: &[(&str, &str)],
    missing: &mut Vec<String>,
) -> anyhow::Result<String> {
    let columns = get_columns(conn, table)?;
    Ok(defaults
        .iter()
        .map(|(column, default)| {
            if columns.contains(*column) {
                column.to_string()
            } else {
                missing.push((*column).to_owned());
                format!("{default} AS {column}")
            }
        })
        .collect::<Vec<_>>()
        .join(", "))
}

pub fn parse_scores(path: &str, server_now: i64) -> anyhow::Result<ParsedScores> {
    let mut conn = open_readonly(Path::new(path))?;
    let conn = conn.transaction()?;
    let columns = get_columns(&conn, "score_history")?;
    let mandatory = [
        "chart_sha256",
        "played_at",
        "clear_type",
        "total_notes",
        "ex_score",
        "bp",
        "max_combo",
        "autoplay",
    ];
    let missing: Vec<_> = mandatory
        .into_iter()
        .chain(JUDGMENTS.map(|(_, col)| col))
        .filter(|col| !columns.contains(*col))
        .map(str::to_owned)
        .collect();
    if !missing.is_empty() {
        return Err(MissingColumns(missing).into());
    }
    let mut missing_optional = Vec::new();
    let optional = optional_columns(
        &conn,
        "score_history",
        &[
            ("rule_mode", "'Beatoraja'"),
            ("ln_policy", "'ForceLn'"),
            ("double_option", "'Off'"),
            ("source_kind", "'Local'"),
            ("normal_best_eligible", "1"),
        ],
        &mut missing_optional,
    )?;
    let judges = JUDGMENTS.map(|(_, col)| col).join(", ");
    let sql = format!("SELECT * FROM (SELECT {}, {judges}, {optional} FROM score_history)
        WHERE source_kind = 'Local' AND autoplay = 0 AND played_at > 0 AND played_at <= ?1
        ORDER BY played_at, lower(chart_sha256), rule_mode, ex_score DESC, total_notes, {judges}, bp, max_combo, clear_type",
        mandatory.join(", "));
    let mut stmt = conn.prepare(&sql)?;
    let mut rows = stmt.query([server_now])?;
    let mut lanes = Daily::new();
    let mut totals = [0_i64; 12];
    let (mut playcount, mut clearcount) = (0, 0);
    while let Some(row) = rows.next()? {
        let Some(hash) = valid_hash(&row.get::<_, String>("chart_sha256")?, 64) else {
            continue;
        };
        let at: i64 = row.get("played_at")?;
        if time::OffsetDateTime::from_unix_timestamp(at).is_err() {
            continue;
        }
        let client = rule_client(&row.get::<_, String>("rule_mode")?);
        let raw: String = row.get("clear_type")?;
        let cleared = !matches!(raw.as_str(), "NoPlay" | "Failed");
        let best = row.get::<_, i64>("normal_best_eligible")? == 1
            && !matches!(
                row.get::<_, String>("double_option")?.as_str(),
                "Battle" | "BattleAutoScratch" | "BattleAssist"
            );
        for ((_, col), total) in JUDGMENTS.iter().zip(totals.iter_mut()) {
            *total += row.get::<_, i64>(*col)?;
        }
        playcount += 1;
        clearcount += i64::from(cleared);
        let ex = row.get("ex_score")?;
        let notes = row.get("total_notes")?;
        let bp = row.get("bp")?;
        let combo = row.get("max_combo")?;
        add_snapshot(&mut lanes, hash, client, at, &[], |state| {
            state.record(
                cleared,
                best.then(|| lamp(&raw, ex, notes)),
                best.then(|| (ex, bp, combo, notes, Some(judgments(row)))),
            )
        })?;
    }
    let playtime = if get_columns(&conn, "player_stats")?.contains("playtime_seconds") {
        conn.query_row("SELECT sum(playtime_seconds) FROM player_stats", [], |r| {
            r.get(0)
        })?
    } else {
        missing_optional.push("player_stats.playtime_seconds".into());
        None
    };
    if !table_exists(&conn, "player_info")? {
        missing_optional.push("player_info".into());
    }
    let courses = parse_courses(&conn, server_now, &mut missing_optional)?;
    Ok(ParsedScores {
        scores: sorted_snapshots(lanes),
        courses,
        player_uuid: uuid_from_connection(&conn)?,
        stats: PlayerStats {
            client_type: "bmz".into(),
            playcount: Some(playcount),
            clearcount: Some(clearcount),
            playtime,
            judgments: Some(Value::Object(
                JUDGMENTS
                    .iter()
                    .zip(totals)
                    .map(|((key, _), total)| (key.to_string(), json!(total)))
                    .collect(),
            )),
        },
        missing_optional,
    })
}

fn parse_courses(
    conn: &Connection,
    server_now: i64,
    missing: &mut Vec<String>,
) -> anyhow::Result<Vec<ScoreItem>> {
    let mut available = true;
    for table in ["course_scores", "course_score_charts"] {
        if !table_exists(conn, table)? {
            missing.push(table.into());
            available = false;
        }
    }
    if !available {
        return Ok(Vec::new());
    }
    let optional = optional_columns(
        conn,
        "course_scores",
        &[("replay_only", "0"), ("rule_mode", "'Beatoraja'")],
        missing,
    )?;
    let sql = format!("SELECT * FROM (SELECT c.id, chart_sha256s_json, played_at, clear_type,
        course_clear, max_ex_score, ex_score, bp, max_combo, {optional} FROM course_scores c
        WHERE EXISTS (SELECT 1 FROM course_score_charts stage WHERE stage.course_score_id = c.id))
        WHERE replay_only = 0 AND played_at > 0 AND played_at <= ?1
        ORDER BY played_at, chart_sha256s_json, rule_mode, ex_score DESC, max_ex_score, bp, max_combo, clear_type");
    let mut stmt = conn.prepare(&sql)?;
    let mut rows = stmt.query([server_now])?;
    let mut lanes = Daily::new();
    while let Some(row) = rows.next()? {
        let raw: String = row.get("chart_sha256s_json")?;
        let raw: Vec<String> =
            serde_json::from_str(&raw).context("Invalid BMZ course chart list")?;
        if raw.len() > 32 {
            log::warn!(target:"bmz", "Skipping BMZ course with {} stages", raw.len());
            continue;
        }
        let Some(charts) = raw
            .iter()
            .map(|hash| valid_hash(hash, 64))
            .collect::<Option<Vec<_>>>()
        else {
            continue;
        };
        if charts.is_empty() {
            continue;
        }
        let at = row.get("played_at")?;
        let client = rule_client(&row.get::<_, String>("rule_mode")?);
        let ex = row.get("ex_score")?;
        let notes = row.get::<_, i64>("max_ex_score")? / 2;
        let bp = row.get("bp")?;
        let combo = row.get("max_combo")?;
        let cleared = row.get::<_, i64>("course_clear")? == 1;
        let clear = lamp(&row.get::<_, String>("clear_type")?, ex, notes);
        add_snapshot(&mut lanes, charts.join(""), client, at, &charts, |state| {
            state.record(
                cleared,
                Some(if cleared { clear } else { clear.min(1) }),
                ((ex, bp, combo) != (0, 0, 0)).then_some((ex, bp, combo, notes, None)),
            )
        })?;
    }
    Ok(sorted_snapshots(lanes))
}

/// Read chart details for explicit full synchronization.
pub fn parse_library(path: &str) -> anyhow::Result<Vec<FumenDetailItem>> {
    let conn = open_readonly(Path::new(path))?;
    let version: i64 = conn.query_row("PRAGMA user_version", [], |r| r.get(0))?;
    log::info!(target:"bmz","Opened BMZ library schema v{version}: {path}");
    let columns = get_columns(&conn, "charts")?;
    let required = ["id", "sha256", "md5", "title", "artist", "total_notes"];
    let missing: Vec<_> = required
        .into_iter()
        .filter(|name| !columns.contains(*name))
        .map(str::to_owned)
        .collect();
    if !missing.is_empty() {
        return Err(MissingColumns(missing).into());
    }
    let analysis = get_columns(&conn, "chart_analysis")?.contains("chart_id");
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

#[cfg(test)]
#[test]
fn revision23_fixture_oracle() {
    let Ok(path) = std::env::var("BMZ_FIXTURE_SCORE") else {
        return;
    };
    let parsed = parse_scores(&path, i64::MAX).unwrap();
    assert_eq!(parsed.scores.len(), 44);
    assert!(parsed.scores.iter().all(|score| score.scorehash.is_none()
        && score.options.is_none()
        && score.fumen_md5.is_none()));
    // The sample has only eligible attempts, all in the same rule. Derive
    // daily cumulative counters and performance independently in SQLite.
    let conn = open_readonly(Path::new(&path)).unwrap();
    let mut statement = conn.prepare(
        "WITH local AS (
            SELECT *, date(played_at, 'unixepoch') day
            FROM score_history WHERE source_kind = 'Local' AND autoplay = 0
        ), days AS (
            SELECT chart_sha256, day, max(played_at) last
            FROM local GROUP BY chart_sha256, day
        )
        SELECT days.chart_sha256, days.last, count(*),
               sum(local.clear_type NOT IN ('NoPlay', 'Failed')),
               max(CASE local.clear_type WHEN 'Failed' THEN 1 WHEN 'Hard' THEN 5 WHEN 'Perfect' THEN 8 END),
               max(local.ex_score), min(local.bp), max(local.max_combo)
        FROM days JOIN local ON days.chart_sha256 = local.chart_sha256 AND local.day <= days.day
        GROUP BY days.chart_sha256, days.day ORDER BY days.last, days.chart_sha256"
    ).unwrap();
    let mut rows = statement.query([]).unwrap();
    for score in &parsed.scores {
        let row = rows.next().unwrap().unwrap();
        assert_eq!(score.fumen_sha256, Some(row.get::<_, String>(0).unwrap()));
        assert_eq!(score.recorded_at, unix_to_rfc3339(row.get(1).unwrap()));
        assert_eq!(score.play_count, row.get(2).unwrap());
        assert_eq!(score.clear_count, row.get(3).unwrap());
        assert_eq!(score.clear_type, row.get(4).unwrap());
        assert_eq!(score.exscore, row.get(5).unwrap());
        assert_eq!(score.min_bp, row.get(6).unwrap());
        assert_eq!(score.max_combo, row.get(7).unwrap());
    }
    assert!(rows.next().unwrap().is_none());
    let serialized_bytes = serde_json::to_vec(&parsed.scores).unwrap().len();
    println!(
        "BMZ chart array: {} items, {serialized_bytes} bytes",
        parsed.scores.len()
    );
    let stats = parsed.stats;
    assert_eq!(
        (stats.playcount, stats.clearcount, stats.playtime),
        (Some(89), Some(33), Some(11820))
    );
    assert_eq!(
        stats.judgments.unwrap(),
        serde_json::json!({
            "epg":47241,"lpg":34898,"egr":6172,"lgr":7054,"egd":449,"lgd":838,
            "ebd":404,"lbd":249,"epr":0,"lpr":482,"ems":317,"lms":0
        })
    );
    assert!(parsed.courses.is_empty());
}

#[cfg(test)]
#[test]
fn older_schema_defaults_future_filter_and_cumulative_performance() {
    let path = std::env::temp_dir().join(format!("bmz-snapshot-{}.sqlite", uuid::Uuid::new_v4()));
    let conn = Connection::open(&path).unwrap();
    let judge_columns = JUDGMENTS
        .map(|(_, column)| format!("{column} INTEGER NOT NULL DEFAULT 1"))
        .join(", ");
    conn.execute_batch(&format!(
        "PRAGMA user_version = 4; CREATE TABLE score_history (
        chart_sha256 TEXT, played_at INTEGER, clear_type TEXT, total_notes INTEGER,
        ex_score INTEGER, bp INTEGER, max_combo INTEGER, autoplay INTEGER, {judge_columns}
    )"
    ))
    .unwrap();
    conn.execute(
        "INSERT INTO score_history (chart_sha256, played_at, clear_type, total_notes,
        ex_score, bp, max_combo, autoplay) VALUES
        (?1, 100, 'AssistEasy', 600, 1000, 10, 20, 0),
        (?1, 200, 'Hard', 600, 900, 2, 40, 0),
        (?1, 300, 'Max', 700, 1200, 6, 30, 0),
        (?1, 86500, 'Failed', 600, 800, 7, 23, 0),
        (?1, 87000, 'Max', 700, 1400, 0, 700, 1),
        ('invalid', 100, 'Hard', 20, 40, 0, 20, 0)",
        ["A".repeat(64)],
    )
    .unwrap();
    drop(conn);
    let path = path.to_str().unwrap();
    let first = parse_scores(path, 86400).unwrap();
    assert_eq!(first.scores.len(), 1);
    assert_eq!(
        first.scores[0].fumen_sha256.as_deref(),
        Some("a".repeat(64).as_str())
    );
    assert_eq!(first.scores[0].client_type, "bmz_beatoraja");
    assert_eq!(first.scores[0].play_count, Some(3));
    assert_eq!(first.scores[0].exscore, Some(1200));
    assert_eq!(first.scores[0].clear_type, Some(8));
    assert_eq!(first.scores[0].min_bp, Some(2));
    assert_eq!(first.scores[0].max_combo, Some(40));
    assert_eq!(first.stats.playtime, None);
    assert!(first.player_uuid.is_empty() && first.missing_optional.contains(&"source_kind".into()));
    let next = parse_scores(path, 90000).unwrap();
    assert_eq!(next.scores.len(), 2);
    assert_eq!(next.scores[1].play_count, Some(4));
    assert_eq!(next.scores[1].exscore, Some(1200));
    assert_eq!(next.scores[1].clear_count, Some(3));
    assert_eq!(
        super::upload_cache::item_hash(&first.scores[0]),
        super::upload_cache::item_hash(&next.scores[0])
    );
    std::fs::remove_file(path).unwrap();
}

#[cfg(test)]
#[test]
fn course_snapshots_require_stages_and_keep_only_supported_attempts() {
    let db = Connection::open_in_memory().unwrap();
    db.execute_batch(
        "CREATE TABLE course_scores (
        id INTEGER PRIMARY KEY, chart_sha256s_json TEXT, played_at INTEGER, clear_type TEXT,
        course_clear INTEGER, max_ex_score INTEGER, ex_score INTEGER, bp INTEGER, max_combo INTEGER,
        replay_only INTEGER
    );
    CREATE TABLE course_score_charts (course_score_id INTEGER);
    INSERT INTO course_score_charts VALUES (1), (2), (3), (4), (5);",
    )
    .unwrap();
    let short = json!(["a".repeat(64), "b".repeat(64)]).to_string();
    let long = json!(vec!["a".repeat(64); 33]).to_string();
    db.execute(
        "INSERT INTO course_scores VALUES
        (1, ?1, 100, 'LightAssistEasy', 0, 1000, 0, 0, 0, 0),
        (2, ?1, 200, 'Hard', 1, 1000, 800, 12, 70, 0),
        (3, ?1, 86500, 'Failed', 0, 1000, 400, 24, 40, 0),
        (4, ?1, 300, 'Max', 1, 1000, 1000, 0, 500, 1),
        (5, ?2, 400, 'Max', 1, 1000, 1000, 0, 500, 0),
        (6, ?1, 500, 'Max', 1, 1000, 1000, 0, 500, 0)",
        [&short, &long],
    )
    .unwrap();
    let assist = parse_courses(&db, 100, &mut Vec::new()).unwrap();
    assert_eq!(assist[0].clear_type, Some(1));
    assert_eq!(assist[0].exscore, None);
    assert_eq!(assist[0].min_bp, None);

    let days = parse_courses(&db, 90000, &mut Vec::new()).unwrap();
    assert_eq!(days.len(), 2);
    assert_eq!(assist[0].scorehash, days[0].scorehash);
    assert_ne!(days[0].scorehash, days[1].scorehash);
    assert!(days[0]
        .scorehash
        .as_deref()
        .unwrap()
        .starts_with("bmz:course:"));
    assert_eq!(days[0].song_hashes.len(), 2);
    assert_eq!(days[0].play_count, Some(2));
    assert_eq!(days[1].play_count, Some(3));
    assert_eq!(days[1].clear_count, Some(1));
    assert_eq!(days[1].exscore, Some(800));
    assert_eq!(days[1].min_bp, Some(12));
    assert_eq!(days[1].notes, Some(500));
    assert!(days[1].judgments.is_none());
}

#[cfg(test)]
#[test]
fn revision23_fixture_quick_full_forced_cache_workflow() {
    use std::collections::{HashMap, HashSet};

    use super::upload_cache::{batch_keys, plan_upload, ScopeState, UploadCache};

    let Ok(path) = std::env::var("BMZ_FIXTURE_SCORE") else {
        return;
    };
    let fixture = Path::new(&path);
    let scratch = fixture
        .parent()
        .unwrap()
        .join(format!("workflow-{}", uuid::Uuid::new_v4()));
    std::fs::create_dir(&scratch).unwrap();
    let modified = scratch.join("score.db");
    std::fs::copy(fixture, &modified).unwrap();
    let modified = modified.to_str().unwrap();
    let initial = parse_scores(modified, i64::MAX).unwrap();

    let cache_path = scratch.join("cache.sqlite");
    let scope = "fixture-profile";
    let scopes = |upload_all| {
        HashMap::from([(
            "bmz".into(),
            ScopeState {
                scope: scope.into(),
                upload_all,
            },
        )])
    };
    let mut cache = UploadCache::open(&cache_path).unwrap();
    cache
        .prepare_scope(scope, "bmz", "fixture-account", Some("1"))
        .unwrap();
    let cold = plan_upload(initial.scores.clone(), &scopes(true), &HashMap::new());
    assert_eq!(cold.items.len(), 44);
    let keys = batch_keys(&cold.items, &scopes(true));
    cache.record_acknowledged(&keys).unwrap();

    let approvals = |cache: &UploadCache| -> HashMap<String, HashSet<_>> {
        HashMap::from([(scope.into(), cache.acknowledged(scope).unwrap())])
    };
    let quick = plan_upload(initial.scores.clone(), &scopes(false), &approvals(&cache));
    assert!(quick.items.is_empty());
    let forced = plan_upload(initial.scores, &scopes(true), &approvals(&cache));
    assert_eq!(forced.items.len(), 44);
    cache.revoke(&keys).unwrap();
    cache.record_acknowledged(&keys).unwrap();

    {
        let db = Connection::open(modified).unwrap();
        let mut columns: Vec<_> = get_columns(&db, "score_history")
            .unwrap()
            .into_iter()
            .filter(|name| name != "id")
            .collect();
        columns.sort();
        // Append a duplicate play on the newest day, keeping all source fields valid.
        let columns = columns.join(", ");
        db.execute(
            &format!(
                "INSERT INTO score_history ({columns}) SELECT {columns}
            FROM score_history WHERE source_kind = 'Local' AND autoplay = 0
            ORDER BY played_at DESC, id DESC LIMIT 1"
            ),
            [],
        )
        .unwrap();
    }
    let changed = parse_scores(modified, i64::MAX).unwrap();
    assert_eq!(changed.stats.playcount, Some(90));
    let changed = plan_upload(changed.scores, &scopes(false), &approvals(&cache));
    assert_eq!(changed.items.len(), 1);
    drop(cache);

    for (label, items) in [
        ("first full", cold.items),
        ("unchanged quick", quick.items),
        ("forced", forced.items),
        ("changed quick", changed.items),
    ] {
        println!(
            "{label}: {} chart items, {} bytes",
            items.len(),
            serde_json::to_vec(&items).unwrap().len()
        );
    }
    println!(
        "cache bytes after close: {}",
        std::fs::metadata(&cache_path).unwrap().len()
    );
    std::fs::remove_dir_all(scratch).unwrap();
}

#[cfg(test)]
#[test]
fn v19_and_v34_use_only_defaults_for_absent_columns() {
    for version in [19, 34] {
        let path = std::env::temp_dir().join(format!("bmz-v{version}-{}.db", uuid::Uuid::new_v4()));
        let db = Connection::open(&path).unwrap();
        let judges = JUDGMENTS
            .map(|(_, name)| format!("{name} INTEGER NOT NULL DEFAULT 1"))
            .join(", ");
        let source_kind = if version == 34 {
            ", source_kind TEXT DEFAULT 'Local'"
        } else {
            ""
        };
        db.execute_batch(&format!(
            "PRAGMA user_version = {version};
            CREATE TABLE player_info (id INTEGER, player_uuid TEXT);
            INSERT INTO player_info VALUES (1, 'legacy-profile');
            CREATE TABLE player_stats (playtime_seconds INTEGER);
            INSERT INTO player_stats VALUES (20);
            CREATE TABLE score_history (
                chart_sha256 TEXT, played_at INTEGER, clear_type TEXT, total_notes INTEGER,
                ex_score INTEGER, bp INTEGER, max_combo INTEGER, autoplay INTEGER, {judges},
                ln_policy TEXT DEFAULT 'ForceLn', rule_mode TEXT DEFAULT 'Lr2Oraja',
                double_option TEXT DEFAULT 'Off' {source_kind}
            );"
        ))
        .unwrap();
        db.execute(
            "INSERT INTO score_history (chart_sha256, played_at, clear_type,
            total_notes, ex_score, bp, max_combo, autoplay, double_option)
            VALUES (?1, 100, 'Hard', 100, 150, 3, 40, 0, 'Off'),
                   (?1, 200, 'Max', 100, 200, 0, 100, 0, 'Battle')",
            ["a".repeat(64)],
        )
        .unwrap();
        if version == 34 {
            db.execute(
                "UPDATE score_history SET source_kind = 'Lr2' WHERE played_at = 200",
                [],
            )
            .unwrap();
        }
        drop(db);
        let result = parse_scores(path.to_str().unwrap(), 300).unwrap();
        assert_eq!(result.player_uuid, "legacy-profile");
        assert_eq!(result.stats.playtime, Some(20));
        assert_eq!(
            result.stats.playcount,
            Some(if version == 19 { 2 } else { 1 })
        );
        assert_eq!(result.scores[0].client_type, "bmz_lr2oraja");
        assert_eq!(result.scores[0].exscore, Some(150));
        assert!(result
            .missing_optional
            .contains(&"normal_best_eligible".to_string()));
        assert_eq!(
            result.missing_optional.contains(&"source_kind".to_string()),
            version == 19
        );
        std::fs::remove_file(path).unwrap();
    }
}
