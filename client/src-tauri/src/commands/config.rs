use std::path::PathBuf;

use serde::Serialize;
use tauri::AppHandle;
use tauri::Manager;
use tauri_plugin_dialog::DialogExt;

use crate::domain::config::{self, ClientConfig};
use crate::logging;

#[derive(Debug, Clone, Serialize)]
pub struct PathProbe {
    pub path: String,
    pub exists: bool,
    pub kind: Option<String>,
    pub size_bytes: Option<u64>,
}

#[derive(Debug, Clone, Serialize)]
pub struct DiagnosticsInfo {
    pub os: String,
    pub exe_path: Option<String>,
    pub config_dir: Option<String>,
    pub logs_dir: Option<String>,
}

#[tauri::command]
pub fn get_config(app: AppHandle) -> Result<ClientConfig, String> {
    config::load(&app).map_err(|error| error.to_string())
}

#[tauri::command]
pub fn save_config(app: AppHandle, config: ClientConfig) -> Result<ClientConfig, String> {
    let saved = config::update(&app, |current| merge_ui_config(config, &current))
        .map_err(|error| error.to_string())?;
    logging::set_verbose_disk_logging(saved.verbose_disk_logging);
    Ok(saved)
}

fn merge_ui_config(mut incoming: ClientConfig, current: &ClientConfig) -> ClientConfig {
    incoming.bmz_player_uuid = current.bmz_player_uuid.clone();
    incoming.bmz_last_history_id = current.bmz_last_history_id;
    incoming.bmz_last_course_id = current.bmz_last_course_id;
    incoming.bmz_last_synced_at = current.bmz_last_synced_at.clone();
    incoming.bmz_checkpoint_scope = current.bmz_checkpoint_scope.clone();
    incoming.last_synced_at = current.last_synced_at.clone();
    incoming
}

#[tauri::command]
pub fn import_legacy_config(app: AppHandle, path: String) -> Result<ClientConfig, String> {
    let path = PathBuf::from(path);
    config::import_legacy(&app, &path).map_err(|error| error.to_string())
}

#[tauri::command]
pub fn pick_file(app: AppHandle, kind: String) -> Result<Option<String>, String> {
    let dialog = apply_file_filter(app.dialog().file(), &kind);
    Ok(dialog.blocking_pick_file().map(|path| path.to_string()))
}

#[tauri::command]
pub fn pick_folder(app: AppHandle, _kind: String) -> Result<Option<String>, String> {
    Ok(app
        .dialog()
        .file()
        .blocking_pick_folder()
        .map(|path| path.to_string()))
}

#[tauri::command]
pub fn probe_path(path: String) -> Result<PathProbe, String> {
    let path_buf = PathBuf::from(&path);
    let metadata = std::fs::metadata(&path_buf);
    let (exists, kind, size_bytes) = match metadata {
        Ok(meta) => {
            let kind = if meta.is_file() {
                Some("file".to_string())
            } else if meta.is_dir() {
                Some("dir".to_string())
            } else {
                None
            };
            let size_bytes = meta.is_file().then_some(meta.len());
            (true, kind, size_bytes)
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => (false, None, None),
        Err(error) => return Err(error.to_string()),
    };

    Ok(PathProbe {
        path,
        exists,
        kind,
        size_bytes,
    })
}

#[tauri::command]
pub fn get_diagnostics_info(app: AppHandle) -> Result<DiagnosticsInfo, String> {
    let config_dir = config::config_dir(&app)
        .ok()
        .map(|path| path.to_string_lossy().to_string());
    let logs_dir = app
        .path()
        .app_log_dir()
        .ok()
        .map(|path| path.to_string_lossy().to_string());

    let exe_path = std::env::current_exe()
        .ok()
        .map(|path| path.to_string_lossy().to_string());

    Ok(DiagnosticsInfo {
        os: format!("{} {}", std::env::consts::OS, std::env::consts::ARCH),
        exe_path,
        config_dir,
        logs_dir,
    })
}

fn apply_file_filter<R: tauri::Runtime>(
    dialog: tauri_plugin_dialog::FileDialogBuilder<R>,
    kind: &str,
) -> tauri_plugin_dialog::FileDialogBuilder<R> {
    if kind.contains("config") {
        return dialog.add_filter("JSON config", &["json"]);
    }
    dialog.add_filter("SQLite database", &["db", "sqlite", "sqlite3"])
}

/// Discover the active installed BMZ profile, or inspect a selected portable data folder.
#[tauri::command]
pub fn detect_bmz_paths(data_dir: Option<String>) -> crate::domain::bmz::BmzPaths {
    crate::domain::bmz::detect_paths(data_dir.as_deref())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stale_ui_save_preserves_latest_backend_sync_checkpoints() {
        let current = ClientConfig {
            bmz_player_uuid: Some("new-profile".to_string()),
            bmz_last_history_id: Some(30),
            bmz_last_course_id: Some(4),
            bmz_last_synced_at: Some("2026-11-23T01:00:00Z".to_string()),
            bmz_checkpoint_scope: Some("scope-of-account".to_string()),
            last_synced_at: Some("2026-11-23T01:00:00Z".to_string()),
            ..Default::default()
        };
        let stale = ClientConfig {
            language: "en".to_string(),
            bmz_last_history_id: Some(5),
            ..Default::default()
        };
        let merged = merge_ui_config(stale, &current);
        assert_eq!(merged.language, "en");
        assert_eq!(merged.bmz_player_uuid, current.bmz_player_uuid);
        assert_eq!(merged.bmz_last_history_id, Some(30));
        assert_eq!(merged.bmz_last_course_id, Some(4));
        assert_eq!(merged.bmz_last_synced_at, current.bmz_last_synced_at);
        assert_eq!(merged.last_synced_at, current.last_synced_at);
        assert_eq!(merged.bmz_checkpoint_scope, current.bmz_checkpoint_scope);
    }
}
