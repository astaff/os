use std::process::Command;

use crate::error::{CoreError, Result};
use crate::ipsw::MacIdentityQuery;

/// Static hardware specification for a supported Apple Silicon MacBook (M1–M4).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct MacBookSpec {
    pub board: &'static str,
    pub board_id: u32,
    pub chip_id: u32,
    pub device_class: &'static str,
    pub brcm_board_type: &'static str,
    pub wifi_chips: &'static [&'static str],
    pub has_touch_bar: bool,
    pub has_mtp_trackpad: bool,
    pub is_imx958_center_stage: bool,
    pub mac_product_name: &'static str,
    pub default_scale: f64,
}

impl MacBookSpec {
    pub const fn uses_execute_window(&self) -> bool {
        uses_execute_window(self.chip_id)
    }

    pub fn board_id_hex(&self) -> String {
        format!("0x{:02X}", self.board_id)
    }

    pub fn chip_id_hex(&self) -> String {
        format!("0x{:04X}", self.chip_id)
    }

    pub fn identity_query(&self) -> MacIdentityQuery {
        MacIdentityQuery::new(self.board_id_hex(), self.chip_id_hex(), self.device_class)
    }
}

/// Runtime-detected Mac hardware combining live macOS `sysctl` / `ioreg` values with
/// the validated 29-board M1–M4 MacBook catalog.
#[derive(Debug, Clone, PartialEq)]
pub struct MacHardwareInfo {
    pub board: String,
    pub board_id: u32,
    pub chip_id: u32,
    pub device_class: String,
    pub hw_model: Option<String>,
    pub uses_execute_window: bool,
    pub brcm_board_type: String,
    pub has_touch_bar: bool,
    pub has_mtp_trackpad: bool,
    pub is_imx958_center_stage: bool,
    pub mac_product_name: String,
    pub default_scale: f64,
    pub spec: MacBookSpec,
}

impl MacHardwareInfo {
    pub fn board_id_hex(&self) -> String {
        format!("0x{:02X}", self.board_id)
    }

    pub fn chip_id_hex(&self) -> String {
        format!("0x{:04X}", self.chip_id)
    }

    pub fn identity_query(&self) -> MacIdentityQuery {
        MacIdentityQuery::new(self.board_id_hex(), self.chip_id_hex(), &self.device_class)
    }
}

/// Returns true iff `chip_id` requires CTXR execute-window padding on Stage 1
/// (`src/aura/data/execute-window.json`: `0x8130..=0x8FFF`, `0x6040..=0x6FFF`).
pub const fn uses_execute_window(chip_id: u32) -> bool {
    (chip_id >= 0x8130 && chip_id <= 0x8FFF) || (chip_id >= 0x6040 && chip_id <= 0x6FFF)
}

