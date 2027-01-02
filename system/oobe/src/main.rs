use crossterm::{
    event::{self, Event, KeyCode, KeyEventKind, KeyModifiers},
    execute,
    terminal::{disable_raw_mode, enable_raw_mode, EnterAlternateScreen, LeaveAlternateScreen},
};
use os_oobe::{
    apply_oobe, format_oobe_title, generate_default_hostname, validate_hostname, validate_password,
    validate_username, ApplyConfig, InstallMeta, DEFAULT_DT_MODEL_PATH,
};
use ratatui::{
    backend::CrosstermBackend,
    layout::{Alignment, Constraint, Direction, Layout, Rect},
    style::{Color, Modifier, Style},
    text::{Line, Span},
    widgets::{Block, Borders, Clear, Paragraph, Wrap},
    Terminal,
};
use std::io;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

// Tokyo Night Storm palette
const BG: Color = Color::Rgb(31, 35, 53);
const SURFACE: Color = Color::Rgb(36, 40, 59);
const PRIMARY: Color = Color::Rgb(122, 162, 247);
const SECONDARY: Color = Color::Rgb(187, 154, 247);
const TEXT: Color = Color::Rgb(192, 202, 245);
const MUTED: Color = Color::Rgb(169, 177, 214);
const BORDER: Color = Color::Rgb(86, 95, 137);
const ERROR: Color = Color::Rgb(247, 118, 142);
const INFO: Color = Color::Rgb(125, 207, 255);

#[derive(Debug)]
struct Args {
    dry_run: bool,
    meta_path: PathBuf,
    host_json_path: PathBuf,
    password_hash_path: PathBuf,
    done_marker_path: PathBuf,
    flake_dir: PathBuf,
    hostname: Option<String>,
    user: Option<String>,
    password: Option<String>,
}

impl Default for Args {
    fn default() -> Self {
        Self {
            dry_run: false,
            meta_path: PathBuf::from("/var/lib/os/install-meta.json"),
            host_json_path: PathBuf::from("/etc/nixos/host.json"),
            password_hash_path: PathBuf::from("/var/lib/os/secrets/user-password.hash"),
            done_marker_path: PathBuf::from("/var/lib/os/.oobe-done"),
            flake_dir: PathBuf::from("/etc/nixos"),
            hostname: None,
            user: None,
            password: None,
        }
    }
}

fn parse_args() -> Result<Args, String> {
    let mut args = Args::default();
    let mut it = std::env::args().skip(1);
    while let Some(arg) = it.next() {
        match arg.as_str() {
            "--dry-run" => args.dry_run = true,
            "--meta" => args.meta_path = PathBuf::from(it.next().ok_or("--meta needs a path")?),
            "--host-json" => {
                args.host_json_path = PathBuf::from(it.next().ok_or("--host-json needs a path")?)
            }
            "--password-hash" => {
                args.password_hash_path =
                    PathBuf::from(it.next().ok_or("--password-hash needs a path")?)
            }
            "--done-marker" => {
                args.done_marker_path =
                    PathBuf::from(it.next().ok_or("--done-marker needs a path")?)
            }
            "--flake-dir" => {
                args.flake_dir = PathBuf::from(it.next().ok_or("--flake-dir needs a path")?)
            }
            "--hostname" => args.hostname = Some(it.next().ok_or("--hostname needs a value")?),
            "--user" => args.user = Some(it.next().ok_or("--user needs a value")?),
            "--password" => args.password = Some(it.next().ok_or("--password needs a value")?),
            "-h" | "--help" => {
                println!(
                    "os-oobe — Apple Silicon NixOS First-Boot Setup (Tokyo Night Storm)\n\
                     Usage: os-oobe [--dry-run] [--meta PATH] [--host-json PATH] [--flake-dir PATH]\n\
                                    [--password-hash PATH] [--hostname NAME --user NAME --password PASS]"
                );
                std::process::exit(0);
            }
            other => return Err(format!("Unknown argument: {other}")),
        }
    }
    Ok(args)
}

struct FormState {
    hostname: String,
    username: String,
    password: String,
    confirm: String,
    focus: usize, // 0=hostname, 1=username, 2=password, 3=confirm
    error: Option<String>,
}

impl FormState {
    fn new() -> Self {
        Self {
            hostname: generate_default_hostname(),
            username: String::new(),
            password: String::new(),
            confirm: String::new(),
            focus: 0,
            error: None,
        }
    }

    fn active_mut(&mut self) -> &mut String {
        match self.focus {
            0 => &mut self.hostname,
            1 => &mut self.username,
            2 => &mut self.password,
            _ => &mut self.confirm,
        }
    }

    fn validate_all(&self) -> Result<(String, String), String> {
        let h = validate_hostname(&self.hostname)?;
        let u = validate_username(&self.username)?;
        validate_password(&self.password, &self.confirm)?;
        Ok((h, u))
    }
}

