# Optional Waydroid support (opt-in via host.json: `"waydroid": true`).
# Pure-eval safe: uses nixpkgs' waydroid without hardcoded /nix/store paths.
{ lib, pkgs, host, ... }:
lib.mkIf (host.waydroid or false) {
  virtualisation.waydroid.enable = true;
  # Android cannot load host kernel modules from its container mount namespace.
  boot.kernelModules = [
    "xfrm_user"
    "xfrm_interface"
    "esp4"
    "esp6"
    "xt_policy"
    "xt_u32"
    "xt_NFLOG"
    "nfnetlink_log"
    "dummy"
    "xt_connlimit"
    "xt_helper"
    "xt_length"
    "xt_mac"
    "xt_socket"
    "xt_statistic"
    "xt_string"
    "xt_time"
    "xt_NFQUEUE"
    "xt_TPROXY"
    "xt_TRACE"
    "nf_conntrack_netlink"

    "ip_tables"
    "ip6_tables"
    "iptable_filter"
    "ip6table_filter"
    "iptable_mangle"
    "ip6table_mangle"
    "iptable_nat"
    "ip6table_nat"
    "iptable_raw"
    "ip6table_raw"
    "xt_bpf"
    "xt_owner"
    "xt_mark"
    "xt_connmark"
    "xt_comment"
    "xt_cgroup"
    "xt_hashlimit"
    "xt_iprange"
    "xt_limit"
    "xt_multiport"
    "xt_quota"
    "xt_state"
    "xt_CHECKSUM"
    "xt_CLASSIFY"
    "xt_IDLETIMER"
    "xt_TCPMSS"
    "xt_MASQUERADE"
    "xt_REDIRECT"
    "ipt_REJECT"
    "ip6t_REJECT"
    "udp_diag"
  ];
  boot.extraModprobeConfig = "options dummy numdummies=0\n";
  environment.systemPackages = [ pkgs.wl-clipboard ];
}