/// Complete 29-board M1–M4 MacBook catalog matching `src/linux/arch/arm64/boot/dts/apple/Makefile`
/// and `UniversalMac_27.2.1_26B131_Restore.ipsw` `BuildManifest.plist`.
pub const SUPPORTED_MACBOOK_CATALOG: &[MacBookSpec] = &[
    // M1 (t8103)
    MacBookSpec {
        board: "j293",
        board_id: 0x24,
        chip_id: 0x8103,
        device_class: "j293ap",
        brcm_board_type: "apple,honshu",
        wifi_chips: &["4378"],
        has_touch_bar: true,
        has_mtp_trackpad: false,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (13-inch, M1, 2020)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j313",
        board_id: 0x26,
        chip_id: 0x8103,
        device_class: "j313ap",
        brcm_board_type: "apple,shikoku",
        wifi_chips: &["4378"],
        has_touch_bar: false,
        has_mtp_trackpad: false,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Air (M1, 2020)",
        default_scale: 2.0,
    },
    // M1 Pro (t6000)
    MacBookSpec {
        board: "j314s",
        board_id: 0x08,
        chip_id: 0x6000,
        device_class: "j314sap",
        brcm_board_type: "apple,maldives",
        wifi_chips: &["4387"],
        has_touch_bar: false,
        has_mtp_trackpad: false,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (14-inch, M1 Pro, 2021)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j316s",
        board_id: 0x0A,
        chip_id: 0x6000,
        device_class: "j316sap",
        brcm_board_type: "apple,madagascar",
        wifi_chips: &["4387"],
        has_touch_bar: false,
        has_mtp_trackpad: false,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (16-inch, M1 Pro, 2021)",
        default_scale: 2.0,
    },
    // M1 Max (t6001)
    MacBookSpec {
        board: "j314c",
        board_id: 0x08,
        chip_id: 0x6001,
        device_class: "j314cap",
        brcm_board_type: "apple,maldives",
        wifi_chips: &["4387"],
        has_touch_bar: false,
        has_mtp_trackpad: false,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (14-inch, M1 Max, 2021)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j316c",
        board_id: 0x0A,
        chip_id: 0x6001,
        device_class: "j316cap",
        brcm_board_type: "apple,madagascar",
        wifi_chips: &["4387"],
        has_touch_bar: false,
        has_mtp_trackpad: false,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (16-inch, M1 Max, 2021)",
        default_scale: 2.0,
    },
    // M2 (t8112)
    MacBookSpec {
        board: "j413",
        board_id: 0x28,
        chip_id: 0x8112,
        device_class: "j413ap",
        brcm_board_type: "apple,hokkaido",
        wifi_chips: &["4387"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Air (13-inch, M2, 2022)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j415",
        board_id: 0x2E,
        chip_id: 0x8112,
        device_class: "j415ap",
        brcm_board_type: "apple,snake",
        wifi_chips: &["4387"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Air (15-inch, M2, 2023)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j493",
        board_id: 0x2A,
        chip_id: 0x8112,
        device_class: "j493ap",
        brcm_board_type: "apple,kyushu",
        wifi_chips: &["4378"],
        has_touch_bar: true,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (13-inch, M2, 2022)",
        default_scale: 2.0,
    },
    // M2 Pro (t6020)
    MacBookSpec {
        board: "j414s",
        board_id: 0x04,
        chip_id: 0x6020,
        device_class: "j414sap",
        brcm_board_type: "apple,tokara",
        wifi_chips: &["4387", "4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (14-inch, M2 Pro, 2023)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j416s",
        board_id: 0x06,
        chip_id: 0x6020,
        device_class: "j416sap",
        brcm_board_type: "apple,amami",
        wifi_chips: &["4387", "4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (16-inch, M2 Pro, 2023)",
        default_scale: 2.0,
    },
    // M2 Max (t6021)
    MacBookSpec {
        board: "j414c",
        board_id: 0x04,
        chip_id: 0x6021,
        device_class: "j414cap",
        brcm_board_type: "apple,tokara",
        wifi_chips: &["4387", "4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (14-inch, M2 Max, 2023)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j416c",
        board_id: 0x06,
        chip_id: 0x6021,
        device_class: "j416cap",
        brcm_board_type: "apple,amami",
        wifi_chips: &["4387", "4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (16-inch, M2 Max, 2023)",
        default_scale: 2.0,
    },
    // M3 (t8122)
    MacBookSpec {
        board: "j504",
        board_id: 0x22,
        chip_id: 0x8122,
        device_class: "j504ap",
        brcm_board_type: "apple,tresco",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (14-inch, M3, 2023)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j613",
        board_id: 0x30,
        chip_id: 0x8122,
        device_class: "j613ap",
        brcm_board_type: "apple,dnieper",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Air (13-inch, M3, 2024)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j615",
        board_id: 0x32,
        chip_id: 0x8122,
        device_class: "j615ap",
        brcm_board_type: "apple,tuzla",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Air (15-inch, M3, 2024)",
        default_scale: 2.0,
    },
    // M3 Pro (t6030)
    MacBookSpec {
        board: "j514s",
        board_id: 0x04,
        chip_id: 0x6030,
        device_class: "j514sap",
        brcm_board_type: "apple,texa",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (14-inch, M3 Pro, Nov 2023)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j516s",
        board_id: 0x06,
        chip_id: 0x6030,
        device_class: "j516sap",
        brcm_board_type: "apple,jura",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (16-inch, M3 Pro, Nov 2023)",
        default_scale: 2.0,
    },
    // M3 Max (t6031 / t6034)
    MacBookSpec {
        board: "j514c",
        board_id: 0x44,
        chip_id: 0x6031,
        device_class: "j514cap",
        brcm_board_type: "apple,texa",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (14-inch, M3 Max, 16-core, Nov 2023)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j516c",
        board_id: 0x46,
        chip_id: 0x6031,
        device_class: "j516cap",
        brcm_board_type: "apple,jura",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (16-inch, M3 Max, 16-core, Nov 2023)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j514m",
        board_id: 0x44,
        chip_id: 0x6034,
        device_class: "j514map",
        brcm_board_type: "apple,texa",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (14-inch, M3 Max, 14-core, Nov 2023)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j516m",
        board_id: 0x46,
        chip_id: 0x6034,
        device_class: "j516map",
        brcm_board_type: "apple,jura",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: false,
        mac_product_name: "MacBook Pro (16-inch, M3 Max, 14-core, Nov 2023)",
        default_scale: 2.0,
    },
    // M4 (t8132)
    MacBookSpec {
        board: "j604",
        board_id: 0x22,
        chip_id: 0x8132,
        device_class: "j604ap",
        brcm_board_type: "apple,guam",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: true,
        mac_product_name: "MacBook Pro (14-inch, M4, 2024)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j713",
        board_id: 0x2C,
        chip_id: 0x8132,
        device_class: "j713ap",
        brcm_board_type: "apple,garden",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: true,
        mac_product_name: "MacBook Air (13-inch, M4, 2025)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j715",
        board_id: 0x2E,
        chip_id: 0x8132,
        device_class: "j715ap",
        brcm_board_type: "apple,kos",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: true,
        mac_product_name: "MacBook Air (15-inch, M4, 2025)",
        default_scale: 2.0,
    },
    // M4 Pro (t6040)
    MacBookSpec {
        board: "j614s",
        board_id: 0x04,
        chip_id: 0x6040,
        device_class: "j614sap",
        brcm_board_type: "apple,mriya",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: true,
        mac_product_name: "MacBook Pro (14-inch, M4 Pro, 2024)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j616s",
        board_id: 0x06,
        chip_id: 0x6040,
        device_class: "j616sap",
        brcm_board_type: "apple,hostomel",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: true,
        mac_product_name: "MacBook Pro (16-inch, M4 Pro, 2024)",
        default_scale: 2.0,
    },
    // M4 Max (t6041)
    MacBookSpec {
        board: "j614c",
        board_id: 0x04,
        chip_id: 0x6041,
        device_class: "j614cap",
        brcm_board_type: "apple,mriya",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: true,
        mac_product_name: "MacBook Pro (14-inch, M4 Max, 2024)",
        default_scale: 2.0,
    },
    MacBookSpec {
        board: "j616c",
        board_id: 0x06,
        chip_id: 0x6041,
        device_class: "j616cap",
        brcm_board_type: "apple,hostomel",
        wifi_chips: &["4388"],
        has_touch_bar: false,
        has_mtp_trackpad: true,
        is_imx958_center_stage: true,
        mac_product_name: "MacBook Pro (16-inch, M4 Max, 2024)",
        default_scale: 2.0,
    },
];

pub fn lookup_board(board: &str) -> Option<&'static MacBookSpec> {
    let norm = board.trim().to_ascii_lowercase();
    SUPPORTED_MACBOOK_CATALOG
        .iter()
        .find(|s| s.board == norm)
}

pub fn lookup_device_class(device_class: &str) -> Option<&'static MacBookSpec> {
    let norm = device_class.trim().to_ascii_lowercase();
    SUPPORTED_MACBOOK_CATALOG
        .iter()
        .find(|s| s.device_class == norm)
}

/// Parses `sysctl -n hw.target` (e.g. `"J616cAP"` or `"J313AP"`) into `(board, device_class)`
/// such as `("j616c", "j616cap")`.
pub fn parse_hw_target(raw: &str) -> Option<(String, String)> {
    let trimmed = raw.trim().to_ascii_lowercase();
    if trimmed.is_empty() || !trimmed.bytes().all(|b| b.is_ascii_alphanumeric()) {
        return None;
    }
    if let Some(board) = trimmed.strip_suffix("ap") {
        if board.is_empty() {
            return None;
        }
        Some((board.to_string(), trimmed))
    } else {
        let dc = format!("{trimmed}ap");
        Some((trimmed, dc))
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct IoregDeviceTreeInfo {
    pub board_id: Option<u32>,
    pub chip_id: Option<u32>,
    pub compatible: Vec<String>,
}

/// Parses `ioreg -l -p IODeviceTree -d 2` output for `board-id`, `chip-id`, and `compatible`.
pub fn parse_ioreg_device_tree(output: &str) -> IoregDeviceTreeInfo {
    let mut info = IoregDeviceTreeInfo::default();

    for raw_line in output.lines() {
        let line = raw_line.trim();
        let Some((lhs, rhs)) = line.split_once('=') else {
            continue;
        };
        let key = lhs.trim().trim_matches(|c| c == '"' || c == '|' || c == ' ');
        let val = rhs.trim();

        match key {
            "board-id" if info.board_id.is_none() => {
                info.board_id = parse_ioreg_u32_prop(val);
            }
            "chip-id" if info.chip_id.is_none() => {
                info.chip_id = parse_ioreg_u32_prop(val);
            }
            "compatible" if info.compatible.is_empty() => {
                info.compatible = parse_ioreg_string_list(val);
            }
            _ => {}
        }
    }

    info
}

fn parse_ioreg_u32_prop(val: &str) -> Option<u32> {
    let v = val.trim();
    if let Some(inner) = v.strip_prefix('<').and_then(|s| s.strip_suffix('>')) {
        let hex_str: String = inner.chars().filter(|c| c.is_ascii_hexdigit()).collect();
        if hex_str.len() == 8 {
            let mut bytes = [0u8; 4];
            for (i, slot) in bytes.iter_mut().enumerate() {
                *slot = u8::from_str_radix(&hex_str[i * 2..i * 2 + 2], 16).ok()?;
            }
            return Some(u32::from_le_bytes(bytes));
        } else if !hex_str.is_empty() && hex_str.len() <= 8 {
            return u32::from_str_radix(&hex_str, 16).ok();
        }
        return None;
    }
    if let Some(hex) = v.strip_prefix("0x").or_else(|| v.strip_prefix("0X")) {
        return u32::from_str_radix(hex, 16).ok();
    }
    v.parse::<u32>().ok()
}

fn parse_ioreg_string_list(val: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut in_quotes = false;
    let mut cur = String::new();
    for ch in val.chars() {
        if ch == '"' {
            if in_quotes {
                if !cur.is_empty() {
                    out.push(cur.clone());
                    cur.clear();
                }
                in_quotes = false;
            } else {
                in_quotes = true;
            }
        } else if in_quotes {
            cur.push(ch);
        }
    }
    out
}

/// Pure-Rust hardware detector taking optional `sysctl -n hw.target`, `sysctl -n hw.model`,
/// and `ioreg -l -p IODeviceTree -d 2` outputs (fully mockable offline and in tests).
pub fn detect_mac_hardware_from_outputs(
    hw_target: Option<&str>,
    hw_model: Option<&str>,
    ioreg_output: Option<&str>,
) -> Result<MacHardwareInfo> {
    let ioreg = ioreg_output.map(parse_ioreg_device_tree).unwrap_or_default();

    let hw_model_clean = hw_model
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);

    let parsed_target = hw_target.and_then(parse_hw_target).or_else(|| {
        ioreg
            .compatible
            .iter()
            .find(|c| c.to_ascii_lowercase().ends_with("ap"))
            .and_then(|c| parse_hw_target(c))
    });

    let spec = if let Some((ref board, ref dc)) = parsed_target {
        lookup_board(board)
            .or_else(|| lookup_device_class(dc))
            .copied()
            .ok_or_else(|| {
                CoreError::Manifest(format!(
                    "Unsupported Apple hardware target `{board}` (`{dc}`): not in supported 29-board M1–M4 MacBook catalog"
                ))
            })?
    } else if let (Some(bid), Some(cid)) = (ioreg.board_id, ioreg.chip_id) {
        SUPPORTED_MACBOOK_CATALOG
            .iter()
            .copied()
            .find(|s| s.board_id == bid && s.chip_id == cid)
            .ok_or_else(|| {
                CoreError::Manifest(format!(
                    "Unsupported Apple hardware (chip_id=0x{cid:04x}, board_id=0x{bid:02x}): not in supported M1–M4 MacBook catalog"
                ))
            })?
    } else {
        return Err(CoreError::Manifest(
            "Unable to detect Mac hardware: missing `hw.target` and IODeviceTree `board-id`/`chip-id`"
                .into(),
        ));
    };

    let board_id = ioreg.board_id.unwrap_or(spec.board_id);
    let chip_id = ioreg.chip_id.unwrap_or(spec.chip_id);

    Ok(MacHardwareInfo {
        board: spec.board.to_string(),
        board_id,
        chip_id,
        device_class: spec.device_class.to_string(),
        hw_model: hw_model_clean,
        uses_execute_window: uses_execute_window(chip_id),
        brcm_board_type: spec.brcm_board_type.to_string(),
        has_touch_bar: spec.has_touch_bar,
        has_mtp_trackpad: spec.has_mtp_trackpad,
        is_imx958_center_stage: spec.is_imx958_center_stage,
        mac_product_name: spec.mac_product_name.to_string(),
        default_scale: spec.default_scale,
        spec,
    })
}

fn run_capture(bin: &str, args: &[&str]) -> Option<String> {
    let out = Command::new(bin).args(args).output().ok()?;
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

/// Queries live macOS `sysctl` and `ioreg` to identify the host MacBook.
pub fn detect_mac_hardware() -> Result<MacHardwareInfo> {
    let hw_target = run_capture("sysctl", &["-n", "hw.target"]);
    let hw_model = run_capture("sysctl", &["-n", "hw.model"]);
    let ioreg_out = run_capture("ioreg", &["-l", "-p", "IODeviceTree", "-d", "2"]);
    detect_mac_hardware_from_outputs(
        hw_target.as_deref(),
        hw_model.as_deref(),
        ioreg_out.as_deref(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;

    #[test]
    fn catalog_covers_all_29_m1_to_m4_macbooks_uniquely() {
        assert_eq!(SUPPORTED_MACBOOK_CATALOG.len(), 29);

        let boards: HashSet<&str> = SUPPORTED_MACBOOK_CATALOG.iter().map(|s| s.board).collect();
        let dcs: HashSet<&str> = SUPPORTED_MACBOOK_CATALOG
            .iter()
            .map(|s| s.device_class)
            .collect();
        assert_eq!(boards.len(), 29);
        assert_eq!(dcs.len(), 29);

        // Execute window applies strictly to M4 (0x8132, 0x6040, 0x6041), never M1-M3
        for spec in SUPPORTED_MACBOOK_CATALOG {
            let is_m4 = matches!(spec.chip_id, 0x8132 | 0x6040 | 0x6041);
            assert_eq!(
                spec.uses_execute_window(),
                is_m4,
                "execute window mismatch for {}",
                spec.board
            );
            assert_eq!(
                spec.has_touch_bar,
                matches!(spec.board, "j293" | "j493"),
                "touch bar mismatch for {}",
                spec.board
            );
            assert_eq!(
                spec.has_mtp_trackpad,
                !matches!(spec.chip_id, 0x8103 | 0x6000 | 0x6001),
                "mtp trackpad mismatch for {}",
                spec.board
            );
            assert_eq!(
                spec.is_imx958_center_stage,
                is_m4,
                "imx958 mismatch for {}",
                spec.board
            );
        }
    }

    #[test]
    fn parses_ioreg_little_endian_board_chip_and_compatible() {
        let sample = r#"
+-o Root  <class IORegistryEntry, id 0x100000100, retain 27>
  {
    "compatible" = ("J616cAP","Mac16,5","AppleARM")
    "model" = <"Mac16,5">
  }
  +-o arm-io  <class IOPlatformExpertDevice, id 0x100000110, registered, matched, active, busy 0 (1 ms), retain 40>
    {
      "board-id" = <06000000>
      "chip-id" = <41600000>
    }
"#;
        let parsed = parse_ioreg_device_tree(sample);
        assert_eq!(parsed.board_id, Some(0x06));
        assert_eq!(parsed.chip_id, Some(0x6041));
        assert_eq!(
            parsed.compatible,
            vec!["J616cAP", "Mac16,5", "AppleARM"]
        );

        let hw = detect_mac_hardware_from_outputs(Some("J616cAP"), Some("Mac16,5"), Some(sample))
            .unwrap();
        assert_eq!(hw.board, "j616c");
        assert_eq!(hw.board_id, 0x06);
        assert_eq!(hw.chip_id, 0x6041);
        assert_eq!(hw.device_class, "j616cap");
        assert!(hw.uses_execute_window);
        assert!(hw.is_imx958_center_stage);
        assert!(!hw.has_touch_bar);
        assert!(hw.has_mtp_trackpad);
        assert_eq!(hw.brcm_board_type, "apple,hostomel");
    }

    #[test]
    fn detects_m1_m2_m3_macbooks_and_rejects_unsupported_targets() {
        let m1_ioreg = r#"
  "compatible" = ("J293AP","MacBookPro17,1","AppleARM")
  "board-id" = <24000000>
  "chip-id" = <03810000>
"#;
        let j293 = detect_mac_hardware_from_outputs(
            Some("J293AP"),
            Some("MacBookPro17,1"),
            Some(m1_ioreg),
        )
        .unwrap();
        assert_eq!(j293.board, "j293");
        assert_eq!(j293.board_id, 0x24);
        assert_eq!(j293.chip_id, 0x8103);
        assert!(!j293.uses_execute_window);
        assert!(j293.has_touch_bar);
        assert!(!j293.has_mtp_trackpad);
        assert!(!j293.is_imx958_center_stage);
        assert_eq!(j293.brcm_board_type, "apple,honshu");

        let m2_j493 = detect_mac_hardware_from_outputs(Some("J493AP"), None, None).unwrap();
        assert_eq!(m2_j493.board, "j493");
        assert_eq!(m2_j493.chip_id, 0x8112);
        assert!(!m2_j493.uses_execute_window);
        assert!(m2_j493.has_touch_bar);
        assert!(m2_j493.has_mtp_trackpad);

        // Unsupported desktop/unknown target must fail cleanly without defaulting to j616c
        assert!(detect_mac_hardware_from_outputs(Some("J475dAP"), None, None).is_err());
        assert!(detect_mac_hardware_from_outputs(None, None, None).is_err());
    }
}
