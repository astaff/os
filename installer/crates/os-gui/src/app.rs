use std::path::{Path, PathBuf};

use anyhow::Result;
use os_core::apfs::verify_host_macos_version;
use os_core::gpt::{read_diskutil_info, read_gpt, verify_free_space_after_apfs, DEFAULT_SECTOR_SIZE};
use os_core::manifest::{required_free_bytes_for_bundle, RootfsMeta};
use os_core::settings::{harvest_macos_settings, HarvestedSettings};
use os_core::verify::verify_bundle_manifest_quick;

#[allow(dead_code)]
#[derive(Debug, Clone)]
pub struct EnvInspection {
    pub host_macos_summary: String,
    pub host_macos_ok: bool,
    pub disk_summary: String,
    pub disk_has_free_space: bool,
    pub required_free_gib: u64,
    pub rootfs_raw_mib: f64,
    pub is_full_edition: bool,
    pub settings: HarvestedSettings,
    pub stub_candidates: Vec<String>,
    pub bundle_dir: Option<PathBuf>,
    pub os_install_bin: Option<PathBuf>,
    pub recovery_app: Option<PathBuf>,
    pub volume_icon: Option<PathBuf>,
    pub bundle_summary: String,
    pub bundle_verified: bool,
}

/// Locates `Contents/MacOS/os-install`, `Contents/Resources/`, and sibling `.bundle/`
/// when running inside `Install OS.app`, or falls back to the provided `--bundle-dir`.
pub fn discover_app_resources(
    explicit_bundle: Option<&Path>,
) -> (
    Option<PathBuf>,
    Option<PathBuf>,
    Option<PathBuf>,
    Option<PathBuf>,
) {
    let mut bundle_dir = explicit_bundle.map(|p| p.to_path_buf());
    let mut os_install_bin = None;
    let mut recovery_app = None;
    let mut volume_icon = None;

    if let Ok(exe) = std::env::current_exe() {
        // 1. Sibling `os-install` in `Install OS.app/Contents/MacOS/os-install` (or target/release)
        if let Some(dir) = exe.parent() {
            let sib = dir.join("os-install");
            if sib.is_file() {
                os_install_bin = Some(sib);
            }
        }
        // 2. Hidden sibling `.bundle/` on the DMG root next to `Install OS.app`:
        //    <dmg-mount>/Install OS.app/Contents/MacOS/os-gui -> <dmg-mount>/.bundle
        if bundle_dir.is_none() {
            if let Some(dmg_root) = exe
                .parent()
                .and_then(|p| p.parent())
                .and_then(|p| p.parent())
                .and_then(|p| p.parent())
            {
                let hidden = dmg_root.join(".bundle");
                if hidden.is_dir() {
                    bundle_dir = Some(hidden);
                }
            }
        }
        // 3. Inspect `Install OS.app/Contents/Resources/`
        if let Some(contents) = exe.parent().and_then(|p| p.parent()) {
            let res = contents.join("Resources");
            if res.is_dir() {
                if res.join("Finish OS Install.app").is_dir() {
                    recovery_app = Some(res.join("Finish OS Install.app"));
                }
                if res.join("nixos.icns").is_file() {
                    volume_icon = Some(res.join("nixos.icns"));
                } else if res.join("nixos-icon.png").is_file() {
                    volume_icon = Some(res.join("nixos-icon.png"));
                }
            }
        }
    }

    if recovery_app.is_none() {
        if let Some(ref b) = bundle_dir {
            let cand = b.join("Finish OS Install.app");
            if cand.is_dir() {
                recovery_app = Some(cand);
            }
        }
    }

    (bundle_dir, os_install_bin, recovery_app, volume_icon)
}

/// Performs read-only environment inspection for `Install OS.app` (never touches `Macintosh HD`
/// or modifies any disk/volume), requiring host macOS `>= 27.2`.
pub fn inspect_environment(
    explicit_bundle: Option<&Path>,
    allow_unsigned_dev: bool,
) -> EnvInspection {
    inspect_environment_with_root(explicit_bundle, allow_unsigned_dev, Path::new("/"))
}

