# Extend boot acquisition and ignore legacy firstboot markers. Keep Aurora's check phase,
# playback gate, provisioning, self-check, switch and rollback unchanged.
auroraPkgs:
auroraPkgs.speaker-upgrade.overrideAttrs (old: {
  patches = (old.patches or [ ]) ++ [
    ../patches/aurora-speaker-upgrade-installer.patch
    ../patches/aurora-speaker-upgrade-login.patch
  ];
  postCheck = (old.postCheck or "") + ''
    python3 -I -B ${./tests/speaker_upgrade.py} ${./collect_macos.py}
  '';
})
