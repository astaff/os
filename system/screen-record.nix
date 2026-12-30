# Interactive video screen capture for niri (Cmd+Shift+6 via mac-keys.nix).
# First press opens a niri-style layer-shell overlay:
#   - Space / Enter : record the full screen (hovered/focused monitor)
#   - Drag          : draw a crop region; release to start recording
#   - Z             : toggle Auto-Zoom (follows clicks & typing, zooms out after 3s idle)
#   - Esc / RMB     : cancel
# Second press of Cmd+Shift+6 stops recording, applies spring-physics auto-zoom
# if enabled, and notifies via DMS with Open / Open Folder actions.
{ stdenv
, pkg-config
, gtk4
, gtk4-layer-shell
, pango
, cairo
, pipewire
, glib
, writeShellApplication
, wf-recorder
, ffmpeg-full
, coreutils
, util-linux
, gnugrep
, gawk
, jq
, niri
, dux-shell
}:
let
  tools = stdenv.mkDerivation {
    pname = "screen-record-tools";
    version = "0.2.0";
    dontUnpack = true;
    nativeBuildInputs = [ pkg-config ];
    buildInputs = [ gtk4-layer-shell gtk4 pango cairo pipewire glib ];

    buildPhase = ''
      # Link gtk4-layer-shell BEFORE gtk4/wayland-client so its Wayland
      # layer-shell symbol interposition wins at dynamic link time.
      $CC -O2 -Wall -Wextra -o screen-record-picker ${./screen-record-picker.c} \
        $(pkg-config --cflags gtk4-layer-shell-0 gtk4 pangocairo) \
        -Wl,--no-as-needed $(pkg-config --libs gtk4-layer-shell-0) \
        $(pkg-config --libs gtk4 pangocairo) -lm

      $CC -O2 -Wall -Wextra -o screen-record-telemetry ${./screen-record-telemetry.c} \
        $(pkg-config --cflags libpipewire-0.3 gio-2.0) \
        $(pkg-config --libs libpipewire-0.3 gio-2.0) -lpthread

      $CC -O3 -Wall -Wextra -o screen-record-zoom ${./screen-record-zoom.c} \
        -lpthread -lm
    '';

    installPhase = ''
      install -Dm755 screen-record-picker "$out/bin/screen-record-picker"
      install -Dm755 screen-record-telemetry "$out/bin/screen-record-telemetry"
      install -Dm755 screen-record-zoom "$out/bin/screen-record-zoom"
    '';
  };