pub fn inspect_environment_with_root(
    explicit_bundle: Option<&Path>,
    allow_unsigned_dev: bool,
    host_root: &Path,
) -> EnvInspection {
    let (host_macos_summary, host_macos_ok) = match verify_host_macos_version(host_root) {
        Ok(v) => (
            format!("macOS {} ({}) [OK >= 27.2]", v.product_version, v.build_version),
            true,
        ),
        Err(e) => (format!("{e}"), false),
    };

    let sector_size = read_diskutil_info("disk0")
        .ok()
        .and_then(|i| i.block_size)
        .unwrap_or(DEFAULT_SECTOR_SIZE);

    let (bundle_dir, os_install_bin, recovery_app, volume_icon) =
        discover_app_resources(explicit_bundle);

    let rootfs_meta = bundle_dir.as_deref().and_then(RootfsMeta::load_from_bundle);
    let required_free_bytes = required_free_bytes_for_bundle(bundle_dir.as_deref());
    let required_free_gib = required_free_bytes.div_ceil(1024 * 1024 * 1024);
    let rootfs_raw_mib = rootfs_meta
        .as_ref()
        .map(|m| (m.raw_bytes as f64 / (1024.0 * 1024.0)).max(1024.0))
        .unwrap_or(19_200.0);
    let is_full_edition = rootfs_meta
        .as_ref()
        .map(RootfsMeta::is_full_edition)
        .unwrap_or(false);

    let (disk_summary, disk_has_free_space) = match read_gpt("disk0") {
        Ok(entries) => match verify_free_space_after_apfs(&entries, sector_size, required_free_bytes) {
            Ok(free) => (
                format!(
                    "{:.1} GiB free after APFS [OK >= {} GiB]",
                    free.size_gib(sector_size),
                    required_free_gib
                ),
                true,
            ),
            Err(e) => (
                format!(
                    "{e}. Open Disk Utility -> Partition -> shrink Macintosh HD to leave >= {required_free_gib} GiB free space (never erase Macintosh HD)."
                ),
                false,
            ),
        },
        Err(_) => (
            "Ready to create fresh minimal NixOS (27.2.1) stub in free space after APFS.".to_string(),
            true,
        ),
    };

    let settings = harvest_macos_settings();

    let (bundle_summary, bundle_verified) = match &bundle_dir {
        Some(dir) => match verify_bundle_manifest_quick(dir, None, allow_unsigned_dev) {
            Ok(v) => (
                format!(
                    "Verified ({} files, SHA-512 + ML-DSA-87={})",
                    v.files_present,
                    if v.signature_verified { "PASS" } else { "dev-unsigned" }
                ),
                true,
            ),
            Err(e) => (format!("Verification failed: {e}"), false),
        },
        None => ("No bundle directory found".to_string(), false),
    };

    EnvInspection {
        host_macos_summary,
        host_macos_ok,
        disk_summary,
        disk_has_free_space,
        required_free_gib,
        rootfs_raw_mib,
        is_full_edition,
        settings,
        stub_candidates: vec!["NixOS (fresh 27.2.1 minimal stub)".to_string()],
        bundle_dir,
        os_install_bin,
        recovery_app,
        volume_icon,
        bundle_summary,
        bundle_verified,
    }
}

pub const GUI_INSTALL_LOG_PATH: &str = "/tmp/os-install-gui.log";

pub fn sh_quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\\''"))
}

pub fn build_logged_shell_command(argv: &[String], log_path: &Path) -> String {
    format!(
        "{} > {} 2>&1",
        argv.iter().map(|a| sh_quote(a)).collect::<Vec<_>>().join(" "),
        sh_quote(&log_path.to_string_lossy())
    )
}

pub fn build_applescript_admin_command(shell_cmd: &str) -> String {
    let escaped = shell_cmd.replace('\\', "\\\\").replace('"', "\\\"");
    format!("do shell script \"{escaped}\" with administrator privileges")
}

