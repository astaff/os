"""Standalone black-box acceptance tests for M1-M4 MacBook generalization, OEM flow,
relative memory limits, and j616c preservation.

Run from /home/astaff/os:
    python3 -B -m unittest system/tests/test_m1_m4_acceptance.py -v
"""
from __future__ import annotations

import gzip
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
SYSTEM_DIR = REPO_ROOT / "system"
INSTALLER_DIR = REPO_ROOT / "installer"

# All 29 M1-M4 MacBook boards supported in upstream aurora-silicon/linux
ALL_29_BOARDS: tuple[tuple[str, str], ...] = (
    # M1
    ("t8103", "j293"),
    ("t8103", "j313"),
    ("t6000", "j314s"),
    ("t6000", "j316s"),
    ("t6001", "j314c"),
    ("t6001", "j316c"),
    # M2
    ("t8112", "j413"),
    ("t8112", "j415"),
    ("t8112", "j493"),
    ("t6020", "j414s"),
    ("t6020", "j416s"),
    ("t6021", "j414c"),
    ("t6021", "j416c"),
    # M3
    ("t8122", "j504"),
    ("t8122", "j613"),
    ("t8122", "j615"),
    ("t6030", "j514s"),
    ("t6030", "j516s"),
    ("t6031", "j514c"),
    ("t6031", "j516c"),
    ("t6034", "j514m"),
    ("t6034", "j516m"),
    # M4
    ("t8132", "j604"),
    ("t8132", "j713"),
    ("t8132", "j715"),
    ("t6040", "j614s"),
    ("t6040", "j616s"),
    ("t6041", "j614c"),
    ("t6041", "j616c"),
)

VARIANT_DTB_STEMS: tuple[str, ...] = (
    "t8112-j413-fw27",
    "t8112-j415-fw27",
    "t8112-j493-fw27",
    "t8122-j613-25g83",
    "t8122-j615-25g83",
)

EXPECTED_LOCKED_NODES: dict[str, dict[str, str]] = {
    "nixos-aurora": {
        "rev": "549b73126848ec37859c4f313d65aa7910c4085d",
        "narHash": "sha256-OEdrNxohjysiREQvacdhK8xm30lEYLC4iXes24xvpL8=",
    },
    "apple-silicon": {
        "rev": "12cd234285d3037cedfab979aa70b75284a59afc",
        "narHash": "sha256-A3JRH8qkp+NrP3sSwfutu7nZ5AclDY/HDmn/xDxduM4=",
    },
    "nixpkgs": {
        "rev": "c844c734907996d0ba3628f9b4815934b41e6248",
        "narHash": "sha256-rI7bDbY2rfK1YowuoHYtnbwXe7WD2nwa+HBCUgoArbw=",
    },
    "nixpkgs_2": {
        "rev": "23bf3288d87fd6d46b0f2ef6e7050b770839f5d6",
        "narHash": "sha256-NxW4dvb9hbBje56jymYsBWiG0ychvcbDJknuLDnO7zE=",
    },
    "home-manager": {
        "rev": "3c830b3ed879d0919da958ec9f3e30ab54e736bc",
        "narHash": "sha256-vsrt3LMW0FZYh1oYJD2IWq3IHsS3ec9Js1DhaBrWd3U=",
    },
    "hex": {
        "rev": "26e54a836bad1398b825bccd436b67eb573004b5",
        "narHash": "sha256-/ft91arVLUUlNCcN6pXO+CSjQE9Va6NkVre3MqVfjww=",
    },
    "llm-agents": {
        "rev": "b59b2c202e20c5a00e6f9a742882567349491fec",
        "narHash": "sha256-78uhcPvys15JQiv6IHcZG62nrXakQYLHvrffBEs9LV4=",
    },
}


