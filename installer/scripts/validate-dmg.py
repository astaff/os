#!/usr/bin/env python3
"""Non-skipping real-artifact validator for NixOS-MacBook-{full,standard}.dmg.

Mounts the packaged HFS+ DMG read-only, verifies filesystem consistency (`fsck.hfsplus -n`),
cryptographically validates Mach-O 4 KiB page hashes + LC_CODE_SIGNATURE + CodeResources on
`Install OS.app` and `Finish OS Install.app`, streams and verifies the ML-DSA-87 + SHA-512
`.bundle` manifest, validates the ext4 root inode and metadata via `check-image.py`, executes
non-skipping Stage 1 & Stage 2 boot-chain round-trip tests across M1 MBP and M4 Max, simulates
Aura's `payload_fdt_rank()` selector across all 34 embedded FDTs, and runs `os-install --inspect`
preflight across M1 MBP (`j293`, `j314s`, `j316s`, `j314c`, `j316c`) and M4 Max (`j616c`).

Never silently skips: any missing input, tool, mount, signature, or assertion exits non-zero.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile

SCRIPT_DIR = Path(__file__).resolve().parent
INSTALLER_DIR = SCRIPT_DIR.parent
REPO_ROOT = INSTALLER_DIR.parent
SYSTEM_DIR = REPO_ROOT / "system"

ALL_29_BOARDS: tuple[tuple[str, str, str], ...] = (
    ("t8103", "j293", "j293ap"),
    ("t8103", "j313", "j313ap"),
    ("t6000", "j314s", "j314sap"),
    ("t6000", "j316s", "j316sap"),
    ("t6001", "j314c", "j314cap"),
    ("t6001", "j316c", "j316cap"),
    ("t8112", "j413", "j413ap"),
    ("t8112", "j415", "j415ap"),
    ("t8112", "j493", "j493ap"),
    ("t6020", "j414s", "j414sap"),
    ("t6020", "j416s", "j416sap"),
    ("t6021", "j414c", "j414cap"),
    ("t6021", "j416c", "j416cap"),
    ("t8122", "j504", "j504ap"),
    ("t8122", "j613", "j613ap"),
    ("t8122", "j615", "j615ap"),
    ("t6030", "j514s", "j514sap"),
    ("t6030", "j516s", "j516sap"),
    ("t6031", "j514c", "j514cap"),
    ("t6031", "j516c", "j516cap"),
    ("t6034", "j514m", "j514map"),
    ("t6034", "j516m", "j516map"),
    ("t8132", "j604", "j604ap"),
    ("t8132", "j713", "j713ap"),
    ("t8132", "j715", "j715ap"),
    ("t6040", "j614s", "j614sap"),
    ("t6040", "j616s", "j616sap"),
    ("t6041", "j614c", "j614cap"),
    ("t6041", "j616c", "j616cap"),
)


def fail(msg: str) -> None:
    raise RuntimeError(f"[validate-dmg] FAILED: {msg}")


def require(cond: bool, msg: str) -> None:
    if not cond:
        fail(msg)


def can_use_host_mount() -> tuple[bool, list[str]]:
    if os.geteuid() == 0:
        return True, []
    res = subprocess.run(["sudo", "-n", "true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if res.returncode == 0:
        return True, ["sudo"]
    return False, []


def run_checked(cmd: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    if res.returncode != 0:
        fail(f"command {cmd!r} exited {res.returncode}:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
    return res


def verify_macho_adhoc_signature(
    macho_path: Path,
    expected_ident: str | None = None,
    info_plist: Path | None = None,
    code_resources: Path | None = None,
) -> dict[str, object]:
    raw = macho_path.read_bytes()
    require(len(raw) >= 32, f"truncated Mach-O {macho_path}")
    magic, cputype, _cpusub, filetype, ncmds, _sizeofcmds, flags, _res = struct.unpack_from("<8I", raw, 0)
    require(magic == 0xFEEDFACF, f"{macho_path}: bad Mach-O magic 0x{magic:x}")
    require(cputype == 0x0100000C, f"{macho_path}: expected CPU_TYPE_ARM64, got 0x{cputype:x}")
    require(filetype == 2, f"{macho_path}: expected MH_EXECUTE (2), got {filetype}")
    require((flags & 0x200000) != 0, f"{macho_path}: expected MH_PIE flag")

    sig_off = sig_size = None
    minos_str = None
    dylibs: list[str] = []
    off = 32
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<2I", raw, off)
        if cmd == 0x1D:  # LC_CODE_SIGNATURE
            sig_off, sig_size = struct.unpack_from("<2I", raw, off + 8)
        elif cmd == 0x32:  # LC_BUILD_VERSION
            platform, minos, _sdk, _ntools = struct.unpack_from("<4I", raw, off + 8)
            require(platform == 1, f"{macho_path}: expected PLATFORM_MACOS (1), got {platform}")
            minos_str = f"{(minos >> 16) & 0xFFFF}.{(minos >> 8) & 0xFF}.{minos & 0xFF}"
        elif cmd == 0x0C:  # LC_LOAD_DYLIB
            str_off = struct.unpack_from("<I", raw, off + 8)[0]
            end = raw.index(b"\x00", off + str_off)
            dylibs.append(raw[off + str_off : end].decode("utf-8", "replace"))
        off += cmdsize

    require(minos_str == "26.5.0", f"{macho_path}: expected minos 26.5.0, got {minos_str!r}")
    require(any("/usr/lib/libSystem.B.dylib" in d for d in dylibs), f"{macho_path}: missing libSystem.B.dylib")
    for d in dylibs:
        require(
            d.startswith(("/System/Library/", "/usr/lib/")),
            f"{macho_path}: links non-system dylib {d!r}",
        )

    require(
        sig_off is not None and sig_size is not None and sig_off + sig_size <= len(raw),
        f"{macho_path}: missing or out-of-bounds LC_CODE_SIGNATURE",
    )
    sb = raw[sig_off : sig_off + sig_size]
    sb_magic, sb_len, sb_count = struct.unpack_from(">3I", sb, 0)
    require(sb_magic == 0xFADE0CC0 and sb_len <= len(sb), f"{macho_path}: invalid CS_SuperBlob")

    blobs: dict[int, bytes] = {}
    for i in range(sb_count):
        slot_type, blob_off = struct.unpack_from(">2I", sb, 12 + i * 8)
        _b_magic, b_len = struct.unpack_from(">2I", sb, blob_off)
        blobs[slot_type] = sb[blob_off : blob_off + b_len]

    require(0 in blobs, f"{macho_path}: missing CodeDirectory slot (0)")
    cd = blobs[0]
    (
        cd_magic,
        cd_len,
        cd_ver,
        cd_flags,
        hash_off,
        ident_off,
        n_special,
        n_code,
        code_limit,
        hash_size,
        hash_type,
        _platform,
        page_size_log2,
        _spare2,
    ) = struct.unpack_from(">9I4BI", cd, 0)
    require(cd_magic == 0xFADE0C02 and cd_len == len(cd), f"{macho_path}: corrupt CodeDirectory")
    require(cd_ver >= 0x20400, f"{macho_path}: unexpected CodeDirectory version 0x{cd_ver:x}")
    require((cd_flags & 0x2) != 0, f"{macho_path}: missing ADHOC flag (0x2)")
    require(hash_type == 2 and hash_size == 32, f"{macho_path}: expected SHA-256 CodeDirectory")
    require(code_limit == sig_off, f"{macho_path}: codeLimit {code_limit} != sig_off {sig_off}")

    ident = cd[ident_off : cd.index(b"\x00", ident_off)].decode("utf-8")
    if expected_ident is not None:
        require(ident == expected_ident, f"{macho_path}: expected ident {expected_ident!r}, got {ident!r}")

    page_size = 1 << page_size_log2
    expected_pages = (code_limit + page_size - 1) // page_size
    require(n_code == expected_pages, f"{macho_path}: nCodeSlots {n_code} != {expected_pages}")
    for idx in range(n_code):
        start = idx * page_size
        end = min(start + page_size, code_limit)
        page_sha = hashlib.sha256(raw[start:end]).digest()
        slot_sha = cd[hash_off + idx * hash_size : hash_off + (idx + 1) * hash_size]
        require(page_sha == slot_sha, f"{macho_path}: page #{idx} SHA-256 mismatch")

    def special_slot(slot_num: int) -> bytes:
        require(slot_num <= n_special, f"{macho_path}: missing special slot -{slot_num}")
        pos = hash_off - slot_num * hash_size
        return cd[pos : pos + hash_size]

    if info_plist is not None:
        require(
            special_slot(1) == hashlib.sha256(info_plist.read_bytes()).digest(),
            f"{macho_path}: Info.plist slot SHA-256 mismatch",
        )
    if 2 in blobs:
        require(
            special_slot(2) == hashlib.sha256(blobs[2]).digest(),
            f"{macho_path}: RequirementSet slot SHA-256 mismatch",
        )
    if code_resources is not None:
        require(
            special_slot(3) == hashlib.sha256(code_resources.read_bytes()).digest(),
            f"{macho_path}: CodeResources slot SHA-256 mismatch",
        )

    return {
        "identifier": ident,
        "pages_verified": n_code,
        "minos": minos_str,
        "dylibs": dylibs,
        "cdhash": hashlib.sha256(cd).digest()[:20],
    }


def verify_app_bundle(bundle: Path, expected_ident: str) -> dict[str, object]:
    contents = bundle / "Contents"
    info_path = contents / "Info.plist"
    cr_path = contents / "_CodeSignature/CodeResources"
    require(info_path.is_file(), f"missing {info_path}")
    require(cr_path.is_file(), f"missing {cr_path}")
    info = plistlib.loads(info_path.read_bytes())
    require(info.get("CFBundleIdentifier") == expected_ident, f"{info_path}: wrong CFBundleIdentifier")
    require(info.get("LSMinimumSystemVersion") == "27.2", f"{info_path}: expected LSMinimumSystemVersion 27.2")

    cr = plistlib.loads(cr_path.read_bytes())
    main_exe = contents / "MacOS" / info["CFBundleExecutable"]
    main_sig = verify_macho_adhoc_signature(
        main_exe,
        expected_ident=expected_ident,
        info_plist=info_path,
        code_resources=cr_path,
    )

    files1 = cr.get("files", {})
    files2 = cr.get("files2", {})
    require(len(files2) > 0, f"{cr_path}: empty files2 dictionary")

    for rel, entry in files1.items():
        digest = entry["hash"] if isinstance(entry, dict) else entry
        target = contents / rel
        require(target.is_file(), f"{cr_path}: missing file {target}")
        require(hashlib.sha1(target.read_bytes()).digest() == digest, f"{cr_path}: SHA-1 mismatch on {rel}")

    for rel, entry in files2.items():
        target = contents / rel
        require(target.is_file(), f"{cr_path}: missing file2 {target}")
        if "hash2" in entry:
            require(
                hashlib.sha256(target.read_bytes()).digest() == entry["hash2"],
                f"{cr_path}: SHA-256 mismatch on {rel}",
            )
        elif "cdhash" in entry:
            nested_sig = verify_macho_adhoc_signature(target)
            require(
                nested_sig["cdhash"] == entry["cdhash"],
                f"{cr_path}: cdhash mismatch on {rel}",
            )
        else:
            fail(f"{cr_path}: unexpected files2 entry for {rel}: {entry!r}")

    return {"main_sig": main_sig, "resources_verified": len(files2)}


def extract_fdt_profile(fdt: bytes) -> dict[str, object]:
    """Parse FDT v17 root `compatible`, `apple,t8112-mtp` `apple,rtkit-keep-running`,
    and `dcp` `apple,j613-25g83-profile` + `apple,firmware-compat` matching `payload_profile.h`.
    """
    magic, totalsize, off_struct, off_strings = struct.unpack_from(">4I", fdt, 0)
    require(magic == 0xD00DFEED and totalsize == len(fdt), "invalid FDT header")
    pos = off_struct
    stack: list[dict[str, object]] = []
    root_compat: tuple[str, ...] = ()
    has_t8112_mtp_keep_running = False
    has_25g83_dcp_profile = False
    dcp_fw_compat: tuple[int, ...] = ()

    while pos + 4 <= len(fdt):
        token = struct.unpack_from(">I", fdt, pos)[0]
        pos += 4
        if token == 1:  # FDT_BEGIN_NODE
            end = fdt.index(b"\x00", pos)
            name = fdt[pos:end].decode("ascii", "replace")
            pos = (end + 4) & ~3
            stack.append({"name": name, "props": {}})
        elif token == 2:  # FDT_END_NODE
            node = stack.pop()
            props: dict[str, bytes] = node["props"]  # type: ignore[assignment]
            ncompat: list[str] = []
            if "compatible" in props:
                ncompat = [s.decode("ascii", "replace") for s in props["compatible"].rstrip(b"\x00").split(b"\x00") if s]
            if not stack:
                root_compat = tuple(ncompat)
            if "apple,t8112-mtp" in ncompat and "apple,rtkit-keep-running" in props:
                has_t8112_mtp_keep_running = True
            node_base = str(node["name"]).split("@", 1)[0]
            if node_base == "dcp" and "apple,j613-25g83-profile" in props:
                pbytes = props["apple,j613-25g83-profile"]
                if len(pbytes) == 4 and struct.unpack_from(">I", pbytes, 0)[0] == 1:
                    has_25g83_dcp_profile = True
                    cbytes = props.get("apple,firmware-compat", b"")
                    if len(cbytes) == 12:
                        dcp_fw_compat = struct.unpack_from(">3I", cbytes, 0)
        elif token == 3:  # FDT_PROP
            plen, nameoff = struct.unpack_from(">2I", fdt, pos)
            pos += 8
            val = fdt[pos : pos + plen]
            pos = (pos + plen + 3) & ~3
            nend = fdt.index(b"\x00", off_strings + nameoff)
            pname = fdt[off_strings + nameoff : nend].decode("ascii", "replace")
            stack[-1]["props"][pname] = val  # type: ignore[index]
        elif token == 4:  # FDT_NOP
            continue
        elif token == 9:  # FDT_END
            break
        else:
            fail(f"unknown FDT token 0x{token:x}")

    require(len(root_compat) > 0, "FDT root node missing compatible property")
    return {
        "compatibles": root_compat,
        "t8112_mtp_keep_running": has_t8112_mtp_keep_running,
        "dcp_25g83_profile": has_25g83_dcp_profile,
        "dcp_fw_compat": dcp_fw_compat,
    }


def aura_payload_fdt_rank(
    profile: dict[str, object],
    adt_target_type: str,
    os_27: bool = True,
    os_26_6_2: bool = False,
) -> int:
    """Exact mirror of `src/aura/src/payload.c:payload_fdt_rank()` + `payload_profile.h:17-42`."""
    compatibles: tuple[str, ...] = profile["compatibles"]  # type: ignore[assignment]
    expected_board = f"apple,{adt_target_type.strip().lower()}"
    if expected_board not in compatibles:
        return 0
    if profile["t8112_mtp_keep_running"]:
        return 2 if os_27 else 0
    if profile["dcp_25g83_profile"]:
        j613 = "apple,j613" in compatibles
        j615 = "apple,j615" in compatibles
        if not os_26_6_2 or (j613 == j615):
            return 0
        return 2 if profile["dcp_fw_compat"] == (26, 6, 2) else 0
    return 1


def verify_boot_chain_and_aura_dtb_selection(bundle_dir: Path) -> dict[str, object]:
    m1n1 = (bundle_dir / "m1n1.macho").read_bytes()
    boot_bin = (bundle_dir / "boot.bin").read_bytes()

    # 1. Stage 1 m1n1.macho binary invariants (EL2 entry without __TEXT_BOOT_EXEC, STACKBOT + 0x00000000, AURORA-S1-CFG01)
    require(b"__TEXT_BOOT_EXEC" not in m1n1, "Stage 1 m1n1.macho must omit __TEXT_BOOT_EXEC (kcbz=0)")
    require(b"AURORA-S1-CFG01\x00" in m1n1, "Stage 1 m1n1.macho missing AURORA-S1-CFG01 block")
    stackbot_hits = [
        off for off in range(0, len(m1n1) - 12, 8) if m1n1[off : off + 8] == b"STACKBOT"
    ]
    require(len(stackbot_hits) == 1, f"expected 1 aligned STACKBOT in m1n1.macho, found {len(stackbot_hits)}")
    sb_off = stackbot_hits[0]
    after_sb = m1n1[sb_off + 8 : sb_off + 14]
    require(
        after_sb == b"<?xml " or struct.unpack_from("<I", m1n1, sb_off + 8)[0] == 0,
        f"Stage 1 m1n1.macho __PRELINK_INFO / payload boundary after STACKBOT corrupted: {after_sb!r}",
    )

    # 2. Walk all concatenated Stage 2 FDTs in boot.bin and simulate Aura's payload_fdt_rank()
    # Find first valid 8-byte aligned FDT after `chosen.bootargs=`
    bootargs_pos = boot_bin.rfind(b"chosen.bootargs=")
    require(bootargs_pos > 0, "boot.bin missing chosen.bootargs= before FDTs")
    nl_pos = boot_bin.find(b"\n", bootargs_pos)
    require(nl_pos > bootargs_pos, "boot.bin chosen.bootargs= missing newline")
    first_fdt = nl_pos + 1
    require(first_fdt % 8 == 0, f"boot.bin first FDT offset 0x{first_fdt:x} is not 8-byte aligned")

    fdts: list[tuple[int, int, dict[str, object]]] = []
    cursor = first_fdt
    while cursor + 40 <= len(boot_bin) and boot_bin[cursor : cursor + 4] == b"\xd0\x0d\xfe\xed":
        require(cursor % 8 == 0, f"FDT #{len(fdts)} at 0x{cursor:x} is not 8-byte aligned")
        tsize = struct.unpack_from(">I", boot_bin, cursor + 4)[0]
        require(40 <= tsize <= 512 * 1024 and cursor + tsize <= len(boot_bin), f"invalid FDT size {tsize}")
        prof = extract_fdt_profile(boot_bin[cursor : cursor + tsize])
        fdts.append((cursor, tsize, prof))
        cursor += tsize

    require(len(fdts) == 34, f"expected 34 embedded FDTs in universal boot.bin, found {len(fdts)}")
    require(
        boot_bin[cursor : cursor + 3] == b"\x1f\x8b\x08",
        f"expected Image.gz gzip magic immediately at 0x{cursor:x} (zero padding after FDTs)",
    )
    require(b"aura_initramfs" in boot_bin[cursor:], "boot.bin missing aura_initramfs marker after Image.gz")

    # Simulate Aura's exact payload_run() / load_fdt() selection loop across all 29 MacBook boards
    # under required macOS 27.2+ firmware (os_27=True; no pre-27.2 backwards compatibility):
    selected_on_27_2: dict[str, tuple[str, ...]] = {}
    for soc, board, _dc in ALL_29_BOARDS:
        best_rank = 0
        best_prof: dict[str, object] | None = None
        ties = 0
        for _off, _sz, prof in fdts:
            rank = aura_payload_fdt_rank(prof, board.upper(), os_27=True)
            if rank > best_rank:
                best_rank = rank
                best_prof = prof
                ties = 1
            elif rank > 0 and rank == best_rank:
                ties += 1
        require(
            best_prof is not None and best_rank >= 1 and ties == 1,
            f"ambiguous or missing Aura FDT selection for {board} ({soc}): rank={best_rank}, ties={ties}",
        )
        best_compat: tuple[str, ...] = best_prof["compatibles"]  # type: ignore[assignment]
        require(
            f"apple,{board}" in best_compat and f"apple,{soc}" in best_compat,
            f"selected FDT {best_compat} for {board} missing apple,{board} or apple,{soc}",
        )
        if board in ("j413", "j415", "j493"):
            require(best_rank == 2 and bool(best_prof["t8112_mtp_keep_running"]), f"{board} on macOS 27.2 must pick -fw27 DTB")
        selected_on_27_2[board] = best_compat

    return {
        "m1n1_bytes": len(m1n1),
        "boot_bin_bytes": len(boot_bin),
        "fdt_count": len(fdts),
        "first_fdt_offset": first_fdt,
        "image_gz_offset": cursor,
        "j293_dtb": selected_on_27_2["j293"],
        "j314s_dtb": selected_on_27_2["j314s"],
        "j316c_dtb": selected_on_27_2["j316c"],
        "j616c_dtb": selected_on_27_2["j616c"],
    }


def validate_dmg(dmg_path: Path, edition: str, os_install_bin: Path | None = None) -> dict[str, object]:
    require(dmg_path.is_file(), f"DMG does not exist: {dmg_path}")
    if os_install_bin is None:
        run_checked(
            ["cargo", "build", "--locked", "--release", "--manifest-path", str(INSTALLER_DIR / "Cargo.toml"), "-p", "os-install"]
        )
        os_install_bin = INSTALLER_DIR / "target/release/os-install"
    require(os_install_bin.is_file(), f"missing native os-install binary: {os_install_bin}")

    use_host_mount, priv = can_use_host_mount()
    mnt_root = Path(tempfile.mkdtemp(prefix="validate-dmg-"))
    mnt_dir = mnt_root / "mnt"
    mnt_dir.mkdir()
    loop_dev: str | None = None
    mounted = False

    try:
        if use_host_mount:
            fsck_hfsplus = shutil.which("fsck.hfsplus")
            require(fsck_hfsplus is not None, "fsck.hfsplus not found on PATH")
            lo_res = run_checked([*priv, "losetup", "--find", "--show", "--read-only", str(dmg_path)])
            loop_dev = lo_res.stdout.strip()
            require(loop_dev.startswith("/dev/loop"), f"unexpected loop device {loop_dev!r}")
            fsck_res = run_checked([*priv, fsck_hfsplus, "-n", loop_dev])
            fsck_summary = fsck_res.stdout.strip().splitlines()[-1] if fsck_res.stdout.strip() else "OK"
            run_checked([*priv, "mount", "-t", "hfsplus", "-o", "ro,nosuid,nodev,noexec", loop_dev, str(mnt_dir)])
            mounted = True
            active_root = mnt_dir
        else:
            # Unprivileged KVM block-device verification: runs real fsck.hfsplus -n /dev/vda,
            # mounts via real Linux hfsplus.ko read-only, streams os-install --verify-manifest
            # and check-image.py over the full 40+ GiB .bundle, runs --inspect across 6 boards,
            # and copies back the mounted app bundle + boot artifacts for host cryptographic checks.
            out_meta = mnt_root / "kvm-meta"
            run_checked(
                [
                    str(SCRIPT_DIR / "kvm-hfsplus.sh"),
                    "validate",
                    "--dmg",
                    str(dmg_path),
                    "--out-meta-dir",
                    str(out_meta),
                    "--os-install-bin",
                    str(os_install_bin),
                    "--edition",
                    edition,
                ]
            )
            fsck_txt = (out_meta / "fsck.txt").read_text(encoding="utf-8")
            require("appears to be OK" in fsck_txt, f"fsck.hfsplus did not report OK:\n{fsck_txt}")
            fsck_summary = fsck_txt.strip().splitlines()[-1]
            for line in (out_meta / "tree.tsv").read_text(encoding="utf-8").splitlines():
                rel_p = line.split("\t", 1)[0]
                require(not rel_p.endswith((".key", ".ed25519")), f"DMG leaked private key file: {rel_p}")
            active_root = out_meta / "mounted"

        # 2. Top-level DMG layout & key hygiene
        app_dir = active_root / "Install OS.app"
        rec_dir = app_dir / "Contents/Resources/Finish OS Install.app"
        bundle_dir = active_root / ".bundle"
        readme_path = active_root / "README.txt"
        require(app_dir.is_dir(), "mounted DMG missing 'Install OS.app'")
        require(rec_dir.is_dir(), "mounted DMG missing nested 'Finish OS Install.app'")
        require(bundle_dir.is_dir(), "mounted DMG missing '.bundle'")
        require(readme_path.is_file(), "mounted DMG missing 'README.txt'")

        for p in active_root.rglob("*"):
            require(not p.name.endswith((".key", ".ed25519")), f"DMG leaked private key file: {p}")

        # 3. Verify macOS app bundles, Mach-O headers, 4 KiB CodeDirectory page hashes, CodeResources & assets
        require((app_dir / "Contents/Resources/nixos.icns").is_file(), "Install OS.app missing nixos.icns")
        require((app_dir / "Contents/Resources/nixos-icon.png").is_file(), "Install OS.app missing nixos-icon.png")
        require((rec_dir / "Contents/Resources/nixos.icns").is_file(), "Finish OS Install.app missing nixos.icns")
        strings_txt = (rec_dir / "Contents/Resources/en.lproj/InfoPlist.strings").read_text(encoding="utf-8")
        require('"CFBundleDisplayName" = "Finish OS Install";' in strings_txt, "missing localized Finish OS Install display name")

        for p in app_dir.rglob("*"):
            if p.is_file():
                b = p.read_bytes()
                require(b"org.j616c.os-installer" not in b, f"stale J616c bundle ID in {p}")
                require(b"org.j616c.os-recovery" not in b, f"stale J616c bundle ID in {p}")

        rec_verify = verify_app_bundle(rec_dir, "org.nixos.apple-silicon.os-recovery")
        app_verify = verify_app_bundle(app_dir, "org.nixos.apple-silicon.os-installer")
        install_sig = verify_macho_adhoc_signature(app_dir / "Contents/MacOS/os-install")

        pubkey_pem = (INSTALLER_DIR / "crates/os-core/src/release-mldsa87.pub").read_bytes()
        pubkey_raw = base64.b64decode(b"".join(ln for ln in pubkey_pem.splitlines() if not ln.startswith(b"-----")))
        require(len(pubkey_raw) == 2592, "unexpected ML-DSA-87 public key byte length")

        for rel_bin in ("Contents/MacOS/os-gui", "Contents/MacOS/os-install"):
            blob = (app_dir / rel_bin).read_bytes()
            require(pubkey_pem in blob, f"Darwin {rel_bin} missing embedded release-mldsa87.pub")
            require(b"j616c-os-release-v4-mldsa87" in blob, f"Darwin {rel_bin} missing ML-DSA-87 signing context")
            for _soc, _board, dc in ALL_29_BOARDS:
                require(dc.encode("ascii") in blob, f"Darwin {rel_bin} missing board {dc}")

        # 4. Full streaming ML-DSA-87 + SHA-512 verification of mounted .bundle & ext4 root inode check
        if use_host_mount:
            run_checked([str(os_install_bin), "--verify-manifest", str(bundle_dir)])
            min_free_res = run_checked([sys.executable, "-I", "-B", str(SCRIPT_DIR / "check-image.py"), str(bundle_dir), edition])
            min_free_gib = int(min_free_res.stdout.strip())
        else:
            min_free_gib = int((mnt_root / "kvm-meta/min_free_gib.txt").read_text(encoding="utf-8").strip())

        readme_txt = readme_path.read_text(encoding="utf-8")
        require(f">= {min_free_gib} GiB" in readme_txt, f"README.txt missing '>= {min_free_gib} GiB'")
        require("M1–M4" in readme_txt or "M1-M4" in readme_txt, "README.txt missing M1-M4 header")
        require("macOS 27.2" in readme_txt, "README.txt missing required host macOS 27.2 notice")

        # 5. Non-skipping Stage 1 + Stage 2 Rust round-trip & Aura 34-FDT selector verification
        cargo_env = os.environ.copy()
        cargo_env["OS_BUNDLE_TEST_DIR"] = str(bundle_dir)
        cargo_env["OS_BUNDLE_REQUIRE_REAL"] = "1"
        cargo_res = run_checked(
            [
                "cargo",
                "test",
                "--locked",
                "--manifest-path",
                str(INSTALLER_DIR / "Cargo.toml"),
                "-p",
                "os-core",
                "patch::tests::real_bundle_m1n1_and_boot_bin_roundtrip",
                "--",
                "--exact",
                "--nocapture",
            ],
            env=cargo_env,
        )
        require(
            "test result: ok. 1 passed; 0 failed; 0 ignored" in cargo_res.stdout,
            f"real_bundle_m1n1_and_boot_bin_roundtrip did not execute 1 test:\n{cargo_res.stdout}",
        )
        boot_summary = verify_boot_chain_and_aura_dtb_selection(bundle_dir)

        # 6. Installer preflight (`os-install --inspect --board <board>`) across M1 MBP & M4 Max generations
        preflight_boards: dict[str, str] = {}
        for board, expected_dc in (
            ("j293", "j293ap"),
            ("j314s", "j314sap"),
            ("j316s", "j316sap"),
            ("j314c", "j314cap"),
            ("j316c", "j316cap"),
            ("j616c", "j616cap"),
        ):
            if use_host_mount:
                insp_out = run_checked(
                    [str(os_install_bin), "--inspect", "--bundle-dir", str(bundle_dir), "--board", board]
                ).stdout
            else:
                insp_out = (mnt_root / f"kvm-meta/inspect-{board}.txt").read_text(encoding="utf-8")
            require(expected_dc in insp_out, f"--inspect --board {board} missing {expected_dc}")
            require("ML-DSA-87 signature valid" in insp_out, f"--inspect --board {board} did not verify ML-DSA-87")
            preflight_boards[board] = expected_dc

        return {
            "dmg_path": str(dmg_path),
            "dmg_bytes": dmg_path.stat().st_size,
            "edition": edition,
            "mount_backend": "host-loop-hfsplus" if use_host_mount else "kvm-linux-hfsplus",
            "fsck_hfsplus": fsck_summary,
            "min_free_gib": min_free_gib,
            "app_bundle": {
                "outer_identifier": "org.nixos.apple-silicon.os-installer",
                "inner_identifier": "org.nixos.apple-silicon.os-recovery",
                "os_gui_pages_verified": app_verify["main_sig"]["pages_verified"],
                "os_install_pages_verified": install_sig["pages_verified"],
                "os_recovery_pages_verified": rec_verify["main_sig"]["pages_verified"],
                "outer_resources_verified": app_verify["resources_verified"],
                "inner_resources_verified": rec_verify["resources_verified"],
            },
            "boot_chain": boot_summary,
            "preflight_boards_verified": preflight_boards,
        }
    finally:
        if mounted:
            subprocess.run([*priv, "umount", str(mnt_dir)], check=False)
        if loop_dev:
            subprocess.run([*priv, "losetup", "-d", loop_dev], check=False)
        shutil.rmtree(mnt_root, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate packaged NixOS-MacBook DMG (never silently skips).")
    parser.add_argument("--dmg", default=os.environ.get("OS_RELEASE_DMG_PATH", ""), help="Path to NixOS-MacBook-*.dmg")
    parser.add_argument("--edition", default="full", choices=("full", "standard"))
    parser.add_argument("--os-install-bin", default="", help="Optional path to native Linux os-install binary")
    args = parser.parse_args()

    if not args.dmg:
        fail("--dmg <path> (or OS_RELEASE_DMG_PATH) is required; refusing to silently skip real-artifact validation")

    summary = validate_dmg(
        Path(args.dmg).resolve(),
        args.edition,
        Path(args.os_install_bin).resolve() if args.os_install_bin else None,
    )
    print(json.dumps(summary, indent=2))
    print("[validate-dmg] ALL REAL-ARTIFACT CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
