# blood-esp

Bare-metal ESP32-C6 (RISC-V RV32IMAC) toolchain, peripheral register crate, HAL, TCP/IP stack, and hardware benchmarks for [Blood](https://github.com/anomalyco/blood).

<p align="center">
  <img src="docs/blood_liquid.webp" alt="FLIP fluid simulation running in bare-metal Blood on an ESP32-C6 with I2C OLED and accelerometer" width="520" />
</p>

Firmware runs without ESP-IDF or FreeRTOS (loaded by the board's existing ESP32-C6 second-stage bootloader at `0x0`) and builds with stock Blood `0.0.28`. The build script compiles Blood normally through typechecking, ownership, linear-type checking, and the BIR prover, then retargets the freestanding 32-bit LLVM IR to `riscv32-unknown-none-elf` with full LTO and automatic IRAM/Flash placement.

## Packages

- [`pac/esp32c6`](pac/esp32c6): Generated register constants for 17 ESP32-C6 peripherals, plus [`pac/esp32c6_gen.py`](pac/esp32c6_gen.py) for Espressif headers and SVD files.
- [`hal/esp_hal`](hal/esp_hal): Bare-metal HAL with refinement-typed pins and DMA channels, linear `DmaTransfer` and `Aes128Session` handles, GPIO, I2C, UART, timers, SPI2, GDMA, hardware AES-128 / raw RNG, and a `SimBus` layer for host tests.
- [`net/blood_net`](net/blood_net): Pure-Blood, zero-heap TCP/IP, UDP, ICMP, ARP, and DHCP stack tested over an in-memory loopback device.
- [`compiler/ir_pipeline`](compiler/ir_pipeline): Blood IR to RV32IMAC retargeter (`retarget_rv32.py`) with IRAM/Flash tiering, ABI checks, and `--wifi` builds.
- [`compiler/rt`](compiler/rt): Startup assembly, linker script (`esp32c6.ld`), minimal freestanding runtime, and LTO-inlined MMIO/CSR intrinsics.
- [`compiler/wifi_rt`](compiler/wifi_rt): Bare-metal Wi-Fi runtime and double-buffered QSPI Flash store wrapping Espressif's RF blobs behind a small preemptive RV32 scheduler.
- [`tools/blood-esp`](tools/blood-esp): CLI for `doctor`, `build`, `flash`, `monitor`, `run`, `size`, `asm`, and `stack-check`. See [`docs/dripstone-sync.md`](docs/dripstone-sync.md) for the read-only Dripstone backport workflow (`tools/compare_dripstone.py`).

## Example

A GPIO + GDMA cycle using `esp_hal`. On chip, `esp_hal.Hardware` inlines down to `sw`/`lw`/`csrr`; on Linux, `esp_hal.SimBus` runs the same function under `blood test`. Forgetting to pass `tx` to `wait_complete` or `cancel` fails at compile time (`linear_not_consumed`), though `DmaTransfer` only enforces handle consumption rather than exclusive buffer borrowing.

```blood
pub fn sensor_cycle(pin: esp_hal.gpio.Pin, ch: esp_hal.dma.Channel, desc_addr: u32) -> u32 needs { esp_hal.EspBus } {
    esp_hal.gpio.set_high(pin)
    let tx = esp_hal.dma.start_spi_tx(ch, desc_addr, 64)
    let receipt = esp_hal.dma.wait_complete(move tx)
    esp_hal.gpio.set_low(pin)
    if receipt.completed { receipt.bytes_requested } else { 0 }
}

pub fn main() -> u8 {
    provide { esp_hal.Hardware } {
        let _ = sensor_cycle(8, 0, 0x4080_2000)
        0
    }
}

@budget(max_heap_allocs: 0)
priv fn check_zero_heap() -> u32 needs { esp_hal.EspBus } {
    sensor_cycle(8, 0, 0x4080_2000)
}

test "zero-heap sensor cycle" {
    provide { esp_hal.SimBus } {
        assert check_zero_heap() == 64
    }
}
```

## Requirements

You need [Blood](https://github.com/anomalyco/blood) `0.0.28`, Clang/LLVM with the RISC-V backend (`clang`, `llvm-link`, `llvm-dis`, `opt`, `llc`, `llvm-size`, `llvm-objdump`, `llvm-readelf`), `ld.lld` or `rust-lld`, `esptool`, and Python 3.10+.

## Usage

Run the health check and host test suites:

```sh
./tools/blood-esp doctor
blood test
python3 compiler/ir_pipeline/test_retarget.py
python3 tools/test_stack_budget.py
```

Build, inspect, stack-check, and flash an example. An explicit `--port` is required so multi-board setups never flash the wrong chip.

```sh
./tools/blood-esp build . linear_dma_sensor.main -o build/linear_dma_sensor --name linear_dma_sensor
./tools/blood-esp size build/linear_dma_sensor/linear_dma_sensor.elf
./tools/blood-esp stack-check build/linear_dma_sensor/linear_dma_sensor.elf --example linear_dma_sensor
./tools/blood-esp run . linear_dma_sensor.main \
    -o build/linear_dma_sensor --name linear_dma_sensor \
    --port /dev/serial/by-id/<YOUR-ESP32-C6-PORT> \
    --stop-marker "=== HAL_DEMO_OK ==="
```

## Examples

Runnable firmware lives in [`examples/`](examples/): `blinky`, `linear_dma_sensor`, `iram_hot_cold`, `blood_liquid`, and `wifi_echo`.

`blood_liquid` is a 100 Hz FLIP fluid simulation for a 128x64 I2C OLED (`SSD1306`/`SSD1315`) and `MMA8452Q` accelerometer (1,354 particles in `1x1` mode, 453 in `2x2` mode). Wire shared I2C to `GPIO6` (SDA) and `GPIO7` (SCL) at `3V3`/`GND` (swapped SDA/SCL on the accelerometer is auto-detected), and buttons `K1`–`K4` to `GPIO4` (`1x1`/`2x2`), `GPIO5` (re-form/melt), `GPIO1` (orientation), and `GPIO0` (FPS HUD).

```sh
./tools/blood-esp run . blood_liquid.main \
    -o build/blood_liquid --name blood_liquid --tiering auto --opt O3 \
    --port /dev/serial/by-id/<YOUR-ESP32-C6-PORT> --timeout 10
```

`wifi_echo` runs a SoftAP/STA TCP + UDP echo server on port 7 (RFC 862) with ARP, ICMP ping, DHCPv4, a double-buffered Flash boot counter, and runtime main-stack high-water / Wi-Fi heap telemetry. Fetch the pinned Espressif RF blobs once before building with `--wifi`:

```sh
python3 compiler/wifi_rt/fetch_blobs.py
./tools/blood-esp run . wifi_echo.main --wifi \
    -o build/wifi_echo --name wifi_echo --ap-ssid BLOOD-ESP \
    --port /dev/serial/by-id/<YOUR-ESP32-C6-PORT> --timeout 10
```

## Stack Budgets & Known Limitations

`retarget_rv32.py` emits `.stack_sizes` metadata (0 B Flash/SRAM overhead) and `./tools/blood-esp stack-check` checks built ELFs against [`tools/stack_budgets.json`](tools/stack_budgets.json):

| Example | Configured Main Stack | Static Direct-Call Est. (`stack-check`) | Largest Frame | Budget Cap (incl. ISR reserve) |
| --- | ---: | ---: | ---: | ---: |
| `blinky` | Shared SRAM (`432,736 B` free) | `304 B` | `256 B` (`blinky.main`) | `512 B` |
| `linear_dma_sensor` | Shared SRAM (`431,520 B` free) | `464 B` | `384 B` (`linear_dma_sensor.main`) | `768 B` |
| `iram_hot_cold` | Shared SRAM (`432,864 B` free) | `224 B` | `176 B` (`iram_hot_cold.main`) | `512 B` |
| `blood_liquid` | Shared SRAM (`406,768 B` free) | `49,408 B` | `47,248 B` (`blood_liquid.main`) | `53,248 B` |
| `wifi_echo` (`--wifi-stack-kb 64`) | `65,536 B` (64 KiB) | `50,272 B` (+ `4,096 B` ISR reserve = `54,368 B`) | `49,328 B` (`wifi_echo.main`) | `57,344 B` |

- **Incomplete lower bound, not a formal proof:** `stack-check` reads `.stack_sizes` and traverses direct RV32 calls only. It explicitly flags functions missing `.stack_sizes` (assembly stubs and precompiled Espressif Wi-Fi `.a` blobs), indirect calls, recursion cycles, and Mask ROM calls, and does not decode dynamic SP/VLAs (e.g. `ppCalTkipMic`/`ppTxFragmentProc` in `libpp.a`). Use runtime stack painting (`wifi_rt_main_stack_high_water()`) and hardware soak testing alongside static checks.
- **Blood `0.0.28` large-struct constructor temporaries:** Large non-inlined constructors or NRVO locals can still allocate duplicate `%sret` temporaries (tracked upstream in `anomalyco/blood#8363`). `blood_net` mitigates this for `NetStack.new` (`544 B` frame vs `41,936 B` un-inlined) by marking its inner constructors `@inline`.
- **HAL & driver scope:** `DmaTransfer` and `Aes128Session` enforce single-threaded handle consumption/cleanup, not interrupt or multi-task locking; `esp_hal.crypto.rng_read_raw_u32()` is a raw register read (not a standalone TRNG without active RF/SAR-ADC entropy and rate limiting); hardware SHA-256 is intentionally omitted until implemented and silicon-verified.

## Benchmarks

<p align="center">
  <img src="results/benchmark_chart.png" alt="ESP32-C6 Hardware Benchmarks: Bare-Metal Blood vs Safe Rust and C++20" width="840" />
</p>

Measured on an ESP32-C6 (QFN40 rev v0.2, 160 MHz HP core, DIO 80 MHz Flash) with Blood `0.0.28`, `rustc 1.99.0` (`#[forbid(unsafe_code)]` on compute bodies, `-C linker-plugin-lto`), and `clang++ 23.1.8` (`-fno-exceptions -fno-rtti`, `llvm-link` + `clang -O3` bitcode LTO). All 11 binaries share `compiler/rt/` startup, PLL setup, linker script, and `CSR_PCCR_MACHINE` cycle counter, and the tuned tiers (`blood_auto`, `rust_opt_*`, `cpp_o3_restrict_iram`) use matching RV32IMAC tuning (`sifive-e31`, 4-byte loop alignment, post-RA scheduling). Each number is the median of 3 hardware resets with verified checksums. Full tables, `-Oz` results, hashes, and raw logs are in [`results/esp32c6-hardware-report.md`](results/esp32c6-hardware-report.md); workloads are specified in [`bench/workloads.md`](bench/workloads.md).

| Workload (160 MHz cycles, lower is better) | Blood `auto` (`-O3` IRAM / `-Oz` Flash) | Blood `flash` (`-O3`) | Rust Safe (`-O3`) | Rust Safe Opt (`-O3` IRAM) | C++20 (`-O3`) | C++20 Tuned (`__restrict__` IRAM) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `dsp_fir_q15` (10x512x16 taps) | 272,174 | 276,139 | 784,355 | 273,851 | 355,776 | **269,977** |
| `telemetry_parse` (20x64 frames) | **130,069** | 134,624 | 149,708 | 135,438 | 131,646 | 137,426 |
| `fnv1a_4k` (20x4 KB) | **409,998** | 411,394 | 575,174 | 411,290 | 574,335 | 411,001 |
| `crc32_slice` (10x4 KB) | 450,850 | 453,066 | 493,380 | 415,932 | 452,288 | **415,931** |
| `sm_warm` (10x128 pkts) | **411,963** | 416,621 | 425,920 | 412,592 | 419,023 | 417,787 |
| `sm_cold` (post I-cache inv, Flash vs. IRAM) | 42,959 | 77,671 | 79,684 | **42,760** | 78,128 | 42,957 |
| **Compute + Cold geomean (6)** (Blood `auto` speedup) | 1.000x | 1.116x | 1.462x | 0.994x | 1.229x | 0.997x |
| `mmio_gpio_burst` (10k writes, APB bus floor) | 360,021 | 360,115 | 360,544 | 360,051 | 360,114 | **360,018** |
| Total code / `.rodata` | 12,544 / **752 B** | 12,340 / **752 B** | 11,928 / 1,792 B | 11,380 / 1,808 B | **11,332** / 1,648 B | 11,844 / 1,648 B |
| Kernel bounds-check calls | **0** | **0** | 3 | **0** | 0 *(unchecked)* | 0 *(unchecked)* |

Across the six compute and cold-cache workloads, Blood `auto` runs 1.46x faster than baseline Safe Rust, 1.23x faster than idiomatic C++20, and within 0.3%–0.6% of the hand-tuned IRAM builds (`0.997x` vs. C++20 `__restrict__` IRAM, `0.994x` vs. bounds-elided Safe Rust IRAM). Because stock Blood's `wasm32` target still carries 64-bit slice lengths, the Blood kernels bound lengths with `requires len <= 0xFFFF_FFFF` and iterate with `u32` counters (0 inner bounds checks, 3 entry `requires` checks across the 10 kernels).

```sh
bash bench/blood_bench/build.sh && bash bench/rust_bench/build.sh && bash bench/cpp_bench/build.sh
python3 bench/run_benchmarks.py --port <PORT> --runs 3
python3 bench/generate_report.py
```

## Upstream compiler patches

[`compiler/upstream_patches/`](compiler/upstream_patches/) holds patches against `anomalyco/blood` (`v0.0.28` @ `c3b7430d`, 36/36 upstream compiler tests passing) adding native `riscv32imc`/`riscv32imac`/`riscv32imafc` targets, `TargetSpec.RiscV32`, an embedded freestanding runtime, and compact RV32C alignment. Design notes live in [`docs/upstream-rfcs/`](docs/upstream-rfcs/).

## License

MIT. See [LICENSE](LICENSE).
