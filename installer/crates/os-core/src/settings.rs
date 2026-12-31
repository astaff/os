use std::path::Path;
use std::process::Command;

use serde::{Deserialize, Serialize};

/// Read-only harvested macOS host preferences (zero Keychain prompts).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct HarvestedSettings {
    /// IANA timezone, e.g. `"America/New_York"`.
    pub timezone: String,
    /// POSIX UTF-8 locale, e.g. `"en_US.UTF-8"`.
    pub locale: String,
    /// Primary language locale, e.g. `"en_US.UTF-8"` (normalized from `AppleLanguages`).
    pub language: String,
    /// XKB keyboard layout, e.g. `"us"`, `"gb"`, `"de"`.
    pub keyboard: String,
}

/// Harvests timezone, locale, language, and keyboard layout from macOS (read-only,
/// zero Keychain prompts). Falls back safely to `UTC` / `en_US.UTF-8` / `en-US` / `us`
/// if any individual preference cannot be read.
pub fn harvest_macos_settings() -> HarvestedSettings {
    let timezone = std::fs::read_link("/etc/localtime")
        .ok()
        .and_then(|p| parse_timezone_link(&p))
        .unwrap_or_else(|| "UTC".to_string());

    let locale = run_defaults(&["read", "-g", "AppleLocale"])
        .as_deref()
        .and_then(parse_apple_locale)
        .unwrap_or_else(|| "en_US.UTF-8".to_string());

    let language = run_defaults(&["read", "-g", "AppleLanguages"])
        .as_deref()
        .and_then(parse_apple_languages)
        .unwrap_or_else(|| locale.clone());

    let keyboard = run_defaults(&[
        "read",
        "com.apple.HIToolbox",
        "AppleCurrentKeyboardLayoutInputSourceID",
    ])
    .as_deref()
    .and_then(map_apple_keyboard_to_xkb)
    .or_else(|| {
        run_defaults(&["read", "com.apple.HIToolbox", "AppleSelectedInputSources"])
            .as_deref()
            .and_then(parse_selected_input_sources_to_xkb)
    })
    .unwrap_or_else(|| "us".to_string());

    HarvestedSettings {
        timezone,
        locale,
        language,
        keyboard,
    }
}

fn run_defaults(args: &[&str]) -> Option<String> {
    let out = Command::new("defaults").args(args).output().ok()?;
    if !out.status.success() {
        return None;
    }
    let s = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if s.is_empty() {
        None
    } else {
        Some(s)
    }
}

/// Extracts an IANA timezone from a `/etc/localtime` symlink target, e.g.
/// `/var/db/timezone/zoneinfo/America/New_York` -> `"America/New_York"`.
pub fn parse_timezone_link(target: &Path) -> Option<String> {
    let s = target.to_string_lossy();
    let (_, tz) = s.split_once("zoneinfo/")?;
    let tz = tz.trim().trim_matches('/');
    if tz.is_empty() || tz.contains("..") {
        None
    } else {
        Some(tz.to_string())
    }
}

/// Normalizes `defaults read -g AppleLocale` (e.g. `"en_US"` or `"en_US@rg=uszzzz"`)
/// into a POSIX UTF-8 locale string (`"en_US.UTF-8"`).
pub fn parse_apple_locale(raw: &str) -> Option<String> {
    let base = raw.trim().split('@').next()?.split('.').next()?.trim();
    if base.is_empty() || !base.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') {
        return None;
    }
    Some(format!("{base}.UTF-8"))
}

/// Parses the first language entry from `defaults read -g AppleLanguages` plist output
/// and normalizes it to POSIX UTF-8 format (e.g. `"en-US"` -> `"en_US.UTF-8"`).
pub fn parse_apple_languages(raw: &str) -> Option<String> {
    for line in raw.lines() {
        let trimmed = line
            .trim()
            .trim_end_matches(',')
            .trim_matches('"')
            .trim();
        if trimmed.is_empty() || trimmed == "(" || trimmed == ")" {
            continue;
        }
        if trimmed
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
        {
            let norm = trimmed.replace('-', "_");
            return Some(format!("{norm}.UTF-8"));
        }
    }
    None
}

