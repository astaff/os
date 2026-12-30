# Declarative Zoom Meetings Web App launcher (Chrome --app mode + zoommtg:// / zoomus:// handler).
{ pkgs, lib }:
let
  zoomBin = pkgs.writers.writePython3Bin "zoom" { flakeIgnore = [ "E501" "W503" ]; } ''
    """Launch Zoom Meetings Web App in Google Chrome and handle zoommtg:// / zoomus:// links."""

    from __future__ import annotations

    import os
    import re
    import shutil
    import sys
    from urllib.parse import parse_qsl, urlencode, urlparse

    DEFAULT_URL = "https://app.zoom.us/wc/home"
    STANDARD_HOST_RE = re.compile(r"^(?:app\.|pwa\.|us\d+web\.|eu\d+web\.)?zoom\.(?:us|com)$", re.IGNORECASE)
    ALLOWED_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)*zoom(?:gov)?\.(?:us|com)$", re.IGNORECASE)
    MEETING_PATH_RE = re.compile(r"^/(?:j|s|w)/(\d+)(?:/.*)?$")
    WC_PATH_RE = re.compile(r"^/wc/(?:join/(\d+)|(\d+)/join)(?:/.*)?$")


    def normalize_host(host: str) -> str:
        host = (host or "").strip().lower()
        if not host or STANDARD_HOST_RE.match(host):
            return "app.zoom.us"
        if ALLOWED_HOST_RE.match(host):
            return host
        return "app.zoom.us"


    def to_web_client_url(raw: str) -> str:
        raw = raw.strip()
        if not raw:
            return DEFAULT_URL

        digits_only = re.sub(r"[\s-]+", "", raw)
        if digits_only.isdigit() and 9 <= len(digits_only) <= 13:
            return f"https://app.zoom.us/wc/{digits_only}/join"

        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()

        if scheme in ("zoommtg", "zoomus"):
            host = normalize_host(parsed.hostname or "")
            params = dict(parse_qsl(parsed.query, keep_blank_values=False))
            confno = re.sub(r"\D+", "", params.pop("confno", ""))
            params.pop("action", None)
            if confno:
                qs = urlencode(params)
                base = f"https://{host}/wc/{confno}/join"
                return f"{base}?{qs}" if qs else base
            return f"https://{host}/wc/home"

        if scheme in ("http", "https"):
            host = normalize_host(parsed.hostname or "")
            m = MEETING_PATH_RE.match(parsed.path)
            if m:
                confno = m.group(1)
                qs = parsed.query
                base = f"https://{host}/wc/{confno}/join"
                return f"{base}?{qs}" if qs else base
            m_wc = WC_PATH_RE.match(parsed.path)
            if m_wc:
                confno = m_wc.group(1) or m_wc.group(2)
                qs = parsed.query
                base = f"https://{host}/wc/{confno}/join"
                return f"{base}?{qs}" if qs else base
            if ALLOWED_HOST_RE.match((parsed.hostname or "").lower()):
                return raw

        return DEFAULT_URL


    def find_chrome() -> str:
        for candidate in (
            "/run/current-system/sw/bin/google-chrome-stable",
            "/run/current-system/sw/bin/google-chrome",
            shutil.which("google-chrome-stable"),
            shutil.which("google-chrome"),
        ):
            if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        raise SystemExit("zoom: google-chrome-stable not found in PATH or /run/current-system/sw/bin")


    def main(argv: list[str]) -> int:
        print_only = False
        args = argv[1:]
        if args and args[0] == "--print-url":
            print_only = True
            args = args[1:]

        target = to_web_client_url(args[0]) if args else DEFAULT_URL

        if print_only:
            print(target)
            return 0

        chrome = find_chrome()
        os.execv(chrome, [chrome, f"--app={target}"])
        return 0


    if __name__ == "__main__":
        raise SystemExit(main(sys.argv))
  '';

  desktopItem = pkgs.makeDesktopItem {
    name = "zoom-meetings";
    desktopName = "Zoom Meetings";
    genericName = "Video Conferencing";
    comment = "Join and host Zoom meetings via the Zoom Web App";
    exec = "${lib.getExe zoomBin} %u";
    icon = "zoom-meetings";
    terminal = false;
    startupNotify = true;
    startupWMClass = "chrome-app.zoom.us__wc_home-Default";
    categories = [ "Network" "VideoConference" "AudioVideo" ];
    keywords = [ "zoom" "meeting" "video" "conference" "call" "webinar" ];
    mimeTypes = [ "x-scheme-handler/zoommtg" "x-scheme-handler/zoomus" ];
  };
in
pkgs.symlinkJoin {
  name = "zoom-webapp";
  paths = [
    zoomBin
    desktopItem
    (pkgs.runCommand "zoom-meetings-icon" { } ''
      install -Dm644 ${./assets/icons/zoom-meetings.svg} \
        "$out/share/icons/hicolor/scalable/apps/zoom-meetings.svg"
    '')
  ];
}
