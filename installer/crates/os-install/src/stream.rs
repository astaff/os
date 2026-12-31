use std::fs::{File, OpenOptions};
use std::io::{Read, Write};
use std::path::Path;

use anyhow::{bail, Context, Result};
use indicatif::ProgressBar;
use sha2::{Digest, Sha512};

/// 4 MiB aligned write chunk size for fast streaming to `/dev/rdisk0sN`.
pub const STREAM_CHUNK_SIZE: usize = 4 * 1024 * 1024;

/// Apple Silicon NVMe physical sector alignment (4096 bytes).
pub const RAW_SECTOR_ALIGN: usize = 4096;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StreamStats {
    pub bytes_decompressed: u64,
    pub bytes_written: u64,
    pub chunks_written: u64,
    pub sha512: String,
}

/// Transparent `Read` wrapper that computes SHA-512 (CNSA 2.0) over every compressed byte read.
struct Sha512Reader<R> {
    inner: R,
    hasher: Sha512,
}

impl<R> Sha512Reader<R> {
    fn new(inner: R) -> Self {
        Self {
            inner,
            hasher: Sha512::new(),
        }
    }

    fn finalize_hex(self) -> String {
        hex::encode(self.hasher.finalize())
    }
}

impl<R: Read> Read for Sha512Reader<R> {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let n = self.inner.read(buf)?;
        if n > 0 {
            self.hasher.update(&buf[..n]);
        }
        Ok(n)
    }
}

/// Streams a `.img.zst` rootfs image directly to a raw device (`/dev/rdisk0sN`) or file
/// in 4 MiB aligned chunks using the bundled `zstd` crate, computing SHA-512 over the
/// compressed input **on the fly** in a single pass.
///
/// If `expected_sha512` is `Some(hex)`, fails closed if the computed digest does not match.
///
/// The final partial chunk is zero-padded to a 4096-byte sector boundary so raw device
/// writes on Apple Silicon NVMe never fail with `EINVAL`.
///
/// Note: NO `e2fsprogs`/`resize2fs`/`debugfs` is invoked on macOS — online ext4 resize
/// happens inside NixOS `os-firstboot.service`.
pub fn stream_zstd_to_raw_device(
    src_zst: &Path,
    dst_path: &Path,
    expected_sha512: Option<&str>,
    progress: Option<&ProgressBar>,
) -> Result<StreamStats> {
    let src_file = File::open(src_zst)
        .with_context(|| format!("failed to open zstd image {}", src_zst.display()))?;
    let mut decoder = zstd::stream::read::Decoder::new(Sha512Reader::new(src_file))
        .with_context(|| format!("failed to initialize zstd decoder for {}", src_zst.display()))?;

    let mut dst_file = OpenOptions::new()
        .write(true)
        .create(true)
        .open(dst_path)
        .with_context(|| format!("failed to open target {} for writing", dst_path.display()))?;

    let mut buf = vec![0u8; STREAM_CHUNK_SIZE];
    let mut bytes_decompressed: u64 = 0;
    let mut bytes_written: u64 = 0;
    let mut chunks_written: u64 = 0;

    loop {
        let filled = read_full_chunk(&mut decoder, &mut buf)?;
        if filled == 0 {
            break;
        }
        bytes_decompressed += filled as u64;

        let write_len = align_up_sector(filled);
        if write_len > filled {
            buf[filled..write_len].fill(0);
        }

        dst_file
            .write_all(&buf[..write_len])
            .with_context(|| format!("failed writing {write_len}B chunk to {}", dst_path.display()))?;

        bytes_written += write_len as u64;
        chunks_written += 1;

        if let Some(pb) = progress {
            pb.set_position(bytes_decompressed);
        }

        // Emit periodic newline-delimited progress every ~52 MiB (13 x 4 MiB chunks)
        // so log-tailing UIs (`Install OS.app`) advance smoothly instead of stalling on a spinner.
        if chunks_written % 13 == 0 {
            let mib = bytes_decompressed / (1024 * 1024);
            println!("      rootfs progress: {mib} MiB written");
            let _ = std::io::stdout().flush();
        }
    }

    // macOS raw character devices (`/dev/rdisk*`) are unbuffered direct-I/O and return
    // ENOTTY (25) or EINVAL (22) on fsync/F_FULLFSYNC; ignore those and propagate real I/O errors.
    match dst_file.sync_all() {
        Ok(()) => {}
        Err(e) if matches!(e.raw_os_error(), Some(25 | 22)) => {}
        Err(e) => return Err(e).with_context(|| format!("failed syncing {}", dst_path.display())),
    }

    // Drain any unread trailing bytes from the underlying file so SHA-512 covers 100% of EOF.
    let mut sha_reader = decoder.finish().into_inner();
    let _ = std::io::copy(&mut sha_reader, &mut std::io::sink())?;
    let actual_sha512 = sha_reader.finalize_hex();

    if let Some(expected) = expected_sha512 {
        let exp = expected.trim().to_ascii_lowercase();
        if actual_sha512 != exp {
            bail!(
                "SHA-512 mismatch while streaming {}: expected {exp}, got {actual_sha512}",
                src_zst.display()
            );
        }
    }

    if let Some(pb) = progress {
        pb.finish_with_message("rootfs streamed");
    }

    Ok(StreamStats {
        bytes_decompressed,
        bytes_written,
        chunks_written,
        sha512: actual_sha512,
    })
}

