use std::fs::OpenOptions;
use std::io::{Read, Write};
use std::os::unix::io::FromRawFd;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use crate::apfs::{assert_not_protected_vgid, verify_stub_mount_version, VolumeGroup};
use crate::error::{CoreError, Result};
use crate::patch::verify_stage1_m1n1_stamped;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EnrollStep {
    Preflight,
    Bputil,
    Kmutil,
    Complete,
}

/// macOS Administrator credentials for non-interactive 1TR `bputil` & `kmutil` enrollment.
#[derive(Clone)]
pub struct EnrollCredentials {
    pub username: String,
    pub password: String,
}

impl std::fmt::Debug for EnrollCredentials {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("EnrollCredentials")
            .field("username", &self.username)
            .field("password", &"<redacted>")
            .finish()
    }
}

#[derive(Debug, Clone)]
pub struct EnrollRequest {
    pub stub_vg: VolumeGroup,
    pub protected_vgids: Vec<String>,
    pub stub_mount: PathBuf,
    pub stage1_macho: PathBuf,
    pub credentials: Option<EnrollCredentials>,
    pub dry_run: bool,
}

#[derive(Debug, Clone)]
pub struct EnrollPlan {
    pub bputil_args: Vec<String>,
    pub kmutil_args: Vec<String>,
}

/// Validates all enrollment safety invariants before touching `bputil` or `kmutil`:
/// 1. Target VGID is NOT `Macintosh HD` and NOT in `protected_vgids`.
/// 2. `stage1_macho` exists and has a stamped config (`AURORA-S1-CFG01` or `STACKBOT + 8`).
/// 3. `stub_mount` exists and (if `SystemVersion.plist` is present) is macOS 27.2+.
/// 4. If `credentials` are provided, username and password are non-empty.
pub fn preflight_enroll(req: &EnrollRequest) -> Result<EnrollPlan> {
    // 1. Hard-refuse Macintosh HD / main macOS VGID
    assert_not_protected_vgid(&req.stub_vg, &req.protected_vgids)?;

    // 2. Verify Stage 1 m1n1.macho exists and is stamped
    if !req.stage1_macho.is_file() {
        return Err(CoreError::EnrollPreflight(format!(
            "Stage 1 binary not found at {}",
            req.stage1_macho.display()
        )));
    }
    let stage1_bytes = std::fs::read(&req.stage1_macho)?;
    verify_stage1_m1n1_stamped(&stage1_bytes, None)?;

    // 3. Verify stub mount exists and check macOS 27.2+ version if plist is readable
    if !req.stub_mount.is_dir() {
        return Err(CoreError::EnrollPreflight(format!(
            "Stub mount directory not found at {}",
            req.stub_mount.display()
        )));
    }
    let plist = req
        .stub_mount
        .join("System/Library/CoreServices/SystemVersion.plist");
    if plist.is_file() {
        verify_stub_mount_version(&req.stub_mount)?;
    }

    // 4. Validate credentials if provided
    let mut bputil_args = vec![
        "-nc".to_string(),
        "-v".to_string(),
        req.stub_vg.vgid.clone(),
    ];
    if let Some(ref creds) = req.credentials {
        if creds.username.trim().is_empty() {
            return Err(CoreError::EnrollPreflight(
                "macOS Admin username must not be empty".into(),
            ));
        }
        if creds.password.is_empty() {
            return Err(CoreError::EnrollPreflight(
                "macOS Admin password must not be empty".into(),
            ));
        }
        bputil_args.push("-u".to_string());
        bputil_args.push(creds.username.trim().to_string());
        bputil_args.push("-p".to_string());
        bputil_args.push(creds.password.clone());
    }

    let kmutil_args = vec![
        "configure-boot".to_string(),
        "--compress".to_string(),
        "-c".to_string(),
        req.stage1_macho.to_string_lossy().into_owned(),
        "-v".to_string(),
        req.stub_mount.to_string_lossy().into_owned(),
    ];

    Ok(EnrollPlan {
        bputil_args,
        kmutil_args,
    })
}

