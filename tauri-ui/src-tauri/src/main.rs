// Prevents a console window from appearing on Windows in release builds.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod db;
mod tray;

use std::path::PathBuf;

use tauri::Manager;

/// Find the bundled `vec0.dll`: next to the executable (dev: target/debug,
/// prod: bundled resource sits beside the exe) or in the Tauri resource dir.
fn resolve_vec_extension(app: &tauri::App) -> PathBuf {
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            candidates.push(dir.join("vec0.dll"));
        }
    }
    if let Some(res) = app.path_resolver().resolve_resource("vec0.dll") {
        candidates.push(res);
    }
    candidates
        .into_iter()
        .find(|p| p.exists())
        .unwrap_or_else(|| PathBuf::from("vec0.dll"))
}

fn main() {
    tauri::Builder::default()
        .system_tray(tray::build())
        .on_system_tray_event(tray::handle_event)
        .setup(|app| {
            let vec0 = resolve_vec_extension(app);
            app.manage(db::VecExtension(vec0));
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            db::list_memories_full,
            db::list_activity,
            db::list_project_tags,
            db::list_blacklist,
            db::delete_memory,
            db::nuke_all,
            db::add_blacklist_term,
            db::remove_blacklist_term,
        ])
        .on_window_event(|event| {
            // Hide to tray instead of closing when the user clicks X.
            if let tauri::WindowEvent::CloseRequested { api, .. } = event.event() {
                event.window().hide().unwrap();
                api.prevent_close();
            }
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