/// Maps an Apple HIToolbox `AppleCurrentKeyboardLayoutInputSourceID` (e.g.
/// `com.apple.keylayout.US`) or layout name (`"U.S."`, `"British"`) to an XKB layout name.
pub fn map_apple_keyboard_to_xkb(raw: &str) -> Option<String> {
    let cleaned = raw
        .trim()
        .trim_matches('"')
        .strip_prefix("com.apple.keylayout.")
        .unwrap_or(raw.trim().trim_matches('"'));
    let lower = cleaned.to_ascii_lowercase();
    let xkb = match lower.as_str() {
        "us" | "u.s." | "abc" | "usinternational-pc" | "us-extended" | "abc-extended" => "us",
        "british" | "british-pc" | "uk" => "gb",
        "german" | "austrian" => "de",
        "french" | "french-pc" => "fr",
        "spanish" | "spanish-iso" | "latinamerican" => "es",
        "canadian" | "canadian-csa" => "ca",
        "dvorak" | "dvorak-qwertycmd" => "us(dvorak)",
        "colemak" => "us(colemak)",
        "japanese" | "romaji" => "jp",
        "korean" => "kr",
        "swedish" | "swedish-pro" => "se",
        "norwegian" => "no",
        "danish" => "dk",
        "finnish" => "fi",
        "italian" | "italian-pro" => "it",
        "portuguese" | "brazilian" => "pt",
        "russian" | "russianwin" | "russian-phonetic" => "ru",
        "polish" | "polishpro" => "pl",
        "swissgerman" => "ch",
        "swissfrench" => "ch(fr)",
        "dutch" => "nl",
        "czech" => "cz",
        "turkish" | "turkish-qwerty-pc" => "tr",
        _ => return None,
    };
    Some(xkb.to_string())
}

/// Parses `defaults read com.apple.HIToolbox AppleSelectedInputSources` for
/// `"KeyboardLayout Name" = "...";` and maps it to XKB.
pub fn parse_selected_input_sources_to_xkb(raw: &str) -> Option<String> {
    for line in raw.lines() {
        let trimmed = line.trim();
        if let Some(rest) = trimmed.strip_prefix("\"KeyboardLayout Name\"") {
            if let Some((_, rhs)) = rest.split_once('=') {
                let name = rhs.trim().trim_end_matches(';').trim().trim_matches('"');
                if let Some(xkb) = map_apple_keyboard_to_xkb(name) {
                    return Some(xkb);
                }
            }
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn parses_macos_localtime_symlink() {
        assert_eq!(
            parse_timezone_link(&PathBuf::from("/var/db/timezone/zoneinfo/America/New_York"))
                .as_deref(),
            Some("America/New_York")
        );
        assert_eq!(
            parse_timezone_link(&PathBuf::from("/usr/share/zoneinfo/Europe/Berlin")).as_deref(),
            Some("Europe/Berlin")
        );
        assert_eq!(parse_timezone_link(&PathBuf::from("/etc/invalid")), None);
    }

    #[test]
    fn parses_apple_locale_and_languages() {
        assert_eq!(parse_apple_locale("en_US").as_deref(), Some("en_US.UTF-8"));
        assert_eq!(
            parse_apple_locale("de_DE@rg=dezzzz").as_deref(),
            Some("de_DE.UTF-8")
        );
        let langs = "(\n    \"en-US\",\n    \"ru-US\"\n)\n";
        assert_eq!(parse_apple_languages(langs).as_deref(), Some("en_US.UTF-8"));
    }

    #[test]
    fn maps_hitoolbox_keyboard_layouts_to_xkb() {
        assert_eq!(
            map_apple_keyboard_to_xkb("com.apple.keylayout.US").as_deref(),
            Some("us")
        );
        assert_eq!(
            map_apple_keyboard_to_xkb("com.apple.keylayout.British").as_deref(),
            Some("gb")
        );
        assert_eq!(
            map_apple_keyboard_to_xkb("com.apple.keylayout.Colemak").as_deref(),
            Some("us(colemak)")
        );
        let selected = r#"(
            {
                InputSourceKind = "Keyboard Layout";
                "KeyboardLayout ID" = 0;
                "KeyboardLayout Name" = "U.S.";
            }
        )"#;
        assert_eq!(
            parse_selected_input_sources_to_xkb(selected).as_deref(),
            Some("us")
        );
    }
}