fn centered_rect(width: u16, height: u16, area: Rect) -> Rect {
    let w = width.min(area.width);
    let h = height.min(area.height);
    Rect {
        x: area.x + (area.width.saturating_sub(w)) / 2,
        y: area.y + (area.height.saturating_sub(h)) / 2,
        width: w,
        height: h,
    }
}

fn run_tui(meta: &InstallMeta, form: &mut FormState) -> io::Result<(String, String, String)> {
    let title = format!(
        "  {}  ",
        format_oobe_title(meta, Path::new(DEFAULT_DT_MODEL_PATH))
    );
    enable_raw_mode()?;
    let mut stdout = io::stdout();
    execute!(stdout, EnterAlternateScreen)?;
    let backend = CrosstermBackend::new(stdout);
    let mut terminal = Terminal::new(backend)?;

    let result = loop {
        terminal.draw(|f| {
            let full = f.area();
            f.render_widget(
                Block::default().style(Style::default().bg(BG).fg(TEXT)),
                full,
            );

            let card = centered_rect(76, 22, full);
            f.render_widget(Clear, card);
            f.render_widget(
                Block::default()
                    .title(Span::styled(
                        title.as_str(),
                        Style::default().fg(PRIMARY).add_modifier(Modifier::BOLD),
                    ))
                    .borders(Borders::ALL)
                    .border_style(Style::default().fg(PRIMARY))
                    .style(Style::default().bg(SURFACE).fg(TEXT)),
                card,
            );

            let inner = Rect {
                x: card.x + 2,
                y: card.y + 1,
                width: card.width.saturating_sub(4),
                height: card.height.saturating_sub(2),
            };
            let chunks = Layout::default()
                .direction(Direction::Vertical)
                .constraints([
                    Constraint::Length(3), // Harvested macOS summary
                    Constraint::Length(3), // Machine Name
                    Constraint::Length(3), // Username
                    Constraint::Length(3), // Password
                    Constraint::Length(3), // Confirm Password
                    Constraint::Length(3), // Error / Status
                    Constraint::Length(2), // Help footer
                ])
                .split(inner);

            let summary = Paragraph::new(vec![
                Line::from(vec![
                    Span::styled("Detected from macOS: ", Style::default().fg(SECONDARY).add_modifier(Modifier::BOLD)),
                    Span::styled(
                        format!(
                            "TZ {}  •  Locale {}  •  Keymap {}",
                            meta.effective_timezone(),
                            meta.effective_locale(),
                            meta.effective_keyboard()
                        ),
                        Style::default().fg(INFO),
                    ),
                ]),
            ])
            .block(
                Block::default()
                    .borders(Borders::BOTTOM)
                    .border_style(Style::default().fg(BORDER))
                    .style(Style::default().bg(SURFACE)),
            )
            .wrap(Wrap { trim: true });
            f.render_widget(summary, chunks[0]);

            let masked_pw: String = "•".repeat(form.password.chars().count());
            let masked_cf: String = "•".repeat(form.confirm.chars().count());
            let fields = [
                ("Machine Name (RFC-1123)", form.hostname.as_str()),
                ("Username (POSIX)", form.username.as_str()),
                ("Password", masked_pw.as_str()),
                ("Confirm Password", masked_cf.as_str()),
            ];

            for (i, (label, val)) in fields.iter().enumerate() {
                let active = form.focus == i;
                let border_color = if active { PRIMARY } else { BORDER };
                let title_style = if active {
                    Style::default().fg(PRIMARY).add_modifier(Modifier::BOLD)
                } else {
                    Style::default().fg(MUTED)
                };
                let display = if active {
                    format!("{val}▌")
                } else {
                    (*val).to_string()
                };
                let p = Paragraph::new(display)
                    .style(Style::default().bg(BG).fg(TEXT))
                    .block(
                        Block::default()
                            .title(Span::styled(format!(" {label} "), title_style))
                            .borders(Borders::ALL)
                            .border_style(Style::default().fg(border_color)),
                    );
                f.render_widget(p, chunks[i + 1]);
            }

            let status_line = if let Some(ref err) = form.error {
                Line::from(Span::styled(
                    err.as_str(),
                    Style::default().fg(ERROR).add_modifier(Modifier::BOLD),
                ))
            } else {
                Line::from(Span::styled(
                    "Press Enter on Confirm Password to apply and launch desktop.",
                    Style::default().fg(MUTED),
                ))
            };
            f.render_widget(
                Paragraph::new(status_line)
                    .alignment(Alignment::Center)
                    .wrap(Wrap { trim: true }),
                chunks[5],
            );

            f.render_widget(
                Paragraph::new(Line::from(vec![
                    Span::styled("Tab/↑/↓", Style::default().fg(INFO)),
                    Span::styled(" Switch field   ", Style::default().fg(MUTED)),
                    Span::styled("Enter", Style::default().fg(INFO)),
                    Span::styled(" Next / Submit", Style::default().fg(MUTED)),
                ]))
                .alignment(Alignment::Center),
                chunks[6],
            );
        })?;

        if let Event::Key(key) = event::read()? {
            if key.kind != KeyEventKind::Press {
                continue;
            }
            if key.modifiers.contains(KeyModifiers::CONTROL) {
                match key.code {
                    // Never exit OOBE on Ctrl+C (would hand off to tuigreet with
                    // zero user accounts created); clear the active field instead.
                    KeyCode::Char('c') => {
                        let was_empty = form.active_mut().is_empty();
                        form.active_mut().clear();
                        form.error = if was_empty {
                            Some("Complete first-boot setup to create your account.".into())
                        } else {
                            None
                        };
                    }
                    KeyCode::Char('u') | KeyCode::Char('w') => {
                        form.active_mut().clear();
                        form.error = None;
                    }
                    _ => {}
                }
                continue;
            }
            match key.code {
                KeyCode::Tab | KeyCode::Down => {
                    form.focus = (form.focus + 1) % 4;
                    form.error = None;
                }
                KeyCode::BackTab | KeyCode::Up => {
                    form.focus = (form.focus + 3) % 4;
                    form.error = None;
                }
                KeyCode::Backspace => {
                    form.active_mut().pop();
                    form.error = None;
                }
                KeyCode::Char(c) => {
                    form.active_mut().push(c);
                    form.error = None;
                }
                KeyCode::Enter => {
                    if form.focus < 3 {
                        form.focus += 1;
                    } else {
                        match form.validate_all() {
                            Ok((h, u)) => break (h, u, form.password.clone()),
                            Err(e) => form.error = Some(e),
                        }
                    }
                }
                _ => {}
            }
        }
    };

    let _ = disable_raw_mode();
    let _ = execute!(terminal.backend_mut(), LeaveAlternateScreen);
    let _ = terminal.show_cursor();
    Ok(result)
}

