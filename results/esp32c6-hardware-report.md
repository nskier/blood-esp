# ESP32-C6 Hardware-in-the-Loop Benchmark Report (`blood-esp`)

*(Auto-generated from [`results/raw/esp32c6_bench_results.json`](raw/esp32c6_bench_results.json) by [`bench/generate_report.py`](../bench/generate_report.py).)*

- **Measured Silicon:** Physical ESP32-C6 (QFN40, rev v0.2), 160 MHz HP RV32IMAC core, 16 MB QSPI Flash (DIO 80 MHz), 512 KB HP SRAM.
- **Toolchains & Fair Tuning:** `blood 0.0.26 (#9278c48e, store vintage #33f2e756)` (`opt -passes=default<O3>` / `default<O2>` + `optsize minsize` on cold/Oz functions, `tune-cpu=sifive-e31`), `rustc 1.99.0 (b940084d7 2026-09-28)` (`-C linker-plugin-lto`, `+relax`, tuned variants with `-C target-cpu=sifive-e31`), `clang version 23.1.8 (Fedora 23.1.8-2.fc45)` (`clang++ -emit-llvm` + `llvm-link` + `clang -O3`/`-Oz` bitcode LTO, tuned variant with `-mtune=sifive-e31`), `esptool v5.5.0`.
- **Apples-to-Apples Parity:** All 3 languages execute identical workload algorithms from [`bench/workloads.md`](../bench/workloads.md) (1-sample FIR loop, 1-byte CRC-32/FNV-1a loops, 64-frame telemetry parser, 4-stage state machine, 10k APB GPIO writes) with `0 unsafe` in Blood and Safe Rust compute kernels. All 3 tuned tiers (`blood_auto`, `rust_opt_*`, `cpp_o3_restrict_iram`) use symmetric RV32IMAC codegen tuning (`sifive-e31` in-order scheduling, 4-byte loop alignment, post-RA scheduling, no asymmetric runtime unrolling).
- **Provenance:** Git revision `a720eb0` (timestamp `2026-12-28T19:49:43Z`, partial_merge=`False`).
- **Methodology:** All 11 binaries share `compiler/rt/` startup, 160 MHz PLL setup, `CSR_PCCR_MACHINE` (`0x7e2`) hardware cycle counter, `Cache_Invalidate_ICache_Items`, and `esp32c6.ld`. Each binary was flashed and reset 3 times (231 total silicon measurements); all 7 reference checksums were verified bit-for-bit on every run.

---

## 1. Summary: Compute Throughput vs. Cold-Cache Latency

Compute geomean covers the 5 CPU-bound warm kernels (`crc32_slice`, `telemetry_parse`, `dsp_fir_q15`, `sm_warm`, `fnv1a_4k`) without the APB-bus-locked `mmio_gpio_burst` floor (360k cycles across all 11 variants). Compute+Cold adds `sm_cold`; Steady-State (6) and All-7 include `mmio_gpio_burst`. Values `> 1.000x` mean the left-hand Blood variant is faster.

| Comparison | Compute Geomean (5) | Compute + Cold (6) | `sm_cold` Ratio | Steady-State (6) | All-7 Geomean |
| --- | ---: | ---: | ---: | ---: | ---: |
| Blood `auto` (IRAM) vs. Rust Safe baseline (`rust_o3`, Flash) | 1.394x | 1.463x | 1.861x | 1.319x | 1.386x |
| Blood `auto` (IRAM) vs. Rust Safe optimized (`rust_opt_o3`, Flash) | 0.981x | 1.085x | 1.795x | 0.984x | 1.073x |
| Blood `auto` (IRAM) vs. Rust Safe optimized (`rust_opt_iram`, IRAM) | 0.994x | 0.995x | 0.999x | 0.995x | 0.996x |
| Blood `auto` (IRAM) vs. C++20 idiomatic (`cpp_o3`, Flash) | 1.136x | 1.229x | 1.825x | 1.112x | 1.194x |
| Blood `auto` (IRAM) vs. C++20 idiomatic (`cpp_o3_iram`, IRAM) | 1.139x | 1.118x | 1.019x | 1.115x | 1.101x |
| Blood `auto` (IRAM) vs. C++20 tuned (`cpp_o3_restrict_iram`, `__restrict__` + IRAM) | 0.997x | 0.998x | 1.003x | 0.997x | 0.998x |
| Blood `flash` (Flash) vs. Rust Safe baseline (`rust_o3`, Flash) | 1.378x | 1.314x | 1.033x | 1.307x | 1.264x |
| Blood `flash` (Flash) vs. Rust Safe optimized (`rust_opt_o3`, Flash) | 0.970x | 0.975x | 0.996x | 0.975x | 0.978x |
| Blood `flash` (Flash) vs. C++20 idiomatic (`cpp_o3`, Flash) | 1.123x | 1.104x | 1.013x | 1.102x | 1.088x |

---

## 2. Exact Hardware Cycle Medians (`-O3` Variants, 160 MHz)

Lower is better (`160 cycles = 1.000 us`). Bold marks the lowest median in each row.

