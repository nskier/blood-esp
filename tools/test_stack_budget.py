#!/usr/bin/env python3
"""Unit & regression tests for tools/check_stack_budget.py and .stack_sizes emission."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "ir_pipeline"))
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_stack_budget import analyze_elf, evaluate_budget, run_stack_check  # noqa: E402
from retarget_rv32 import find_rust_lld  # noqa: E402

CLANG_RV32 = [
    "clang",
    "--target=riscv32-unknown-none-elf",
    "-march=rv32imac",
    "-mabi=ilp32",
    "-ffreestanding",
    "-fno-builtin",
    "-O2",
    "-ffunction-sections",
    "-fdata-sections",
]


def _build_synthetic_elf(tmp: Path) -> Path:
    tu_a = tmp / "a.c"
    tu_b = tmp / "b.c"
    tu_blob = tmp / "blob.c"
    start_s = tmp / "start.S"

    tu_a.write_text(
        """
#include <stdint.h>
extern uint32_t blob_fn(uint32_t x);
extern uint32_t call_b(uint32_t x);
extern uint32_t cyc_a(uint32_t x);

__attribute__((noinline))
static uint32_t dup_helper(uint32_t x) {
    uint8_t buf[45008];
    __asm__ volatile("" :: "r"(buf) : "memory");
    buf[0] = (uint8_t)x;
    buf[45007] = (uint8_t)(x >> 1);
    __asm__ volatile("" :: "r"(buf) : "memory");
    return buf[0] + buf[45007];
}

__attribute__((noinline))
uint32_t unused_dead_huge(uint32_t x) {
    volatile uint8_t dead[60000];
    dead[0] = (uint8_t)x;
    return dead[0];
}

__attribute__((noinline))
uint32_t cyc_b(uint32_t x) {
    volatile uint8_t b[96];
    b[0] = (uint8_t)x;
    if (x > 1) return cyc_a(x - 1) + b[0];
    return b[0];
}

__attribute__((noinline))
uint32_t cyc_a(uint32_t x) {
    volatile uint8_t a[64];
    a[0] = (uint8_t)x;
    if (x > 0) return cyc_b(x - 1) + a[0];
    return a[0];
}

typedef uint32_t (*fn_t)(uint32_t);
volatile fn_t g_cb = 0;

__attribute__((noinline))
uint32_t esp_app_main(void) {
    uint32_t v = dup_helper(7) + call_b(3) + blob_fn(5) + cyc_a(2);
    fn_t cb = g_cb;
    if (cb) v += cb(v);
    return v;
}
""",
        encoding="utf-8",
    )

    tu_b.write_text(
        """
#include <stdint.h>

__attribute__((noinline))
static uint32_t dup_helper(uint32_t x) {
    uint8_t buf[1024];
    __asm__ volatile("" :: "r"(buf) : "memory");
    buf[0] = (uint8_t)x;
    buf[1023] = (uint8_t)(x + 1);
    __asm__ volatile("" :: "r"(buf) : "memory");
    return buf[0] + buf[1023];
}

__attribute__((noinline))
uint32_t call_b(uint32_t x) {
    return dup_helper(x) + 1;
}
""",
        encoding="utf-8",
    )

    # Compiled WITHOUT -fstack-size-section to simulate a vendor blob.
    tu_blob.write_text(
        """
#include <stdint.h>
__attribute__((noinline))
uint32_t blob_fn(uint32_t x) {
    volatile uint8_t tmp[128];
    tmp[0] = (uint8_t)x;
    return tmp[0] + 42;
}
""",
        encoding="utf-8",
    )

    start_s.write_text(
        """
    .section .iram1.entry, "ax", @progbits
    .global _start
    .type _start, @function
_start:
    la sp, _stack_top
    call esp_app_main
1:  j 1b
    .size _start, . - _start