fn main() -> ExitCode {
    let args = match parse_args() {
        Ok(a) => a,
        Err(e) => {
            eprintln!("os-oobe: {e}");
            return ExitCode::from(2);
        }
    };

    let meta = InstallMeta::load_or_default(&args.meta_path);
    let cfg = ApplyConfig {
        host_json_path: &args.host_json_path,
        password_hash_path: &args.password_hash_path,
        done_marker_path: &args.done_marker_path,
        flake_dir: &args.flake_dir,
        dry_run: args.dry_run,
    };

    if let (Some(h), Some(u), Some(p)) = (&args.hostname, &args.user, &args.password) {
        return match apply_oobe(&cfg, h, u, p, &meta) {
            Ok(msg) => {
                println!("{msg}");
                ExitCode::SUCCESS
            }
            Err(e) => {
                eprintln!("os-oobe: {e}");
                ExitCode::from(1)
            }
        };
    }

    if args.dry_run {
        let dry_host = args.hostname.unwrap_or_else(generate_default_hostname);
        let dry_user = args.user.unwrap_or_else(|| "alice".into());
        let dry_pass = args.password.unwrap_or_else(|| "dryrun-pass".into());
        return match apply_oobe(&cfg, &dry_host, &dry_user, &dry_pass, &meta) {
            Ok(msg) => {
                println!("{msg}");
                ExitCode::SUCCESS
            }
            Err(e) => {
                eprintln!("os-oobe: {e}");
                ExitCode::from(1)
            }
        };
    }

    let mut form = FormState::new();
    let mut tty_failures = 0u8;
    loop {
        match run_tui(&meta, &mut form) {
            Ok((hostname, username, password)) => {
                tty_failures = 0;
                match apply_oobe(&cfg, &hostname, &username, &password, &meta) {
                    Ok(msg) => {
                        println!("{msg}");
                        return ExitCode::SUCCESS;
                    }
                    Err(e) => {
                        form.password.clear();
                        form.confirm.clear();
                        form.focus = 2;
                        form.error = Some(e);
                    }
                }
            }
            Err(e) => {
                tty_failures = tty_failures.saturating_add(1);
                if tty_failures >= 5 {
                    eprintln!("os-oobe: TUI error: {e}");
                    return ExitCode::from(1);
                }
                std::thread::sleep(std::time::Duration::from_millis(300));
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use os_oobe::{HOSTNAME_ADJECTIVES, HOSTNAME_SCIENTISTS};

    #[test]
    fn args_default_uses_var_lib_os_paths() {
        let args = Args::default();
        assert_eq!(
            args.meta_path,
            PathBuf::from("/var/lib/os/install-meta.json")
        );
        assert_eq!(
            args.password_hash_path,
            PathBuf::from("/var/lib/os/secrets/user-password.hash")
        );
        assert_eq!(
            args.done_marker_path,
            PathBuf::from("/var/lib/os/.oobe-done")
        );
    }

    #[test]
    fn form_state_default_hostname_is_adj_scientist_and_not_j616c() {
        let form = FormState::new();
        assert_ne!(form.hostname, "j616c");
        assert!(validate_hostname(&form.hostname).is_ok());
        let parts: Vec<&str> = form.hostname.split('-').collect();
        assert_eq!(parts.len(), 2);
        assert!(HOSTNAME_ADJECTIVES.contains(&parts[0]));
        assert!(HOSTNAME_SCIENTISTS.contains(&parts[1]));
    }
}
