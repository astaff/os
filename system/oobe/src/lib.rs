use serde::{Deserialize, Deserializer, Serialize};
use serde_json::{Map, Value};
use std::collections::hash_map::RandomState;
use std::fs;
use std::hash::{BuildHasher, Hasher};
use std::io::{Read, Write};
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{SystemTime, UNIX_EPOCH};

pub const DEFAULT_DT_MODEL_PATH: &str = "/sys/firmware/devicetree/base/model";
pub const DEFAULT_OOBE_TITLE: &str = "NixOS on Apple Silicon — First-Boot Setup";

fn deserialize_opt_string_or_u64<'de, D>(deserializer: D) -> Result<Option<String>, D::Error>
where
    D: Deserializer<'de>,
{
    let val: Option<Value> = Option::deserialize(deserializer)?;
    match val {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => Ok(Some(s)),
        Some(Value::Number(n)) => Ok(Some(n.to_string())),
        Some(other) => Err(serde::de::Error::custom(format!(
            "expected string, integer, or null, got {other}"
        ))),
    }
}

/// Harvested macOS installer metadata written to `/var/lib/os/install-meta.json`.
#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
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
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "deserialize_opt_string_or_u64"
    )]
    pub board_id: Option<String>,
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "deserialize_opt_string_or_u64"
    )]
    pub chip_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub device_class: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mac_product_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub default_scale: Option<f64>,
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

/// Curated lowercase ASCII adjectives for `{adj}-{computer-scientist}` default hostnames.
pub const HOSTNAME_ADJECTIVES: &[&str] = &[
    "agile", "amber", "bold", "bright", "brisk", "calm", "clear", "clever", "crisp", "curious",
    "deft", "eager", "earnest", "gentle", "keen", "kind", "lively", "lucid", "merry", "nimble",
    "noble", "patient", "quiet", "rapid", "serene", "sharp", "silent", "solid", "steady", "sturdy",
    "subtle", "swift", "vivid", "warm", "wise", "witty",
];

/// Curated lowercase ASCII computer scientist surnames for `{adj}-{computer-scientist}` hostnames.
pub const HOSTNAME_SCIENTISTS: &[&str] = &[
    "turing",
    "lovelace",
    "hopper",
    "dijkstra",
    "knuth",
    "shannon",
    "liskov",
    "lamport",
    "ritchie",
    "thompson",
    "babbage",
    "church",
    "curry",
    "backus",
    "mccarthy",
    "hamming",
    "hoare",
    "rivest",
    "nygaard",
    "kay",
    "engelbart",
    "kernighan",
    "stroustrup",
    "goldwasser",
    "karp",
    "cook",
    "tarjan",
    "pearl",
    "hinton",
];

/// Deterministically generate an RFC-1123 `{adj}-{computer-scientist}` hostname from `seed`.
pub fn generate_hostname_from_seed(seed: u64) -> String {
    let mut z = seed.wrapping_add(0x9E37_79B9_7F4A_7C15);
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    z ^= z >> 31;

    let adj_idx = (z as usize) % HOSTNAME_ADJECTIVES.len();
    let sci_idx = ((z >> 32) as usize) % HOSTNAME_SCIENTISTS.len();
    format!(
        "{}-{}",
        HOSTNAME_ADJECTIVES[adj_idx], HOSTNAME_SCIENTISTS[sci_idx]
    )
}

fn runtime_entropy_seed() -> u64 {
    let mut seed = 0u64;

    if let Ok(mut f) = fs::File::open("/dev/urandom") {
        let mut buf = [0u8; 8];
        if f.read_exact(&mut buf).is_ok() {
            seed ^= u64::from_le_bytes(buf);
        }
    }

    let mut hasher = RandomState::new().build_hasher();
    hasher.write_u32(std::process::id());
    seed ^= hasher.finish();

    if let Ok(dur) = SystemTime::now().duration_since(UNIX_EPOCH) {
        let nanos = dur.as_nanos();
        seed ^= (nanos as u64) ^ ((nanos >> 64) as u64);
    }

    seed
}

/// Generate a runtime entropy-seeded `{adj}-{computer-scientist}` default hostname.
pub fn generate_default_hostname() -> String {
    generate_hostname_from_seed(runtime_entropy_seed())
}

/// Parse a DeviceTree `/sys/firmware/devicetree/base/model` byte buffer, stripping trailing NULs.
pub fn parse_devicetree_model_bytes(raw: &[u8]) -> Option<String> {
    let text = String::from_utf8_lossy(raw);
    let first = text.split('\0').next().unwrap_or("");
    let cleaned = first.trim();
    if cleaned.is_empty() {
        None
    } else {
        Some(cleaned.to_string())
    }
}

