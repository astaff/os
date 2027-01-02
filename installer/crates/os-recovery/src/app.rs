use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use os_core::apfs::{
    find_macintosh_hd_vgid, list_volume_groups, resolve_stub_volume_group, VolumeGroup,
};
use os_core::enroll::{preflight_enroll, EnrollRequest};
use os_core::manifest::InstallManifest;

/// Discovers `os-install-manifest.json` next to the `.app` bundle, in the current
/// directory, or under `/Volumes/*/os-install-manifest.json` / `/Volumes/*/os-recovery/`.
pub fn discover_manifest(explicit: Option<&Path>) -> Result<(PathBuf, InstallManifest)> {
    if let Some(p) = explicit {
        let m = InstallManifest::load(p)?;
        return Ok((p.to_path_buf(), m));
    }

    let mut candidates = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        // Inside Finish OS Install.app/Contents/MacOS/os-recovery -> check Contents/Resources first
        if let Some(contents_dir) = exe.parent().and_then(|p| p.parent()) {
            candidates.push(contents_dir.join("Resources").join(InstallManifest::FILENAME));
        }
        // Also check sibling of .app bundle
        if let Some(app_parent) = exe
            .parent()
            .and_then(|p| p.parent())
            .and_then(|p| p.parent())
            .and_then(|p| p.parent())
        {
            candidates.push(app_parent.join(InstallManifest::FILENAME));
        }
        if let Some(exe_dir) = exe.parent() {
            candidates.push(exe_dir.join(InstallManifest::FILENAME));
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.join(InstallManifest::FILENAME));
    }
    if let Ok(entries) = std::fs::read_dir("/Volumes") {
        for entry in entries.flatten() {
            let root = entry.path();
            candidates.push(root.join(InstallManifest::FILENAME));
            candidates.push(root.join("os-recovery").join(InstallManifest::FILENAME));
        }
    }

    for path in candidates {
        if path.is_file() {
            let manifest = InstallManifest::load(&path)?;
            return Ok((path, manifest));
        }
    }

    anyhow::bail!(
        "Could not locate `{}`. Pass `--manifest <path>` or place Finish OS Install.app next to the manifest.",
        InstallManifest::FILENAME
    )
}

/// Cross-checks the manifest against live `diskutil apfs listVolumeGroups` and builds
/// a verified `EnrollRequest` (guaranteed to refuse `Macintosh HD`).
pub fn build_verified_request(
    manifest: &InstallManifest,
    dry_run: bool,
) -> Result<(EnrollRequest, VolumeGroup)> {
    let groups = list_volume_groups()?;
    let mut protected_vgids = Vec::new();
    if let Some(mac_vgid) = find_macintosh_hd_vgid(&groups) {
        protected_vgids.push(mac_vgid);
    }

    let stub_vg = resolve_stub_volume_group(&groups, &manifest.stub_vgid, &protected_vgids)
        .with_context(|| {
            format!(
                "stub VGID `{}` failed live APFS verification",
                manifest.stub_vgid
            )
        })?;

    // Resolve stage1_macho_path: prefer manifest path, fall back to sibling m1n1.macho on <System>
    // or bundled Contents/Resources/m1n1.macho (keeps .app signature sealed & works even if Data isn't mounted yet).
    let mut stage1_macho = manifest.stage1_macho_path.clone();
    if !stage1_macho.is_file() {
        if let Ok(exe) = std::env::current_exe() {
            let sibling = exe
                .parent()
                .and_then(|p| p.parent())
                .and_then(|p| p.parent())
                .and_then(|p| p.parent())
                .map(|v| v.join("m1n1.macho"));
            let bundled = exe
                .parent()
                .and_then(|p| p.parent())
                .map(|c| c.join("Resources/m1n1.macho"));
            if let Some(p) = sibling.filter(|p| p.is_file()) {
                stage1_macho = p;
            } else if let Some(p) = bundled.filter(|p| p.is_file()) {
                stage1_macho = p;
            }
        }
    }

    // Resolve stub_mount: prefer manifest path, fall back to containing volume of .app
    let mut stub_mount = manifest.stub_mount.clone();
    if !stub_mount.is_dir() {
        if let Ok(exe) = std::env::current_exe() {
            if let Some(vol) = exe
                .parent()
                .and_then(|p| p.parent())
                .and_then(|p| p.parent())
                .and_then(|p| p.parent())
            {
                if vol.is_dir() {
                    stub_mount = vol.to_path_buf();
                }
            }
        }
    }

    let req = EnrollRequest {
        stub_vg: stub_vg.clone(),
        protected_vgids,
        stub_mount,
        stage1_macho,
        credentials: None,
        dry_run,
    };

    // Run preflight immediately so UI/CLI knows safety status before any button press.
    preflight_enroll(&req)?;
    Ok((req, stub_vg))
}

