# Architecture

Blood, Clang C++, and `rustc` all compile through LLVM. Emitting host-configured LLVM IR for `riscv32-unknown-none-elf` brings defaults that fit poorly on an ESP32-C6: a ~202 KiB per-thread slab runtime against 512 KiB of HP SRAM, `align 64` function padding on 16-bit RV32C code, `"frame-pointer"="non-leaf"` tying up `s0`, and no built-in volatile MMIO or section attributes.

`blood-esp` works around this in two layers. Today, [`compiler/ir_pipeline/retarget_rv32.py`](../compiler/ir_pipeline/retarget_rv32.py) takes Blood `0.0.28`'s freestanding 32-bit IR (`--emit ir --target wasm32-unknown-unknown`, after typechecking, ownership, linear checks, effect monomorphization, and the BIR prover), retargets it to `riscv32-unknown-none-elf`, enforces a scalar/pointer C FFI subset, swaps in [`compiler/rt/blood_rt_embedded.c`](../compiler/rt/blood_rt_embedded.c), inlines MMIO/CSR intrinsics from [`compiler/rt/esp_intrinsics.c`](../compiler/rt/esp_intrinsics.c), places hot and cold functions into IRAM or Flash, and runs `opt -passes=verify`. Longer term, [`compiler/upstream_patches/`](../compiler/upstream_patches/) and [`docs/upstream-rfcs/`](upstream-rfcs/) prototype native RISC-V32 targets and an embedded freestanding runtime directly inside `anomalyco/blood`.

## Key choices

The BIR prover (`compiler/prove/`) eliminates bounds checks for loops bounded by slice lengths and `requires` contracts before LLVM runs, keeping safe Blood code branch-free inside loops. (Safe Rust can also eliminate them via fixed-size array refs and `chunks_exact`; the benchmark suite includes both styles.)

On ESP32-C6, Flash executes through a 32 KB shared L1 XIP cache at 80 MHz QSPI while HP SRAM (`0x40800000`) runs at zero wait states. `retarget_rv32.py` moves hot user loops and their non-cold callees into `.iram1.text` and marks them `noinline` so cold `.flash.text` callers cannot pull them back into Flash. Cold paths keep `optsize minsize`.

Lexical ownership lets Blood emit `noalias readonly nocapture` on slice arguments without lifetime annotations or manual `__restrict__`. Hardware access goes through `service` capabilities (`needs { esp_hal.EspBus }`), wired to `esp_hal.Hardware` on chip and `esp_hal.SimBus` in `blood test`.

`linear struct DmaTransfer` forces callers to consume transfer handles via `wait_complete(move tx)` or `cancel(move tx)`. That currently covers handle consumption only; full DMA memory safety would also require exclusive channel tokens and owned/pinned buffers. `@budget(max_heap_allocs: 0)` in test wrappers checks that hot paths stay heap-free.

## Memory map (`compiler/rt/esp32c6.ld`)

Flashing at `0x10000` assumes a standard ESP32-C6 second-stage bootloader and partition table are already installed in flash.

| Region | Address Range | Contents |
| :--- | :--- | :--- |
| DROM (Flash XIP) | `0x42000020 ..` | `esp_app_desc_t` (`0xABCD5432`, 256 B) and `.flash.rodata` |
| IROM (Flash XIP) | `0x42010020 ..` | Cold Blood code (`.flash.text`), UART, and trap handlers |
| IRAM (HP SRAM) | `0x40800000 ..` | 256B-aligned `norvc` `mtvec` vector table, `_start`, hot kernels |
| DRAM (HP SRAM) | after `.iram1.text` | `.dram0.data`, `.dram0.bss`, 8 KB `.dram0.heap`, 8 KB `.dram0.arena`, stack from `0x4086E000` |
| ESP32-C6 ROM | `0x40000000 ..` | ROM `ets_printf`, `uart_tx_one_char`, `ets_delay_us`, `Cache_Invalidate_ICache_Items` |

## Wi-Fi memory map & stack telemetry (`compiler/wifi_rt/esp32c6_wifi.ld`)

`--wifi` builds link against `esp32c6_wifi.ld` (`sram_seg = 0x40800000..0x4087C000`, 496 KiB total HP SRAM):

- Loadable `.iram1.text + .dram0.data` is asserted `<= 0x4086E000` (below the 2nd-stage bootloader).
- `.dram0.bss` and the 4 KiB `.dram0.arena` sit immediately after `.dram0.data`, followed by the coalescing Wi-Fi blob + RTOS task heap (`_wifi_heap_start.._wifi_heap_end`, asserted `>= 64 KiB`).
- The main stack occupies `_wifi_heap_end.._stack_top` (`0x4087C000`), defaulting to 64 KiB (`--wifi-stack-kb`, configurable `16..256`). At boot, `start_wifi.S` paints the main stack with `0xA5A5A5A5` before calling `wifi_hw_early_init`, enabling runtime high-water inspection via `wifi_rt_main_stack_high_water()` alongside `wifi_rt_free_heap()` and `wifi_rt_min_free_heap()`.
- `retarget_rv32.py` passes `--stack-size-section` to `llc` and `-fstack-size-section` to `clang` for `wifi_rt` C sources. `rust-lld --gc-sections` keeps `.stack_sizes` as a non-`SHF_ALLOC` metadata section (0 B Flash/SRAM overhead), consumed by `./tools/blood-esp stack-check` (`tools/check_stack_budget.py`) as an incomplete static lower-bound regression gate.
