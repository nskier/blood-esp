# esp_hal

Bare-metal ESP32-C6 (RV32IMAC) HAL written in Blood. Callers use `needs { esp_hal.EspBus }`, which compiles down to LTO-inlined `lw`/`sw`/`csrr` under `provide { esp_hal.Hardware }` on chip and runs against an in-memory simulator under `provide { esp_hal.SimBus }` in `blood test`.

Pins and GDMA channels use refinement types (`Pin = u8 where self <= 30`, `Channel = u8 where self <= 2`), so out-of-range values fail at compile time. `linear struct DmaTransfer` forces every path to call `wait_complete(move tx)` or `cancel(move tx)`, and `linear struct Aes128Session` forces callers of `esp_hal.crypto` to call `aes128_close(move session)` to wipe hardware key registers (both enforce single-threaded lifecycle cleanup rather than interrupt/multi-task locking). `esp_hal.crypto.rng_read_raw_u32()` exposes raw `LPPERI_RNG_DATA_REG` reads and is explicitly not a standalone TRNG without active RF/SAR-ADC entropy and rate limiting. Hot GPIO, timer, UART, SPI, DMA, and crypto paths are checked with `@budget(max_heap_allocs: 0)`.

## `RawEsp` intrinsics (`compiler/rt/` ABI)

| Blood method | C symbol | Signature |
|---|---|---|
| `RawEsp.mmio_read32` | `esp_mmio_read32` | `uint32_t esp_mmio_read32(uint32_t addr)` |
| `RawEsp.mmio_write32` | `esp_mmio_write32` | `void esp_mmio_write32(uint32_t addr, uint32_t val)` |
| `RawEsp.read_cycles` | `esp_read_cycles` | `uint32_t esp_read_cycles(void)` |
| `RawEsp.delay_us` | `esp_delay_us` | `void esp_delay_us(uint32_t us)` |
| `RawEsp.fence` | `esp_fence` | `void esp_fence(void)` |
| `RawEsp.uart_putc` | `esp_uart_putc` | `void esp_uart_putc(uint8_t ch)` |

## Verification

```sh
cd hal/esp_hal
blood check
blood lint
blood test
blood build esp_hal.hardware_ir_smoke --release --emit ir --target wasm32-unknown-unknown -o /tmp/esp_hal_ir
```
