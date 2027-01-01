use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::fs;
use std::io::Write;
use std::path::Path;
use std::process::{Command, Stdio};

/// Harvested macOS installer metadata written to `/var/lib/os/install-meta.json`.
#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct InstallMeta {
    #[serde(default, alias = "timeZone")]
    pub timezone: Option<String>,
    #[serde(default)]
    pub locale: Option<String>,
    #[serde(default)]
    pub language: Option<String>,
    #[serde(default, alias = "keymap")]
    pub keyboard: Option<String>,
    #[serde(default)]
    pub machine_model: Option<String>,
    #[serde(default)]
    pub macos_version: Option<String>,
}

impl InstallMeta {
    pub fn load_or_default(path: &Path) -> Self {
        fs::read_to_string(path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default()
    }

    pub fn effective_timezone(&self) -> String {
        self.timezone
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or("UTC")
            .to_string()
    }

    pub fn effective_locale(&self) -> String {
        self.locale
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or("en_US.UTF-8")
            .to_string()
    }

    pub fn effective_language(&self) -> String {
        self.language
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .unwrap_or_else(|| self.effective_locale())
    }

    pub fn effective_keyboard(&self) -> String {
        self.keyboard
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or("us")
            .to_string()
    }
}

/// Validate RFC-1123 single-label hostname (lowercase ASCII alphanumerics and '-', 1..=63 chars).
pub fn validate_hostname(input: &str) -> Result<String, String> {
    let h = input.trim();
    if h.is_empty() {
        return Err("Machine name cannot be empty.".into());
    }
    if h.len() > 63 {
        return Err("Machine name must be 63 characters or fewer.".into());
    }
    if h.starts_with('-') || h.ends_with('-') {
        return Err("Machine name cannot start or end with '-'.".into());
    }
    if !h
        .bytes()
        .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
    {
        return Err("Use lowercase letters (a-z), digits (0-9), and '-' only.".into());
    }
    if h == "oem" {
        return Err("Machine name 'oem' is reserved for installer builds.".into());
    }
    Ok(h.to_string())
}

const RESERVED_USERS: &[&str] = &[
    "root",
    "user",
    "daemon",
    "bin",
    "sys",
    "sync",
    "nobody",
    "nogroup",
    "greeter",
    "sshd",
    "polkituser",
    "rtkit",
    "systemd-network",
    "systemd-resolve",
    "messagebus",
];

/// Validate POSIX username (`^[a-z_][a-z0-9_-]{0,31}$`, excluding reserved system accounts).
pub fn validate_username(input: &str) -> Result<String, String> {
    let u = input.trim();
    if u.is_empty() {
        return Err("Username cannot be empty.".into());
    }
    if u.len() > 32 {
        return Err("Username must be 32 characters or fewer.".into());
    }
    let bytes = u.as_bytes();
    if !(bytes[0].is_ascii_lowercase() || bytes[0] == b'_') {
        return Err("Username must start with a lowercase letter (a-z) or '_'.".into());
    }
    if !bytes
        .iter()
        .all(|&b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_' || b == b'-')
    {
        return Err("Username may only contain a-z, 0-9, '_', and '-'.".into());
    }
    if RESERVED_USERS.contains(&u) || u.starts_with("nixbld") {
        return Err(format!("Username '{u}' is reserved by the system."));
    }
    Ok(u.to_string())
}

/// Validate non-empty password, no newline/NUL framing characters, and matching confirmation.
pub fn validate_password(password: &str, confirm: &str) -> Result<(), String> {
    if password.is_empty() {
        return Err("Password cannot be empty.".into());
    }
    if password
        .bytes()
        .any(|b| b == b'\n' || b == b'\r' || b == 0)
    {
        return Err("Password cannot contain newline or NUL characters.".into());
    }
    if password != confirm {
        return Err("Passwords do not match.".into());
    }
    Ok(())
}

/// Merge OOBE values and harvested macOS settings into an existing `host.json` object
/// without dropping any pre-existing hardware/flake keys (`graphics`, `audioAop`, etc.).
pub fn merge_host_json(
    existing_raw: Option<&str>,
    hostname: &str,
    username: &str,
    meta: &InstallMeta,
) -> Result<String, String> {
    let mut obj: Map<String, Value> = match existing_raw {
        Some(raw) if !raw.trim().is_empty() => serde_json::from_str::<Value>(raw)
            .map_err(|e| format!("Invalid existing host.json: {e}"))?
            .as_object()
            .cloned()
            .ok_or_else(|| "Existing host.json must be a JSON object".to_string())?,
        _ => Map::new(),
    };

    obj.insert("hostname".into(), Value::String(hostname.to_string()));
    obj.insert("user".into(), Value::String(username.to_string()));

    if let Some(tz) = meta.timezone.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        obj.insert("timeZone".into(), Value::String(tz.to_string()));
    } else if !obj.contains_key("timeZone") {
        obj.insert("timeZone".into(), Value::String("UTC".into()));
    }
    if let Some(loc) = meta.locale.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        obj.insert("locale".into(), Value::String(loc.to_string()));
    } else if !obj.contains_key("locale") {
        obj.insert("locale".into(), Value::String("en_US.UTF-8".into()));
    }
    if let Some(lang) = meta
        .language
        .as_deref()
        .or(meta.locale.as_deref())
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        obj.insert("language".into(), Value::String(lang.to_string()));
    } else if !obj.contains_key("language") {
        obj.insert("language".into(), Value::String("en_US.UTF-8".into()));
    }
    if let Some(kb) = meta.keyboard.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        obj.insert("keyboard".into(), Value::String(kb.to_string()));
    } else if !obj.contains_key("keyboard") {
        obj.insert("keyboard".into(), Value::String("us".into()));
    }

    let mut out = serde_json::to_string_pretty(&Value::Object(obj))
        .map_err(|e| format!("Failed to serialize host.json: {e}"))?;
    out.push('\n');
    Ok(out)
}

