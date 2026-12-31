# Upstream Blood compiler patches

Two patches against [`anomalyco/blood`](https://github.com/anomalyco/blood) (`dev` @ `1e05ab6258cac855380ffc7f9d82e50a4030312d`), verified with LLVM 23.1.8 (`riscv32` backend). Both apply cleanly with `git apply --check` on a fresh checkout at `1e05ab62`; both need rebasing for `v0.0.28` (`c3b7430d`) due to upstream target-profile refactors (`0001`) and a hunk conflict in `compiler/llvm/ffi/trampoline_emit.blood` (`0002`).

[`0001-riscv32-baremetal-targets.patch`](./0001-riscv32-baremetal-targets.patch) (30 files, +311/-74) adds `TargetArch.RiscV32`, `TargetOsKind.BareMetal`, `ParsedEnv.Elf`, `CAbi.RiscVIlp32`, and `TargetRuntime.EmbeddedFreestanding`, along with `esp32c3` (`riscv32imc`), `esp32c6` (`riscv32imac`), and `esp32p4` (`riscv32imafc`) target profiles. It separates canonical Blood triples from normalized `riscv32-unknown-none-elf` LLVM triples and default ISA features, sets the RV32 data layout (`e-m:e-p:32:32-i64:64-n32-S128`), registers `LlvmArch.RISCV` in `libllvm/load.blood`, implements Clang-23-matched `riscv_ilp32_agg` lowering, gates volatile widths to `U8`/`U16`/`U32`, and updates target test tables.

[`0002-embedded-freestanding-rt-and-align.patch`](./0002-embedded-freestanding-rt-and-align.patch) (7 files, +550/-13) adds `loop_align_for` (`align 2` on embedded RV32, keeping `align 64` elsewhere), extends compact trap sites to all freestanding targets, introduces `compiler/llvm/runtime/embedded.blood` (~124 B static RAM, 16B-aligned `aligned_alloc`/`free`, `@__blood_arena_drops`, traps forwarded to `@__blood_embedded_trap`), and adds `compiler/llvm/llvm_riscv32_tests.blood` covering live `llc -O2 -filetype=obj` lowering without `-mtriple`/`-mattr` overrides.

Out of scope for this series: removing `thread_local` / `@llvm.threadlocal.address.p0` across the 19 shard emitters for single-core MCUs without `.tdata`/`.tbss` startup, and full `ld.lld` + linker script + `esptool` driver integration.

## Applying

```sh
git clone --depth 1 --branch dev https://github.com/anomalyco/blood.git blood-upstream
cd blood-upstream
git am /path/to/blood-esp/compiler/upstream_patches/0001-riscv32-baremetal-targets.patch
git am /path/to/blood-esp/compiler/upstream_patches/0002-embedded-freestanding-rt-and-align.patch
```

## Verification

Run inside the patched checkout at `1e05ab62`. All 36 tests pass:

```text
$ blood check compiler/emit/libllvm.blood && blood check compiler/llvm/runtime/embedded.blood
ok: check
ok: check

$ blood test compiler/codegen/target_spec_tests.blood
ok listed=0 picked=3 executed=3 passed=3 failed=0 skipped=0 refused=0

$ blood test compiler/llvm/target_profile_tests.blood
ok listed=0 picked=7 executed=7 passed=7 failed=0 skipped=0 refused=0

$ blood test compiler/drive_core/target_tests.blood
ok listed=0 picked=14 executed=14 passed=14 failed=0 skipped=0 refused=0

$ blood test compiler/llvm/volatile_tests.blood
ok listed=0 picked=8 executed=7 passed=8 failed=0 skipped=0 refused=0 cached=1

$ blood test compiler/llvm/llvm_riscv32_tests.blood
ok listed=0 picked=4 executed=4 passed=4 failed=0 skipped=0 refused=0
```

Companion design notes are in [`docs/upstream-rfcs/`](../../docs/upstream-rfcs/): [001-riscv32-target-profile.md](../../docs/upstream-rfcs/001-riscv32-target-profile.md), [002-embedded-freestanding-rt.md](../../docs/upstream-rfcs/002-embedded-freestanding-rt.md), [003-volatile-mmio-and-sections.md](../../docs/upstream-rfcs/003-volatile-mmio-and-sections.md), and [004-compact-32bit-and-iram-tiering.md](../../docs/upstream-rfcs/004-compact-32bit-and-iram-tiering.md).
