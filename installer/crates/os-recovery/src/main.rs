mod app;

use std::path::PathBuf;

use anyhow::Result;

use crate::app::{build_verified_request, discover_manifest, run_native_window};

#[derive(Debug, Default, PartialEq, Eq)]
struct CliArgs {
    manifest: Option<PathBuf>,
    verify_only: bool,
    dry_run: bool,
}

/// Forgiving argument parser for macOS 1TR RecoveryOS.
///
/// Recovery Springboard / LaunchServices passes flags such as `-psn_0_...` or
/// `-AppleLanguages (...)` when auto-launching `.IAPhysicalMedia` apps; strict
/// `clap::Parser::parse()` would exit with status 2 before the window opens.
fn parse_args<I, S>(args: I) -> CliArgs
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    let mut parsed = CliArgs::default();
    let mut iter = args.into_iter().skip(1);
    while let Some(arg) = iter.next() {
        let a = arg.as_ref();
        match a {
            "--verify-only" => parsed.verify_only = true,
            "--dry-run" => parsed.dry_run = true,
            "--manifest" => {
                if let Some(val) = iter.next() {
                    parsed.manifest = Some(PathBuf::from(val.as_ref()));
                }
            }
            _ if a.starts_with("--manifest=") => {
                parsed.manifest = Some(PathBuf::from(&a["--manifest=".len()..]));
            }
            _ => {
                // Ignore unknown macOS LaunchServices / RecoverySpringBoard flags
            }
        }
    }
    parsed
}

fn main() -> Result<()> {
    let cli = parse_args(std::env::args());

    if cli.verify_only {
        let (path, manifest) = discover_manifest(cli.manifest.as_deref())?;
        let (_req, vg) = build_verified_request(&manifest, true)?;
        println!(
            "Verified manifest {}: stub \"{}\" VGID={} (macOS {} / {}) — safe to enroll",
            path.display(),
            vg.display_name(),
            vg.vgid,
            manifest.stub_macos_version,
            manifest.stub_macos_build
        );
        return Ok(());
    }

    run_native_window(cli.manifest, cli.dry_run)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ignores_macos_launchservices_psn_and_apple_flags() {
        let parsed = parse_args([
            "os-recovery",
            "-psn_0_123456",
            "-AppleLanguages",
            "(en)",
            "-NSDocumentRevisionsDebugMode",
            "YES",
        ]);
        assert_eq!(parsed, CliArgs::default());

        let parsed2 = parse_args([
            "os-recovery",
            "-psn_0_999",
            "--dry-run",
            "--manifest",
            "/tmp/m.json",
        ]);
        assert!(parsed2.dry_run);
        assert_eq!(parsed2.manifest, Some(PathBuf::from("/tmp/m.json")));
    }
}