/// Recursively copy `src` into `dst`, dereferencing symlinks into real writable files
/// (`0644`, or `0755` when the source has an executable bit) so apps like `pi`, DMS,
/// niri, and Ghostty can edit configs freely without hitting read-only `/nix/store` links.
/// Keeps the top-level home directory `0700` while subdirectories use `0755`.
fn copy_tree_dereferencing(src: &Path, dst: &Path, is_home_root: bool) -> Result<(), String> {
    fs::create_dir_all(dst).map_err(|e| format!("mkdir {}: {e}", dst.display()))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let dir_mode = if is_home_root { 0o700 } else { 0o755 };
        let _ = fs::set_permissions(dst, fs::Permissions::from_mode(dir_mode));
    }
    let entries = fs::read_dir(src).map_err(|e| format!("readdir {}: {e}", src.display()))?;
    for entry in entries {
        let entry = entry.map_err(|e| format!("dir entry in {}: {e}", src.display()))?;
        let src_path = entry.path();
        let dst_path = dst.join(entry.file_name());
        // Follow symlinks so Nix store entries in `/etc/os` materialize as real files.
        let meta = fs::metadata(&src_path)
            .map_err(|e| format!("stat {}: {e}", src_path.display()))?;
        if meta.is_dir() {
            copy_tree_dereferencing(&src_path, &dst_path, false)?;
        } else if meta.is_file() {
            if dst_path.symlink_metadata().is_ok() {
                let _ = fs::remove_file(&dst_path);
            }
            fs::copy(&src_path, &dst_path)
                .map_err(|e| format!("copy {} -> {}: {e}", src_path.display(), dst_path.display()))?;
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let mode = if meta.permissions().mode() & 0o111 != 0 {
                    0o755
                } else {
                    0o644
                };
                fs::set_permissions(&dst_path, fs::Permissions::from_mode(mode))
                    .map_err(|e| format!("chmod {}: {e}", dst_path.display()))?;
            }
        }
    }
    Ok(())
}