#[cfg(target_os = "macos")]
pub fn run_native_window(manifest_path: Option<PathBuf>, dry_run: bool) -> Result<()> {
    macos_gui::launch(manifest_path, dry_run)
}

#[cfg(not(target_os = "macos"))]
pub fn run_native_window(manifest_path: Option<PathBuf>, dry_run: bool) -> Result<()> {
    let (path, manifest) = discover_manifest(manifest_path.as_deref())?;
    println!(
        "os-recovery (non-macOS headless fallback): loaded {} for stub {} ({}), dry_run={dry_run}",
        path.display(),
        manifest.stub_name,
        manifest.stub_vgid
    );
    Ok(())
}

#[cfg(target_os = "macos")]
mod macos_gui {
    use std::cell::{Cell, RefCell};
    use std::path::PathBuf;
    use std::process::Command;
    use std::sync::{Arc, Mutex};
    use std::time::Instant;

    use anyhow::Result;
    use objc2::rc::Retained;
    use objc2::runtime::AnyObject;
    use objc2::{define_class, msg_send, sel, AnyThread, DefinedClass, MainThreadOnly};
    use objc2_app_kit::{
        NSApplication, NSApplicationActivationPolicy, NSBackingStoreType, NSBezelStyle, NSButton,
        NSColor, NSFont, NSImage, NSImageView, NSProgressIndicator, NSProgressIndicatorStyle,
        NSSecureTextField, NSTextAlignment, NSTextField, NSWindow, NSWindowStyleMask,
    };
    use objc2_foundation::{
        MainThreadMarker, NSPoint, NSRect, NSSize, NSString, NSTimer,
    };

    use os_core::enroll::{
        enroll_bootloader, is_auth_error, EnrollCredentials, EnrollRequest, EnrollStep,
    };
    use os_core::manifest::InstallManifest;

    use super::{build_verified_request, discover_manifest};

    const APP_TITLE: &str = "NixOS on MacBook";
    const SUBTITLE_TEXT: &str = "Enter your macOS admin login to install the NixOS bootloader.\nYour Mac will restart straight into NixOS when finished.";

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
    struct WorkerProgress {
        percent: f64,
        ceiling: f64,
        status: String,
        finished: bool,
        succeeded: bool,
    }

    struct ControllerIvars {
        window: Retained<NSWindow>,
        username_field: Retained<NSTextField>,
        password_field: Retained<NSSecureTextField>,
        status_label: Retained<NSTextField>,
        stopwatch_label: Retained<NSTextField>,
        progress_bar: Retained<NSProgressIndicator>,
        enroll_button: Retained<NSButton>,
        request: RefCell<Option<EnrollRequest>>,
        dry_run: bool,
        shared: Arc<Mutex<WorkerProgress>>,
        timer: RefCell<Option<Retained<NSTimer>>>,
        started_at: Cell<Option<Instant>>,
    }

