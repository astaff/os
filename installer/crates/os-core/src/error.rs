use thiserror::Error;

/// Unified error type for `os-core` operations.
#[derive(Debug, Error)]
pub enum CoreError {
    #[error("I/O error: {0}")]
    Io(#[from] std::io::Error),

    #[error("command `{cmd}` failed (status {status:?}): {stderr}")]
    CommandFailed {
        cmd: String,
        status: Option<i32>,
        stderr: String,
    },

    #[error("GPT parse error: {0}")]
    GptParse(String),

    #[error("insufficient contiguous free space: found {found_gib:.2} GiB, need at least {required_gib:.2} GiB")]
    InsufficientFreeSpace { found_gib: f64, required_gib: f64 },

    #[error("REFUSED: target Volume Group `{vgid}` belongs to protected macOS volume `{name}`")]
    ProtectedVolumeGroup { vgid: String, name: String },

    #[error("APFS error: {0}")]
    Apfs(String),

    #[error("unsupported stub macOS version `{found}` (build `{build}`): daily27 requires macOS >= {min_major}.{min_minor}")]
    UnsupportedMacOsVersion {
        found: String,
        build: String,
        min_major: u32,
        min_minor: u32,
    },

    #[error("ESP error: {0}")]
    Esp(String),

    #[error("invalid UUID `{0}`")]
    InvalidUuid(String),

    #[error("binary patch assertion failed: {0}")]
    PatchAssertion(String),

    #[error("enrollment preflight failed: {0}")]
    EnrollPreflight(String),

    #[error("manifest error: {0}")]
    Manifest(String),
}

pub type Result<T> = std::result::Result<T, CoreError>;
