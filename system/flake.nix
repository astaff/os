{
  description = "NixOS for Apple Silicon MacBooks (M1-M4) — aurora-silicon + ggml-agx";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/23bf3288d87fd6d46b0f2ef6e7050b770839f5d6";
    home-manager = {
      url = "github:nix-community/home-manager/3c830b3ed879d0919da958ec9f3e30ab54e736bc";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    nixos-aurora = {
      url = "github:aurora-silicon/nixos-aurora/549b73126848ec37859c4f313d65aa7910c4085d";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    hex = {
      url = "github:anomalyco/hex/26e54a836bad1398b825bccd436b67eb573004b5";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.home-manager.follows = "home-manager";
    };
    # Kept unfollowed so prebuilt coding-agent binaries substitute from cache.numtide.com.
    llm-agents.url = "github:numtide/llm-agents.nix/b59b2c202e20c5a00e6f9a742882567349491fec";
  };

  outputs =
    { self, nixpkgs, home-manager, ... }@inputs:
    let
      lib = nixpkgs.lib;

      # Per-machine settings; overridden by ./host.json (written by os-oobe on first boot).
      # Secrets never live here (password hash: /var/lib/os/secrets/user-password.hash;
      # Wi-Fi: /var/lib/iwd; personal git identity: ~/.config/git/local.config).
      defaults = {
        hostname = null;
        dtb = null;
        user = "user";
        locale = "en_US.UTF-8";
        language = "en_US.UTF-8";
        keyboard = "us";
        timeZone = "UTC";
        installMedia = false;
        swapAltSuper = false;
        scale = 2.0;
        graphics = "aurora";
        softwareEgl = false;
        audioAop = true;
        audioAopAutoProtect = true;
        audioRouting = true;
        hex = true;
        sepTouchId = true;
        touchIdSudo = true;
        waydroid = false;
      };
      hasHostJson = builtins.pathExists ./host.json;
      host = defaults // (
        if hasHostJson then
          builtins.fromJSON (builtins.readFile ./host.json)
        else
          { }
      );
      nativePkgs = import nixpkgs { system = "aarch64-linux"; };
      auroraSources = lib.importJSON (inputs.nixos-aurora + "/sources.json");

      # Exercise the shipped drop-ins together, independent of personal host
      # options or an installed NixOS generation.
      audioTestEnv = let
        cfg = (lib.nixosSystem {
          system = "aarch64-linux";
          specialArgs = { inherit inputs; host = defaults; };
          modules = [ ./audio { system.stateVersion = "26.11"; } ];
        }).config;
      in {
        OS_AUDIO_PIPEWIRE_CONFIG = cfg.environment.etc.pipewire.source;
        OS_AUDIO_WIREPLUMBER_PATH = cfg.systemd.user.services.wireplumber.environment.XDG_DATA_DIRS;
      };

      mkSystem = { hostCfg, isExplicitOem ? false }:
        let
          oem = isExplicitOem || (hostCfg.user or "") == "" || (hostCfg.user or "") == "user";
        in
        lib.nixosSystem {
          specialArgs = { inherit inputs; host = hostCfg; installerBoot = isExplicitOem; };
          modules = [
            ./macbook
            ./configuration.nix
            ./desktop.nix
            ./graphics.nix
            ./mac-keys.nix
            ./macbook/sep.nix
            ./macbook/disp.nix
            ./macbook/daily.nix
            home-manager.nixosModules.home-manager
            {
              home-manager = {
                useGlobalPkgs = true;
                useUserPackages = true;
                backupFileExtension = "hm-bak";
                extraSpecialArgs = { inherit inputs; host = hostCfg; };
                users = lib.optionalAttrs (!oem) {
                  ${hostCfg.user}.imports = [ ./home.nix ];
                };
              };
            }
            (lib.optionalAttrs (!isExplicitOem && !hasHostJson) {
              # Refuse building non-OEM profiles without `system/host.json` (which happens if
              # `nixos-rebuild` is run without `path:` on a git repo where `host.json`
              # is gitignored, preventing an accidental switch to OEM defaults).
              system.extraSystemBuilderCmds = ''
                echo "ERROR: nixosConfigurations was built without system/host.json (git flakes omit gitignored files)." >&2
                echo "Re-run with path: so your host.json is included:" >&2
                echo '  sudo nixos-rebuild switch --flake "path:$HOME/os/system#macbook"' >&2
                echo "For scrubbed OEM installer images, build nixosConfigurations.oem instead." >&2
                exit 1
              '';
            })
          ];
        };

      desktopSystem = mkSystem { hostCfg = host; };
      # Scrubbed OEM configuration for installer images (`build-image.sh` / `build-all.sh`),
      # isolated from any local gitignored `system/host.json`.
      oemSystem = mkSystem { hostCfg = defaults; isExplicitOem = true; };
    in
    {
      # Expose `macbook` / `j616c` (local host) and `oem` (scrubbed installer target)
      # alongside `${host.hostname}` when configured.
      nixosConfigurations =
        {
          j616c = desktopSystem;
          macbook = desktopSystem;
          oem = oemSystem;
        }
        // lib.optionalAttrs (
          (host.hostname or null) != null
          && host.hostname != ""
          && host.hostname != "j616c"
          && host.hostname != "macbook"
          && host.hostname != "oem"
        ) {
          ${host.hostname} = desktopSystem;
        };

      devShells.aarch64-linux.default = import ./devshell.nix { pkgs = nativePkgs; };

      packages.aarch64-linux = {
        boot-bin = desktopSystem.config.system.build.bootBin;
        oem-boot-bin = oemSystem.config.system.build.bootBin;
        os-audio = nativePkgs.callPackage ./audio/package.nix {
          inherit (inputs.nixos-aurora.packages.aarch64-linux) pipewire;
        };
        # Separate from flake check to keep large model downloads opt-in.
        audio-hex-recording-test = nativePkgs.callPackage ./audio/tests/record-hex.nix {
          inherit audioTestEnv;
          inherit (inputs.hex.packages.aarch64-linux) hex;
          inherit (inputs.nixos-aurora.packages.aarch64-linux) pipewire;
          inherit (self.packages.aarch64-linux) os-audio;
        };
        os-oobe = nativePkgs.callPackage ./oobe { };
        isp-dewarp = nativePkgs.callPackage ./macbook/isp-dewarp/package.nix { };
        llama-cpp-agx = nativePkgs.callPackage ./llm/llama-agx.nix { };
        offline-sources =
          let
            fetchAurora = key: nativePkgs.fetchurl {
              url = auroraSources.${key}.source_url;
              hash = auroraSources.${key}.nix_hash;
            };
            llamaPin = import ./llama-cpp-source.nix;
          in
          nativePkgs.linkFarm "os-offline-sources" [
            { name = "linux.tar.gz"; path = fetchAurora "kernel-aurora"; }
            { name = "mesa.tar.gz"; path = fetchAurora "mesa-aurora"; }
            { name = "aura.tar.gz"; path = fetchAurora "aura"; }
            { name = "llama.cpp"; path = nativePkgs.fetchFromGitHub { inherit (llamaPin) owner repo rev hash; }; }
          ];
      };

      checks.aarch64-linux = {
        audio-hex = nativePkgs.callPackage ./audio/tests/hex.nix {
          inherit (inputs.hex.packages.aarch64-linux) hex;
          inherit (self.packages.aarch64-linux) os-audio;
        };
        speaker-upgrade = import ./audio/speaker-upgrade.nix inputs.nixos-aurora.packages.aarch64-linux;
        audio = nativePkgs.callPackage ./audio/checks.nix {
          inherit audioTestEnv auroraSources;
          inherit (inputs.nixos-aurora.packages.aarch64-linux) pipewire;
          inherit (self.packages.aarch64-linux) os-audio;
        };
        isp-dewarp = self.packages.aarch64-linux.isp-dewarp;
        touchid = nativePkgs.callPackage ./touchid/checks.nix { };
        llm = nativePkgs.callPackage ./llm/checks.nix { };
      };
    };
}