/// Converts a block device path (`/dev/disk0s6` or `disk0s6`) to its raw device (`/dev/rdisk0s6`).
pub fn to_raw_disk_path(device: &str) -> String {
    let trimmed = device.trim();
    if trimmed.starts_with("/dev/rdisk") {
        trimmed.to_string()
    } else if let Some(rest) = trimmed.strip_prefix("/dev/disk") {
        format!("/dev/rdisk{rest}")
    } else if let Some(rest) = trimmed.strip_prefix("disk") {
        format!("/dev/rdisk{rest}")
    } else {
        trimmed.to_string()
    }
}

fn read_full_chunk<R: Read>(reader: &mut R, buf: &mut [u8]) -> std::io::Result<usize> {
    let mut total = 0;
    while total < buf.len() {
        match reader.read(&mut buf[total..]) {
            Ok(0) => break,
            Ok(n) => total += n,
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        }
    }
    Ok(total)
}

fn align_up_sector(n: usize) -> usize {
    if n == 0 {
        0
    } else {
        (n + RAW_SECTOR_ALIGN - 1) & !(RAW_SECTOR_ALIGN - 1)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn streams_zstd_image_with_4096b_sector_alignment_and_on_the_fly_sha512() {
        let tmp = std::env::temp_dir().join(format!("os-install-stream-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        std::fs::create_dir_all(&tmp).unwrap();

        let src_zst = tmp.join("rootfs.img.zst");
        let dst_raw = tmp.join("rdisk0s6.img");

        // 5000 bytes (not 4096-aligned) -> should write 8192 bytes (2 sectors)
        let payload: Vec<u8> = (0..5000).map(|i| (i % 251) as u8).collect();
        let compressed = zstd::bulk::compress(&payload, 3).unwrap();
        let expected_sha = hex::encode(Sha512::digest(&compressed));
        std::fs::write(&src_zst, &compressed).unwrap();

        // Matching expected SHA-512 succeeds
        let stats =
            stream_zstd_to_raw_device(&src_zst, &dst_raw, Some(&expected_sha), None).unwrap();
        assert_eq!(stats.bytes_decompressed, 5000);
        assert_eq!(stats.bytes_written, 8192);
        assert_eq!(stats.chunks_written, 1);
        assert_eq!(stats.sha512, expected_sha);

        let written = std::fs::read(&dst_raw).unwrap();
        assert_eq!(written.len(), 8192);
        assert_eq!(&written[..5000], &payload[..]);
        assert!(written[5000..].iter().all(|&b| b == 0));

        // Mismatched expected SHA-512 fails closed!
        let bad_sha = "0".repeat(128);
        let err = stream_zstd_to_raw_device(&src_zst, &dst_raw, Some(&bad_sha), None).unwrap_err();
        assert!(err.to_string().contains("SHA-512 mismatch"));

        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn converts_disk_device_to_rdisk() {
        assert_eq!(to_raw_disk_path("disk0s6"), "/dev/rdisk0s6");
        assert_eq!(to_raw_disk_path("/dev/disk0s6"), "/dev/rdisk0s6");
        assert_eq!(to_raw_disk_path("/dev/rdisk0s6"), "/dev/rdisk0s6");
    }
}