| Workload | Blood `auto` | Blood `flash` | Rust `o3` | Rust `opt_o3` | Rust `opt_iram` | C++ `o3` | C++ `o3_iram` | C++ `restrict_iram` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `crc32_slice (10x4 KB)` | 450,850 | 453,016 | 493,380 | **410,982** | 415,932 | 452,288 | 495,288 | 415,931 |
| `telemetry_parse (20x64 fr)` | **130,079** | 134,643 | 149,708 | 130,632 | 135,438 | 131,646 | 134,523 | 137,426 |
| `dsp_fir_q15 (10x512x16)` | 272,174 | 276,047 | 784,355 | **269,580** | 273,851 | 355,776 | 372,186 | 269,977 |
| `mmio_gpio_burst (10k writes)` | 360,129 | 360,200 | 360,544 | 360,259 | 360,051 | 360,114 | 360,118 | **360,018** |
| `sm_warm (10x128 pkts)` | **412,007** | 412,020 | 425,920 | 412,277 | 412,592 | 419,023 | 423,209 | 417,787 |
| `fnv1a_4k (20x4 KB)` | **409,980** | 411,104 | 575,174 | 410,942 | 411,290 | 574,335 | 492,822 | 411,001 |
| `sm_cold (post I-cache inv)` | 42,813 | 77,159 | 79,684 | 76,868 | **42,760** | 78,128 | 43,641 | 42,957 |

### Size-Optimized (`-Oz`) Variants

| Workload | Blood `oz` | Rust `oz` | C++ `oz` |
| --- | ---: | ---: | ---: |
| `crc32_slice (10x4 KB)` | 493,004 | 533,290 | **491,987** |
| `telemetry_parse (20x64 fr)` | 136,655 | 147,774 | **131,207** |
| `dsp_fir_q15 (10x512x16)` | 811,862 | 1,230,318 | **799,432** |
| `mmio_gpio_burst (10k writes)` | 360,324 | 360,272 | **360,081** |
| `sm_warm (10x128 pkts)` | 539,060 | **474,246** | 482,800 |
| `fnv1a_4k (20x4 KB)` | 574,811 | **574,304** | 655,898 |
| `sm_cold (post I-cache inv)` | 81,764 | **73,960** | 74,533 |

---

## 3. Code Size, SRAM, Bounds Checks, and Artifact Integrity

Kernel bounds-check and `requires`-trap counts inspect the 10 timed benchmark functions (`llvm-objdump -d`); whole-image bounds checks include wrapper/setup code. `blood_auto` emits 0 inner kernel bounds checks and 3 one-time entry `requires` precondition trap calls across the 10 kernels, bounding slice lengths via `requires len <= 0xFFFF_FFFF` with `u32` loop counters to avoid RV32 64-bit induction overhead cleanly. Static `.dram0.bss` reflects C++/Rust placing benchmark arrays statically while Blood allocates each workload's working buffers on the stack; all variants share the same linker-reserved `.dram0.heap` (8 KB) + `.dram0.arena` (8 KB) pool.

| Variant | `.flash.text` | `.iram1.text` | Total Code | `.flash.rodata` (+appdesc) | `.dram0.bss` | Kernel Bounds | Kernel Requires | Total Bounds | Max Run Jitter (cyc) | ELF SHA-256 (short) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `blood_auto` | 2,288 B | 10,340 B | 12,628 B | 752 B | 0 B | 0 | 3 | 7 | 32 | `cb4ae6b8b5e6` |
| `blood_flash` | 11,044 B | 1,316 B | 12,360 B | 752 B | 0 B | 0 | 3 | 7 | 0 | `c02d4489bdbd` |
| `blood_oz` | 9,220 B | 912 B | 10,132 B | 752 B | 0 B | 0 | 3 | 9 | 132 | `9476925589ef` |
| `rust_o3` | 10,604 B | 1,324 B | 11,928 B | 1,792 B | 13,504 B | 3 | 0 | 3 | 5,284 | `ba4ed443ac09` |
| `rust_oz` | 6,748 B | 868 B | 7,616 B | 896 B | 13,504 B | 3 | 0 | 3 | 0 | `47ff1989d317` |
| `rust_opt_o3` | 9,692 B | 1,324 B | 11,016 B | 1,808 B | 13,504 B | 0 | 0 | 0 | 3,444 | `20f99469ccae` |
| `rust_opt_iram` | 3,536 B | 7,844 B | 11,380 B | 1,808 B | 13,504 B | 0 | 0 | 0 | 0 | `837de26846fd` |
| `cpp_o3` | 10,196 B | 1,136 B | 11,332 B | 1,648 B | 13,504 B | 0 | 0 | 0 | 0 | `f6fca1d8c216` |
| `cpp_oz` | 6,108 B | 856 B | 6,964 B | 880 B | 13,504 B | 0 | 0 | 0 | 0 | `2985b4a56312` |
| `cpp_o3_iram` | 4,080 B | 7,728 B | 11,808 B | 1,648 B | 13,504 B | 0 | 0 | 0 | 0 | `5e7dd5b37be9` |
| `cpp_o3_restrict_iram` | 4,196 B | 7,648 B | 11,844 B | 1,648 B | 13,504 B | 0 | 0 | 0 | 0 | `392bb285d28e` |

---

## 4. Reproducing These Results

```sh
# 1. Build all 11 firmware variants (Blood, Safe Rust, C++20)
bash bench/blood_bench/build.sh
bash bench/rust_bench/build.sh
bash bench/cpp_bench/build.sh

# 2. Flash and measure all 11 variants on physical ESP32-C6 silicon
python3 bench/run_benchmarks.py --port /dev/serial/by-id/<YOUR-ESP32-C6-PORT> --runs 3

# 3. Regenerate this report and HTML/SVG/PNG chart directly from JSON
python3 bench/generate_report.py
```