/// Returns true when `bputil`, `bless`, or `kmutil` output indicates an invalid macOS
/// Admin username or password (as opposed to a pairing or policy error).
pub fn is_auth_error(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    [
        "authentication failed",
        "failed to authenticate",
        "unable to authenticate",
        "invalid credentials",
        "incorrect password",
        "wrong password",
        "bad password",
        "invalid password",
        "unknown user",
        "no such user",
        "user not found",
        "invalid username",
        "invalid user",
        "not an administrator",
        "not authorized",
        "could not verify",
        "couldn't verify",
        "authorization failed",
        "sorry, try again",
    ]
    .iter()
    .any(|needle| lower.contains(needle))
}

const INVALID_CREDENTIALS_MSG: &str =
    "Invalid macOS Admin username or password. Please check your credentials and try again.";

/// Executes 1TR bootloader enrollment (`bputil -nc -v <VGID> [-u user -p pass]` +
/// `kmutil configure-boot`) with full safety guards, PTY credential feeding, and progress callbacks.
pub fn enroll_bootloader<F>(req: &EnrollRequest, mut on_progress: F) -> Result<EnrollPlan>
where
    F: FnMut(EnrollStep, &str),
{
    on_progress(
        EnrollStep::Preflight,
        "Verifying stub VGID safety and Stage 1 payload...",
    );
    let plan = preflight_enroll(req)?;

    if req.dry_run {
        on_progress(
            EnrollStep::Complete,
            "Dry-run preflight passed; no boot policy modified.",
        );
        return Ok(plan);
    }

    // Make <System> writable and open os-recovery.log BEFORE bputil/bless/kmutil
    // so every step is recorded for diagnostics.
    let mount_out = Command::new("/sbin/mount")
        .args(["-u", "-w", &req.stub_mount.to_string_lossy()])
        .output();

    let log_path = req.stub_mount.join("os-recovery.log");
    let _ = std::fs::write(&log_path, "=== Finish OS Install (1TR) ===\n");
    let append_log = |msg: &str| {
        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&log_path) {
            let _ = writeln!(f, "{msg}");
        }
    };
    match mount_out {
        Ok(out) if !out.status.success() => {
            append_log(&format!(
                "[mount] warning: mount -u -w exited {:?}: {}",
                out.status.code(),
                String::from_utf8_lossy(&out.stderr).trim()
            ));
        }
        Err(e) => append_log(&format!("[mount] warning: mount -u -w failed: {e}")),
        _ => {}
    }

    // Make SystemVersion.plist visible BEFORE bless/bputil (keep .IAPhysicalMedia active
    // until kmutil succeeds so 1TR can still relaunch if auth is mistyped).
    // Roll back to SystemVersion-disabled.plist automatically if bputil/kmutil returns Err.
    struct SysVerRollbackGuard {
        active: PathBuf,
        disabled: PathBuf,
        armed: bool,
    }
    impl Drop for SysVerRollbackGuard {
        fn drop(&mut self) {
            if self.armed && self.active.is_file() && !self.disabled.is_file() {
                let _ = std::fs::rename(&self.active, &self.disabled);
            }
        }
    }

    let sysver_disabled = req
        .stub_mount
        .join("System/Library/CoreServices/SystemVersion-disabled.plist");
    let sysver_active = req
        .stub_mount
        .join("System/Library/CoreServices/SystemVersion.plist");
    let mut sysver_guard = SysVerRollbackGuard {
        active: sysver_active.clone(),
        disabled: sysver_disabled.clone(),
        armed: false,
    };
    if !sysver_active.is_file() && sysver_disabled.is_file() {
        if let Err(e) = std::fs::rename(&sysver_disabled, &sysver_active) {
            append_log(&format!("[prep] failed restoring SystemVersion.plist: {e}"));
        } else {
            sysver_guard.armed = true;
            append_log("[prep] restored SystemVersion.plist for bputil/kmutil (rollback armed)");
        }
    }

    on_progress(
        EnrollStep::Bputil,
        &format!("Setting Permissive Security on VGID {}...", req.stub_vg.vgid),
    );
    append_log(&format!(
        "[bputil] running: bputil {}",
        redact_args(&plan.bputil_args)
    ));
    if let Err(e) = run_checked_redacted("bputil", &plan.bputil_args) {
        let msg = e.to_string();
        append_log(&format!("[bputil] initial attempt failed: {msg}"));
        if is_auth_error(&msg) {
            return Err(CoreError::EnrollPreflight(INVALID_CREDENTIALS_MSG.into()));
        }
        let lower = msg.to_ascii_lowercase();
        if lower.contains("pairing") || lower.contains("not paired") || lower.contains("local policy") {
            on_progress(
                EnrollStep::Bputil,
                "Pairing NixOS stub via bless --setBoot and retrying bputil...",
            );
            append_log("[bless] attempting in-1TR bless --setBoot fallback");
            let mut bless_cmd = Command::new("/usr/sbin/bless");
            bless_cmd.args([
                "--setBoot",
                "--mount",
                &req.stub_mount.to_string_lossy(),
            ]);
            let bless_out = if let Some(ref creds) = req.credentials {
                bless_cmd
                    .args(["--user", creds.username.trim(), "--stdinpass"])
                    .stdin(Stdio::piped())
                    .stdout(Stdio::piped())
                    .stderr(Stdio::piped());
                match bless_cmd.spawn() {
                    Ok(mut child) => {
                        if let Some(mut stdin) = child.stdin.take() {
                            let _ = stdin.write_all(format!("{}\n", creds.password).as_bytes());
                        }
                        child.wait_with_output().ok()
                    }
                    Err(be) => {
                        append_log(&format!("[bless] spawn failed: {be}"));
                        None
                    }
                }
            } else {
                bless_cmd.output().ok()
            };
            if let Some(out) = bless_out {
                let stderr_txt = String::from_utf8_lossy(&out.stderr).trim().to_string();
                append_log(&format!(
                    "[bless] exited {:?}: {}",
                    out.status.code(),
                    stderr_txt
                ));
                if !out.status.success() && is_auth_error(&stderr_txt) {
                    return Err(CoreError::EnrollPreflight(INVALID_CREDENTIALS_MSG.into()));
                }
            }
            if let Err(e2) = run_checked_redacted("bputil", &plan.bputil_args) {
                let msg2 = e2.to_string();
                append_log(&format!("[bputil] retry failed: {msg2}"));
                if is_auth_error(&msg2) {
                    return Err(CoreError::EnrollPreflight(INVALID_CREDENTIALS_MSG.into()));
                }
                return Err(e2);
            }
        } else {
            return Err(e);
        }
    }
    append_log("[bputil] SUCCESS");

    on_progress(
        EnrollStep::Kmutil,
        &format!(
            "Configuring custom boot object on {}...",
            req.stub_mount.display()
        ),
    );
    append_log(&format!(
        "[kmutil] running: kmutil {}",
        redact_args(&plan.kmutil_args)
    ));
    let kmutil_res = if let Some(ref creds) = req.credentials {
        run_with_pty_prompts_logged(
            "/usr/bin/kmutil",
            &plan.kmutil_args,
            creds,
            Duration::from_secs(300),
            |line| {
                append_log(&format!("[kmutil] {line}"));
                on_progress(EnrollStep::Kmutil, &format!("kmutil: {line}"));
            },
        )
        .map(|_| ())
    } else {
        run_checked_redacted("/usr/bin/kmutil", &plan.kmutil_args)
    };
    if let Err(e) = kmutil_res {
        let msg = e.to_string();
        append_log(&format!("[kmutil] FAILED: {msg}"));
        if is_auth_error(&msg) {
            return Err(CoreError::EnrollPreflight(INVALID_CREDENTIALS_MSG.into()));
        }
        return Err(e);
    }
    append_log("[kmutil] SUCCESS");
    sysver_guard.armed = false;

    // Spec §4.3: flip `.IAPhysicalMedia` & `SystemVersion-disabled.plist` back before reboot
    // so the next boot enters the enrolled `m1n1.macho` instead of looping back into 1TR.
    crate::stub::restore_post_enroll_markers(&req.stub_mount)?;
    append_log("[done] Restored post-enroll markers; ready to reboot.");

    on_progress(
        EnrollStep::Complete,
        "Bootloader enrollment succeeded. Ready to reboot.",
    );
    Ok(plan)
}

