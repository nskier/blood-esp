# Dripstone -> `blood-esp` Synchronization Workflow

## Upstreaming Model

Dripstone (`bloodcraft-esp`) serves as the primary real-world proving ground for `blood_net` and `esp_hal` under sustained over-the-air ESP32-C6 workloads. Both repositories remain independent with no forced external dependency and no automatic two-way mirroring:

- **Direction:** Dripstone -> `blood-esp` (manual, selective, reviewed backports).
- **Invariant:** Never overwrite files in either repository automatically, and never break `blood-esp`'s public API, zero-heap budgets, or lean default SRAM footprint.
- **Mapped packages:**
  - `packages/blood_net` -> `net/blood_net`
  - `packages/esp_hal` -> `hal/esp_hal`

## Step-by-Step Migration Checklist

### 1. Inspect Drift (Read-Only)

Run the read-only comparison tool from `blood-esp`:

```sh
python3 tools/compare_dripstone.py --dripstone ../bloodcraft-esp
```

Inspect any file flagged with `REVIEW` or `only-in-dripstone`:

```sh
python3 tools/compare_dripstone.py --dripstone ../bloodcraft-esp --file net/blood_net/tcp.blood
python3 tools/compare_dripstone.py --dripstone ../bloodcraft-esp --diff --only-changed
```

`tools/compare_dripstone.py` never writes to either repository.

### 2. Work in an Isolated Git Worktree

Create a dedicated branch and worktree from `master` so the primary checkout stays untouched:

```sh
git worktree add -b sync/dripstone-backports ../blood-esp-sync master
cd ../blood-esp-sync
```

### 3. Apply Selective Porting & Exclusion Guardrails

Review every hunk before porting. Exclude downstream or unverified code:

- **Exclude application identity & protocol constants:**
  - Keep DHCP Option 12 hostname `"blood-esp"` in `net/blood_net/dhcp.blood` (do not port `"bloodcraft"`).
  - Do not introduce Minecraft- or application-specific ports, comments, or payload layouts.
- **Preserve lean SRAM defaults & eliminate constructor stack bloat:**
  - Keep `UDP_RX_SLOTS = 2` (`UdpQueue.rx: [UdpSlot; 2]`, `3,152 B` / ~3.1 KiB SRAM) in `net/blood_net/` instead of Dripstone's 12-slot voice chat ring (+5 KB SRAM).
  - Keep `@inline` on `TcpConn.empty`, `ArpTable.new`, `DhcpServer.new`, and `DhcpClient.disabled` so `NetStack.new` folds directly into `%__sret` (~544 B frame) instead of materializing a ~41.9 KB temporary stack copy.
- **Preserve existing public APIs:**
  - Keep existing exported types, constants, and method signatures backwards-compatible across `hal/esp_hal` and `net/blood_net`.
- **Enforce hardware safety & honesty in `hal/esp_hal`:**
  - Cross-check all new register addresses/masks against `pac/esp32c6` and official Espressif ESP32-C6 headers (`*_reg.h`, `*_ll.h`).
  - Report hardware timeouts and invalid states explicitly via `fails { ... }` (never silently return stale register output).
  - Wipe secret hardware key registers (`KEY_0..7`, `TEXT_IN_0..3`) on both normal completion and error paths (enforced via `linear struct Aes128Session`).
  - Never expose raw `LPPERI_RNG_DATA_REG` reads as a standalone cryptographic TRNG or IV generator unless an active RF or SAR-ADC entropy source and rate limiting (15-75 kHz per `esp_random.h`) are verified.
  - Omit incomplete peripheral stubs (e.g., clock-init-only `sha256_init()` with no hashing implementation).
- **Keep `tools/compare_dripstone.py` intentional rules current:**
  - When introducing a new deliberate divergence, document it in `INTENTIONAL_RULES` in `tools/compare_dripstone.py` so future runs surface only newly introduced drift.

### 4. Verify Before Committing

Run the full host test suite, linter, retargeter tests, and example firmware builds (no hardware flashing required):

```sh
./tools/blood-esp doctor
blood check --all-errors
blood lint
blood test
python3 compiler/ir_pipeline/test_retarget.py
python3 tools/test_stack_budget.py
```

Build and stack-check the reference firmware examples (use a temporary output directory and remove it before committing):

```sh
./tools/blood-esp build . blinky.main -o build/verify_blinky --name blinky
./tools/blood-esp stack-check build/verify_blinky/blinky.elf --example blinky
./tools/blood-esp build . linear_dma_sensor.main -o build/verify_dma --name linear_dma_sensor
./tools/blood-esp stack-check build/verify_dma/linear_dma_sensor.elf --example linear_dma_sensor
./tools/blood-esp build . iram_hot_cold.main -o build/verify_iram --name iram_hot_cold
./tools/blood-esp stack-check build/verify_iram/iram_hot_cold.elf --example iram_hot_cold
./tools/blood-esp build . blood_liquid.main -o build/verify_liquid --name blood_liquid --tiering auto --opt O3
./tools/blood-esp stack-check build/verify_liquid/blood_liquid.elf --example blood_liquid
./tools/blood-esp build . wifi_echo.main --wifi -o build/verify_wifi --name wifi_echo --blobs-dir /path/to/blobs
./tools/blood-esp stack-check build/verify_wifi/wifi_echo.elf --example wifi_echo
rm -rf build/
```

Re-run the comparison tool and confirm zero uncategorized hunks remain:

```sh
python3 tools/compare_dripstone.py --dripstone ../bloodcraft-esp
git status
```

Commit changes in logical units (`blood_net`, `esp_hal`, sync tooling/docs).