/// Read the DeviceTree machine model string from `dt_model_path`.
pub fn read_devicetree_model_from(dt_model_path: &Path) -> Option<String> {
    let bytes = fs::read(dt_model_path).ok()?;
    parse_devicetree_model_bytes(&bytes)
}

/// Resolve the Mac product name from `InstallMeta::mac_product_name` or the DeviceTree model file.
pub fn resolve_product_name(meta: &InstallMeta, dt_model_path: &Path) -> Option<String> {
    if let Some(name) = meta
        .mac_product_name
        .as_deref()
        .map(|s| s.trim_matches(|c: char| c == '\0' || c.is_whitespace()))
        .filter(|s| !s.is_empty())
    {
        return Some(name.to_string());
    }
    read_devicetree_model_from(dt_model_path)
}

/// Format the OOBE window title dynamically for the detected Mac model or generic Apple Silicon.
pub fn format_oobe_title(meta: &InstallMeta, dt_model_path: &Path) -> String {
    match resolve_product_name(meta, dt_model_path) {
        Some(model) => format!("NixOS on {model} — First-Boot Setup"),
        None => DEFAULT_OOBE_TITLE.to_string(),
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
    if !obj.contains_key("scale") {
        if let Some(scale) = meta.default_scale.filter(|s| s.is_finite() && *s > 0.0) {
            if let Some(num) = serde_json::Number::from_f64(scale) {
                obj.insert("scale".into(), Value::Number(num));
            }
        }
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

/// Write the resolved HiDPI display scale into `niri/dms/outputs.kdl` so OOBE
/// accounts start directly at the board's `default_scale` (or `host.json["scale"]`).
pub fn apply_scale_to_niri_outputs(outputs_kdl_path: &Path, scale: f64) {
    if !scale.is_finite() || !(0.5..=4.0).contains(&scale) {
        return;
    }
    let scale_str = if (scale - scale.round()).abs() < 1e-6 {
        format!("{}", scale.round() as i64)
    } else {
        format!("{scale}")
    };
    if let Some(parent) = outputs_kdl_path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let content = format!(
        "output \"Unknown-1\" {{ scale {scale_str}; }}\noutput \"eDP-1\" {{ scale {scale_str}; }}\n"
    );
    let _ = fs::write(outputs_kdl_path, content);
}

fn resolved_scale_from_host_json(host_json: &str, meta: &InstallMeta) -> f64 {
    serde_json::from_str::<Value>(host_json)
        .ok()
        .and_then(|v| v.get("scale").and_then(Value::as_f64))
        .or(meta.default_scale)
        .filter(|s| s.is_finite() && (0.5..=4.0).contains(s))
        .unwrap_or(2.0)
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

    // 1. Atomic write of /etc/nixos/host.json (used by `sudo nixos-rebuild switch --flake "path:$HOME/os/system"` once online)
    if let Some(parent) = cfg.host_json_path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("mkdir {}: {e}", parent.display()))?;
    }
    let tmp = cfg.host_json_path.with_extension("json.tmp");
    fs::write(&tmp, &merged).map_err(|e| format!("write {}: {e}", tmp.display()))?;
    fs::rename(&tmp, cfg.host_json_path)
        .map_err(|e| format!("rename -> {}: {e}", cfg.host_json_path.display()))?;

    // 2. Write SHA-512 password hash for NixOS hashedPasswordFile (/var/lib/os/secrets/user-password.hash)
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
    let resolved_scale = resolved_scale_from_host_json(&merged, meta);
    apply_scale_to_niri_outputs(
        &user_home.join(".config/niri/dms/outputs.kdl"),
        resolved_scale,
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
            ..Default::default()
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
        let summary = apply_oobe(&cfg, "curious-turing", "alice", "hunter2", &meta).unwrap();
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

    #[test]
    fn hostname_generator_all_pairs_valid_rfc1123_and_never_j616c() {
        use std::collections::HashSet;

        let adj_set: HashSet<&str> = HOSTNAME_ADJECTIVES.iter().copied().collect();
        let sci_set: HashSet<&str> = HOSTNAME_SCIENTISTS.iter().copied().collect();
        assert_eq!(adj_set.len(), HOSTNAME_ADJECTIVES.len());
        assert_eq!(sci_set.len(), HOSTNAME_SCIENTISTS.len());
        assert!(HOSTNAME_ADJECTIVES.len() >= 20);
        assert!(HOSTNAME_SCIENTISTS.len() >= 25);

        for adj in HOSTNAME_ADJECTIVES {
            assert!(adj.bytes().all(|b| b.is_ascii_lowercase()));
            for sci in HOSTNAME_SCIENTISTS {
                assert!(sci.bytes().all(|b| b.is_ascii_lowercase()));
                let candidate = format!("{adj}-{sci}");
                assert!(candidate.len() <= 63);
                assert_ne!(candidate, "j616c");
                assert_ne!(candidate, "oem");
                assert_eq!(validate_hostname(&candidate).unwrap(), candidate);
            }
        }
    }

    #[test]
    fn hostname_generator_deterministic_and_runtime() {
        let h1 = generate_hostname_from_seed(42);
        let h2 = generate_hostname_from_seed(42);
        assert_eq!(h1, h2);
        assert!(validate_hostname(&h1).is_ok());

        let mut distinct = std::collections::HashSet::new();
        for seed in 0..64u64 {
            let h = generate_hostname_from_seed(seed);
            let parts: Vec<&str> = h.split('-').collect();
            assert_eq!(parts.len(), 2);
            assert!(HOSTNAME_ADJECTIVES.contains(&parts[0]));
            assert!(HOSTNAME_SCIENTISTS.contains(&parts[1]));
            assert_ne!(h, "j616c");
            assert!(validate_hostname(&h).is_ok());
            distinct.insert(h);
        }
        assert!(distinct.len() > 20);

        let runtime = generate_default_hostname();
        let parts: Vec<&str> = runtime.split('-').collect();
        assert_eq!(parts.len(), 2);
        assert!(HOSTNAME_ADJECTIVES.contains(&parts[0]));
        assert!(HOSTNAME_SCIENTISTS.contains(&parts[1]));
        assert_ne!(runtime, "j616c");
        assert!(validate_hostname(&runtime).is_ok());
    }

    #[test]
    fn devicetree_model_parsing_strips_nuls_and_whitespace() {
        assert_eq!(
            parse_devicetree_model_bytes(b"Apple MacBook Air (13-inch, M1, 2020)\0"),
            Some("Apple MacBook Air (13-inch, M1, 2020)".to_string())
        );
        assert_eq!(
            parse_devicetree_model_bytes(b"  Apple MacBook Pro (14-inch, M3, Nov 2023) \0\0\n"),
            Some("Apple MacBook Pro (14-inch, M3, Nov 2023)".to_string())
        );
        assert_eq!(parse_devicetree_model_bytes(b"\0\0\n  "), None);
        assert_eq!(parse_devicetree_model_bytes(b""), None);
    }

    #[test]
    fn oobe_title_prefers_meta_then_dt_then_fallback() {
        let dir = TempDir::new().unwrap();
        let dt_path = dir.path().join("model");

        // 1. Neither install-meta product name nor DT model -> generic Apple Silicon fallback
        let empty_meta = InstallMeta::default();
        assert_eq!(
            format_oobe_title(&empty_meta, &dt_path),
            "NixOS on Apple Silicon — First-Boot Setup"
        );

        // 2. DT model present (with trailing NUL) -> uses DT model
        fs::write(&dt_path, b"Apple MacBook Air (15-inch, M2, 2023)\0").unwrap();
        assert_eq!(
            format_oobe_title(&empty_meta, &dt_path),
            "NixOS on Apple MacBook Air (15-inch, M2, 2023) — First-Boot Setup"
        );

        // 3. install-meta mac_product_name takes precedence over DT model
        let rich_meta = InstallMeta {
            mac_product_name: Some("MacBook Pro (16-inch, M4 Max, Nov 2024)".into()),
            ..Default::default()
        };
        assert_eq!(
            format_oobe_title(&rich_meta, &dt_path),
            "NixOS on MacBook Pro (16-inch, M4 Max, Nov 2024) — First-Boot Setup"
        );

        // 4. Blank mac_product_name falls back to DT model
        let blank_meta = InstallMeta {
            mac_product_name: Some("   \0 ".into()),
            ..Default::default()
        };
        assert_eq!(
            format_oobe_title(&blank_meta, &dt_path),
            "NixOS on Apple MacBook Air (15-inch, M2, 2023) — First-Boot Setup"
        );
    }

    #[test]
    fn install_meta_parses_minimal_and_additive_fields() {
        // Older / minimal install-meta.json without additive fields
        let minimal = r#"{
            "machine_model": "j313",
            "macos_version": "15.2",
            "macos_build": "24C101",
            "esp_partuuid": "00000000-0000-0000-0000-000000000001",
            "linux_partuuid": "00000000-0000-0000-0000-000000000002",
            "model_filename": "Qwen4-35B-A3B-UD-Q4_K_XL"
        }"#;
        let parsed_min: InstallMeta = serde_json::from_str(minimal).unwrap();
        assert_eq!(parsed_min.machine_model.as_deref(), Some("j313"));
        assert_eq!(parsed_min.board_id, None);
        assert_eq!(parsed_min.chip_id, None);
        assert_eq!(parsed_min.device_class, None);
        assert_eq!(parsed_min.mac_product_name, None);
        assert_eq!(parsed_min.default_scale, None);

        // Full additive install-meta.json with string board_id/chip_id
        let full = r#"{
            "timezone": "America/Los_Angeles",
            "locale": "en_US.UTF-8",
            "language": "en_US.UTF-8",
            "keyboard": "us",
            "machine_model": "j413",
            "macos_version": "27.2.1",
            "board_id": "0x28",
            "chip_id": "0x8112",
            "device_class": "j413ap",
            "mac_product_name": "MacBook Air (13-inch, M2, 2022)",
            "default_scale": 1.5
        }"#;
        let parsed_full: InstallMeta = serde_json::from_str(full).unwrap();
        assert_eq!(parsed_full.board_id.as_deref(), Some("0x28"));
        assert_eq!(parsed_full.chip_id.as_deref(), Some("0x8112"));
        assert_eq!(parsed_full.device_class.as_deref(), Some("j413ap"));
        assert_eq!(
            parsed_full.mac_product_name.as_deref(),
            Some("MacBook Air (13-inch, M2, 2022)")
        );
        assert_eq!(parsed_full.default_scale, Some(1.5));

        // Numeric board_id / chip_id also accepted gracefully
        let numeric = r#"{"board_id": 40, "chip_id": 33042, "default_scale": 2}"#;
        let parsed_num: InstallMeta = serde_json::from_str(numeric).unwrap();
        assert_eq!(parsed_num.board_id.as_deref(), Some("40"));
        assert_eq!(parsed_num.chip_id.as_deref(), Some("33042"));
        assert_eq!(parsed_num.default_scale, Some(2.0));

        // merge_host_json propagates default_scale when scale is absent, preserves existing scale
        let merged_new = merge_host_json(None, "curious-turing", "alice", &parsed_full).unwrap();
        let v_new: Value = serde_json::from_str(&merged_new).unwrap();
        assert_eq!(v_new["scale"], 1.5);

        let merged_keep =
            merge_host_json(Some(r#"{"scale":2.0}"#), "curious-turing", "alice", &parsed_full)
                .unwrap();
        let v_keep: Value = serde_json::from_str(&merged_keep).unwrap();
        assert_eq!(v_keep["scale"], 2.0);
    }

    #[test]
    fn apply_scale_to_niri_outputs_writes_resolved_board_and_host_scales() {
        let dir = TempDir::new().unwrap();
        let out_kdl = dir.path().join("dms/outputs.kdl");

        // Fractional M1 Pro 14" scale (1.75)
        let meta_j314s = InstallMeta {
            default_scale: Some(1.75),
            ..Default::default()
        };
        let merged_j314s = merge_host_json(None, "calm-hopper", "alice", &meta_j314s).unwrap();
        let s1 = resolved_scale_from_host_json(&merged_j314s, &meta_j314s);
        assert!((s1 - 1.75).abs() < 1e-6);
        apply_scale_to_niri_outputs(&out_kdl, s1);
        let text1 = fs::read_to_string(&out_kdl).unwrap();
        assert_eq!(
            text1,
            "output \"Unknown-1\" { scale 1.75; }\noutput \"eDP-1\" { scale 1.75; }\n"
        );

        // Integer Retina scale (2.0 -> formatted cleanly as `scale 2;`)
        apply_scale_to_niri_outputs(&out_kdl, 2.0);
        let text2 = fs::read_to_string(&out_kdl).unwrap();
        assert_eq!(
            text2,
            "output \"Unknown-1\" { scale 2; }\noutput \"eDP-1\" { scale 2; }\n"
        );

        // Out-of-range / NaN values leave existing outputs.kdl untouched
        apply_scale_to_niri_outputs(&out_kdl, f64::NAN);
        apply_scale_to_niri_outputs(&out_kdl, 0.2);
        apply_scale_to_niri_outputs(&out_kdl, 8.0);
        assert_eq!(fs::read_to_string(&out_kdl).unwrap(), text2);
    }
}