fn redact_args(args: &[String]) -> String {
    let mut out = Vec::with_capacity(args.len());
    let mut skip_next = false;
    for arg in args {
        if skip_next {
            out.push("<redacted>".to_string());
            skip_next = false;
        } else {
            if arg == "-p" {
                skip_next = true;
            }
            out.push(arg.clone());
        }
    }
    out.join(" ")
}

fn run_checked_redacted(bin: &str, args: &[String]) -> Result<()> {
    let output = Command::new(bin).args(args).output()?;
    if !output.status.success() {
        return Err(CoreError::CommandFailed {
            cmd: format!("{bin} {}", redact_args(args)),
            status: output.status.code(),
            stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
        });
    }
    Ok(())
}

/// Spawns `bin` attached to a real Unix PTY (`openpty`) and automatically responds to
/// interactive username / password prompts (e.g. `kmutil configure-boot` in 1TR).
///
/// Zero external `expect` dependency.
pub fn run_with_pty_prompts(
    bin: &str,
    args: &[String],
    creds: &EnrollCredentials,
) -> Result<String> {
    run_with_pty_prompts_logged(bin, args, creds, Duration::from_secs(300), |_| {})
}

pub fn run_with_pty_prompts_logged<F>(
    bin: &str,
    args: &[String],
    creds: &EnrollCredentials,
    timeout: Duration,
    mut on_line: F,
) -> Result<String>
where
    F: FnMut(&str),
{
    let mut master_fd: libc::c_int = -1;
    let mut slave_fd: libc::c_int = -1;

    let rc = unsafe {
        libc::openpty(
            &mut master_fd,
            &mut slave_fd,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    };
    if rc != 0 {
        return Err(CoreError::Io(std::io::Error::last_os_error()));
    }

    // Leave ECHO enabled initially so we can detect getpass()'s TCSAFLUSH -> ~ECHO transition
    // before sending the password (prevents kmutil's getpass("") from flushing our password).
    unsafe {
        let mut term: libc::termios = std::mem::zeroed();
        if libc::tcgetattr(slave_fd, &mut term) == 0 {
            term.c_lflag |= libc::ECHO;
            term.c_lflag &= !libc::ECHONL;
            let _ = libc::tcsetattr(slave_fd, libc::TCSANOW, &term);
        }
    }

    let slave_in = unsafe { Stdio::from_raw_fd(libc::dup(slave_fd)) };
    let slave_out = unsafe { Stdio::from_raw_fd(libc::dup(slave_fd)) };
    let slave_err = unsafe { Stdio::from_raw_fd(libc::dup(slave_fd)) };

    let slave_for_child = slave_fd;
    let master_for_child = master_fd;

    let mut cmd = Command::new(bin);
    cmd.args(args)
        .stdin(slave_in)
        .stdout(slave_out)
        .stderr(slave_err);

    unsafe {
        cmd.pre_exec(move || {
            libc::close(master_for_child);
            libc::setsid();
            #[cfg(target_os = "macos")]
            let _ = libc::ioctl(slave_for_child, libc::TIOCSCTTY as libc::c_ulong, 0);
            #[cfg(not(target_os = "macos"))]
            let _ = libc::ioctl(slave_for_child, libc::TIOCSCTTY, 0);
            libc::close(slave_for_child);
            Ok(())
        });
    }

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            unsafe {
                libc::close(master_fd);
                libc::close(slave_fd);
            }
            return Err(CoreError::Io(e));
        }
    };

    // Drop `cmd` (closing parent's duplicated slave Stdio fds) and close `slave_fd`
    // so master sees EOF/EIO immediately when the child exits.
    drop(cmd);
    unsafe {
        libc::close(slave_fd);
    }

    let mut master_read = unsafe { std::fs::File::from_raw_fd(master_fd) };
    let mut master_write = master_read.try_clone()?;

    let mut transcript = String::new();
    let mut pending = String::new();
    let mut sent_confirm = false;
    let mut sent_user = false;
    let mut sent_pass = false;
    let mut pass_written = false;
    let mut password_waiting = false;
    let mut auth_rejected = false;
    let mut exited = false;
    let mut timed_out = false;
    let deadline = Instant::now() + timeout;
    let child_pid = child.id() as libc::pid_t;
    let mut buf = [0u8; 512];

    loop {
        if !exited {
            if let Ok(Some(_)) = child.try_wait() {
                exited = true;
            } else if Instant::now() >= deadline {
                timed_out = true;
                unsafe {
                    libc::kill(-child_pid, libc::SIGKILL);
                    libc::kill(child_pid, libc::SIGKILL);
                }
                break;
            }
        }

        // Wait for getpass()'s TCSAFLUSH + ~ECHO transition before sending the password.
        if password_waiting && !exited {
            let mut current: libc::termios = unsafe { std::mem::zeroed() };
            if unsafe { libc::tcgetattr(master_fd, &mut current) } == 0
                && (current.c_lflag & (libc::ECHO | libc::ECHONL)) == 0
            {
                let line = format!("{}\n", creds.password);
                let _ = master_write.write_all(line.as_bytes());
                let _ = master_write.flush();
                password_waiting = false;
                pass_written = true;
            }
        }

        let mut pfd = libc::pollfd {
            fd: master_fd,
            events: libc::POLLIN,
            revents: 0,
        };
        let timeout_ms = if exited {
            0
        } else if password_waiting {
            10
        } else {
            100
        };
        let prc = unsafe { libc::poll(&mut pfd, 1, timeout_ms) };
        if prc < 0 {
            let err = std::io::Error::last_os_error();
            if err.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            break;
        }
        if prc == 0 || (pfd.revents & libc::POLLIN) == 0 {
            if exited {
                break;
            }
            continue;
        }

        match master_read.read(&mut buf) {
            Ok(0) => {
                if exited {
                    break;
                }
            }
            Ok(n) => {
                let chunk = String::from_utf8_lossy(&buf[..n]);
                let clean_chunk = if !creds.password.is_empty() {
                    chunk.replace(&creds.password, "[redacted]")
                } else {
                    chunk.into_owned()
                };
                transcript.push_str(&clean_chunk);
                for l in clean_chunk.lines() {
                    let t = l.trim();
                    if !t.is_empty() {
                        on_line(t);
                    }
                }
                pending.push_str(&clean_chunk.to_ascii_lowercase());
                if exited {
                    continue;
                }
                let trimmed = pending.trim_end();
                let last_line = trimmed
                    .rsplit(['\n', '\r'])
                    .next()
                    .unwrap_or(trimmed);

                let is_pass_prompt = last_line.contains(':') && last_line.contains("password");
                let is_user_prompt = last_line.contains(':')
                    && (last_line.contains("username")
                        || last_line.contains("user name")
                        || last_line.contains("authorized user")
                        || last_line.contains("enter user")
                        || last_line.contains("local user"));

                // If we already submitted the password and kmutil re-prompts or reports an
                // authentication error, abort immediately instead of hanging until timeout.
                if pass_written && (is_pass_prompt || is_user_prompt || is_auth_error(last_line)) {
                    auth_rejected = true;
                    unsafe {
                        libc::kill(-child_pid, libc::SIGKILL);
                        libc::kill(child_pid, libc::SIGKILL);
                    }
                    break;
                }

                if !sent_confirm
                    && (last_line.contains("[y/n]")
                        || last_line.contains("(y/n)")
                        || last_line.contains("(enter y or n)")
                        || last_line.contains("continue?"))
                {
                    let _ = master_write.write_all(b"y\n");
                    let _ = master_write.flush();
                    sent_confirm = true;
                    pending.clear();
                } else if !sent_pass && is_pass_prompt {
                    sent_pass = true;
                    password_waiting = true;
                    pending.clear();
                } else if !sent_user && is_user_prompt {
                    let line = format!("{}\n", creds.username.trim());
                    let _ = master_write.write_all(line.as_bytes());
                    let _ = master_write.flush();
                    sent_user = true;
                    pending.clear();
                }
            }
            Err(e) => {
                if e.raw_os_error() == Some(libc::EIO) {
                    if exited {
                        break;
                    }
                    continue;
                }
                if e.kind() == std::io::ErrorKind::Interrupted {
                    continue;
                }
                break;
            }
        }
    }

    let status = child.wait()?;
    if auth_rejected {
        return Err(CoreError::EnrollPreflight(INVALID_CREDENTIALS_MSG.into()));
    }
    if timed_out {
        return Err(CoreError::CommandFailed {
            cmd: format!("{bin} {}", redact_args(args)),
            status: None,
            stderr: format!(
                "timed out after {}s; last output: {}",
                timeout.as_secs(),
                transcript.trim()
            ),
        });
    }
    if !status.success() {
        if is_auth_error(&transcript) {
            return Err(CoreError::EnrollPreflight(INVALID_CREDENTIALS_MSG.into()));
        }
        return Err(CoreError::CommandFailed {
            cmd: format!("{bin} {}", redact_args(args)),
            status: status.code(),
            stderr: transcript.trim().to_string(),
        });
    }

    Ok(transcript)
}