/// Seed `/home/<username>` from `/etc/os` as real writable files (Dux Shell
/// config/state, `niri/config.kdl`, Ghostty config/theme, and `AGENTS.md`),
/// applying any harvested XKB keyboard layout (`kb`) to `niri/config.kdl`.
pub fn apply_keyboard_to_niri_config(niri_kdl_path: &Path, keyboard: &str) {
    let kb = keyboard.trim();
    if kb.is_empty()
        || kb == "us"
        || kb.len() > 32
        || !kb
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        return;
    }
    if let Ok(raw) = fs::read_to_string(niri_kdl_path) {
        let updated = raw.replace("layout \"us\"", &format!("layout \"{kb}\""));
        if updated != raw {
            let _ = fs::write(niri_kdl_path, updated);
        }
    }
}

pub fn seed_user_home_from_os_template(
    template_dir: &Path,
    target_home: &Path,
) -> Result<(), String> {
    if !template_dir.is_dir() || template_dir == target_home {
        return Ok(());
    }
    copy_tree_dereferencing(template_dir, target_home, true)
}

/// Write `hostname` to `path` unless `path` is already a symlink (such as a NixOS
/// `/etc/static/hostname` managed link). Returns `Ok(true)` if written, `Ok(false)`
/// if skipped due to an existing symlink.
pub fn write_hostname_file_if_not_symlink(path: &Path, hostname: &str) -> Result<bool, String> {
    let is_symlink = fs::symlink_metadata(path)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false);
    if is_symlink {
        return Ok(false);
    }
    fs::write(path, format!("{hostname}\n"))
        .map_err(|e| format!("write {}: {e}", path.display()))?;
    Ok(true)
}

/// Run a child command with stdin/stdout disconnected from `/dev/tty8` and stderr
/// captured so diagnostic or ANSI hint text never flashes onto the OOBE TTY.
fn run_command_quiet(program: &str, args: &[&str]) -> std::io::Result<std::process::Output> {
    Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .output()
}

fn service_is_active(unit: &str) -> bool {
    run_command_quiet("systemctl", &["is-active", "--quiet", unit])
        .map(|o| o.status.success())
        .unwrap_or(false)
}

#[derive(Debug, Clone)]
pub struct ApplyConfig<'a> {
    pub host_json_path: &'a Path,
    pub password_hash_path: &'a Path,
    pub done_marker_path: &'a Path,
    pub flake_dir: &'a Path,
    pub dry_run: bool,
}