""",
        encoding="utf-8",
    )

    a_o, b_o, blob_o, s_o = tmp / "a.o", tmp / "b.o", tmp / "blob.o", tmp / "start.o"
    elf = tmp / "synth.elf"

    subprocess.run(CLANG_RV32 + ["-fstack-size-section", "-c", str(tu_a), "-o", str(a_o)], check=True)
    subprocess.run(CLANG_RV32 + ["-fstack-size-section", "-c", str(tu_b), "-o", str(b_o)], check=True)
    subprocess.run(CLANG_RV32 + ["-c", str(tu_blob), "-o", str(blob_o)], check=True)
    subprocess.run(CLANG_RV32 + ["-c", str(start_s), "-o", str(s_o)], check=True)

    ld_script = REPO_ROOT / "compiler" / "rt" / "esp32c6.ld"
    subprocess.run(
        [
            find_rust_lld(),
            "-flavor",
            "gnu",
            "-T",
            str(ld_script),
            "--gc-sections",
            "-o",
            str(elf),
            str(s_o),
            str(a_o),
            str(b_o),
            str(blob_o),
        ],
        check=True,
    )
    return elf


def test_synthetic_stack_sizes_and_edge_cases() -> None:
    with tempfile.TemporaryDirectory(prefix="test_stack_budget_") as td:
        elf = _build_synthetic_elf(Path(td))
        rep = analyze_elf(elf, root_name="_start", top_n=20)

        # 1. Dead 60 KB function must be GC'd out of .stack_sizes
        frame_names = {f["name"] for f in rep["largest_frames"]}
        assert "unused_dead_huge" not in frame_names, f"GC'd function leaked into .stack_sizes: {frame_names}"

        # 2. Both duplicate static `dup_helper` functions survive distinctly (addr-keyed, >2 KiB ULEB128)
        dup_sizes = sorted(f["frame_bytes"] for f in rep["largest_frames"] if f["name"] == "dup_helper")
        assert len(dup_sizes) == 2, f"Expected 2 distinct dup_helper entries, got {dup_sizes}"
        assert dup_sizes[0] >= 1024 and dup_sizes[1] >= 45008, f"Unexpected dup_helper frame sizes: {dup_sizes}"

        # 3. Missing-meta blob, indirect call, and mutual recursion cycle must all be reported
        assert "blob_fn" in rep["unknown_frame_funcs"], f"Missing-meta blob_fn not flagged: {rep['unknown_frame_funcs']}"
        assert rep["indirect_calls_count"] >= 1, f"Expected indirect call count >= 1, got {rep['indirect_calls_count']}"
        assert rep["cycles_count"] >= 1, f"Expected cycle count >= 1, got {rep['cyclic_sccs']}"
        assert rep["completeness"] == "INCOMPLETE_LOWER_BOUND", rep["completeness"]

        # 4. Budget evaluation pass & fail semantics
        ok, fails = evaluate_budget(
            rep,
            {
                "max_peak_bytes": rep["estimated_peak_bytes"] + 1024,
                "max_func_frame_bytes": rep["max_frame_bytes"] + 64,
                "check_linker_stack": True,
                "isr_overlay_bytes": 256,
            },
        )
        assert ok and not fails, f"Expected budget pass, got {fails}"

        ok2, fails2 = evaluate_budget(
            rep,
            {
                "max_peak_bytes": 4096,
                "max_func_frame_bytes": 4096,
                "max_indirect_calls": 0,
                "max_cycles": 0,
                "max_unknown_frame_funcs": 0,
            },
        )
        assert not ok2 and len(fails2) == 5, f"Expected 5 budget failures, got {fails2}"

        # 5. CLI JSON exit codes
        with contextlib.redirect_stdout(io.StringIO()):
            rc_pass = run_stack_check(elf, max_peak=rep["estimated_peak_bytes"] + 256, as_json=True)
            rc_fail = run_stack_check(elf, max_peak=1024, as_json=True)
        assert rc_pass == 0 and rc_fail == 1


def test_blood_net_constructor_stack_regression() -> None:
    """Regression guard: NetStack.new must NOT regress back to a 41+ KB %sret shadow copy."""
    env = os.environ.copy()
    blood_bin = Path.home() / ".blood" / "bin"
    if blood_bin.is_dir():
        env["PATH"] = f"{blood_bin}:{env.get('PATH', '')}"

    with tempfile.TemporaryDirectory(prefix="test_netstack_reg_") as td:
        tmp = Path(td)
        shutil.copytree(REPO_ROOT / "net" / "blood_net", tmp / "blood_net")
        pkg_dir = tmp / "net_smoke_pkg"
        pkg_dir.mkdir()
        (tmp / "workspace.blood").write_text(
            'Workspace {\n    toolchain: "0.0.30"\n    members: [\n        "blood_net"\n        "net_smoke_pkg"\n    ]\n}\n',
            encoding="utf-8",
        )
        (pkg_dir / "package.blood").write_text(
            """Package {
    name: "net_smoke_pkg"
    version: "0.1.0"
    entry: "net_smoke_pkg.main"
    caps: []
    deps: [
        Dep { name: "blood_net", source: .Path { path: "../blood_net" } }
    ]
}
""",
            encoding="utf-8",
        )
        (pkg_dir / "main.blood").write_text(
            """namespace net_smoke_pkg