in
writeShellApplication {
  name = "screen-record";
  runtimeInputs = [
    tools
    wf-recorder
    ffmpeg-full
    coreutils
    util-linux
    gnugrep
    gawk
    jq
    niri
    dux-shell
  ];
  text = ''
    STATE_DIR="''${XDG_RUNTIME_DIR:-/tmp}/screen-record"
    PREF_DIR="''${XDG_STATE_HOME:-''${HOME}/.local/state}/screen-record"
    PREF_AUTOZOOM="$PREF_DIR/autozoom"

    PID_FILE="$STATE_DIR/recorder.pid"
    TELEM_PID_FILE="$STATE_DIR/telemetry.pid"
    FILE_FILE="$STATE_DIR/recorder.file"
    RAW_FILE_FILE="$STATE_DIR/recorder.raw"
    AUTOZOOM_FILE="$STATE_DIR/recorder.autozoom"
    OFFSET_FILE="$STATE_DIR/recorder.offset"
    START_FILE="$STATE_DIR/recorder.start"
    PICKER_PID_FILE="$STATE_DIR/picker.pid"
    EVENTS_FILE="$STATE_DIR/events.jsonl"
    LOG_FILE="$STATE_DIR/recorder.log"
    LOCK_FILE="$STATE_DIR/lock"
    OUT_DIR="''${HOME}/Videos/Recordings"
    SEL_FILE=""

    mkdir -p "$STATE_DIR" "$PREF_DIR"

    cleanup() {
      if [ -n "$SEL_FILE" ]; then
        rm -f "$SEL_FILE"
      fi
    }
    trap cleanup EXIT

    read_autozoom_pref() {
      if [ -f "$PREF_AUTOZOOM" ]; then
        local v
        v=$(tr -d ' \t\r\n' < "$PREF_AUTOZOOM" 2>/dev/null || echo "1")
        if [ "$v" = "0" ]; then
          echo "0"
          return
        fi
      fi
      echo "1"
    }

    is_running() {
      local pid_file="$1"
      local expected_comm="$2"
      [ -f "$pid_file" ] || return 1
      local pid
      pid=$(cat "$pid_file" 2>/dev/null || true)
      [ -n "$pid" ] || return 1
      kill -0 "$pid" 2>/dev/null || return 1
      local comm
      comm=$(cat "/proc/$pid/comm" 2>/dev/null || true)
      # /proc/<pid>/comm is truncated to 15 bytes (TASK_COMM_LEN - 1).
      [ "$comm" = "''${expected_comm:0:15}" ]
    }

    notify_info() {
      dms ipc call toast info "$1" >/dev/null 2>&1 \
        || dms notify "$1" --icon video-x-generic --app-name "Screen Recorder" --expire-time 2500 >/dev/null 2>&1 \
        || true
    }

    notify_error() {
      dms notify "Screen recording failed" "$1" --icon dialog-error --app-name "Screen Recorder" --expire-time 5000 >/dev/null 2>&1 \
        || dms ipc call toast error "$1" >/dev/null 2>&1 \
        || true
    }

    format_duration() {
      local secs="$1"
      if [ "$secs" -ge 60 ]; then
        printf '%dm %02ds' $((secs / 60)) $((secs % 60))
      else
        printf '%ds' "$secs"
      fi
    }

    apply_autozoom() {
      local raw_file="$1"
      local outfile="$2"
      local off_x="$3"
      local off_y="$4"

      if [ ! -s "$EVENTS_FILE" ]; then
        mv "$raw_file" "$outfile"
        return 0
      fi

      local probe src_w src_h nb_frames dur fps_frac fps dst_w dst_h
      probe=$(ffprobe -v error -select_streams v:0 \
        -show_entries stream=width,height,nb_frames,r_frame_rate,duration \
        -of json "$raw_file" 2>/dev/null || true)

      src_w=$(jq -r '.streams[0].width // empty' <<< "$probe")
      src_h=$(jq -r '.streams[0].height // empty' <<< "$probe")
      fps_frac=$(jq -r '.streams[0].r_frame_rate // "60/1"' <<< "$probe")
      dur=$(jq -r '.streams[0].duration // "1"' <<< "$probe")
      nb_frames=$(jq -r '.streams[0].nb_frames // empty' <<< "$probe")
      if ! [[ "''${src_w:-}" =~ ^[0-9]+$ && "''${src_h:-}" =~ ^[0-9]+$ ]]; then
        mv "$raw_file" "$outfile"
        return 0
      fi

      fps=$(awk -F'/' '{ if (NF == 2 && $2 > 0) printf "%.4f", $1/$2; else if ($1 > 0) printf "%.4f", $1; else print "60" }' <<< "''${fps_frac:-60/1}")
      if ! [[ "''${nb_frames:-}" =~ ^[0-9]+$ ]] || [ "$nb_frames" -le 0 ]; then
        nb_frames=$(awk -v d="''${dur:-1}" -v f="$fps" 'BEGIN { n = int(d * f + 0.5); print (n > 0 ? n : 1) }')
      fi

      # Cap output width at 1920px so 4K/Retina captures stay 100% sharp at 1.85x zoom
      # and render quickly.
      if [ "$src_w" -gt 1920 ]; then
        dst_w=1920
        dst_h=$(( (src_h * 1920 / src_w) / 2 * 2 ))
        [ "$dst_h" -lt 2 ] && dst_h=2
      else
        dst_w=$src_w
        dst_h=$src_h
      fi

      # Skip re-encoding if no clicks/typing triggered any zoom.
      if ! screen-record-zoom \
        --events "$EVENTS_FILE" \
        --src-w "$src_w" --src-h "$src_h" \
        --dst-w "$dst_w" --dst-h "$dst_h" \
        --fps "$fps" --frames "$nb_frames" \
        --offset-x "$off_x" --offset-y "$off_y" \
        --zoom 1.85 --idle 3.0 \
        --check-active; then
        mv "$raw_file" "$outfile"
        return 0
      fi

      notify_info "Applying auto-zoom…"

      local tmp_out="$STATE_DIR/zoomed.mp4"
      rm -f "$tmp_out"

      if ffmpeg -hide_banner -loglevel error -i "$raw_file" -f rawvideo -pix_fmt rgb24 pipe:1 \
        | screen-record-zoom \
            --events "$EVENTS_FILE" \
            --src-w "$src_w" --src-h "$src_h" \
            --dst-w "$dst_w" --dst-h "$dst_h" \
            --fps "$fps" --frames "$nb_frames" \
            --offset-x "$off_x" --offset-y "$off_y" \
            --zoom 1.85 --idle 3.0 \
        | ffmpeg -hide_banner -loglevel error -y \
            -f rawvideo -pix_fmt rgb24 -s "''${dst_w}x''${dst_h}" -r "$fps" -i pipe:0 \
            -c:v libx264 -preset veryfast -crf 19 -pix_fmt yuv420p -movflags +faststart \
            "$tmp_out" && [ -s "$tmp_out" ]; then
        mv "$tmp_out" "$outfile"
        rm -f "$raw_file"
      else
        rm -f "$tmp_out"
        mv "$raw_file" "$outfile"
      fi
    }

    stop_recording() {
      local pid tpid outfile raw_file autozoom off_line off_x off_y start_ts now elapsed dur
      pid=$(cat "$PID_FILE" 2>/dev/null || true)
      tpid=$(cat "$TELEM_PID_FILE" 2>/dev/null || true)
      outfile=$(cat "$FILE_FILE" 2>/dev/null || true)
      raw_file=$(cat "$RAW_FILE_FILE" 2>/dev/null || true)
      autozoom=$(cat "$AUTOZOOM_FILE" 2>/dev/null || echo "0")
      off_line=$(cat "$OFFSET_FILE" 2>/dev/null || echo "0 0")
      start_ts=$(cat "$START_FILE" 2>/dev/null || true)
      read -r off_x off_y <<< "$off_line"
      off_x="''${off_x:-0}"
      off_y="''${off_y:-0}"

      rm -f "$PID_FILE" "$TELEM_PID_FILE" "$FILE_FILE" "$RAW_FILE_FILE" \
        "$AUTOZOOM_FILE" "$OFFSET_FILE" "$START_FILE"

      if [ -n "$tpid" ] && kill -0 "$tpid" 2>/dev/null; then
        kill -TERM "$tpid" 2>/dev/null || true
      fi

      if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        kill -INT "$pid" 2>/dev/null || true
        local i=0
        while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 200 ]; do
          sleep 0.05
          i=$((i + 1))
        done
        if kill -0 "$pid" 2>/dev/null; then
          kill -TERM "$pid" 2>/dev/null || true
        fi
      fi

      if [ -n "$tpid" ]; then
        local j=0
        while kill -0 "$tpid" 2>/dev/null && [ "$j" -lt 40 ]; do
          sleep 0.05
          j=$((j + 1))
        done
      fi

      if [ "$autozoom" = "1" ] && [ -n "$raw_file" ] && [ -s "$raw_file" ]; then
        apply_autozoom "$raw_file" "$outfile" "$off_x" "$off_y"
      fi
      rm -f "$EVENTS_FILE" "$raw_file" 2>/dev/null || true

      if [ -n "$outfile" ] && [ -s "$outfile" ]; then
        local body
        body=$(basename "$outfile")
        if [ -n "$start_ts" ]; then
          now=$(date +%s)
          elapsed=$((now - start_ts))
          [ "$elapsed" -lt 0 ] && elapsed=0
          dur=$(format_duration "$elapsed")
          body="$body ($dur)"
        fi
        dms notify "Screen recording saved" "$body" \
          --file "$outfile" \
          --icon video-x-generic \
          --app-name "Screen Recorder" \
          --expire-time 6000 >/dev/null 2>&1 || true
      else
        rm -f "$outfile" 2>/dev/null || true
        notify_error "Recording produced an empty file"
        return 1
      fi
    }

    start_with_args() {
      local mode="$1"        # geometry | output
      local target="$2"      # geom string or output connector
      local output_name="$3" # connector name for telemetry (may be empty)
      local autozoom="$4"    # 0 | 1
      local off_x="$5"       # physical X offset of crop in output
      local off_y="$6"       # physical Y offset of crop in output

      local outfile rec_target rpid tpid=""

      mkdir -p "$OUT_DIR"
      outfile="$OUT_DIR/$(date '+%Y-%m-%d %H-%M-%S').mp4"

      if [ "$autozoom" = "1" ] && [ -n "$output_name" ]; then
        rec_target="$STATE_DIR/raw.mp4"
        rm -f "$rec_target" "$EVENTS_FILE"
        setsid screen-record-telemetry --output "$output_name" --out "$EVENTS_FILE" \
          </dev/null >/dev/null 2>&1 9>&- &
        tpid=$!
      else
        autozoom="0"
        rec_target="$outfile"
      fi

      local -a wf_args=(
        -D
        -r 60
        -c libx264
        -p preset=ultrafast
        -p crf=20
        -x yuv420p
        -F 'scale=trunc(iw/2)*2:trunc(ih/2)*2'
        -f "$rec_target"
      )
      if [ "$mode" = "geometry" ]; then
        wf_args=(-g "$target" "''${wf_args[@]}")
      else
        wf_args=(-o "$target" "''${wf_args[@]}")
      fi

      # Close lock fd 9 so wf-recorder never inherits the flock.
      setsid wf-recorder "''${wf_args[@]}" </dev/null >"$LOG_FILE" 2>&1 9>&- &
      rpid=$!

      # Confirm wf-recorder stays alive past initialization.
      sleep 0.25
      if ! kill -0 "$rpid" 2>/dev/null; then
        if [ -n "$tpid" ]; then
          kill -TERM "$tpid" 2>/dev/null || true
        fi
        rm -f "$rec_target" "$EVENTS_FILE" 2>/dev/null || true
        local err="wf-recorder exited unexpectedly"
        if grep -qi "overlapping outputs" "$LOG_FILE" 2>/dev/null; then
          err="Selection cannot span multiple monitors"
        elif [ -s "$LOG_FILE" ]; then
          err=$(tail -n 1 "$LOG_FILE")
        fi
        notify_error "$err"
        return 1
      fi

      printf '%s\n' "$rpid" > "$PID_FILE"
      if [ -n "$tpid" ]; then
        printf '%s\n' "$tpid" > "$TELEM_PID_FILE"
      fi
      printf '%s\n' "$outfile" > "$FILE_FILE"
      if [ "$autozoom" = "1" ]; then
        printf '%s\n' "$rec_target" > "$RAW_FILE_FILE"
      fi
      printf '%s\n' "$autozoom" > "$AUTOZOOM_FILE"
      printf '%s %s\n' "$off_x" "$off_y" > "$OFFSET_FILE"
      date +%s > "$START_FILE"

      if [ "$autozoom" = "1" ]; then
        notify_info "Recording (Auto-Zoom ON) — Cmd+Shift+6 to stop"
      else
        notify_info "Recording started — Cmd+Shift+6 to stop"
      fi
    }

    run_interactive_picker() {
      local focused az_pref picker_pid picker_rc selection
      local kind conn rx ry rw rh az ox oy scale off_x off_y
      SEL_FILE=$(mktemp "$STATE_DIR/sel.XXXXXX")

      focused=$(niri msg --json focused-output 2>/dev/null | jq -r '.name // empty' 2>/dev/null || true)
      az_pref=$(read_autozoom_pref)

      local -a picker_args=(--autozoom "$az_pref")
      if [ -n "$focused" ]; then
        picker_args+=(--focused-output "$focused")
      fi

      screen-record-picker "''${picker_args[@]}" >"$SEL_FILE" 2>/dev/null &
      picker_pid=$!
      printf '%s\n' "$picker_pid" > "$PICKER_PID_FILE"

      picker_rc=0
      wait "$picker_pid" || picker_rc=$?
      rm -f "$PICKER_PID_FILE"

      if [ "$picker_rc" -ne 0 ]; then
        return 0
      fi

      selection=$(tr -d '\r\n' < "$SEL_FILE")
      [ -n "$selection" ] || return 0

      # Give niri a couple frames to unmap the overlay before capturing frame 1.
      sleep 0.08

      exec 9>"$LOCK_FILE"
      flock 9
      if is_running "$PID_FILE" "wf-recorder"; then
        return 0
      fi

      read -r kind conn rx ry rw rh az <<< "$selection"
      case "$kind" in
        output)
          az="''${rx:-$az_pref}"
          [ -n "$conn" ] || return 0
          printf '%s\n' "$az" > "$PREF_AUTOZOOM"
          start_with_args output "$conn" "$conn" "$az" 0 0
          ;;
        region)
          az="''${az:-$az_pref}"
          [ -n "$conn" ] && [ -n "$rw" ] && [ -n "$rh" ] || return 0
          printf '%s\n' "$az" > "$PREF_AUTOZOOM"
          local ojson
          ojson=$(niri msg --json outputs 2>/dev/null || true)
          ox=$(jq -r --arg o "$conn" '.[$o].logical.x // empty' <<< "$ojson")
          oy=$(jq -r --arg o "$conn" '.[$o].logical.y // empty' <<< "$ojson")
          scale=$(jq -r --arg o "$conn" '.[$o].logical.scale // 1' <<< "$ojson")
          if ! [[ "$ox" =~ ^-?[0-9]+$ && "$oy" =~ ^-?[0-9]+$ ]]; then
            notify_error "Could not resolve output coordinates for $conn"
            return 1
          fi
          off_x=$(awk -v r="$rx" -v s="$scale" 'BEGIN { printf "%.2f", r * s }')
          off_y=$(awk -v r="$ry" -v s="$scale" 'BEGIN { printf "%.2f", r * s }')
          start_with_args geometry "$((ox + rx)),$((oy + ry)) ''${rw}x''${rh}" "$conn" "$az" "$off_x" "$off_y"
          ;;
        *)
          return 0
          ;;
      esac
    }

    cmd="''${1:-toggle}"
    case "$cmd" in
      status)
        if is_running "$PID_FILE" "wf-recorder"; then
          printf 'recording %s\n' "$(cat "$FILE_FILE" 2>/dev/null || true)"
          exit 0
        else
          printf 'idle\n'
          exit 1
        fi
        ;;
      stop)
        exec 9>"$LOCK_FILE"
        flock 9
        if is_running "$PID_FILE" "wf-recorder"; then
          stop_recording
        elif is_running "$PICKER_PID_FILE" "screen-record-picker"; then
          kill -TERM "$(cat "$PICKER_PID_FILE")" 2>/dev/null || true
          rm -f "$PICKER_PID_FILE"
        fi
        ;;
      start)
        shift || true
        exec 9>"$LOCK_FILE"
        flock 9
        if is_running "$PID_FILE" "wf-recorder"; then
          notify_info "Already recording — Cmd+Shift+6 to stop"
          exit 0
        fi
        local_mode=""
        local_target=""
        local_az=$(read_autozoom_pref)
        while [ $# -gt 0 ]; do
          case "$1" in
            --output|-o)
              local_mode="output"; local_target="''${2:-}"; shift 2 || { echo "Missing output" >&2; exit 2; }
              ;;
            --geometry|-g)
              local_mode="geometry"; local_target="''${2:-}"; shift 2 || { echo "Missing geometry" >&2; exit 2; }
              ;;
            --autozoom)
              local_az="1"; shift
              ;;
            --no-autozoom)
              local_az="0"; shift
              ;;
            *)
              echo "Unknown option: $1" >&2; exit 2
              ;;
          esac
        done
        if [ -z "$local_mode" ]; then
          exec 9>&-
          run_interactive_picker
        elif [ "$local_mode" = "output" ]; then
          start_with_args output "$local_target" "$local_target" "$local_az" 0 0
        else
          start_with_args geometry "$local_target" "" 0 0 0
        fi
        ;;
      toggle)
        exec 9>"$LOCK_FILE"
        flock 9
        if is_running "$PID_FILE" "wf-recorder"; then
          stop_recording
          exit 0
        fi
        if is_running "$PICKER_PID_FILE" "screen-record-picker"; then
          kill -TERM "$(cat "$PICKER_PID_FILE")" 2>/dev/null || true
          rm -f "$PICKER_PID_FILE"
          exit 0
        fi
        rm -f "$PID_FILE" "$TELEM_PID_FILE" "$FILE_FILE" "$RAW_FILE_FILE" \
          "$AUTOZOOM_FILE" "$OFFSET_FILE" "$START_FILE" "$PICKER_PID_FILE" "$EVENTS_FILE"
        # Close lock fd 9 and detach picker so xremap never blocks on overlay/wf-recorder.
        exec 9>&-
        setsid "$0" _pick </dev/null >/dev/null 2>&1 &
        ;;
      _pick)
        run_interactive_picker
        ;;
      *)
        echo "Usage: screen-record [toggle|start [--output OUT|--geometry GEOM] [--autozoom|--no-autozoom]|stop|status]" >&2
        exit 2
        ;;
    esac
  '';
}
