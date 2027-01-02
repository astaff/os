# Clean multi-model local LLM plumbing (bare-metal AGX3 llama.cpp / ggml-agx).
#
# No model weights or servers are configured by default (`instances = { }`).
# When you pick one or more models, declare them under `services.localLlm.instances.<name>`:
#
#   services.localLlm.instances.main = {
#     model = "/var/lib/models/my-model.gguf";
#     port = 8080;
#     ctxSize = 131072;
#     extraArgs = [ "--load-mode" "auto" "--lazy-mode" "auto" ];
#   };
{ config, lib, pkgs, ... }:
let
  cfg = config.services.localLlm;
  instanceOpts = { name, ... }: {
    options = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Whether to run this local llama-server user service.";
      };
      model = lib.mkOption {
        type = lib.types.str;
        description = "Path to the primary GGUF model file (supports systemd %h specifier).";
      };
      alias = lib.mkOption {
        type = lib.types.str;
        default = name;
        description = "Model alias exposed on the OpenAI-compatible API.";
      };
      host = lib.mkOption {
        type = lib.types.str;
        default = "127.0.0.1";
        description = "Bind address for llama-server.";
      };
      port = lib.mkOption {
        type = lib.types.port;
        default = 8080;
        description = "TCP port for llama-server.";
      };
      ctxSize = lib.mkOption {
        type = lib.types.ints.positive;
        default = 131072;
        description = "Total context size (-c).";
      };
      kvType = lib.mkOption {
        type = lib.types.str;
        default = "q8_0";
        description = "KV cache quantization type (-ctk / -ctv).";
      };
      parallel = lib.mkOption {
        type = lib.types.ints.positive;
        default = 1;
        description = "Number of parallel slots (-np).";
      };
      threads = lib.mkOption {
        type = lib.types.nullOr lib.types.ints.positive;
        default = null;
        description = "CPU thread count (-t). Defaults to dynamically detected P-core count at service start.";
      };
      cpuAffinity = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "P-core CPU affinity list passed to taskset. Defaults to dynamically detected P-cores at service start.";
      };
      mmproj = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Optional vision projector GGUF path (--mmproj).";
      };
      draftModel = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Optional speculative draft GGUF path (--spec-draft-model).";
      };
      extraArgs = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        description = "Extra CLI flags passed to llama-server.";
      };
      extraEnv = lib.mkOption {
        type = lib.types.attrsOf lib.types.str;
        default = { };
        description = "Extra environment variables for the service.";
      };
    };
  };

  localLlmLaunch = pkgs.writeShellScript "local-llm-launch" ''
    set -euo pipefail
    affinity_req="$1"
    threads_req="$2"
    bin="$3"
    shift 3

    resolve_p_cores() {
      local max_freq=0
      local policy freq cpus online_raw on_val
      local -a pol_cpus=() pol_freqs=()
      shopt -s nullglob
      for policy in /sys/devices/system/cpu/cpufreq/policy*; do
        [ -r "$policy/cpuinfo_max_freq" ] || continue
        if [ -r "$policy/related_cpus" ]; then
          cpus=$(< "$policy/related_cpus") || continue
        elif [ -r "$policy/affected_cpus" ]; then
          cpus=$(< "$policy/affected_cpus") || continue
        else
          continue
        fi
        freq=$(< "$policy/cpuinfo_max_freq") || continue
        [[ "$freq" =~ ^[0-9]+$ ]] || continue
        [ -n "$cpus" ] || continue
        pol_cpus+=("$cpus")
        pol_freqs+=("$freq")
        if [ "$freq" -gt "$max_freq" ]; then
          max_freq="$freq"
        fi
      done

      local -a selected=()
      if [ "$max_freq" -gt 0 ]; then
        local i c
        for i in "''${!pol_freqs[@]}"; do
          if [ "''${pol_freqs[$i]}" -eq "$max_freq" ]; then
            for c in ''${pol_cpus[$i]}; do
              [[ "$c" =~ ^[0-9]+$ ]] || continue
              if [ -r "/sys/devices/system/cpu/cpu$c/online" ]; then
                on_val=$(< "/sys/devices/system/cpu/cpu$c/online") || on_val="1"
                [ "$on_val" = "1" ] || continue
              fi
              selected+=("$c")
            done
          fi
        done
      fi

      if [ "''${#selected[@]}" -gt 0 ]; then
        local sorted count
        sorted=$(printf '%s\n' "''${selected[@]}" | ${pkgs.coreutils}/bin/sort -n -u | ${pkgs.coreutils}/bin/paste -sd, -)
        count=$(printf '%s\n' "''${selected[@]}" | ${pkgs.coreutils}/bin/sort -n -u | ${pkgs.coreutils}/bin/wc -l)
        printf '%s\n%s\n' "$sorted" "$count"
        return 0
      fi

      local n
      n=$(${pkgs.coreutils}/bin/nproc 2>/dev/null || echo 1)
      if [ -r /sys/devices/system/cpu/online ]; then
        online_raw=$(< /sys/devices/system/cpu/online) || online_raw=""
        if [ -n "$online_raw" ]; then
          printf '%s\n%s\n' "$online_raw" "$n"
          return 0
        fi
      fi

      if [ "$n" -gt 1 ]; then
        printf '0-%s\n%s\n' "$((n - 1))" "$n"
      else
        printf '0\n1\n'
      fi
    }

    resolved_affinity=""
    resolved_threads=""
    if [ "$affinity_req" = "auto" ] || [ "$threads_req" = "auto" ]; then
      {
        read -r resolved_affinity
        read -r resolved_threads
      } < <(resolve_p_cores)
    fi

    affinity="$affinity_req"
    if [ "$affinity" = "auto" ]; then
      affinity="$resolved_affinity"
    fi

    extra_args=()
    if [ "$threads_req" = "auto" ]; then
      extra_args+=(-t "$resolved_threads")
    fi

    if [ -n "$affinity" ] && [ "$affinity" != "auto" ]; then
      exec ${pkgs.util-linux}/bin/taskset --cpu-list "$affinity" "$bin" "''${extra_args[@]}" "$@"
    else
      exec "$bin" "''${extra_args[@]}" "$@"
    fi
  '';

  mkService = name: inst:
    let
      args = [
        "-m" inst.model
        "--alias" inst.alias
        "-ngl" "99"
        "--fit" "off"
        "-fa" "on"
        "-c" (toString inst.ctxSize)
        "-ctk" inst.kvType
        "-ctv" inst.kvType
        "-np" (toString inst.parallel)
        "--jinja"
        "--host" inst.host
        "--port" (toString inst.port)
      ]
      ++ lib.optionals (inst.threads != null) [ "-t" (toString inst.threads) ]
      ++ lib.optionals (inst.mmproj != null) [ "--mmproj" inst.mmproj ]
      ++ lib.optionals (inst.draftModel != null) [ "--spec-draft-model" inst.draftModel "-ngld" "99" ]
      ++ inst.extraArgs;
      execStart =
        if inst.threads != null && inst.cpuAffinity != null then
          "${pkgs.util-linux}/bin/taskset --cpu-list ${lib.escapeShellArg inst.cpuAffinity} ${cfg.package}/bin/llama-server ${lib.escapeShellArgs args}"
        else
          let
            affinityArg = if inst.cpuAffinity != null then lib.escapeShellArg inst.cpuAffinity else "auto";
            threadsArg = if inst.threads != null then "explicit" else "auto";
          in
          "${localLlmLaunch} ${affinityArg} ${threadsArg} ${cfg.package}/bin/llama-server ${lib.escapeShellArgs args}";
    in
    lib.nameValuePair "local-llm-${name}" {
      description = "Local LLM Server (${inst.alias} on ${inst.host}:${toString inst.port}, ggml-agx)";
      after = [ "default.target" ];
      wantedBy = [ "default.target" ];
      unitConfig.ConditionPathExists = inst.model;
      environment = {
        GOMP_SPINCOUNT = "0";
      } // inst.extraEnv;
      serviceConfig = {
        Type = "simple";
        ExecStart = execStart;
        SuccessExitStatus = "0 143";
        Restart = "on-failure";
        RestartSec = 5;
      };
    };

  enabledInstances = lib.filterAttrs (_: v: v.enable) cfg.instances;

  osQwenPy = builtins.path {
    path = ./os-qwen.py;
    name = "os-qwen.py";
  };

  # Place LocalAi.qml inside its own store directory so Quickshell's QML
  # directory scanner only indexes 1 file instead of walking /nix/store.
  osQwenQmlDir = pkgs.runCommand "os-qwen-qml" { } ''
    install -Dm644 ${./LocalAi.qml} "$out/LocalAi.qml"
  '';

  osQwen = pkgs.writeShellApplication {
    name = "os-qwen";
    runtimeInputs = [
      cfg.package
      pkgs.quickshell
      pkgs.niri
      pkgs.curl
      pkgs.ghostty
      pkgs.libnotify
      pkgs.systemd
      pkgs.coreutils
    ];
    text = ''
      export OS_QWEN_QML="${osQwenQmlDir}/LocalAi.qml"
      exec ${pkgs.python3}/bin/python3 -I -B ${osQwenPy} "$@"
    '';
  };