    define_class!(
        #[unsafe(super(objc2_foundation::NSObject))]
        #[thread_kind = MainThreadOnly]
        #[name = "OsRecoveryController"]
        #[ivars = ControllerIvars]
        struct RecoveryController;

        impl RecoveryController {
            #[unsafe(method(usernameSubmitted:))]
            fn username_submitted(&self, _sender: Option<&AnyObject>) {
                let ivars = self.ivars();
                let password = ivars.password_field.stringValue().to_string();
                if password.is_empty() {
                    ivars.window.makeFirstResponder(Some(&ivars.password_field));
                } else {
                    let _: () = unsafe {
                        msg_send![self, enrollClicked: std::ptr::null::<AnyObject>()]
                    };
                }
            }

            #[unsafe(method(enrollClicked:))]
            fn enroll_clicked(&self, _sender: Option<&AnyObject>) {
                let ivars = self.ivars();
                if !ivars.enroll_button.isEnabled() {
                    return;
                }
                let mut req = match ivars.request.borrow().clone() {
                    Some(r) => r,
                    None => return,
                };

                let username = ivars.username_field.stringValue().to_string();
                let password = ivars.password_field.stringValue().to_string();
                if username.trim().is_empty() {
                    ivars.status_label.setStringValue(&NSString::from_str(
                        "Please enter your macOS admin username.",
                    ));
                    ivars.window.makeFirstResponder(Some(&ivars.username_field));
                    return;
                }
                if password.is_empty() {
                    ivars.status_label.setStringValue(&NSString::from_str(
                        "Please enter your macOS admin password.",
                    ));
                    ivars.window.makeFirstResponder(Some(&ivars.password_field));
                    return;
                }
                req.credentials = Some(EnrollCredentials {
                    username: username.trim().to_string(),
                    password,
                });

                ivars.username_field.setEnabled(false);
                ivars.password_field.setEnabled(false);
                ivars.enroll_button.setEnabled(false);
                ivars.progress_bar.setDoubleValue(10.0);
                ivars.started_at.set(Some(Instant::now()));
                ivars
                    .stopwatch_label
                    .setStringValue(&NSString::from_str("00:00"));
                ivars
                    .status_label
                    .setStringValue(&NSString::from_str("Step 1 of 3: Checking NixOS volume"));

                {
                    let mut st = ivars.shared.lock().unwrap();
                    st.percent = 10.0;
                    st.ceiling = 30.0;
                    st.status = "Step 1 of 3: Checking NixOS volume".to_string();
                    st.finished = false;
                    st.succeeded = false;
                }

                let shared_bg = Arc::clone(&ivars.shared);
                std::thread::spawn(move || {
                    let res = enroll_bootloader(&req, |step, _msg| {
                        let (floor_pct, ceil_pct, label) = match step {
                            EnrollStep::Preflight => (15.0, 32.0, "Step 1 of 3: Checking NixOS volume"),
                            EnrollStep::Bputil => (35.0, 60.0, "Step 2 of 3: Authorizing NixOS bootloader"),
                            EnrollStep::Kmutil => (62.0, 96.0, "Step 3 of 3: Installing NixOS bootloader"),
                            EnrollStep::Complete => (100.0, 100.0, "Done! Restarting into NixOS"),
                        };
                        if let Ok(mut st) = shared_bg.lock() {
                            if floor_pct > st.percent {
                                st.percent = floor_pct;
                            }
                            if ceil_pct > st.ceiling {
                                st.ceiling = ceil_pct;
                            }
                            st.status = label.to_string();
                        }
                    });

                    if let Ok(mut st) = shared_bg.lock() {
                        match res {
                            Ok(_) => {
                                st.percent = 100.0;
                                st.ceiling = 100.0;
                                st.finished = true;
                                st.succeeded = true;
                                st.status = if req.dry_run {
                                    "Dry-run check passed. No changes were made.".into()
                                } else {
                                    "Done! Restarting into NixOS".into()
                                };
                            }
                            Err(e) => {
                                st.percent = 0.0;
                                st.finished = true;
                                st.succeeded = false;
                                let msg = e.to_string();
                                st.status = if is_auth_error(&msg)
                                    || msg.contains("Invalid macOS Admin username or password")
                                {
                                    "Invalid macOS admin username or password. Please try again.".into()
                                } else {
                                    format!(
                                        "Could not install bootloader. See {}/os-recovery.log and try again.",
                                        req.stub_mount.display()
                                    )
                                };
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

                let snapshot = {
                    let mut st = ivars.shared.lock().unwrap();
                    if !st.finished && st.percent < st.ceiling {
                        st.percent = (st.percent + 0.15).min(st.ceiling);
                    }
                    st.clone()
                };

                ivars.progress_bar.setDoubleValue(snapshot.percent);
                ivars
                    .status_label
                    .setStringValue(&NSString::from_str(&snapshot.status));

                if let Some(t0) = ivars.started_at.get() {
                    let elapsed = t0.elapsed().as_secs();
                    let formatted = format!("{:02}:{:02}", elapsed / 60, elapsed % 60);
                    ivars
                        .stopwatch_label
                        .setStringValue(&NSString::from_str(&formatted));
                }

                if snapshot.finished {
                    if let Some(t) = ivars.timer.borrow_mut().take() {
                        t.invalidate();
                    }
                    if snapshot.succeeded {
                        if !ivars.dry_run {
                            let _ = Command::new("/sbin/reboot").status();
                        } else {
                            ivars.username_field.setEnabled(true);
                            ivars.password_field.setEnabled(true);
                            ivars.enroll_button.setEnabled(true);
                        }
                    } else {
                        ivars.started_at.set(None);
                        ivars.stopwatch_label.setStringValue(&NSString::from_str(""));
                        ivars.progress_bar.setDoubleValue(0.0);
                        ivars.password_field.setStringValue(&NSString::from_str(""));
                        ivars.username_field.setEnabled(true);
                        ivars.password_field.setEnabled(true);
                        ivars.enroll_button.setEnabled(true);
                        ivars.window.makeFirstResponder(Some(&ivars.password_field));
                    }
                }
            }
        }
    );

    impl RecoveryController {
        #[allow(clippy::too_many_arguments)]
        fn new(
            mtm: MainThreadMarker,
            window: Retained<NSWindow>,
            username_field: Retained<NSTextField>,
            password_field: Retained<NSSecureTextField>,
            status_label: Retained<NSTextField>,
            stopwatch_label: Retained<NSTextField>,
            progress_bar: Retained<NSProgressIndicator>,
            enroll_button: Retained<NSButton>,
            request: Option<EnrollRequest>,
            dry_run: bool,
        ) -> Retained<Self> {
            let shared = Arc::new(Mutex::new(WorkerProgress {
                percent: 0.0,
                ceiling: 0.0,
                status: String::new(),
                finished: false,
                succeeded: false,
            }));
            let this = mtm.alloc().set_ivars(ControllerIvars {
                window,
                username_field,
                password_field,
                status_label,
                stopwatch_label,
                progress_bar,
                enroll_button,
                request: RefCell::new(request),
                dry_run,
                shared,
                timer: RefCell::new(None),
                started_at: Cell::new(None),
            });
            unsafe { msg_send![super(this), init] }
        }
    }

    pub fn launch(manifest_path: Option<PathBuf>, dry_run: bool) -> Result<()> {
        let mtm = MainThreadMarker::new()
            .ok_or_else(|| anyhow::anyhow!("os-recovery GUI must run on the main thread"))?;

        let app = NSApplication::sharedApplication(mtm);
        app.setActivationPolicy(NSApplicationActivationPolicy::Regular);

        // Minimal, consistent centered window matching Install OS.app
        let frame = NSRect::new(NSPoint::new(0.0, 0.0), NSSize::new(480.0, 410.0));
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

        // Centered NixOS snowflake logo (matching Install OS.app)
        let icon_view = NSImageView::initWithFrame(
            mtm.alloc(),
            NSRect::new(NSPoint::new(202.0, 304.0), NSSize::new(76.0, 76.0)),
        );
        let bundled_icns = std::env::current_exe().ok().and_then(|exe| {
            let p = exe.parent()?.parent()?.join("Resources/nixos.icns");
            p.is_file().then_some(p)
        });
        let logo_img = bundled_icns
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
            NSRect::new(NSPoint::new(24.0, 264.0), NSSize::new(432.0, 30.0)),
            &app_title,
            20.0,
            true,
            NSTextAlignment::Center,
        );
        content.addSubview(&title_label);

        // Brief 2-line explanation of what happens now and what happens next
        let subtitle_label = make_label(
            mtm,
            NSRect::new(NSPoint::new(28.0, 218.0), NSSize::new(424.0, 40.0)),
            SUBTITLE_TEXT,
            12.5,
            false,
            NSTextAlignment::Center,
        );
        subtitle_label.setTextColor(Some(&NSColor::secondaryLabelColor()));
        content.addSubview(&subtitle_label);

        // Discover & verify manifest + stub silently (never expose VGIDs/paths in UI)
        let verify_result: Result<(InstallManifest, EnrollRequest)> = (|| {
            let (_path, manifest) = discover_manifest(manifest_path.as_deref())?;
            let (req, _vg) = build_verified_request(&manifest, dry_run)?;
            Ok((manifest, req))
        })();

        let (initial_status, verified_req) = match verify_result {
            Ok((_m, req)) => (
                if dry_run {
                    "Dry-run mode: checks setup without restarting.".to_string()
                } else {
                    "Ready to finish installation.".to_string()
                },
                Some(req),
            ),
            Err(_) => (
                "NixOS volume could not be verified. Please restart into macOS and re-run Install OS.".to_string(),
                None,
            ),
        };

        // Compact centered macOS admin login form
        let user_caption = make_label(
            mtm,
            NSRect::new(NSPoint::new(56.0, 180.0), NSSize::new(96.0, 22.0)),
            "Username:",
            12.5,
            true,
            NSTextAlignment::Right,
        );
        content.addSubview(&user_caption);

        let username_field = NSTextField::initWithFrame(
            mtm.alloc(),
            NSRect::new(NSPoint::new(162.0, 178.0), NSSize::new(252.0, 24.0)),
        );
        username_field.setPlaceholderString(Some(&NSString::from_str("macOS admin username")));
        username_field.setEnabled(verified_req.is_some());
        content.addSubview(&username_field);

        let pass_caption = make_label(
            mtm,
            NSRect::new(NSPoint::new(56.0, 146.0), NSSize::new(96.0, 22.0)),
            "Password:",
            12.5,
            true,
            NSTextAlignment::Right,
        );
        content.addSubview(&pass_caption);

        let password_field = NSSecureTextField::initWithFrame(
            mtm.alloc(),
            NSRect::new(NSPoint::new(162.0, 144.0), NSSize::new(252.0, 24.0)),
        );
        password_field.setPlaceholderString(Some(&NSString::from_str("macOS admin password")));
        password_field.setEnabled(verified_req.is_some());
        content.addSubview(&password_field);

        // Clean centered progress / status line
        let status_label = make_label(
            mtm,
            NSRect::new(NSPoint::new(28.0, 112.0), NSSize::new(424.0, 24.0)),
            &initial_status,
            12.5,
            false,
            NSTextAlignment::Center,
        );
        content.addSubview(&status_label);

        // Progress bar (same position & width as Install OS.app)
        let progress_bar = NSProgressIndicator::initWithFrame(
            mtm.alloc(),
            NSRect::new(NSPoint::new(40.0, 88.0), NSSize::new(400.0, 18.0)),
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
            NSRect::new(NSPoint::new(40.0, 66.0), NSSize::new(400.0, 18.0)),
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

        // Primary button (Enter submits!)
        let enroll_button = NSButton::initWithFrame(
            mtm.alloc(),
            NSRect::new(NSPoint::new(130.0, 22.0), NSSize::new(220.0, 38.0)),
        );
        enroll_button.setTitle(&NSString::from_str("Finish Install & Restart"));
        enroll_button.setBezelStyle(NSBezelStyle::Push);
        enroll_button.setKeyEquivalent(&NSString::from_str("\r"));
        enroll_button.setEnabled(verified_req.is_some());
        content.addSubview(&enroll_button);

        let controller = RecoveryController::new(
            mtm,
            window.clone(),
            username_field.clone(),
            password_field.clone(),
            status_label,
            stopwatch_label,
            progress_bar,
            enroll_button.clone(),
            verified_req,
            dry_run,
        );

        unsafe {
            username_field.setTarget(Some(&controller));
            username_field.setAction(Some(sel!(usernameSubmitted:)));
            password_field.setTarget(Some(&controller));
            password_field.setAction(Some(sel!(enrollClicked:)));
            enroll_button.setTarget(Some(&controller));
            enroll_button.setAction(Some(sel!(enrollClicked:)));
        }

        window.makeKeyAndOrderFront(None);
        window.makeFirstResponder(Some(&username_field));
        #[allow(deprecated)]
        app.activateIgnoringOtherApps(true);

        // Keep `controller` alive for the entire lifetime of the app event loop.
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
