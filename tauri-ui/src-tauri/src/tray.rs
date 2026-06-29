use tauri::{
    AppHandle, CustomMenuItem, Manager, SystemTray, SystemTrayEvent, SystemTrayMenu,
    SystemTrayMenuItem,
};

pub fn build() -> SystemTray {
    let show = CustomMenuItem::new("show_dashboard", "Show Dashboard");
    let clear = CustomMenuItem::new("clear_recent", "Clear Recent Memories");
    let quit = CustomMenuItem::new("exit", "Exit");

    let menu = SystemTrayMenu::new()
        .add_item(show)
        .add_item(clear)
        .add_native_item(SystemTrayMenuItem::Separator)
        .add_item(quit);

    SystemTray::new().with_menu(menu)
}

pub fn handle_event(app: &AppHandle, event: SystemTrayEvent) {
    match event {
        SystemTrayEvent::LeftClick { .. } => show_window(app),
        SystemTrayEvent::MenuItemClick { id, .. } => match id.as_str() {
            "show_dashboard" => show_window(app),
            "clear_recent" => {
                // Delegate to the frontend so it can show a native confirm dialog.
                app.emit_all("tray:clear-recent", ()).ok();
                show_window(app);
            }
            "exit" => std::process::exit(0),
            _ => {}
        },
        _ => {}
    }
}

fn show_window(app: &AppHandle) {
    if let Some(win) = app.get_window("main") {
        win.show().ok();
        win.set_focus().ok();
    }
}