/// Checks if a path is writable (used to verify `- Data` volume vs read-only System volume).
pub fn is_dir_writable(dir: &Path) -> bool {
    let probe = dir.join(".os-installer-write-probe");
    if std::fs::write(&probe, b"ok").is_ok() {
        let _ = std::fs::remove_file(&probe);
        true
    } else {
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::apfs::{VolumeMember, VolumeRole};
    use crate::patch::{stamp_stage1_m1n1, STACKBOT_MAGIC, STACKBOT_OFFSET};

    #[test]
    fn enroll_preflight_refuses_macintosh_hd() {
        let mac_vg = VolumeGroup {
            container_disk: "disk4".into(),
            vgid: "CD585B25-1C19-479F-933E-A6A6DC6F1EF6".into(),
            members: vec![VolumeMember {
                disk: "disk4s1".into(),
                role: VolumeRole::System,
                name: "Macintosh HD".into(),
                volume_uuid: "0A060066-FF19-450A-B57F-E259D24BC57A".into(),
            }],
        };

        let req = EnrollRequest {
            stub_vg: mac_vg,
            protected_vgids: vec![],
            stub_mount: PathBuf::from("/"),
            stage1_macho: PathBuf::from("/nonexistent"),
            credentials: None,
            dry_run: true,
        };

        let err = preflight_enroll(&req).unwrap_err();
        assert!(matches!(err, CoreError::ProtectedVolumeGroup { .. }));
    }

    #[test]
    fn enroll_preflight_builds_exact_bputil_and_kmutil_args_with_credentials() {
        let tmp = std::env::temp_dir().join(format!(
            "os-core-enroll-test-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&tmp);
        let stub_mount = tmp.join("OS27");
        let plist_dir = stub_mount.join("System/Library/CoreServices");
        std::fs::create_dir_all(&plist_dir).unwrap();
        std::fs::write(
            plist_dir.join("SystemVersion.plist"),
            "<plist><dict><key>ProductVersion</key><string>27.2.1</string><key>ProductBuildVersion</key><string>26B131</string></dict></plist>",
        )
        .unwrap();

        let mut raw_stage1 = vec![0u8; STACKBOT_OFFSET + 256];
        raw_stage1[STACKBOT_OFFSET..STACKBOT_OFFSET + 8].copy_from_slice(STACKBOT_MAGIC);
        let stamped =
            stamp_stage1_m1n1(&raw_stage1, "242bf68c-2234-42c2-ade7-de09b91b35ad").unwrap();
        let stage1_path = tmp.join("m1n1.macho");
        std::fs::write(&stage1_path, stamped).unwrap();

        let stub_vg = VolumeGroup {
            container_disk: "disk4".into(),
            vgid: "BC13945E-43F1-44F4-BF9D-32C27801731D".into(),
            members: vec![
                VolumeMember {
                    disk: "disk4s8".into(),
                    role: VolumeRole::System,
                    name: "OS27".into(),
                    volume_uuid: "2EDF90ED-4F0A-4AD3-B3BB-D08EBA68B8B4".into(),
                },
                VolumeMember {
                    disk: "disk4s7".into(),
                    role: VolumeRole::Data,
                    name: "OS27 - Data".into(),
                    volume_uuid: "BC13945E-43F1-44F4-BF9D-32C27801731D".into(),
                },
            ],
        };

        let req = EnrollRequest {
            stub_vg,
            protected_vgids: vec!["CD585B25-1C19-479F-933E-A6A6DC6F1EF6".into()],
            stub_mount: stub_mount.clone(),
            stage1_macho: stage1_path.clone(),
            credentials: Some(EnrollCredentials {
                username: "astaff".into(),
                password: "secret-test-pass".into(),
            }),
            dry_run: true,
        };

        let mut steps = Vec::new();
        let plan = enroll_bootloader(&req, |s, _| steps.push(s)).unwrap();
        assert_eq!(
            plan.bputil_args,
            vec![
                "-nc",
                "-v",
                "BC13945E-43F1-44F4-BF9D-32C27801731D",
                "-u",
                "astaff",
                "-p",
                "secret-test-pass"
            ]
        );
        assert!(redact_args(&plan.bputil_args).contains("<redacted>"));
        assert!(!redact_args(&plan.bputil_args).contains("secret-test-pass"));
        assert_eq!(
            plan.kmutil_args,
            vec![
                "configure-boot",
                "--compress",
                "-c",
                stage1_path.to_str().unwrap(),
                "-v",
                stub_mount.to_str().unwrap()
            ]
        );
        assert_eq!(steps, vec![EnrollStep::Preflight, EnrollStep::Complete]);

        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn pty_runner_feeds_username_and_password_prompts() {
        let creds = EnrollCredentials {
            username: "adminuser".into(),
            password: "test-password-123".into(),
        };
        let args = vec![
            "-c".to_string(),
            "printf 'Install custom boot object? (enter y or n)\\n'; IFS= read -r c; printf 'Authorized user: '; IFS= read -r u; printf 'Password: '; sleep 0.05; stty -echo; IFS= read -r p; stty echo; if [ \"$p\" = 'test-password-123' ]; then printf 'AUTH_OK=%s:%s\\n' \"$c\" \"$u\"; else printf 'AUTH_BAD\\n'; exit 1; fi".to_string(),
        ];
        let out = run_with_pty_prompts("/bin/sh", &args, &creds).unwrap();
        assert!(
            out.contains("AUTH_OK=y:adminuser"),
            "unexpected PTY transcript: {out}"
        );
        assert!(
            !out.contains("test-password-123"),
            "password leaked into transcript: {out}"
        );
    }

    #[test]
    fn auth_error_detector_matches_invalid_credentials() {
        assert!(is_auth_error("bputil: Unable to authenticate user"));
        assert!(is_auth_error("kmutil: Incorrect password. Sorry, try again."));
        assert!(is_auth_error("Unknown user: bogus"));
        assert!(!is_auth_error("Installing custom boot object..."));
        assert!(!is_auth_error("OS Pairing Status: Not Paired"));
    }

    #[test]
    fn pty_runner_aborts_immediately_on_rejected_password_reprompt() {
        let creds = EnrollCredentials {
            username: "adminuser".into(),
            password: "wrong-password".into(),
        };
        let args = vec![
            "-c".to_string(),
            "printf 'Authorized user: '; IFS= read -r u; stty -echo; printf 'Password: '; IFS= read -r p; stty echo; printf '\\nSorry, try again.\\nPassword: '; sleep 30".to_string(),
        ];
        let start = Instant::now();
        let err = run_with_pty_prompts_logged(
            "/bin/sh",
            &args,
            &creds,
            Duration::from_secs(30),
            |_| {},
        )
        .unwrap_err();
        let elapsed = start.elapsed();
        assert!(
            elapsed < Duration::from_secs(5),
            "expected fast abort on rejected password, took {elapsed:?}"
        );
        let msg = err.to_string();
        assert!(
            msg.contains("Invalid macOS Admin username or password"),
            "unexpected error: {msg}"
        );
    }
}