def run_cmd(
    args: list[str],
    cwd: Path | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=cwd or REPO_ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


def nix_eval_raw(target: str) -> str:
    res = run_cmd(["nix", "eval", "--raw", "--no-write-lock-file", target])
    if res.returncode != 0:
        raise AssertionError(f"nix eval --raw {target} failed:\n{res.stderr}")
    return res.stdout


def nix_eval_json(target: str) -> object:
    res = run_cmd(["nix", "eval", "--json", "--no-write-lock-file", target])
    if res.returncode != 0:
        raise AssertionError(f"nix eval --json {target} failed:\n{res.stderr}")
    return json.loads(res.stdout)


def make_synthetic_fdt(compatibles: tuple[str, ...]) -> bytes:
    """Build a minimal valid Devicetree v17 blob with root `compatible` property."""
    compat_val = b"".join(c.encode("ascii") + b"\x00" for c in compatibles)
    compat_padded = compat_val + b"\x00" * ((-len(compat_val)) % 4)
    dt_strings = b"compatible\x00"
    dt_struct = (
        struct.pack(">I", 1)  # FDT_BEGIN_NODE
        + b"\x00\x00\x00\x00"  # root node "" padded to 4 bytes
        + struct.pack(">III", 3, len(compat_val), 0)  # FDT_PROP
        + compat_padded
        + struct.pack(">I", 2)  # FDT_END_NODE
        + struct.pack(">I", 9)  # FDT_END
    )
    mem_rsvmap = b"\x00" * 16
    off_mem_rsvmap = 40
    off_dt_struct = off_mem_rsvmap + len(mem_rsvmap)
    off_dt_strings = off_dt_struct + len(dt_struct)
    raw_total = off_dt_strings + len(dt_strings)
    pad_len = (-raw_total) % 8
    totalsize = raw_total + pad_len
    header = struct.pack(
        ">10I",
        0xD00DFEED,
        totalsize,
        off_dt_struct,
        off_dt_strings,
        off_mem_rsvmap,
        17,
        16,
        0,
        len(dt_strings),
        len(dt_struct),
    )
    return header + mem_rsvmap + dt_struct + dt_strings + (b"\x00" * pad_len)


def make_cpio_newc(files: dict[str, bytes]) -> bytes:
    """Build a minimal SVR4 newc cpio archive."""
    buf = io.BytesIO()
    ino = 1
    for name, data in files.items():
        name_b = name.encode("ascii") + b"\x00"
        hdr = (
            f"070701"
            f"{ino:08x}"
            f"{0o100644:08x}"
            f"{0:08x}{0:08x}{1:08x}{0:08x}"
            f"{len(data):08x}"
            f"{0:08x}{0:08x}{0:08x}{0:08x}"
            f"{len(name_b):08x}"
            f"{0:08x}"
        ).encode("ascii")
        buf.write(hdr)
        buf.write(name_b)
        buf.write(b"\x00" * ((-len(hdr) - len(name_b)) % 4))
        buf.write(data)
        buf.write(b"\x00" * ((-len(data)) % 4))
        ino += 1
    trailer = b"TRAILER!!!\x00"
    hdr = (
        f"070701{0:08x}{0:08x}{0:08x}{0:08x}{1:08x}{0:08x}"
        f"{0:08x}{0:08x}{0:08x}{0:08x}{0:08x}{len(trailer):08x}{0:08x}"
    ).encode("ascii")
    buf.write(hdr)
    buf.write(trailer)
    buf.write(b"\x00" * ((-len(hdr) - len(trailer)) % 4))
    return buf.getvalue()


def copy_system_tree(dst: Path) -> Path:
    """Copy system/ cleanly without build caches or local gitignored host.json."""
    target = dst / "system"
    shutil.copytree(
        SYSTEM_DIR,
        target,
        ignore=shutil.ignore_patterns(
            "target",
            "build",
            "result*",
            "firmware",
            "sep-firmware",
            "host.json",
            "__pycache__",
        ),
    )
    return target


class FlakeLockInvarianceTests(unittest.TestCase):
    def test_upstream_flake_lock_inputs_not_bumped(self) -> None:
        lock = json.loads((SYSTEM_DIR / "flake.lock").read_text())
        nodes = lock["nodes"]
        for name, expected in EXPECTED_LOCKED_NODES.items():
            self.assertIn(name, nodes, f"missing node {name} in system/flake.lock")
            locked = nodes[name]["locked"]
            self.assertEqual(locked["rev"], expected["rev"], f"{name} rev changed")
            self.assertEqual(locked["narHash"], expected["narHash"], f"{name} narHash changed")

        git_res = run_cmd(["git", "diff", "--exit-code", "HEAD", "--", "system/flake.lock"])
        self.assertEqual(
            git_res.returncode,
            0,
            f"system/flake.lock modified relative to HEAD:\n{git_res.stdout}\n{git_res.stderr}",
        )


class NixEvalAnd29BoardCoverageTests(unittest.TestCase):
    def test_core_nixos_and_package_evaluations_succeed(self) -> None:
        targets = (
            f"path:{SYSTEM_DIR}#nixosConfigurations.oem.config.system.build.toplevel.drvPath",
            f"path:{SYSTEM_DIR}#nixosConfigurations.j616c.config.system.build.toplevel.drvPath",
            f"path:{SYSTEM_DIR}#packages.aarch64-linux.oem-boot-bin.drvPath",
            f"path:{SYSTEM_DIR}#packages.aarch64-linux.boot-bin.drvPath",
            f"path:{SYSTEM_DIR}#packages.aarch64-linux.os-oobe.drvPath",
        )
        for target in targets:
            with self.subTest(target=target):
                drv = nix_eval_raw(target).strip()
                self.assertTrue(drv.endswith(".drv"), f"unexpected drvPath for {target}: {drv}")

    def test_oem_boot_bin_includes_all_29_boards_and_variants(self) -> None:
        drv_path = nix_eval_raw(f"path:{SYSTEM_DIR}#packages.aarch64-linux.oem-boot-bin.drvPath").strip()
        res = run_cmd(["nix", "derivation", "show", drv_path])
        self.assertEqual(res.returncode, 0, f"nix derivation show failed:\n{res.stderr}")
        drv_text = res.stdout
        drv_json = json.loads(drv_text)
        extra_chunks = [drv_text]
        drv_entries = drv_json.get("derivations", drv_json)
        for drv in drv_entries.values():
            if not isinstance(drv, dict):
                continue
            for src in drv.get("inputSrcs", []):
                p = Path(src)
                if p.is_file() and p.stat().st_size < 256 * 1024:
                    extra_chunks.append(p.read_text(errors="ignore"))
        haystack = "\n".join(extra_chunks)

        expected_stems = [f"{soc}-{board}" for soc, board in ALL_29_BOARDS] + list(VARIANT_DTB_STEMS)
        missing = [stem for stem in expected_stems if stem not in haystack]
        self.assertEqual(
            missing,
            [],
            f"oem-boot-bin derivation missing expected MacBook DTBs: {missing}",
        )

    def test_evaluated_hardware_memory_and_llm_options(self) -> None:
        forbidden_blacklist = {
            "spi_apple",
            "spi-apple",
            "macsmc_reboot",
            "macsmc-reboot",
            "snd_soc_macaudio",
            "snd-soc-macaudio",
        }

        for cfg in ("oem", "j616c"):
            base = f"path:{SYSTEM_DIR}#nixosConfigurations.{cfg}.config"
            with self.subTest(config=cfg):
                blacklist = set(nix_eval_json(f"{base}.boot.blacklistedKernelModules"))
                self.assertTrue(
                    blacklist.isdisjoint(forbidden_blacklist),
                    f"{cfg} blacklists required M1-M4 modules: {blacklist & forbidden_blacklist}",
                )

                modprobe_cfg = nix_eval_raw(f"{base}.boot.extraModprobeConfig")
                for mod in forbidden_blacklist:
                    self.assertNotRegex(
                        modprobe_cfg,
                        rf"(?m)^install\s+{re.escape(mod)}\s+:",
                        f"{cfg} blocks {mod} in modprobe",
                    )
                self.assertIn("mem_limit_pct=85", modprobe_cfg)
                self.assertIn("ane", modprobe_cfg)
                self.assertIn("ane_t6021", modprobe_cfg)

                sleep_cfg = nix_eval_json(f"{base}.systemd.sleep.settings.Sleep")
                self.assertNotEqual(
                    sleep_cfg.get("MemorySleepMode"),
                    "deep",
                    f"{cfg} forces MemorySleepMode=deep (breaks non-sleep-tested M1-M4 boards)",
                )

                touchbar_enabled = nix_eval_json(f"{base}.hardware.apple.touchBar.enable")
                self.assertIs(touchbar_enabled, True)

                self.assertIs(nix_eval_json(f"{base}.zramSwap.enable"), True)
                self.assertEqual(nix_eval_json(f"{base}.zramSwap.memoryPercent"), 50)
                self.assertIsNone(nix_eval_json(f"{base}.zramSwap.memoryMax"))

                app_slice = nix_eval_json(f"{base}.systemd.user.slices.app.sliceConfig")
                self.assertEqual(app_slice.get("ManagedOOMMemoryPressure"), "kill")
                self.assertEqual(app_slice.get("ManagedOOMSwap"), "kill")

                dl_desc = nix_eval_raw(f"{base}.systemd.user.services.os-qwen-download.description")
                srv_desc = nix_eval_raw(f"{base}.systemd.user.services.os-qwen-server.description")
                self.assertIn("Qwen4-35B-A3B-UD-Q4_K_XL", dl_desc)
                self.assertIn("Qwen4-35B-A3B-UD-Q4_K_XL", srv_desc)

                qwen_exec = nix_eval_raw(
                    f"{base}.systemd.user.services.os-qwen-server.serviceConfig.ExecStart"
                )
                self.assertNotIn("0,5-15", qwen_exec)

                etc_keys = set(
                    json.loads(
                        run_cmd(
                            [
                                "nix",
                                "eval",
                                "--json",
                                "--no-write-lock-file",
                                f"{base}.environment.etc",
                                "--apply",
                                "builtins.attrNames",
                            ]
                        ).stdout
                    )
                )
                self.assertIn("os", etc_keys)
                self.assertIn("macbook/fancurve.py", etc_keys)
                self.assertIn("macbook/isp-60hz.py", etc_keys)
                colliding_os_etc = [k for k in etc_keys if k.startswith("os/")]
                self.assertEqual(
                    colliding_os_etc,
                    [],
                    f"{cfg} declares environment.etc entries under read-only /etc/os symlink: {colliding_os_etc}",
                )

        self.assertEqual(
            nix_eval_json(f"path:{SYSTEM_DIR}#nixosConfigurations.oem.config.networking.hostName"),
            "",
        )

        # Verify services.localLlm.instances.<name> defaults threads and cpuAffinity to null
        expr = (
            f'let fl = builtins.getFlake "path:{SYSTEM_DIR}"; '
            'sys = fl.nixosConfigurations.oem.extendModules { '
            '  modules = [{ services.localLlm.instances.probe.model = "/tmp/m.gguf"; }]; '
            "}; "
            "in { "
            "  inherit (sys.config.services.localLlm.instances.probe) threads cpuAffinity ctxSize; "
            "}"
        )
        res = run_cmd(["nix", "eval", "--impure", "--json", "--expr", expr])
        self.assertEqual(res.returncode, 0, f"localLlm probe eval failed:\n{res.stderr}")
        inst = json.loads(res.stdout)
        self.assertIsNone(inst["threads"])
        self.assertIsNone(inst["cpuAffinity"])
        self.assertEqual(inst["ctxSize"], 131072)


class NoHardcodedJ616cAndHostnameTests(unittest.TestCase):
    def test_host_example_json_has_no_j616c_or_null_hostname(self) -> None:
        example = json.loads((SYSTEM_DIR / "host.example.json").read_text())
        self.assertEqual(example.get("user"), "user")
        if "hostname" in example:
            self.assertIsNotNone(example["hostname"], "host.example.json must not set hostname: null")
            self.assertNotEqual(example["hostname"], "j616c")

    def test_flake_evaluates_with_omitted_null_custom_and_j616c_hostnames(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_sys = copy_system_tree(Path(td))

            cases = [
                ("omitted", {"user": "alice"}, "j616c", lambda hn: bool(hn) and hn != "j616c"),
                ("null", {"user": "alice", "hostname": None}, "j616c", lambda hn: bool(hn) and hn != "j616c"),
                ("custom", {"user": "alice", "hostname": "curious-turing"}, "curious-turing", lambda hn: hn == "curious-turing"),
                ("j616c_preserved", {"user": "alice", "hostname": "j616c"}, "j616c", lambda hn: hn == "j616c"),
            ]
            for label, host_data, attr, check_fn in cases:
                with self.subTest(case=label):
                    (tmp_sys / "host.json").write_text(json.dumps(host_data))
                    oem_hn = nix_eval_json(
                        f"path:{tmp_sys}#nixosConfigurations.oem.config.networking.hostName"
                    )
                    self.assertEqual(oem_hn, "")
                    hn = nix_eval_json(
                        f"path:{tmp_sys}#nixosConfigurations.{attr}.config.networking.hostName"
                    )
                    self.assertTrue(
                        check_fn(hn),
                        f"unexpected networking.hostName={hn!r} for case {label}",
                    )
                    drv = nix_eval_raw(
                        f"path:{tmp_sys}#nixosConfigurations.{attr}.config.system.build.toplevel.drvPath"
                    ).strip()
                    self.assertTrue(drv.endswith(".drv"))

    def test_llm_and_defaults_preserve_qwen4_and_remove_m4max_labels(self) -> None:
        os_qwen = (SYSTEM_DIR / "llm" / "os-qwen.py").read_text()
        local_ai = (SYSTEM_DIR / "llm" / "LocalAi.qml").read_text()
        os_defaults = (SYSTEM_DIR / "os-defaults.nix").read_text()

        for text in (os_qwen, local_ai, os_defaults):
            self.assertNotIn("M4 Max 40-core AGX3 GPU", text)
            self.assertNotIn("M4 Max AGX3", text)

        self.assertIn("Qwen4-35B-A3B-UD-Q4_K_XL", os_qwen)
        self.assertIn("131072", os_qwen)
        self.assertNotIn("0xffe0", os_qwen)
        self.assertNotIn("--cpu-list 0,5-15", os_qwen)
        self.assertNotIn('cpu_list = "0,5-15"', os_qwen)

    def test_audio_and_isp_rules_generalized_for_m1_to_m4(self) -> None:
        audio_default = (SYSTEM_DIR / "audio" / "default.nix").read_text()
        # M1-M3 unified cards must NEVER be hidden by asahi.hide-device = true
        for m1_m3_card in ("J293", "J313", "J314", "J316", "J413", "J414", "J415", "J416", "J493", "J504", "J514", "J516", "J613", "J615"):
            self.assertNotRegex(
                audio_default,
                rf"MacBook[^\"'\n]*{m1_m3_card}",
                f"unified card {m1_m3_card} must not appear in card-hiding regex",
            )
        # M4 split-jack cards must be covered
        self.assertRegex(audio_default, r"604.*614.*616.*713.*715")

        wp_conf = (SYSTEM_DIR / "audio" / "routing" / "wireplumber.conf").read_text()
        os_audio_lua = (SYSTEM_DIR / "audio" / "routing" / "os-audio.lua").read_text()
        self.assertIn("Apple", wp_conf)
        self.assertIn("Apple", os_audio_lua)

        isp_candidates = [
            SYSTEM_DIR / "macbook" / "isp-dewarp.nix",
            SYSTEM_DIR / "j616c" / "isp-dewarp.nix",
        ]
        isp_texts = [p.read_text() for p in isp_candidates if p.exists()]
        self.assertTrue(isp_texts, "missing isp-dewarp.nix")
        joined_isp = "\n".join(isp_texts)
        self.assertIn("distortion_data", joined_isp)


class BootBinRoundTripAndInstallerTests(unittest.TestCase):
    def _build_synthetic_inputs(self, root: Path) -> tuple[Path, Path, Path]:
        # Deliberately omit T6041 and 71F140DC-... so generic M1-M4 aura blobs work.
        aura = root / "m1n1.bin"
        aura.write_bytes(b"AURA\x00" * 64 + b"aurora,aura-stage2-version=1.0\x00FDT: GPU: G13G\x00")

        kernel_raw = bytearray(128)
        kernel_raw[0x38:0x3C] = b"ARM\x64"
        kernel_raw[64:74] = b"apple,dcp\x00"
        image_gz = root / "Image.gz"
        image_gz.write_bytes(gzip.compress(bytes(kernel_raw)))

        cpio = make_cpio_newc(
            {
                "lib/modules/nvme_apple.ko": b"nvme_apple",
                "lib/modules/apple-sart.ko": b"apple-sart",
                "lib/modules/appledrm.ko": b"apple,dcp\x00apple,t8103-dcp\x00apple,t6041-dcp\x00",
            }
        )
        initrd = root / "initrd"
        initrd.write_bytes(gzip.compress(cpio))
        return aura, image_gz, initrd

    def test_build_boot_bin_single_and_multi_dtb_roundtrip_and_padding_rejection(self) -> None:
        script = SYSTEM_DIR / "build-boot-bin.py"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            aura, image_gz, initrd = self._build_synthetic_inputs(root)

            dtb_paths: list[Path] = []
            for soc, board in ALL_29_BOARDS:
                p = root / f"{soc}-{board}.dtb"
                p.write_bytes(make_synthetic_fdt((f"apple,{board}", f"apple,{soc}")))
                dtb_paths.append(p)

            # Single-DTB M1 Air (non-installer & installer)
            for installer_mode in (False, True):
                out = root / f"single-{'inst' if installer_mode else 'oem'}.bin"
                cmd = [
                    "python3",
                    str(script),
                    "--aura",
                    str(aura),
                    "--dtb",
                    str(dtb_paths[1]),  # t8103-j313
                    "--image-gz",
                    str(image_gz),
                    "--initrd",
                    str(initrd),
                    "--out",
                    str(out),
                ]
                if installer_mode:
                    cmd.append("--installer")
                res = run_cmd(cmd)
                self.assertEqual(res.returncode, 0, f"single-DTB build failed:\n{res.stderr}")

                vcmd = ["python3", str(script), "--verify", str(out)]
                if installer_mode:
                    vcmd.append("--installer")
                vres = run_cmd(vcmd)
                self.assertEqual(vres.returncode, 0, f"single-DTB verify failed:\n{vres.stderr}")

            # Multi-DTB with all 29 MacBook boards
            multi_out = root / "multi-29.bin"
            cmd = [
                "python3",
                str(script),
                "--installer",
                "--aura",
                str(aura),
                "--image-gz",
                str(image_gz),
                "--initrd",
                str(initrd),
                "--out",
                str(multi_out),
            ]
            for p in dtb_paths:
                cmd.extend(["--dtb", str(p)])
            res = run_cmd(cmd)
            self.assertEqual(res.returncode, 0, f"29-DTB build failed:\n{res.stderr}")

            vres = run_cmd(["python3", str(script), "--verify", str(multi_out), "--installer"])
            self.assertEqual(vres.returncode, 0, f"29-DTB verify failed:\n{vres.stderr}")

            # Corrupting zero-padding invariant between first and second DTB must fail --verify
            blob = multi_out.read_bytes()
            first_fdt = blob.find(b"\xd0\x0d\xfe\xed")
            self.assertGreaterEqual(first_fdt, 0)
            first_size = struct.unpack_from(">I", blob, first_fdt + 4)[0]
            split = first_fdt + first_size
            corrupted = root / "corrupted.bin"
            corrupted.write_bytes(blob[:split] + b"\x00\x00\x00\x00" + blob[split:])
            bad_res = run_cmd(["python3", str(script), "--verify", str(corrupted), "--installer"])
            self.assertNotEqual(bad_res.returncode, 0, "inter-DTB padding must be rejected by --verify")

    def test_shell_syntax_and_release_signing_context_preserved(self) -> None:
        shell_scripts = [
            SYSTEM_DIR / "build-image.sh",
            SYSTEM_DIR / "build-all.sh",
            *sorted((INSTALLER_DIR / "scripts").glob("*.sh")),
        ]
        res = run_cmd(["bash", "-n", *(str(p) for p in shell_scripts)])
        self.assertEqual(res.returncode, 0, f"bash -n failed:\n{res.stderr}")

        py_res = run_cmd(["python3", "-m", "py_compile", str(INSTALLER_DIR / "scripts" / "check-image.py")])
        self.assertEqual(py_res.returncode, 0, f"py_compile failed:\n{py_res.stderr}")

        verify_rs = (INSTALLER_DIR / "crates" / "os-core" / "src" / "verify.rs").read_text()
        self.assertIn("j616c-os-release-v4-mldsa87", verify_rs)


if __name__ == "__main__":
    unittest.main()