in
{
  options.services.localLlm = {
    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.llama-cpp-agx;
      defaultText = lib.literalExpression "pkgs.llama-cpp-agx";
      description = "llama.cpp package built with ggml-agx backend.";
    };

    instances = lib.mkOption {
      type = lib.types.attrsOf (lib.types.submodule instanceOpts);
      default = { };
      description = "Declarative local llama-server instances (supports running one or multiple models).";
    };
  };

  config = {
    environment.systemPackages = [
      cfg.package
      osQwen
      (pkgs.makeDesktopItem {
        name = "os-qwen";
        desktopName = "Local AI";
        comment = "Download, pause, or chat offline with Qwen4 on this Mac";
        icon = "utilities-terminal";
        exec = "${osQwen}/bin/os-qwen";
        categories = [ "Utility" "Development" ];
      })
    ];

    systemd.user.services =
      (lib.mapAttrs' mkService enabledInstances)
      // {
        os-qwen-welcome = {
          description = "Offer optional local Qwen4 download at first desktop login";
          after = [ "graphical-session.target" ];
          partOf = [ "graphical-session.target" ];
          wantedBy = [ "graphical-session.target" ];
          path = [ "/run/current-system/sw" ];
          unitConfig.ConditionEnvironment = "WAYLAND_DISPLAY";
          serviceConfig = {
            Type = "simple";
            ExecStart = "${osQwen}/bin/os-qwen welcome";
            Restart = "no";
          };
        };
        os-qwen-download = {
          description = "Resumable background Qwen4-35B-A3B-UD-Q4_K_XL downloader";
          serviceConfig = {
            Type = "simple";
            ExecStart = "${osQwen}/bin/os-qwen worker";
            Nice = 10;
            UMask = "0077";
            Restart = "on-abnormal";
            RestartSec = 15;
          };
        };
        os-qwen-server = {
          description = "Local Qwen4-35B-A3B-UD-Q4_K_XL Server (127.0.0.1:8080, ggml-agx)";
          environment.GOMP_SPINCOUNT = "0";
          serviceConfig = {
            Type = "simple";
            ExecStart = "${localLlmLaunch} auto none ${osQwen}/bin/os-qwen serve";
            SuccessExitStatus = "0 143";
            Restart = "on-failure";
            RestartSec = 5;
          };
        };
      };
  };
}
