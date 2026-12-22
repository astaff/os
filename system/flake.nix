{
  description = "NixOS for MacBook Pro 16\" M4 Max (J616c / T6041) — aurora-silicon + ggml-agx";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/7a0f122f5090cf4c2ade2a13a0e229d4e19ba71f";
    home-manager = {
      url = "github:nix-community/home-manager/7b4c5ec4bedaf1e062bbc1bcaeddbc6bd242aa1b";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    llm-agents = {
      url = "github:numtide/llm-agents.nix/ca2e9d5f14679c3fce79fa812c1cbd3a6d2ba745";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    hex = {
      url = "github:anomalyco/hex/26e54a836bad1398b825bccd436b67eb573004b5";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.home-manager.follows = "home-manager";
    };
    nixos-aurora.url = "github:aurora-silicon/nixos-aurora";
  };

  outputs =
    { self, nixpkgs, home-manager, ... }@inputs:
    let
      lib = nixpkgs.lib;

      # Per-machine settings; overridden by ./host.json (written by os-oobe on first boot).
      # Secrets never live here (password hash: /var/lib/m4max/secrets/user-password.hash;
      # Wi-Fi: /var/lib/iwd; personal git identity: ~/.config/git/local.config).
      defaults = {
        hostname = "j616c";
        user = "user";
        locale = "en_US.UTF-8";
        language = "en_US.UTF-8";
        keyboard = "us";
        timeZone = "UTC";
        installMedia = false;
        swapAltSuper = false;
        scale = 2.0;
        gpu = "none";
        kernelBuild = "native";
        graphics = "aurora";
        softwareEgl = false;
        desktopProbe = false;
        audioAop = true;
        audioAopAutoProtect = true;
        audioRouting = true;
        hex = false;
        sepTouchId = false;
        waydroid = false;
      };
      host = defaults // (
        if builtins.pathExists ./host.json then
          builtins.fromJSON (builtins.readFile ./host.json)
        else
          { }
      );
      isOem = (host.user or "") == "" || (host.user or "") == "user";

      nativePkgs = import nixpkgs { system = "aarch64-linux"; };
      crossPkgs = import nixpkgs { localSystem = "x86_64-linux"; crossSystem = "aarch64-linux"; };

      # Exercise the shipped drop-ins together, independent of personal host
      # options, a prebuilt kernel or an installed NixOS generation.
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

      # Placeholder kernel used only when evaluating on a fresh git clone before
      # `./system/build-kernel.sh` has populated `system/j616c/kernel-prebuilt/`.
      # Allows `nix flake check --no-build` to pass 100% pure with zero IFD, while
      # failing loudly at build time if the kernel has not been compiled yet.
      mkKernelPlaceholder = kp:
        kp.buildPackages.callPackage (
          { lib, runCommand, ... }:
          let
            spec = lib.importJSON ./j616c/kernel/kernel.json;
            release = "${spec.version}-j616c-nixos";
            cfg = {
              isSet = _: true;
              getValue = _: "y";
              isYes = _: true;
              isNo = _: false;
              isModule = _: false;
              isEnabled = _: true;
              isDisabled = _: false;
            };
          in
          runCommand "linux-j616c-unbuilt-${release}"
            {
              passthru = {
                inherit (spec) version;
                config = cfg;
                configfile = ./j616c/kernel/recipe-nixos.config;
                modDirVersion = release;
                features = { };
                buildDTBs = false;
                target = "Image";
                isHardened = false;
                isLibre = false;
                isZen = false;
                dtbName = "apple/t6041-j616c.dtb";
                kernelOlder = lib.versionOlder spec.version;
                kernelAtLeast = lib.versionAtLeast spec.version;
              };
            }
            ''
              echo "ERROR: system/j616c/kernel-prebuilt/ is missing." >&2
              echo "Run ./system/build-kernel.sh first to compile aurora-silicon/linux." >&2
              exit 1
            ''
        ) { };

      m4maxFor = host:
        let
          kp = if host.kernelBuild == "native" then nativePkgs else crossPkgs;
        in
        {
          kernel =
            if builtins.pathExists ./j616c/kernel-prebuilt/kernel.release then
              kp.buildPackages.callPackage ./j616c/kernel-prebuilt.nix {
                prebuiltDir = builtins.path {
                  path = ./j616c/kernel-prebuilt;
                  name = "j616c-kernel-prebuilt";
                };
              }
            else
              mkKernelPlaceholder kp;
          loop-wdt = kp.callPackage ./j616c/loop-wdt.nix {
            src = builtins.path { path = ./j616c/loop-wdt.c; name = "loop-wdt.c"; };
          };
          flakeSource = self.outPath;
        };

      desktopSystem = lib.nixosSystem {
        specialArgs = { inherit inputs host; m4max = m4maxFor host; };
        modules = [
          ./j616c
          ./configuration.nix
          ./host-target.nix
          ./desktop.nix
          ./quick-settings.nix
          ./rust-default.nix
          ./graphics.nix
          ./mac-keys.nix
          ./j616c/sep.nix
          ./j616c/disp.nix
          ./j616c/daily.nix
          home-manager.nixosModules.home-manager
          {
            home-manager = {
              useGlobalPkgs = true;
              useUserPackages = true;
              backupFileExtension = "hm-bak";
              extraSpecialArgs = { inherit inputs host; };
              users = lib.optionalAttrs (!isOem) {
                ${host.user}.imports = [ ./home.nix ./user.nix ];
              };
            };
          }
        ];
      };
    in
    {
      # Always expose `j616c` alongside `${host.hostname}` so
      # `nixos-rebuild switch --flake ~/os/system#j616c` works after OOBE renames the host.
      nixosConfigurations =
        { j616c = desktopSystem; }
        // lib.optionalAttrs (host.hostname != "j616c") {
          ${host.hostname} = desktopSystem;
        };

      devShells.aarch64-linux.default = import ./devshell.nix { pkgs = nativePkgs; };

      packages.aarch64-linux = {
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
        camera-overlay = nativePkgs.callPackage ./j616c/camera-overlay/package.nix { };
        llama-cpp-agx = nativePkgs.callPackage ./inkling/llama-agx.nix { };
        inkling-models = nativePkgs.callPackage ./models/inkling.nix { };
        qwen4-models = nativePkgs.callPackage ./models/qwen4.nix { };
        mesa-rust-cache = nativePkgs.callPackage ./mesa-aurora/rust-cache.nix { };
        offline-sources =
          let
            kSpec = lib.importJSON ./j616c/kernel/kernel.json;
            mesaPin = import ./mesa-aurora/source.nix;
            auraPin = import ./aura-source.nix;
            llamaPin = import ./llama-cpp-source.nix;
          in
          nativePkgs.linkFarm "os-offline-sources" [
            { name = "linux"; path = nativePkgs.fetchFromGitHub { owner = kSpec.owner; repo = kSpec.repo; rev = kSpec.base; hash = kSpec.srcHash; }; }
            { name = "mesa"; path = nativePkgs.fetchFromGitHub { inherit (mesaPin) owner repo rev hash; }; }
            { name = "aura"; path = nativePkgs.fetchFromGitHub { inherit (auraPin) owner repo rev hash; }; }
            { name = "llama.cpp"; path = nativePkgs.fetchFromGitHub { inherit (llamaPin) owner repo rev hash; }; }
            { name = "mesa-rust-cache"; path = nativePkgs.callPackage ./mesa-aurora/rust-cache.nix { }; }
          ];
      };

      checks.aarch64-linux = {
        audio-hex = nativePkgs.callPackage ./audio/tests/hex.nix {
          inherit (inputs.hex.packages.aarch64-linux) hex;
          inherit (self.packages.aarch64-linux) os-audio;
        };
        speaker-upgrade = import ./audio/speaker-upgrade.nix inputs.nixos-aurora.packages.aarch64-linux;
        audio = nativePkgs.callPackage ./audio/checks.nix {
          inherit audioTestEnv;
          auroraSources = lib.importJSON (inputs.nixos-aurora + "/sources.json");
          inherit (inputs.nixos-aurora.packages.aarch64-linux) pipewire;
          inherit (self.packages.aarch64-linux) os-audio;
        };
        camera-overlay = self.packages.aarch64-linux.camera-overlay;
      };

      packages.x86_64-linux =
        let
          m4max = m4maxFor host;
        in
        {
          kernel = m4max.kernel;
          loop-wdt = m4max.loop-wdt;
        };
    };
}
