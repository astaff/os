# m4-max loop handoff, NixOS side (sourced by the m4max-wdt activation step and
# m4max-report). Verbatim from rootfs/overlay/usr/libexec/m4max/handoff.sh (Alpine).
#
# The loop initramfs's last stage ("handoff", target/stages/handoff) writes
# /var/lib/asahi-loop/handoff.env and init then switch_roots into this root,
# leaving WD1 armed (30 s idle bound). The file is parsed key by key, never
# sourced, and honoured only for the kernel boot that wrote it (BOOT_ID): a file
# left behind by an interrupted run must not reset a later, interactive boot.

m4max_env=${M4MAX_HANDOFF_ENV:-/var/lib/asahi-loop/handoff.env}

# m4max_handoff_load: sets HO_RUN_ID HO_NONCE HO_MANIFEST_SHA HO_BOOT_ID
# HO_DEADLINE HO_ESP_PARTUUID HO_HOLD_SECONDS HO_ROOTFS_SHA256 HO_MODE.
# MODE (optional, default loop): loop = loop-wdt feeds WD1 and the report resets
# through it; product = the boot an interactive system makes (watchdog daemon on
# /dev/watchdog0, `reboot` through apple_wdt), with the run's hard deadline kept
# by a guard.
# Returns 1 without a file, 2 for a malformed file, 3 for another boot's file.
m4max_handoff_load() {
    test -f "$m4max_env" || return 1
    for m4max_k in RUN_ID NONCE MANIFEST_SHA BOOT_ID DEADLINE ESP_PARTUUID HOLD_SECONDS ROOTFS_SHA256; do
        m4max_v=$(sed -n "s/^$m4max_k=//p" "$m4max_env" | head -n 1)
        eval "HO_$m4max_k=\$m4max_v"
    done
    case "$HO_RUN_ID" in ''|*[!a-z0-9-]*) return 2;; esac
    case "$HO_NONCE$HO_MANIFEST_SHA$HO_ROOTFS_SHA256" in *[!a-f0-9]*) return 2;; esac
    test ${#HO_NONCE} -eq 32 && test ${#HO_MANIFEST_SHA} -eq 64 && test ${#HO_ROOTFS_SHA256} -eq 64 || return 2
    case "$HO_BOOT_ID" in ''|*[!a-f0-9-]*) return 2;; esac
    case "$HO_DEADLINE" in ''|*[!0-9]*) return 2;; esac
    case "$HO_HOLD_SECONDS" in ''|*[!0-9]*) return 2;; esac
    case "$HO_ESP_PARTUUID" in ''|*[!a-f0-9-]*) return 2;; esac
    HO_MODE=$(sed -n 's/^MODE=//p' "$m4max_env" | head -n 1)
    case "${HO_MODE:=loop}" in loop|product) ;; *) return 2;; esac
    test "$HO_BOOT_ID" = "$(cat "${M4MAX_BOOT_ID:-/proc/sys/kernel/random/boot_id}")" || return 3
}
