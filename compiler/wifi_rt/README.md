# compiler/wifi_rt

Freestanding bare-metal Wi-Fi and QSPI Flash runtime for the ESP32-C6 (RV32IMAC), without ESP-IDF, FreeRTOS, or lwIP. It links Espressif's precompiled RF/PHY/MAC static archives behind a small preemptive RV32 scheduler and passes raw 802.3 Ethernet frames directly to [`net/blood_net/`](../../net/blood_net/README.md).

## Layout

| File | Role |
|---|---|
| `start_wifi.S` | Cold boot (`_start`), boot-time `0xA5A5A5A5` main-stack painting, 256B-aligned `norvc` `mtvec` table, PLIC IRQ trampoline, CLINT MSIP context switcher, IRAM exception entry. |
| `wifi_osi.c` | 16B-aligned free-list heap (with min-free-heap & main-stack high-water telemetry), 10-task preemptive scheduler, 1 kHz `SYSTIMER_TARGET0` tick and timer daemon, semaphores/mutexes/queues, `wifi_osi_funcs_t`, ROM syscall table (`0x4087ffd4`), and IRAM-only exception handler. |
| `wifi_phy_c6.c` | Early bringup (APM/WDT disable, 160 MHz PLL, PMU/I2C RF power-up), PHY calibration, SoftAP/WPA2-PSK STA init, and 12-slot raw 802.3 RX ring + TX bridge. |
| `blood_rt_wifi.c` | LTO-inlined intrinsics, Blood `0.0.30` runtime globals and scoped arena hooks (`__blood_arena_drops`, `BLOOD_MIN_ALIGN = 16`), per-function traps, SoftAP/STA config wrappers, and optional stream bridge (`wifi_rt_br_*`). |
| `flash_store.c` | Double-buffered A/B QSPI Flash store at `0x3E0000`/`0x3E4000` (16 KB/slot, 16,368 B max payload, CRC-32, header-last commit, IRAM XIP-safe). Exports `esp_flash_*` and `wifi_flash_*`. |
| `esp32c6_wifi.ld` | Linker script for Flash XIP, IRAM/DRAM, BSS/arena, Wi-Fi heap, and main stack (64 KB default; override via `--defsym=_wifi_main_stack_size=...`). |
| `rom/*.ld` | ESP32-C6 Mask ROM symbol tables. |
| `fetch_blobs.py` | SHA-256-pinned fetcher and verifier for the 12 Espressif RF/PHY `.a` blobs (stored gitignored in `blobs/`). |

## RF blobs

The 12 Espressif static archives (~12.5 MB) are not checked into git. Fetch and verify them once before building Wi-Fi firmware:

```sh
python3 compiler/wifi_rt/fetch_blobs.py
python3 compiler/wifi_rt/fetch_blobs.py --from-dir /path/to/blobs
python3 compiler/wifi_rt/fetch_blobs.py --check
```

## Build macros (`blood_rt_wifi.c`)

| Macro | Default | Description |
|---|---|---|
| `BLOOD_ESP_APP_NAME` | `"blood-esp32c6-wifi"` | `esp_app_desc_t.project_name` |
| `BLOOD_WIFI_AP_SSID` | `"BLOOD-ESP"` | Open SoftAP SSID used by `wifi_rt_start_open_ap()` |
| `BLOOD_WIFI_STA_MODE` | unset (`0`) | Set to `1` to connect to an external AP in STA mode |
| `BLOOD_WIFI_STA_SSID` | `""` | STA SSID when `BLOOD_WIFI_STA_MODE=1` |
| `BLOOD_WIFI_STA_PASS` | `""` | STA WPA2 passphrase when `BLOOD_WIFI_STA_MODE=1` |

See [`NOTICE.md`](NOTICE.md) for Apache-2.0 attribution covering the Espressif ROM linker scripts and fetched RF blobs.