/// Apply OOBE configuration atomically (or simulate cleanly under `dry_run`).
pub fn apply_oobe(
    cfg: &ApplyConfig<'_>,
    hostname: &str,
    username: &str,
    password: &str,
    meta: &InstallMeta,
) -> Result<String, String> {
    let hostname = validate_hostname(hostname)?;
    let username = validate_username(username)?;
    validate_password(password, password)?;

    let existing = fs::read_to_string(cfg.host_json_path).ok();
    let merged = merge_host_json(existing.as_deref(), &hostname, &username, meta)?;

    if cfg.dry_run {
        return Ok(format!(
            "[dry-run] validated hostname={hostname} user={username}\n\
             [dry-run] would write {} ({} bytes)\n\
             [dry-run] would write SHA-512 password hash to {}\n\
             [dry-run] would set hostname={hostname}\n\
             [dry-run] would seed /home/{username} from /etc/os (real writable files)\n\
             [dry-run] would run: chpasswd for {username}\n\
             [dry-run] would touch {}",
            cfg.host_json_path.display(),
            merged.len(),
            cfg.password_hash_path.display(),
            cfg.done_marker_path.display(),
        ));
    }

    // 1. Atomic write of /etc/nixos/host.json (used by `sudo nixos-rebuild switch --flake "path:$HOME/os/system#j616c"` once online)
    if let Some(parent) = cfg.host_json_path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("mkdir {}: {e}", parent.display()))?;
    }
    let tmp = cfg.host_json_path.with_extension("json.tmp");
    fs::write(&tmp, &merged).map_err(|e| format!("write {}: {e}", tmp.display()))?;
    fs::rename(&tmp, cfg.host_json_path)
        .map_err(|e| format!("rename -> {}: {e}", cfg.host_json_path.display()))?;

    // 2. Write SHA-512 password hash for NixOS hashedPasswordFile (/var/lib/m4max/secrets/user-password.hash)
    //    inside a 0700 parent dir using a 0600 temp file so the hash is never briefly 0644.
    if let Some(parent) = cfg.password_hash_path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("mkdir {}: {e}", parent.display()))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(parent, fs::Permissions::from_mode(0o700));
        }
    }
    let mut pw_proc = Command::new("openssl")
        .args(["passwd", "-6", "-stdin"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("spawn openssl passwd: {e}"))?;
    if let Some(mut stdin) = pw_proc.stdin.take() {
        stdin
            .write_all(format!("{password}\n").as_bytes())
            .map_err(|e| format!("write openssl stdin: {e}"))?;
    }
    let pw_out = pw_proc
        .wait_with_output()
        .map_err(|e| format!("wait openssl: {e}"))?;
    if !pw_out.status.success() {
        return Err(format!(
            "openssl passwd failed: {}",
            String::from_utf8_lossy(&pw_out.stderr)
        ));
    }
    let pw_hash = String::from_utf8_lossy(&pw_out.stdout).trim().to_string();
    if !pw_hash.starts_with("$6$") {
        return Err("openssl passwd returned unexpected hash format".into());
    }
    let pw_tmp = cfg.password_hash_path.with_extension("hash.tmp");
    {
        let mut opts = fs::OpenOptions::new();
        opts.write(true).create(true).truncate(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        let mut fh = opts
            .open(&pw_tmp)
            .map_err(|e| format!("open {}: {e}", pw_tmp.display()))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fh.set_permissions(fs::Permissions::from_mode(0o600))
                .map_err(|e| format!("chmod {}: {e}", pw_tmp.display()))?;
        }
        fh.write_all(format!("{pw_hash}\n").as_bytes())
            .map_err(|e| format!("write {}: {e}", pw_tmp.display()))?;
        fh.sync_all()
            .map_err(|e| format!("fsync {}: {e}", pw_tmp.display()))?;
    }
    fs::rename(&pw_tmp, cfg.password_hash_path)
        .map_err(|e| format!("rename -> {}: {e}", cfg.password_hash_path.display()))?;

    // 3. Apply persistent hostname even if D-Bus is unavailable during setup,
    //    ensure user exists, seed writable user defaults from /etc/os, and set password via
    //    chpasswd immediately (instant, zero offline nixos-rebuild stall).
    let hn_ok = run_command_quiet("hostnamectl", &["hostname", &hostname])
        .map(|o| o.status.success())
        .unwrap_or(false);
    if !hn_ok {
        // Persist /etc/hostname when it is absent or a regular file, never clobbering
        // a NixOS-managed `/etc/static/hostname` symlink, and update the live kernel
        // UTS hostname directly even if D-Bus / systemd-hostnamed is unavailable.
        write_hostname_file_if_not_symlink(Path::new("/etc/hostname"), &hostname)?;
        let _ = fs::write("/proc/sys/kernel/hostname", format!("{hostname}\n"));
        let _ = run_command_quiet("hostnamectl", &["--transient", "hostname", &hostname]);
    }

    let user_exists = run_command_quiet("id", &["-u", &username])
        .map(|o| o.status.success())
        .unwrap_or(false);
    if !user_exists {
        let mut groups = String::from("wheel,video,audio,render,input,uinput");
        if fs::read_to_string("/etc/group")
            .map(|g| g.lines().any(|l| l.starts_with("sep-key:")))
            .unwrap_or(false)
        {
            groups.push_str(",sep-key");
        }
        let add_out = run_command_quiet(
            "useradd",
            &[
                "-m",
                "-g",
                "users",
                "-G",
                &groups,
                "-s",
                "/run/current-system/sw/bin/zsh",
                &username,
            ],
        )
        .map_err(|e| format!("spawn useradd: {e}"))?;
        if !add_out.status.success() {
            let stderr = String::from_utf8_lossy(&add_out.stderr).trim().to_string();
            return Err(if stderr.is_empty() {
                format!("useradd {username} failed (exit {})", add_out.status)
            } else {
                format!("useradd {username} failed: {stderr}")
            });
        }
    }

    let user_home = std::path::PathBuf::from(format!("/home/{username}"));
    seed_user_home_from_os_template(Path::new("/etc/os"), &user_home)?;
    apply_keyboard_to_niri_config(
        &user_home.join(".config/niri/config.kdl"),
        &meta.effective_keyboard(),
    );

    // Pre-fill tuigreet (`--remember`) with the newly created OOBE username so
    // the login prompt starts directly on the Password field.
    let tuigreet_dir = Path::new("/var/cache/tuigreet");
    if fs::create_dir_all(tuigreet_dir).is_ok() {
        let lastuser = tuigreet_dir.join("lastuser");
        if fs::write(&lastuser, username.as_bytes()).is_ok() {
            let _ = run_command_quiet("chown", &["-R", "greeter:greeter", "/var/cache/tuigreet"]);
        }
    }

    // During first boot, `os-oobe.service` runs `Before=tailscaled.service` and
    // `Before=bluetooth.service`, so neither daemon has started yet; avoid any
    // synchronous `systemctl start` that would deadlock systemd. When invoked manually
    // post-boot while those units are already active, update them cleanly here.
    if service_is_active("tailscaled.service") {
        let _ = run_command_quiet("tailscale", &["set", &format!("--operator={username}")]);
    }
    if service_is_active("bluetooth.service") {
        let _ = run_command_quiet(
            "systemctl",
            &["try-restart", "--no-block", "bluetooth.service"],
        );
    }

    let mut chp = Command::new("chpasswd")
        .arg("-e")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("spawn chpasswd: {e}"))?;
    if let Some(mut stdin) = chp.stdin.take() {
        stdin
            .write_all(format!("{username}:{pw_hash}\n").as_bytes())
            .map_err(|e| format!("write chpasswd stdin: {e}"))?;
    }
    let chp_out = chp
        .wait_with_output()
        .map_err(|e| format!("wait chpasswd: {e}"))?;
    if !chp_out.status.success() {
        return Err(format!(
            "chpasswd failed: {}",
            String::from_utf8_lossy(&chp_out.stderr)
        ));
    }

    // 3b. Move staged /var/lib/os/workspace + /etc/nixos into /home/<username>/os
    //     (zero duplication) and symlink /etc/nixos -> /home/<username>/os/system so the
    //     user owns their full writable NixOS git repo + upstream source trees (linux/mesa/aura/llama.cpp).
    let user_os = user_home.join("os");
    let staged_ws = Path::new("/var/lib/os/workspace");
    if user_home.is_dir() && !user_os.exists() {
        if staged_ws.is_dir() {
            let _ = fs::rename(staged_ws, &user_os);
        } else {
            let _ = fs::create_dir_all(&user_os);
        }
        let user_system = user_os.join("system");
        let etc_nixos = Path::new("/etc/nixos");
        if !user_system.exists()
            && etc_nixos.is_dir()
            && fs::symlink_metadata(etc_nixos)
                .map(|m| !m.file_type().is_symlink())
                .unwrap_or(false)
        {
            if fs::rename(etc_nixos, &user_system).is_ok() {
                #[cfg(unix)]
                {
                    let _ = std::os::unix::fs::symlink(&user_system, etc_nixos);
                }
            }
        }
    }

    if user_home.is_dir() {
        let user_group = format!("{username}:users");
        let home_str = user_home.to_string_lossy();
        let _ = run_command_quiet("chown", &["-R", &user_group, &home_str]);
    }

    // 4. Mark OOBE complete now that host.json, home dotfiles, password hash, and /etc/shadow are durable
    if let Some(parent) = cfg.done_marker_path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("mkdir {}: {e}", parent.display()))?;
    }
    fs::write(cfg.done_marker_path, "done\n")
        .map_err(|e| format!("write {}: {e}", cfg.done_marker_path.display()))?;

    Ok(format!("Configured {hostname} for user {username}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    #[test]
    fn hostname_validation_rfc1123() {
        assert_eq!(validate_hostname("m4-max").unwrap(), "m4-max");
        assert_eq!(validate_hostname("j616c").unwrap(), "j616c");
        assert_eq!(validate_hostname("a").unwrap(), "a");
        assert!(validate_hostname("").is_err());
        assert!(validate_hostname("oem").is_err());
        assert!(validate_hostname("-bad").is_err());
        assert!(validate_hostname("bad-").is_err());
        assert!(validate_hostname("BadCase").is_err());
        assert!(validate_hostname("bad_under").is_err());
        assert!(validate_hostname(&"a".repeat(64)).is_err());
    }

    #[test]
    fn username_validation_posix() {
        assert_eq!(validate_username("alice").unwrap(), "alice");
        assert_eq!(validate_username("dev_01-x").unwrap(), "dev_01-x");
        assert!(validate_username("").is_err());
        assert!(validate_username("root").is_err());
        assert!(validate_username("user").is_err());
        assert!(validate_username("greeter").is_err());
        assert!(validate_username("nobody").is_err());
        assert!(validate_username("sshd").is_err());
        assert!(validate_username("nixbld1").is_err());
        assert!(validate_username("1bad").is_err());
        assert!(validate_username("Bad").is_err());
        assert!(validate_username(&"a".repeat(33)).is_err());
    }

    #[test]
    fn password_validation_checks_non_empty_and_match() {
        assert!(validate_password("secret:123", "secret:123").is_ok());
        assert!(validate_password("", "").is_err());
        assert!(validate_password("secret123", "secret124").is_err());
        assert!(validate_password("bad\npass", "bad\npass").is_err());
        assert!(validate_password("bad\0pass", "bad\0pass").is_err());
    }

    #[test]
    fn merge_host_json_preserves_existing_hardware_keys() {
        let existing = r#"{
  "user": "user",
  "hostname": "os",
  "locale": "en_US.UTF-8",
  "language": "en_US.UTF-8",
  "keyboard": "us",
  "timeZone": "UTC",
  "scale": 2.0,
  "graphics": "aurora",
  "audioAop": true,
  "audioAopAutoProtect": true,
  "waydroid": false
}"#;
        let meta = InstallMeta {
            timezone: Some("America/New_York".into()),
            locale: Some("en_US.UTF-8".into()),
            language: Some("en_US.UTF-8".into()),
            keyboard: Some("us".into()),
            machine_model: Some("Mac16,5".into()),
            macos_version: Some("27.2.1".into()),
        };
        let merged = merge_host_json(Some(existing), "my-m4", "alice", &meta).unwrap();
        let v: Value = serde_json::from_str(&merged).unwrap();
        assert_eq!(v["hostname"], "my-m4");
        assert_eq!(v["user"], "alice");
        assert_eq!(v["timeZone"], "America/New_York");
        assert_eq!(v["locale"], "en_US.UTF-8");
        assert_eq!(v["keyboard"], "us");
        // All existing hardware keys preserved
        assert_eq!(v["graphics"], "aurora");
        assert_eq!(v["audioAop"], true);
        assert_eq!(v["audioAopAutoProtect"], true);
        assert_eq!(v["scale"], 2.0);
        assert_eq!(v["waydroid"], false);
    }

    #[test]
    fn install_meta_parses_aliases() {
        let raw = r#"{"timeZone":"Europe/Berlin","locale":"de_DE.UTF-8","keymap":"de"}"#;
        let meta: InstallMeta = serde_json::from_str(raw).unwrap();
        assert_eq!(meta.effective_timezone(), "Europe/Berlin");
        assert_eq!(meta.effective_locale(), "de_DE.UTF-8");
        assert_eq!(meta.effective_language(), "de_DE.UTF-8");
        assert_eq!(meta.effective_keyboard(), "de");
    }

    #[test]
    fn apply_oobe_dry_run_does_not_mutate_disk() {
        let dir = TempDir::new().unwrap();
        let host_json = dir.path().join("host.json");
        fs::write(&host_json, r#"{"graphics":"aurora","audioAop":true}"#).unwrap();
        let pw_hash = dir.path().join("user-password.hash");
        let done = dir.path().join(".oobe-done");
        let cfg = ApplyConfig {
            host_json_path: &host_json,
            password_hash_path: &pw_hash,
            done_marker_path: &done,
            flake_dir: dir.path(),
            dry_run: true,
        };
        let meta = InstallMeta {
            timezone: Some("America/New_York".into()),
            ..Default::default()
        };
        let summary = apply_oobe(&cfg, "j616c", "alice", "hunter2", &meta).unwrap();
        assert!(summary.contains("[dry-run]"));
        assert!(!pw_hash.exists());
        assert!(!done.exists());
    }

    #[test]
    fn seed_user_home_from_os_template_materializes_writable_files() {
        let dir = TempDir::new().unwrap();
        let store = dir.path().join("nix-store");
        let etc_os = dir.path().join("etc-os");
        let target = dir.path().join("home-alice");

        fs::create_dir_all(&store).unwrap();
        fs::create_dir_all(etc_os.join(".config/ghostty")).unwrap();
        fs::create_dir_all(etc_os.join(".config/dms")).unwrap();
        fs::create_dir_all(etc_os.join(".local/state/dms")).unwrap();

        let store_cfg = store.join("ghostty-config");
        fs::write(&store_cfg, "theme = tokyonight-storm\n").unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&store_cfg, fs::Permissions::from_mode(0o444)).unwrap();
            std::os::unix::fs::symlink(&store_cfg, etc_os.join(".config/ghostty/config")).unwrap();
        }
        #[cfg(not(unix))]
        fs::copy(&store_cfg, etc_os.join(".config/ghostty/config")).unwrap();

        fs::write(
            etc_os.join(".config/dms/settings.json"),
            r#"{"customThemeFile":"/etc/os/.config/dms/themes/tokyoNightStorm/theme.json"}"#,
        )
        .unwrap();
        fs::write(
            etc_os.join(".local/state/dms/session.json"),
            r#"{"wallpaperPath":"/etc/os/Pictures/Wallpapers/art002e009288orig.jpg"}"#,
        )
        .unwrap();

        seed_user_home_from_os_template(&etc_os, &target).unwrap();

        let cfg_dst = target.join(".config/ghostty/config");
        let cfg_meta = fs::symlink_metadata(&cfg_dst).unwrap();
        assert!(!cfg_meta.file_type().is_symlink());
        assert!(cfg_meta.is_file());
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(
                fs::metadata(&target).unwrap().permissions().mode() & 0o777,
                0o700
            );
            assert_eq!(
                fs::metadata(target.join(".config")).unwrap().permissions().mode() & 0o777,
                0o755
            );
            assert_eq!(cfg_meta.permissions().mode() & 0o777, 0o644);
        }
        // Confirm user apps can overwrite seeded config freely
        fs::write(&cfg_dst, "theme = custom\n").unwrap();

        let settings =
            fs::read_to_string(target.join(".config/dms/settings.json")).unwrap();
        assert!(settings.contains("/etc/os/.config/dms/themes/tokyoNightStorm/theme.json"));
        assert!(!settings.contains("/home/user/"));

        let session =
            fs::read_to_string(target.join(".local/state/dms/session.json")).unwrap();
        assert!(session.contains("/etc/os/Pictures/Wallpapers/art002e009288orig.jpg"));
        assert!(!session.contains("/home/user/"));
    }

    #[test]
    fn apply_keyboard_to_niri_config_updates_non_us_and_rejects_unsafe() {
        let dir = TempDir::new().unwrap();
        let kdl = dir.path().join("config.kdl");
        let base = "input {\n    keyboard {\n        xkb {\n            layout \"us\"\n        }\n    }\n}\n";
        fs::write(&kdl, base).unwrap();

        // "us" and unsafe strings must leave the file untouched
        apply_keyboard_to_niri_config(&kdl, "us");
        assert_eq!(fs::read_to_string(&kdl).unwrap(), base);
        apply_keyboard_to_niri_config(&kdl, "de\"; spawn \"sh");
        assert_eq!(fs::read_to_string(&kdl).unwrap(), base);

        // Valid non-US XKB layout updates `layout "us"` -> `layout "de"`
        apply_keyboard_to_niri_config(&kdl, "de");
        let updated = fs::read_to_string(&kdl).unwrap();
        assert!(updated.contains("layout \"de\""));
        assert!(!updated.contains("layout \"us\""));
    }

    #[test]
    fn write_hostname_file_creates_and_updates_regular_file() {
        let dir = TempDir::new().unwrap();
        let hn_path = dir.path().join("hostname");

        assert_eq!(
            write_hostname_file_if_not_symlink(&hn_path, "first-name").unwrap(),
            true
        );
        assert_eq!(fs::read_to_string(&hn_path).unwrap(), "first-name\n");

        assert_eq!(
            write_hostname_file_if_not_symlink(&hn_path, "second-name").unwrap(),
            true
        );
        assert_eq!(fs::read_to_string(&hn_path).unwrap(), "second-name\n");
    }

    #[cfg(unix)]
    #[test]
    fn write_hostname_file_preserves_symlinks() {
        let dir = TempDir::new().unwrap();
        let static_target = dir.path().join("static-hostname");
        fs::write(&static_target, "nixos\n").unwrap();

        let hn_link = dir.path().join("hostname");
        std::os::unix::fs::symlink(&static_target, &hn_link).unwrap();

        assert_eq!(
            write_hostname_file_if_not_symlink(&hn_link, "custom-host").unwrap(),
            false
        );
        assert!(fs::symlink_metadata(&hn_link)
            .unwrap()
            .file_type()
            .is_symlink());
        assert_eq!(fs::read_to_string(&static_target).unwrap(), "nixos\n");

        // Dangling symlinks must also remain untouched.
        let dangling_link = dir.path().join("dangling-hostname");
        std::os::unix::fs::symlink(dir.path().join("missing-target"), &dangling_link).unwrap();
        assert_eq!(
            write_hostname_file_if_not_symlink(&dangling_link, "custom-host").unwrap(),
            false
        );
        assert!(fs::symlink_metadata(&dangling_link)
            .unwrap()
            .file_type()
            .is_symlink());
    }

    #[test]
    fn run_command_quiet_isolates_stdio_and_captures_stderr() {
        let out = run_command_quiet(
            "sh",
            &["-c", "printf 'noisy-stdout'; printf 'err-hint' >&2; exit 7"],
        )
        .unwrap();
        assert_eq!(out.status.code(), Some(7));
        assert!(out.stdout.is_empty());
        assert_eq!(out.stderr, b"err-hint");

        let ok = run_command_quiet("sh", &["-c", "printf 'ok-stdout'"]).unwrap();
        assert!(ok.status.success());
        assert!(ok.stdout.is_empty());
        assert!(ok.stderr.is_empty());
    }

    #[test]
    fn service_is_active_returns_false_for_unknown_unit() {
        assert!(!service_is_active(
            "os-oobe-nonexistent-unit-00000000.service"
        ));
    }
}