/// Maps raw `os-install` log lines to clean user-facing `(floor_pct, ceiling_pct, label)`.
/// Detailed technical logs stay in `/tmp/os-install-gui.log` and are never shown in the UI.
pub fn map_install_progress(line: &str, rootfs_raw_mib: f64) -> Option<(f64, f64, &'static str)> {
    let l = line.to_ascii_lowercase();
    if l.contains("[0/7]") || l.contains("manifest ok") {
        Some((8.0, 16.0, "Step 1 of 6: Verifying installer package"))
    } else if l.contains(".dmg.aea")
        || l.contains("streaming & decrypting")
        || l.contains("basesystem")
        || (l.contains("streaming") && l.contains("firmware"))
    {
        Some((22.0, 36.0, "Step 2 of 6: Downloading macOS boot files"))
    } else if l.contains("[1/7]") || (l.contains("creating") && l.contains("stub")) {
        Some((16.0, 22.0, "Step 2 of 6: Creating NixOS startup volume"))
    } else if l.contains("created & formatted") || l.contains("[2/7]") || l.contains("[3/7]") {
        Some((38.0, 46.0, "Step 3 of 6: Setting up disk partitions"))
    } else if l.contains("[4/7]") {
        Some((46.0, 52.0, "Step 4 of 6: Preparing system boot files"))
    } else if let Some(rest) = l.split("rootfs progress:").nth(1) {
        let mib = rest
            .split_whitespace()
            .next()
            .and_then(|s| s.parse::<f64>().ok())
            .unwrap_or(0.0);
        // Scale smoothly across 52%..84% based on actual bundle uncompressed rootfs size
        let total_mib = rootfs_raw_mib.max(1024.0);
        let pct = (52.0 + (mib / total_mib).min(1.0) * 32.0).min(84.0);
        Some((pct, 84.0, "Step 5 of 6: Installing NixOS (this takes a few minutes)"))
    } else if l.contains("[5/7]") || (l.contains("streaming") && l.contains("rootfs")) {
        Some((52.0, 84.0, "Step 5 of 6: Installing NixOS (this takes a few minutes)"))
    } else if l.contains("pairing nixos stub") || l.contains("bless --setboot") {
        Some((93.0, 99.0, "Step 6 of 6: Pairing NixOS startup volume"))
    } else if l.contains("[6/7]") || l.contains("[7/7]") {
        Some((85.0, 93.0, "Step 6 of 6: Finishing system setup"))
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn elevated_gui_command_quotes_spaces_redirects_stderr_and_requests_admin() {
        let argv = vec![
            "/Volumes/NixOS on MacBook/Install OS.app/Contents/MacOS/os-install".to_string(),
            "--create-minimal-stub".to_string(),
            "--create-partitions".to_string(),
        ];
        let sh = build_logged_shell_command(&argv, Path::new(GUI_INSTALL_LOG_PATH));
        assert!(sh.contains("'/Volumes/NixOS on MacBook/Install OS.app/Contents/MacOS/os-install'"));
        assert!(sh.contains("> '/tmp/os-install-gui.log' 2>&1"));
        let script = build_applescript_admin_command(&sh);
        assert!(script.contains("with administrator privileges"));
    }

    #[test]
    fn host_macos_27_2_required_and_older_versions_blocked() {
        let tmp = std::env::temp_dir().join(format!("os-gui-macos27-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        let cs_dir = tmp.join("System/Library/CoreServices");
        std::fs::create_dir_all(&cs_dir).unwrap();

        for valid_ver in ["27.2", "27.2.1", "27.3"] {
            std::fs::write(
                cs_dir.join("SystemVersion.plist"),
                format!(
                    r#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>ProductBuildVersion</key><string>26B131</string>
  <key>ProductVersion</key><string>{valid_ver}</string>
</dict></plist>"#
                ),
            )
            .unwrap();
            let env = inspect_environment_with_root(None, false, &tmp);
            assert!(env.host_macos_ok, "expected host_macos_ok=true for {valid_ver}");
            assert!(env.host_macos_summary.contains("[OK >= 27.2]"));
        }

        for old_ver in ["27.1", "26.5", "15.6", "14.0"] {
            std::fs::write(
                cs_dir.join("SystemVersion.plist"),
                format!(
                    r#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>ProductBuildVersion</key><string>OLD</string>
  <key>ProductVersion</key><string>{old_ver}</string>
</dict></plist>"#
                ),
            )
            .unwrap();
            let env = inspect_environment_with_root(None, false, &tmp);
            assert!(!env.host_macos_ok, "expected host_macos_ok=false for {old_ver}");
            assert!(env.host_macos_summary.contains("macOS >= 27.2"));
        }

        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn install_progress_mapper_hides_raw_logs_and_advances_monotonically() {
        let (p1, _, s1) = map_install_progress("[0/7] Manifest OK: 4 files verified", 19_200.0).unwrap();
        let (p2, _, s2) = map_install_progress("Streaming & decrypting 022-22150-178.dmg.aea (~1.22 GiB) into Recovery...", 19_200.0).unwrap();
        let (p3, _, s3) = map_install_progress("[5/7] Streaming os-rootfs.img.zst -> /dev/rdisk0s5", 19_200.0).unwrap();
        let (p3b, _, _) = map_install_progress("      rootfs progress: 4096 MiB written", 19_200.0).unwrap();
        let (p4, _, s4) = map_install_progress("[7/7] Pairing NixOS stub (disk3s2) via bless --setBoot", 19_200.0).unwrap();
        assert!(p1 < p2 && p2 < p3 && p3 < p3b && p3b < p4);
        assert!(!s1.contains("[0/7]") && !s3.contains("/dev/rdisk0s5") && !s4.contains("disk3s2"));
        assert!(s2.contains("Step 2 of 6"));
    }
}

#[cfg(target_os = "macos")]
pub fn run_native_window(
    bundle_dir: Option<PathBuf>,
    dry_run: bool,
    allow_unsigned_dev: bool,
) -> Result<()> {
    macos_gui::launch(bundle_dir, dry_run, allow_unsigned_dev)
}

#[cfg(not(target_os = "macos"))]
pub fn run_native_window(
    bundle_dir: Option<PathBuf>,
    dry_run: bool,
    allow_unsigned_dev: bool,
) -> Result<()> {
    let env = inspect_environment(bundle_dir.as_deref(), allow_unsigned_dev);
    println!(
        "os-gui (non-macOS headless fallback): {} | {} | dry_run={dry_run}",
        env.host_macos_summary, env.bundle_summary
    );
    Ok(())
}

#[cfg(target_os = "macos")]
mod macos_gui {
    use std::cell::{Cell, RefCell};
    use std::io::{BufRead, BufReader, Seek, SeekFrom};
    use std::path::PathBuf;
    use std::process::{Command, Stdio};
    use std::sync::{Arc, Mutex};
    use std::time::{Duration, Instant};

    use anyhow::Result;
    use objc2::rc::Retained;
    use objc2::runtime::AnyObject;
    use objc2::{define_class, msg_send, sel, AnyThread, DefinedClass, MainThreadOnly};
    use objc2_app_kit::{
        NSApplication, NSApplicationActivationPolicy, NSBackingStoreType, NSBezelStyle, NSButton,
        NSColor, NSFont, NSImage, NSImageView, NSProgressIndicator, NSProgressIndicatorStyle,
        NSSecureTextField, NSTextAlignment, NSTextField, NSWindow, NSWindowStyleMask,
    };
    use objc2_foundation::{MainThreadMarker, NSPoint, NSRect, NSSize, NSString, NSTimer};

    use super::{inspect_environment, map_install_progress, EnvInspection};

    const APP_TITLE: &str = "NixOS on MacBook";
    const SUBTITLE_TEXT: &str = "Installs NixOS in your free disk space without touching macOS.\nNext, shut down and hold the Power button to finish setup.";
    const READY_TO_SHUTDOWN_TEXT: &str = "NixOS is installed and ready for the final step.\nClick Shut Down, then hold the Power button until \"Loading startup options\" appears and choose NixOS.";

    fn dynamic_app_title() -> String {
        match os_core::hardware::detect_mac_hardware() {
            Ok(hw) if hw.mac_product_name.contains("MacBook Air") => {
                "NixOS on MacBook Air".to_string()
            }
            Ok(hw) if hw.mac_product_name.contains("MacBook Pro") => {
                "NixOS on MacBook Pro".to_string()
            }
            _ => APP_TITLE.to_string(),
        }
    }

    #[derive(Debug, Clone)]
    struct InstallProgress {
        percent: f64,
        ceiling: f64,
        status: String,
        finished: bool,
        succeeded: bool,
    }

    struct ControllerIvars {
        window: Retained<NSWindow>,
        password_field: Retained<NSSecureTextField>,
        status_label: Retained<NSTextField>,
        stopwatch_label: Retained<NSTextField>,
        progress_bar: Retained<NSProgressIndicator>,
        install_button: Retained<NSButton>,
        env: EnvInspection,
        already_root: bool,
        current_user: String,
        dry_run: bool,
        allow_unsigned_dev: bool,
        shared: Arc<Mutex<InstallProgress>>,
        timer: RefCell<Option<Retained<NSTimer>>>,
        ready_to_shutdown: Cell<bool>,
        started_at: Cell<Option<Instant>>,
    }

    define_class!(
        #[unsafe(super(objc2_foundation::NSObject))]
        #[thread_kind = MainThreadOnly]
        #[name = "OsInstallGuiController"]
        #[ivars = ControllerIvars]
        struct GuiController;

        impl GuiController {
            #[unsafe(method(installClicked:))]
            fn install_clicked(&self, _sender: Option<&AnyObject>) {
                let ivars = self.ivars();
                if !ivars.install_button.isEnabled() {
                    return;
                }

                if ivars.ready_to_shutdown.get() {
                    ivars.install_button.setEnabled(false);
                    ivars.status_label.setStringValue(&NSString::from_str(
                        "Shutting down. Once off, hold the Power button until \"Loading startup options\" appears.",
                    ));
                    let ok = Command::new("/usr/bin/osascript")
                        .args(["-e", "tell application \"System Events\" to shut down"])
                        .status()
                        .map(|s| s.success())
                        .unwrap_or(false);
                    if !ok {
                        let fallback_ok = Command::new("/sbin/shutdown")
                            .args(["-h", "now"])
                            .status()
                            .map(|s| s.success())
                            .unwrap_or(false);
                        if !fallback_ok {
                            ivars.status_label.setStringValue(&NSString::from_str(
                                "Could not shut down automatically. Please use Apple menu -> Shut Down.",
                            ));
                            ivars.install_button.setEnabled(true);
                        }
                    }
                    return;
                }

                let Some(ref bin) = ivars.env.os_install_bin else {
                    ivars.status_label.setStringValue(&NSString::from_str(
                        "Installer files are incomplete. Please re-open the disk image.",
                    ));
                    return;
                };
                let Some(ref bundle_dir) = ivars.env.bundle_dir else {
                    ivars.status_label.setStringValue(&NSString::from_str(
                        "Installer files are incomplete. Please re-open the disk image.",
                    ));
                    return;
                };

                let entered_password = if !ivars.already_root && !ivars.dry_run {
                    let pw = ivars.password_field.stringValue().to_string();
                    if pw.is_empty() {
                        ivars.status_label.setStringValue(&NSString::from_str(
                            "Please enter your macOS admin password to continue.",
                        ));
                        ivars.window.makeFirstResponder(Some(&ivars.password_field));
                        return;
                    }
                    Some(pw)
                } else {
                    None
                };

                ivars.password_field.setEnabled(false);
                ivars.install_button.setEnabled(false);
                ivars.progress_bar.setDoubleValue(4.0);
                ivars.started_at.set(Some(Instant::now()));
                ivars
                    .stopwatch_label
                    .setStringValue(&NSString::from_str("00:00"));
                ivars
                    .status_label
                    .setStringValue(&NSString::from_str("Preparing installation"));

                {
                    let mut st = ivars.shared.lock().unwrap();
                    st.percent = 4.0;
                    st.ceiling = 8.0;
                    st.status = "Preparing installation".to_string();
                    st.finished = false;
                    st.succeeded = false;
                }

                let bin_path = bin.clone();
                let bdir = bundle_dir.clone();
                let recovery_app = ivars.env.recovery_app.clone();
                let volume_icon = ivars.env.volume_icon.clone();
                let required_free_gib = ivars.env.required_free_gib;
                let rootfs_raw_mib = ivars.env.rootfs_raw_mib;
                let already_root = ivars.already_root;
                let current_user = ivars.current_user.clone();
                let dry_run = ivars.dry_run;
                let allow_unsigned = ivars.allow_unsigned_dev;
                let shared_bg = Arc::clone(&ivars.shared);

                std::thread::spawn(move || {
                    let mut argv = vec![
                        bin_path.to_string_lossy().into_owned(),
                        "--bundle-dir".to_string(),
                        bdir.to_string_lossy().into_owned(),
                        "--create-minimal-stub".to_string(),
                        "--create-partitions".to_string(),
                    ];
                    if let Some(ref icns) = volume_icon {
                        argv.push("--volume-icon".to_string());
                        argv.push(icns.to_string_lossy().into_owned());
                    }
                    if let Some(ref r) = recovery_app {
                        argv.push("--recovery-app".to_string());
                        argv.push(r.to_string_lossy().into_owned());
                    }
                    if dry_run {
                        argv.push("--dry-run".to_string());
                    }
                    if allow_unsigned {
                        argv.push("--allow-unsigned-dev".to_string());
                    }

                    let mut bless_pass_file: Option<PathBuf> = None;
                    let mut admin_password: Option<String> = None;

                    if let Some(password) = entered_password {
                        // Validate password immediately via `sudo -S -v` before touching disk.
                        let sudo_ok = Command::new("/usr/bin/sudo")
                            .args(["-S", "-k", "-v"])
                            .stdin(Stdio::piped())
                            .stdout(Stdio::null())
                            .stderr(Stdio::null())
                            .spawn()
                            .and_then(|mut c| {
                                use std::io::Write;
                                if let Some(mut stdin) = c.stdin.take() {
                                    let _ = stdin.write_all(format!("{password}\n").as_bytes());
                                }
                                c.wait()
                            })
                            .map(|s| s.success())
                            .unwrap_or(false);

                        if !sudo_ok {
                            if let Ok(mut st) = shared_bg.lock() {
                                st.percent = 0.0;
                                st.finished = true;
                                st.succeeded = false;
                                st.status = "Invalid macOS Admin password. Please try again.".to_string();
                            }
                            return;
                        }

                        if let Ok(mut st) = shared_bg.lock() {
                            st.percent = 8.0;
                            st.ceiling = 16.0;
                            st.status = "Step 1 of 6: Verifying installer package".to_string();
                        }

                        // Write 0600 password file for os-install's `bless --setBoot` (unlinked immediately on read).
                        let pw_path = PathBuf::from(format!(
                            "/tmp/os-install-bless-{}.pw",
                            std::process::id()
                        ));
                        let write_ok = {
                            use std::io::Write;
                            use std::os::unix::fs::OpenOptionsExt;
                            std::fs::OpenOptions::new()
                                .create(true)
                                .truncate(true)
                                .write(true)
                                .mode(0o600)
                                .open(&pw_path)
                                .and_then(|mut f| f.write_all(format!("{password}\n").as_bytes()))
                                .is_ok()
                        };
                        if write_ok {
                            argv.push("--bless-user".to_string());
                            argv.push(current_user);
                            argv.push("--bless-pass-file".to_string());
                            argv.push(pw_path.to_string_lossy().into_owned());
                            bless_pass_file = Some(pw_path);
                        }
                        admin_password = Some(password);
                    }

                    let log_path = PathBuf::from(super::GUI_INSTALL_LOG_PATH);
                    let _ = std::fs::write(&log_path, "");
                    let shell_cmd = super::build_logged_shell_command(&argv, &log_path);

                    let mut cmd = if already_root {
                        let mut c = Command::new("/bin/sh");
                        c.arg("-c").arg(&shell_cmd);
                        c
                    } else if admin_password.is_some() {
                        let mut c = Command::new("/usr/bin/sudo");
                        c.args(["-S", "/bin/sh", "-c", &shell_cmd]);
                        c.stdin(Stdio::piped());
                        c
                    } else {
                        if let Ok(mut st) = shared_bg.lock() {
                            st.status = "Requesting administrator privileges...".to_string();
                        }
                        let script = super::build_applescript_admin_command(&shell_cmd);
                        let mut c = Command::new("/usr/bin/osascript");
                        c.arg("-e").arg(script);
                        c
                    };
                    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());

                    let mut child = match cmd.spawn() {
                        Ok(mut c) => {
                            if let Some(ref pw) = admin_password {
                                use std::io::Write;
                                if let Some(mut stdin) = c.stdin.take() {
                                    let _ = stdin.write_all(format!("{pw}\n").as_bytes());
                                }
                            }
                            c
                        }
                        Err(e) => {
                            if let Some(ref p) = bless_pass_file {
                                let _ = std::fs::remove_file(p);
                            }
                            if let Ok(mut st) = shared_bg.lock() {
                                st.finished = true;
                                st.succeeded = false;
                                st.status = format!("Failed to launch os-install: {e}");
                            }
                            return;
                        }
                    };

                    let mut read_pos: u64 = 0;
                    let mut last_line = String::new();
                    let ingest_log = |read_pos: &mut u64, last_line: &mut String| {
                        if let Ok(mut f) = std::fs::File::open(&log_path) {
                            if f.seek(SeekFrom::Start(*read_pos)).is_ok() {
                                let mut reader = BufReader::new(f);
                                let mut line = String::new();
                                while let Ok(n) = reader.read_line(&mut line) {
                                    if n == 0 {
                                        break;
                                    }
                                    *read_pos += n as u64;
                                    let trimmed = line.trim().to_string();
                                    if !trimmed.is_empty() {
                                        *last_line = trimmed.clone();
                                        if let Some((floor_pct, ceil_pct, label)) =
                                            map_install_progress(&trimmed, rootfs_raw_mib)
                                        {
                                            if let Ok(mut st) = shared_bg.lock() {
                                                if floor_pct > st.percent {
                                                    st.percent = floor_pct;
                                                }
                                                if ceil_pct > st.ceiling {
                                                    st.ceiling = ceil_pct;
                                                }
                                                st.status = label.to_string();
                                            }
                                        }
                                    }
                                    line.clear();
                                }
                            }
                        }
                    };

                    let status = loop {
                        ingest_log(&mut read_pos, &mut last_line);
                        match child.try_wait() {
                            Ok(Some(s)) => break Ok(s),
                            Ok(None) => std::thread::sleep(Duration::from_millis(150)),
                            Err(e) => break Err(e),
                        }
                    };
                    ingest_log(&mut read_pos, &mut last_line);
                    if let Some(ref p) = bless_pass_file {
                        let _ = std::fs::remove_file(p);
                    }

                    if let Ok(mut st) = shared_bg.lock() {
                        st.finished = true;
                        match status {
                            Ok(s) if s.success() => {
                                st.percent = 100.0;
                                st.ceiling = 100.0;
                                st.succeeded = true;
                                st.status = if dry_run {
                                    "Dry-run check passed. No changes were made to your Mac.".to_string()
                                } else {
                                    READY_TO_SHUTDOWN_TEXT.to_string()
                                };
                            }
                            Ok(_) => {
                                st.percent = 0.0;
                                st.succeeded = false;
                                let lower = last_line.to_ascii_lowercase();
                                st.status = if lower.contains("unsupported macos version") || lower.contains("macos >= 27.2") {
                                    "macOS 27.2 or newer is required on this Mac. Please update macOS and try again.".to_string()
                                } else if lower.contains("free space") || lower.contains("gib") {
                                    format!(
                                        "Not enough free disk space. Please free at least {required_free_gib} GiB in Disk Utility and try again."
                                    )
                                } else if lower.contains("password") || lower.contains("authenticate") || lower.contains("bless") {
                                    format!(
                                        "Could not authorize with your macOS password. See {} for details.",
                                        super::GUI_INSTALL_LOG_PATH
                                    )
                                } else {
                                    format!(
                                        "Installation could not be completed. See {} for details.",
                                        super::GUI_INSTALL_LOG_PATH
                                    )
                                };
                            }
                            Err(_) => {
                                st.percent = 0.0;
                                st.succeeded = false;
                                st.status = format!(
                                    "Installation was interrupted. See {} for details.",
                                    super::GUI_INSTALL_LOG_PATH
                                );
                            }
                        }
                    }
                });

                let timer = unsafe {
                    NSTimer::scheduledTimerWithTimeInterval_target_selector_userInfo_repeats(
                        0.2,
                        self,
                        sel!(pollProgress:),
                        None,
                        true,
                    )
                };
                *ivars.timer.borrow_mut() = Some(timer);
            }

            #[unsafe(method(pollProgress:))]
            fn poll_progress(&self, _timer: Option<&NSTimer>) {
                let ivars = self.ivars();

                let snap = {
                    let mut st = ivars.shared.lock().unwrap();
                    if !st.finished && st.percent < st.ceiling {
                        st.percent = (st.percent + 0.08).min(st.ceiling);
                    }
                    st.clone()
                };

                ivars.progress_bar.setDoubleValue(snap.percent);
                ivars
                    .status_label
                    .setStringValue(&NSString::from_str(&snap.status));

                if let Some(t0) = ivars.started_at.get() {
                    let elapsed = t0.elapsed().as_secs();
                    let formatted = format!("{:02}:{:02}", elapsed / 60, elapsed % 60);
                    ivars
                        .stopwatch_label
                        .setStringValue(&NSString::from_str(&formatted));
                }

                if snap.finished {
                    if let Some(t) = ivars.timer.borrow_mut().take() {
                        t.invalidate();
                    }
                    if snap.succeeded {
                        if !ivars.dry_run {
                            ivars.ready_to_shutdown.set(true);
                            ivars
                                .install_button
                                .setTitle(&NSString::from_str("Shut Down"));
                            ivars
                                .install_button
                                .setKeyEquivalent(&NSString::from_str("\r"));
                        }
                        ivars.install_button.setEnabled(true);
                    } else {
                        ivars.started_at.set(None);
                        ivars.stopwatch_label.setStringValue(&NSString::from_str(""));
                        ivars.progress_bar.setDoubleValue(0.0);
                        ivars.password_field.setStringValue(&NSString::from_str(""));
                        if !ivars.already_root && !ivars.dry_run {
                            ivars.password_field.setEnabled(true);
                            ivars.window.makeFirstResponder(Some(&ivars.password_field));
                        }
                        ivars.install_button.setEnabled(true);
                    }
                }
            }
        }
    );

    impl GuiController {
        #[allow(clippy::too_many_arguments)]
        fn new(
            mtm: MainThreadMarker,
            window: Retained<NSWindow>,
            password_field: Retained<NSSecureTextField>,
            status_label: Retained<NSTextField>,
            stopwatch_label: Retained<NSTextField>,
            progress_bar: Retained<NSProgressIndicator>,
            install_button: Retained<NSButton>,
            env: EnvInspection,
            already_root: bool,
            current_user: String,
            dry_run: bool,
            allow_unsigned_dev: bool,
        ) -> Retained<Self> {
            let shared = Arc::new(Mutex::new(InstallProgress {
                percent: 0.0,
                ceiling: 0.0,
                status: String::new(),
                finished: false,
                succeeded: false,
            }));
            let this = mtm.alloc().set_ivars(ControllerIvars {
                window,
                password_field,
                status_label,
                stopwatch_label,
                progress_bar,
                install_button,
                env,
                already_root,
                current_user,
                dry_run,
                allow_unsigned_dev,
                shared,
                timer: RefCell::new(None),
                ready_to_shutdown: Cell::new(false),
                started_at: Cell::new(None),
            });
            unsafe { msg_send![super(this), init] }
        }
    }

    pub fn launch(
        bundle_dir: Option<PathBuf>,
        dry_run: bool,
        allow_unsigned_dev: bool,
    ) -> Result<()> {
        let mtm = MainThreadMarker::new()
            .ok_or_else(|| anyhow::anyhow!("os-gui must run on the main thread"))?;
        let env = inspect_environment(bundle_dir.as_deref(), allow_unsigned_dev);

        let app = NSApplication::sharedApplication(mtm);
        app.setActivationPolicy(NSApplicationActivationPolicy::Regular);

        // Minimal, consistent centered window matching Finish OS Install.app
        let frame = NSRect::new(NSPoint::new(0.0, 0.0), NSSize::new(480.0, 440.0));
        let style = NSWindowStyleMask::Titled
            | NSWindowStyleMask::Closable
            | NSWindowStyleMask::Miniaturizable;

        let window = unsafe {
            NSWindow::initWithContentRect_styleMask_backing_defer(
                mtm.alloc(),
                frame,
                style,
                NSBackingStoreType::Buffered,
                false,
            )
        };
        let app_title = dynamic_app_title();
        window.setTitle(&NSString::from_str(&app_title));
        window.center();

        let content = window
            .contentView()
            .ok_or_else(|| anyhow::anyhow!("window missing contentView"))?;

        let already_root = Command::new("id")
            .arg("-u")
            .output()
            .ok()
            .and_then(|o| String::from_utf8(o.stdout).ok())
            .map(|s| s.trim() == "0")
            .unwrap_or(false);

        let current_user = std::env::var("USER")
            .ok()
            .filter(|u| !u.trim().is_empty())
            .or_else(|| {
                Command::new("id")
                    .arg("-un")
                    .output()
                    .ok()
                    .and_then(|o| String::from_utf8(o.stdout).ok())
                    .map(|s| s.trim().to_string())
                    .filter(|u| !u.is_empty())
            })
            .unwrap_or_else(|| "admin".to_string());

        // Centered NixOS snowflake logo
        let icon_view = NSImageView::initWithFrame(
            mtm.alloc(),
            NSRect::new(NSPoint::new(202.0, 336.0), NSSize::new(76.0, 76.0)),
        );
        let logo_img = env
            .volume_icon
            .as_ref()
            .and_then(|p| {
                NSImage::initWithContentsOfFile(
                    NSImage::alloc(),
                    &NSString::from_str(&p.to_string_lossy()),
                )
            })
            .or_else(|| {
                NSImage::imageWithSystemSymbolName_accessibilityDescription(
                    &NSString::from_str("snowflake"),
                    Some(&NSString::from_str("NixOS")),
                )
            });
        if let Some(img) = logo_img {
            icon_view.setImage(Some(&img));
        }
        content.addSubview(&icon_view);

        // Clean centered title
        let title_label = make_label(
            mtm,
            NSRect::new(NSPoint::new(24.0, 296.0), NSSize::new(432.0, 30.0)),
            &app_title,
            20.0,
            true,
            NSTextAlignment::Center,
        );
        content.addSubview(&title_label);

        // Brief 2-line explanation of what happens now and what happens next
        let subtitle_label = make_label(
            mtm,
            NSRect::new(NSPoint::new(28.0, 246.0), NSSize::new(424.0, 44.0)),
            SUBTITLE_TEXT,
            12.5,
            false,
            NSTextAlignment::Center,
        );
        subtitle_label.setTextColor(Some(&NSColor::secondaryLabelColor()));
        content.addSubview(&subtitle_label);

        // Native in-window macOS admin password field (zero AppleScript popups)
        let pass_caption = make_label(
            mtm,
            NSRect::new(NSPoint::new(40.0, 206.0), NSSize::new(112.0, 22.0)),
            "Password:",
            12.5,
            true,
            NSTextAlignment::Right,
        );
        content.addSubview(&pass_caption);

        let password_field = NSSecureTextField::initWithFrame(
            mtm.alloc(),
            NSRect::new(NSPoint::new(160.0, 204.0), NSSize::new(260.0, 24.0)),
        );
        password_field.setPlaceholderString(Some(&NSString::from_str(&format!(
            "macOS password for {current_user}"
        ))));
        let can_install = env.host_macos_ok
            && env.bundle_verified
            && env.disk_has_free_space
            && env.os_install_bin.is_some();
        let needs_password = !already_root && !dry_run;
        pass_caption.setHidden(!needs_password);
        password_field.setHidden(!needs_password);
        password_field.setEnabled(needs_password && can_install);
        content.addSubview(&password_field);

        // Clean progress / status line (no raw logs, no animated ellipsis)
        let initial_status = if !env.host_macos_ok {
            "macOS 27.2 or newer is required on this Mac. Please update macOS in System Settings -> General -> Software Update first.".to_string()
        } else if !env.bundle_verified {
            "Installer package verification failed. Please re-download the disk image.".to_string()
        } else if !env.disk_has_free_space {
            format!(
                "At least {} GiB of free disk space is required. Use Disk Utility to shrink macOS first.",
                env.required_free_gib
            )
        } else if dry_run {
            "Dry-run mode: checks requirements without modifying your disk.".to_string()
        } else {
            "Ready to install.".to_string()
        };
        let status_label = make_label(
            mtm,
            NSRect::new(NSPoint::new(28.0, 120.0), NSSize::new(424.0, 72.0)),
            &initial_status,
            13.0,
            false,
            NSTextAlignment::Center,
        );
        content.addSubview(&status_label);

        // Progress bar
        let progress_bar = NSProgressIndicator::initWithFrame(
            mtm.alloc(),
            NSRect::new(NSPoint::new(40.0, 92.0), NSSize::new(400.0, 18.0)),
        );
        progress_bar.setStyle(NSProgressIndicatorStyle::Bar);
        progress_bar.setIndeterminate(false);
        progress_bar.setMinValue(0.0);
        progress_bar.setMaxValue(100.0);
        progress_bar.setDoubleValue(0.0);
        content.addSubview(&progress_bar);

        // Monospaced-digit elapsed stopwatch (MM:SS) — zero jitter, no animated ellipsis
        let stopwatch_label = make_label(
            mtm,
            NSRect::new(NSPoint::new(40.0, 68.0), NSSize::new(400.0, 18.0)),
            "",
            12.0,
            false,
            NSTextAlignment::Center,
        );
        stopwatch_label.setFont(Some(&NSFont::monospacedDigitSystemFontOfSize_weight(
            12.0, 0.0,
        )));
        stopwatch_label.setTextColor(Some(&NSColor::secondaryLabelColor()));
        content.addSubview(&stopwatch_label);

        // Single primary button ("Install NixOS" -> "Shut Down")
        let install_button = NSButton::initWithFrame(
            mtm.alloc(),
            NSRect::new(NSPoint::new(130.0, 22.0), NSSize::new(220.0, 38.0)),
        );
        install_button.setTitle(&NSString::from_str(if dry_run {
            "Verify Install"
        } else {
            "Install NixOS"
        }));
        install_button.setBezelStyle(NSBezelStyle::Push);
        install_button.setKeyEquivalent(&NSString::from_str("\r"));
        install_button.setEnabled(can_install);
        content.addSubview(&install_button);

        let controller = GuiController::new(
            mtm,
            window.clone(),
            password_field.clone(),
            status_label,
            stopwatch_label,
            progress_bar,
            install_button.clone(),
            env,
            already_root,
            current_user,
            dry_run,
            allow_unsigned_dev,
        );

        unsafe {
            password_field.setTarget(Some(&controller));
            password_field.setAction(Some(sel!(installClicked:)));
            install_button.setTarget(Some(&controller));
            install_button.setAction(Some(sel!(installClicked:)));
        }

        window.makeKeyAndOrderFront(None);
        if needs_password && can_install {
            window.makeFirstResponder(Some(&password_field));
        }
        #[allow(deprecated)]
        app.activateIgnoringOtherApps(true);

        let _keep_alive = controller;
        app.run();
        Ok(())
    }

    fn make_label(
        mtm: MainThreadMarker,
        rect: NSRect,
        text: &str,
        font_size: f64,
        bold: bool,
        align: NSTextAlignment,
    ) -> Retained<NSTextField> {
        let field = NSTextField::initWithFrame(mtm.alloc(), rect);
        field.setStringValue(&NSString::from_str(text));
        field.setBezeled(false);
        field.setDrawsBackground(false);
        field.setEditable(false);
        field.setSelectable(true);
        field.setAlignment(align);
        let font = if bold {
            NSFont::boldSystemFontOfSize(font_size)
        } else {
            NSFont::systemFontOfSize(font_size)
        };
        field.setFont(Some(&font));
        field
    }
}