pub fn main() -> u8 {
    blood_net.ir_smoke()
}
""",
            encoding="utf-8",
        )
        out_dir = tmp / "out"
        subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "tools" / "blood-esp"),
                "build",
                str(tmp),
                "net_smoke_pkg.main",
                "-o",
                str(out_dir),
                "--name",
                "net_smoke",
            ],
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        elf = out_dir / "net_smoke.elf"
        rep = analyze_elf(elf, root_name="_start", top_n=20)
        net_new = [f for f in rep["largest_frames"] if "NetStack.new" in f["name"]]
        assert net_new, f"NetStack.new missing from .stack_sizes: {rep['largest_frames']}"
        frame = net_new[0]["frame_bytes"]
        assert frame <= 2048, (
            f"NetStack.new stack frame regressed to {frame} B (expected <= 2048 B; "
            f"check @inline on TcpConn.empty / ArpTable.new / DhcpServer.new)"
        )
        # Total peak for net_smoke_pkg.main -> blood_net.ir_smoke must stay well below 64 KiB
        assert rep["estimated_peak_bytes"] <= 57344, (
            f"blood_net.ir_smoke estimated peak regressed to {rep['estimated_peak_bytes']} B"
        )
        print(
            f"OK: NetStack.new frame={frame} B, blood_net.ir_smoke peak={rep['estimated_peak_bytes']} B"
        )

        # Also test full wifi_echo build against stack_budgets.json when Wi-Fi blobs are available.
        blobs_candidates = [
            Path(env["BLOOD_ESP_BLOBS_DIR"]) if "BLOOD_ESP_BLOBS_DIR" in env else None,
            REPO_ROOT / "compiler" / "wifi_rt" / "blobs",
        ]
        blobs_dir = next((p for p in blobs_candidates if p and (p / "libnet80211.a").is_file()), None)
        if blobs_dir is not None:
            wifi_out = tmp / "wifi_echo"
            subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "tools" / "blood-esp"),
                    "build",
                    str(REPO_ROOT),
                    "wifi_echo.main",
                    "--wifi",
                    "--blobs-dir",
                    str(blobs_dir),
                    "-o",
                    str(wifi_out),
                    "--name",
                    "wifi_echo",
                ],
                env=env,
                check=True,
                stdout=subprocess.DEVNULL,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                rc = run_stack_check(wifi_out / "wifi_echo.elf", example="wifi_echo")
            assert rc == 0, "wifi_echo failed stack-check against tools/stack_budgets.json"
            print("OK: wifi_echo passed stack-check against tools/stack_budgets.json")


def test_budget_manifest_valid() -> None:
    manifest = json.loads((REPO_ROOT / "tools" / "stack_budgets.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    expected = {"blinky", "linear_dma_sensor", "iram_hot_cold", "blood_liquid", "wifi_echo"}
    assert expected.issubset(manifest["examples"].keys())


def main() -> int:
    test_budget_manifest_valid()
    test_synthetic_stack_sizes_and_edge_cases()
    test_blood_net_constructor_stack_regression()
    print("OK: all stack-budget regression tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
