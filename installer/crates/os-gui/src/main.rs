mod app;

use std::path::PathBuf;

use anyhow::Result;
use clap::Parser;

use crate::app::{inspect_environment, run_native_window};

/// 100% Rust native macOS `Install OS.app` GUI for Apple Silicon MacBooks (M1–M4).
#[derive(Debug, Parser)]
#[command(name = "os-gui", version, about)]
struct Cli {
    /// Override bundle directory (defaults to sibling `.bundle` on the mounted DMG).
    #[arg(long)]
    bundle_dir: Option<PathBuf>,

    /// Print read-only inspection summary and exit (no GUI).
    #[arg(long)]
    inspect: bool,

    /// Launch in dry-run mode (never modifies any disk or partition).
    #[arg(long)]
    dry_run: bool,

    /// Allow unsigned dev manifest (only when `SHA512SUMS.sig` is absent).
    #[arg(long)]
    allow_unsigned_dev: bool,
}

fn main() -> Result<()> {
    let cli = Cli::parse();

    if cli.inspect {
        let env = inspect_environment(cli.bundle_dir.as_deref(), cli.allow_unsigned_dev);
        println!("=== Install OS.app — Environment Inspection (read-only) ===");
        println!("Host macOS:  {}", env.host_macos_summary);
        println!("Disk0 GPT:   {}", env.disk_summary);
        println!("Settings:    tz={} locale={} lang={} keymap={}",
            env.settings.timezone, env.settings.locale, env.settings.language, env.settings.keyboard);
        println!(
            "Edition:     {}",
            if env.is_full_edition {
                "full (bundled Qwen4 weights)"
            } else {
                "standard (no bundled weights)"
            }
        );
        println!("Bundle:      {}", env.bundle_summary);
        println!("Stubs ({}):   {:?}", env.stub_candidates.len(), env.stub_candidates);
        return Ok(());
    }

    run_native_window(cli.bundle_dir, cli.dry_run, cli.allow_unsigned_dev)
}
