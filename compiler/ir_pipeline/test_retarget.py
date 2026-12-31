#!/usr/bin/env python3
"""Unit tests for the blood-esp RV32IMAC IR retargeting and Hot-IRAM/Cold-Flash optimizer."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import retarget_rv32 as r


SAMPLE_BLOOD_SHARD = '''source_filename = "blood"
target datalayout = "e-m:e-p:32:32-p10:8:8-p20:8:8-i64:64-i128:128-n32:64-S128-ni:1:10:20"
target triple = "wasm32-unknown-unknown"
@__blood_buf_empty = external hidden global [8 x i8], align 64
@__blood_heap_allocs = external hidden thread_local global i64, align 8
@.str.tl = private unnamed_addr constant [13 x i8] c"thread_local ", align 1

declare void @esp_uart_putc(i8)
declare i32 @llvm.wasm.memory.size.i32(i32)

define internal fastcc noundef i32 @blood$demo_demo.hot_kernel$abc(ptr noalias readonly nocapture %p, i64 %n) inlinehint align 64 #0 {
entry:
  br label %bb_1
bb_1:
  %c = icmp ult i64 0, %n
  br i1 %c, label %bb_2, label %bb_3
bb_2:
  br label %bb_1
bb_3:
  ret i32 42
}

define internal fastcc i32 @blood$demo_demo.byval_helper$111(ptr byval(i64) align 8 %arg) align 64 #0 {
entry:
  ret i32 1
}

define hidden fastcc noundef i8 @blood$iram_hot_cold_iram_hot_cold.main$def() inlinehint align 64 #0 {
entry:
  %tls = call ptr @llvm.threadlocal.address.p0(ptr noundef nonnull @__blood_heap_allocs)
  call void @esp_uart_putc(i8 65)
  ret i8 0
}

$__blood_drop_t_Str_123 = comdat any

define weak_odr hidden void @__blood_drop_t_Str_123(ptr nonnull nocapture %p) alwaysinline #0 comdat {
entry:
  ret void
}

attributes #0 = { nounwind "frame-pointer"="non-leaf" "target-cpu"="generic" "target-features"="+simd128" }
'''


def test_retarget_hot_cold_and_grammar() -> None:
    hot: list[str] = []
    cold: list[str] = []
    out, btraps, otraps = r.retarget_blood_shard(
        SAMPLE_BLOOD_SHARD,
        is_user_shard=True,
        tiering="auto",
        iram_patterns=[],
        flash_patterns=[],
        noinline_patterns=[],
        hot_funcs=hot,
        cold_funcs=cold,
        target_features="+32bit,+a,+c,+i,+m,+zicsr",
    )
    assert btraps == 0 and otraps == 0
    assert 'target triple = "riscv32-unknown-none-elf"' in out
    assert 'target datalayout = "e-m:e-p:32:32-i64:64-n32-S128"' in out
    assert '"frame-pointer"="none"' in out
    assert '"target-cpu"="generic-rv32"' in out
    assert '"tune-cpu"="sifive-e31"' in out
    assert '"target-features"="+32bit,+a,+c,+i,+m,+zicsr"' in out
    # Global thread_local removed, BUT string constant containing "thread_local " preserved intact!
    assert '@__blood_heap_allocs = external hidden global i64, align 8' in out
    assert 'c"thread_local "' in out
    assert '@__blood_buf_empty = external hidden global [8 x i8], align 64' in out
    assert "getelementptr i8, ptr @__blood_heap_allocs, i32 0" in out
    # Balanced-paren parameter attribute `byval(i64) align 8` preserved intact!
    assert 'define internal fastcc i32 @blood$demo_demo.byval_helper$111(ptr byval(i64) align 8 %arg) ' in out
    assert out.count("align 8") == 2  # global + byval param only (not duplicated in header)
    # Hot loop placed in IRAM with noinline cross-tier protection and compact align 4
    assert 'blood$demo_demo.hot_kernel$abc' in hot
    assert 'noinline #0 section ".iram1.text" align 4 {' in out
    # Namespace `iram_hot_cold` MUST NOT misclassify `main` as IRAM hot!
    assert 'blood$iram_hot_cold_iram_hot_cold.main$def' in cold
    assert 'blood$iram_hot_cold_iram_hot_cold.main$def' not in hot
    assert 'optsize minsize noinline #0 section ".flash.text" align 2 {' in out
    # Comdat grammar preserved & small leaf helpers stay freely inlineable
    assert 'alwaysinline #0 section ".flash.text" comdat {' in out
    # Unused wasm intrinsic declarations stay valid for llvm-link + verify before globaldce strips dead std fns
    assert "declare i32 @llvm.wasm.memory.size.i32(i32)" in out


def test_retarget_rejects_incompatible_c_abi_and_live_wasm() -> None:
    bad_cases = [
        (
            "byval decl",
            'target triple = "wasm32-unknown-unknown"\ndeclare void @c_takes_struct(ptr byval({ i32, i32 }) align 4 %s)\n',
        ),
        (
            "named aggregate decl",
            'target triple = "wasm32-unknown-unknown"\n%Pair = type { i32, i32 }\ndeclare %Pair @take(%Pair)\n',
        ),
        (
            "vector decl",
            'target triple = "wasm32-unknown-unknown"\ndeclare <4 x i32> @vec(<4 x i32>)\n',
        ),
        (
            "exported C def byval",
            'target triple = "wasm32-unknown-unknown"\n%Pair = type { i32, i32 }\ndefine ccc void @give(ptr byval(%Pair) %val) {\nentry:\n  ret void\n}\n',
        ),
        (
            "exported C def returning named aggregate",
            'target triple = "wasm32-unknown-unknown"\n%Pair = type { i32, i32 }\ndefine dso_local %Pair @make_pair() {\nentry:\n  ret %Pair zeroinitializer\n}\n',
        ),
    ]
    for label, ir in bad_cases:
        try:
            r.retarget_blood_shard(ir, True, "auto", [], [], [], [], [])
            raise AssertionError(f"Expected RuntimeError for C ABI case: {label}")
        except RuntimeError as e:
            assert "Unsupported C FFI" in str(e), f"Unexpected error for {label}: {e}"

    # Scalar C FFI declaration and literal string containing "@llvm.wasm.test" MUST pass!
    ok_ir = '''target triple = "wasm32-unknown-unknown"
@.str.wasm = private unnamed_addr constant [17 x i8] c"@llvm.wasm.test\\0A\\00", align 1
declare noundef i32 @c_scalar(ptr noundef %p, i32 noundef %n)
define internal fastcc i32 @blood$demo_demo.print_literal$abc() #0 {
entry:
  ; comment mentioning @llvm.wasm.memory.size.i32
  %rc = call i32 @c_scalar(ptr @.str.wasm, i32 16)
  ret i32 %rc
}
attributes #0 = { nounwind }
'''
    out_ok, _, _ = r.retarget_blood_shard(ok_ir, True, "auto", [], [], [], [], [])
    assert 'c"@llvm.wasm.test\\0A\\00"' in out_ok
    assert not any(r.has_live_wasm_intrinsic_ref(l, skip_declare=False) for l in out_ok.splitlines())

    bad_wasm = '''target triple = "wasm32-unknown-unknown"
declare i32 @llvm.wasm.memory.size.i32(i32)
define i32 @f() {
entry:
  %n = call i32 @llvm.wasm.memory.size.i32(i32 0)
  ret i32 %n
}
'''
    try:
        r.retarget_blood_shard(bad_wasm, True, "auto", [], [], [], [], [])
        raise AssertionError("Expected RuntimeError for live @llvm.wasm.* call")
    except RuntimeError as e:
        assert "Unsupported @llvm.wasm.*" in str(e)


def test_hot_callee_propagation_unbounded_and_cross_shard() -> None:
    # A 6-deep hot chain spanning two separate user IR shards must promote ALL 6 helpers to IRAM.
    def make_helper(idx: int, callee: str | None) -> str:
        body = "\n".join(f"  %v{k} = add i32 %x, {k}" for k in range(65))
        call = f"  %c = call fastcc i32 @{callee}(i32 %v64)\n  ret i32 %c" if callee else "  ret i32 %v64"
        return f"define internal fastcc i32 @blood$b_b.h{idx}$1{idx}(i32 %x) #0 {{\nentry:\n{body}\n{call}\n}}\n"

    shard1 = (
        'target triple = "wasm32-unknown-unknown"\n'
        + make_helper(1, "blood$b_b.h2$12")
        + make_helper(2, "blood$b_b.h3$13")
        + make_helper(3, "blood$b_b.h4$14")
        + '''define internal fastcc i32 @blood$b_b.run_pass$22(i32 %n) #0 {
entry:
  br label %loop
loop:
  %i = phi i32 [ 0, %entry ], [ %ni, %loop ]
  %r = call fastcc i32 @blood$b_b.h1$11(i32 %i)
  %ni = add i32 %i, 1
  %c = icmp ult i32 %ni, %n
  br i1 %c, label %loop, label %exit
exit:
  ret i32 %r
}
attributes #0 = { nounwind }
'''
    )
    shard2 = (
        'target triple = "wasm32-unknown-unknown"\n'
        + make_helper(4, "blood$b_b.h5$15")
        + make_helper(5, "blood$b_b.h6$16")
        + make_helper(6, None)
        + "attributes #0 = { nounwind }\n"
    )
    cross_hot = r.compute_cross_shard_hot_set([shard1, shard2], "auto", [], [], [])
    for k in range(1, 7):
        assert f"blood$b_b.h{k}$1{k}" in cross_hot, f"Expected cross-shard promotion of h{k}"
    hot: list[str] = []
    cold: list[str] = []
    r.retarget_blood_shard(shard1, True, "auto", [], [], [], hot, cold, cross_shard_hot=cross_hot)
    r.retarget_blood_shard(shard2, True, "auto", [], [], [], hot, cold, cross_shard_hot=cross_hot)
    assert "blood$b_b.run_pass$22" in hot
    for k in range(1, 7):
        assert f"blood$b_b.h{k}$1{k}" in hot


def test_entry_extraction_matches_requested_entry() -> None:
    entry_ll = '''@.fn_1 = private constant { i32, i32 } { i32 1, i32 2 }, align 4
@.str_ext = private unnamed_addr constant [10 x i8] c"external!\\00", align 1
@ext_sym = external global i32, align 4
declare hidden fastcc void @blood$other_other.my_app.main$abc()
declare hidden fastcc noundef i8 @blood$app_app.main$def()
define i32 @main() {
entry:
  call fastcc void @blood$other_other.my_app.main$abc()
  %rc = call fastcc noundef i8 @blood$app_app.main$def()
  ret i32 0
}
'''
    sym, out = r.extract_entry_symbol_and_data(entry_ll, entry="app.main")
    assert sym == "@blood$app_app.main$def"
    assert "call fastcc noundef i8 @blood$app_app.main$def()" in out
    assert "@.fn_1 = private constant" in out
    assert 'c"external!\\00"' in out
    assert "@ext_sym" not in out

    # Ambiguity without exact match must fail cleanly
    ambig_ll = '''declare hidden fastcc void @blood$p1_sub.main$aaa()
declare hidden fastcc void @blood$p2_sub.main$bbb()
define i32 @main() {
entry:
  call fastcc void @blood$p1_sub.main$aaa()
  call fastcc void @blood$p2_sub.main$bbb()
  ret i32 0
}
'''
    try:
        r.extract_entry_symbol_and_data(ambig_ll, entry="sub.main")
        raise AssertionError("Expected RuntimeError for ambiguous entry")
    except RuntimeError as e:
        assert "Ambiguous entry" in str(e)

    try:
        r.extract_entry_symbol_and_data(entry_ll, entry="missing.main")
        raise AssertionError("Expected RuntimeError for missing entry")
    except RuntimeError as e:
        assert "not found" in str(e)


def test_flash_only_tiering() -> None:
    hot: list[str] = []
    cold: list[str] = []
    out, _, _ = r.retarget_blood_shard(
        SAMPLE_BLOOD_SHARD,
        is_user_shard=True,
        tiering="flash",
        iram_patterns=[],
        flash_patterns=[],
        noinline_patterns=[],
        hot_funcs=hot,
        cold_funcs=cold,
    )
    assert hot == []
    assert '.iram1.text' not in out


def test_lld_command_flavor_handling() -> None:
    ld_cmd = r.build_lld_cmd("/usr/bin/ld.lld", Path("esp32c6.ld"), [Path("a.o")], Path("out.elf"))
    assert "-flavor" not in ld_cmd
    assert ld_cmd[:3] == ["/usr/bin/ld.lld", "--gc-sections", "-T"]

    rust_cmd = r.build_lld_cmd("/opt/rust/bin/rust-lld", Path("esp32c6.ld"), [Path("a.o")], Path("out.elf"))
    assert rust_cmd[:4] == ["/opt/rust/bin/rust-lld", "-flavor", "gnu", "--gc-sections"]


def test_retargeted_ir_passes_llvm_verify() -> None:
    out, _, _ = r.retarget_blood_shard(
        SAMPLE_BLOOD_SHARD,
        is_user_shard=True,
        tiering="auto",
        iram_patterns=[],
        flash_patterns=[],
        noinline_patterns=[],
        hot_funcs=[],
        cold_funcs=[],
        target_features="+32bit,+a,+c,+i,+m,+zicsr",
    )
    # Add missing declaration for @llvm.threadlocal.address or strip isn't needed since call was lowered
    with tempfile.NamedTemporaryFile("w", suffix=".ll", delete=False) as tf:
        tf.write(out)
        p = Path(tf.name)
    try:
        res = subprocess.run(["opt", "-passes=verify", "-disable-output", str(p)], capture_output=True, text=True)
        assert res.returncode == 0, f"LLVM verify failed:\n{res.stderr}\nIR:\n{out}"
    finally:
        p.unlink(missing_ok=True)


def test_nested_scoped_arena_and_wasm_string_end_to_end() -> None:
    """Compile a real Blood package using nested `provide { std.mem.Arena }` and `@llvm.wasm.test` string to ELF/BIN."""
    repo_root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix="blood_esp_arena_test_") as tmp:
        pkg = Path(tmp) / "pkg"
        out_dir = Path(tmp) / "out"
        pkg.mkdir()
        (pkg / "package.blood").write_text(
            'Package {\n    name: "arena_smoke"\n    version: "0.1.0"\n    entry: "arena_smoke.main"\n    caps: []\n    ffi: Ffi { symbols: ["esp_*"] }\n}\n'
        )
        (pkg / "main.blood").write_text(
            '''namespace arena_smoke

extern service Esp {
    fn putc(ch: u8) -> () = "esp_uart_putc"
}

priv fn write_s(s: str) needs { Esp } {
    for i in 0..s.len() {
        Esp.putc(s.byte(i))
    }
}

pub fn main() -> u8 {
    provide { arena_smoke.Esp } {
        write_s("@llvm.wasm.test\\n")
        provide { std.mem.Arena } {
            let xs = std.slice.new<u8>(32, 7)
            let inner: u8 = provide { std.mem.Arena } {
                let ys = std.slice.new<u8>(16, 3)
                ys[0]
            }
            xs[0] + inner
        }
    }
}
'''
        )
        stats = r.build_blood_esp32c6(
            pkg_dir=pkg,
            entry="arena_smoke.main",
            out_dir=out_dir,
            name="arena_smoke",
            tiering="auto",
            opt_level="O3",
        )
        assert Path(stats.elf_path).exists() and Path(stats.bin_path).exists()
        assert stats.sections.get(".dram0.arena", 0) == 8192
        assert stats.sections.get(".dram0.heap", 0) == 8192
        # Verify unused 64-bit division helpers were garbage-collected out of the ELF!
        nm = subprocess.check_output(["llvm-objdump", "-t", stats.elf_path], text=True)
        for div_sym in ("__udivdi3", "__umoddi3", "__divdi3", "__moddi3"):
            assert div_sym not in nm, f"Unused {div_sym} should be GC'd from {stats.elf_path}"
        # Verify esp_on_cpu_trap has zero Flash (.rodata / 0x4200xxxx) references!
        trap_asm = subprocess.check_output(
            ["llvm-objdump", "-d", "--disassemble-symbols=esp_on_cpu_trap", stats.elf_path],
            text=True,
        )
        assert "4200" not in trap_asm and "4201" not in trap_asm, f"esp_on_cpu_trap referenced Flash:\n{trap_asm}"

        # Verify .stack_sizes metadata is emitted and non-empty (0 B Flash/SRAM overhead)
        ss_out = subprocess.check_output(["llvm-readelf", "--stack-sizes", stats.elf_path], text=True)
        assert "esp_app_main" in ss_out, f"Expected .stack_sizes metadata in {stats.elf_path}:\n{ss_out}"

        # Also compile and execute host runtime unit tests
        rt_test = repo_root / "compiler" / "rt" / "test_rt_host.c"
        rt_bin = Path(tmp) / "test_rt_host"
        subprocess.run(
            ["clang", "-O2", "-Wall", "-Wextra", f"-I{repo_root / 'compiler' / 'rt'}", str(rt_test), "-o", str(rt_bin)],
            check=True,
        )
        subprocess.run([str(rt_bin)], check=True)


def test_c_escape_bytes() -> None:
    assert r.c_escape_bytes("BLOOD-ESP") == "BLOOD-ESP"
    assert r.c_escape_bytes('a"b\\c') == 'a\\"b\\\\c'
    assert r.c_escape_bytes("x\ny\r\t\x00z") == "x\\012y\\015\\011\\000z"

    # Non-ASCII UTF-8 followed by hex digits (e.g. `über`, `caféa`, `🔥07`) MUST compile
    # identically in Clang without `hex escape sequence out of range`!
    tricky = 'A"B\\C\nüber07caféa🔥'
    escaped = r.c_escape_bytes(tricky)
    assert '"' not in escaped.replace('\\"', "")
    assert all(0x20 <= ord(ch) <= 0x7E for ch in escaped)

    with tempfile.TemporaryDirectory(prefix="blood_esp_cesc_") as tmp:
        d = Path(tmp)
        (d / "creds.h").write_text(f'#define FROM_H "{escaped}"\n', encoding="utf-8")
        (d / "check.c").write_text(
            """
#include <stdio.h>
#include <string.h>
int main(void) {
    const unsigned char a[] = FROM_D;
    const unsigned char b[] = FROM_H;
    if (sizeof(a) != sizeof(b) || memcmp(a, b, sizeof(a)) != 0) return 1;
    for (size_t i = 0; i + 1 < sizeof(a); ++i) printf("%02x", a[i]);
    return 0;
}
""",
            encoding="utf-8",
        )
        subprocess.run(
            [
                "clang",
                "-Wall",
                "-Werror",
                f'-DFROM_D="{escaped}"',
                "-include",
                str(d / "creds.h"),
                str(d / "check.c"),
                "-o",
                str(d / "check"),
            ],
            check=True,
        )
        got_hex = subprocess.check_output([str(d / "check")], text=True)
        assert got_hex == tricky.encode("utf-8").hex()

        # Verify _write_wifi_creds_header creates 0600 header with BLOOD_WIFI_* macros
        creds_h = r._write_wifi_creds_header(d, 'My"Net', 'p@ss\\word"über')
        try:
            mode = os.stat(creds_h).st_mode & 0o777
            assert mode == 0o600, f"Expected 0600 permissions on wifi_creds.h, got {oct(mode)}"
            txt = creds_h.read_text(encoding="utf-8")
            assert "#define BLOOD_WIFI_STA_MODE 1" in txt
            assert '#define BLOOD_WIFI_STA_SSID "My\\"Net"' in txt
            assert '#define BLOOD_WIFI_STA_PASS "p@ss\\\\word\\"\\303\\274ber"' in txt
        finally:
            creds_h.unlink(missing_ok=True)

        # Reject --sta-pass-file without --sta-ssid
        try:
            r.build_blood_esp32c6(
                pkg_dir=Path("."),
                entry="x.main",
                out_dir=d / "out",
                name="test",
                wifi=True,
                sta_pass_file=d / "pass.txt",
            )
            raise AssertionError("Expected ValueError for sta_pass_file without sta_ssid")
        except ValueError as e:
            assert "sta-ssid" in str(e)


def test_resolve_wifi_blobs_dir() -> None:
    assert len(r.WIFI_ROM_SCRIPTS) == 11
    assert len(r.WIFI_BLOBS) == 12

    old_env = os.environ.get("BLOOD_ESP_WIFI_BLOBS")
    try:
        os.environ.pop("BLOOD_ESP_WIFI_BLOBS", None)
        with tempfile.TemporaryDirectory(prefix="blood_esp_blobs_") as tmp:
            root = Path(tmp)
            # Missing default dir raises helpful FileNotFoundError mentioning fetch_blobs.py
            try:
                r.resolve_wifi_blobs_dir(root, None)
                raise AssertionError("Expected FileNotFoundError for missing blobs dir")
            except FileNotFoundError as e:
                assert "python3 compiler/wifi_rt/fetch_blobs.py" in str(e)

            # Partial dir (11 of 12 blobs) names missing blob and instructs fetch_blobs.py
            partial = root / "partial"
            partial.mkdir()
            for blob in r.WIFI_BLOBS[:-1]:
                (partial / blob).write_bytes(b"!<arch>\n")
            try:
                r.resolve_wifi_blobs_dir(root, partial)
                raise AssertionError("Expected FileNotFoundError for partial blobs dir")
            except FileNotFoundError as e:
                msg = str(e)
                assert r.WIFI_BLOBS[-1] in msg
                assert "python3 compiler/wifi_rt/fetch_blobs.py" in msg

            # Complete explicit dir succeeds
            (partial / r.WIFI_BLOBS[-1]).write_bytes(b"!<arch>\n")
            assert r.resolve_wifi_blobs_dir(root, partial) == partial.resolve()

            # Complete BLOOD_ESP_WIFI_BLOBS env var succeeds
            os.environ["BLOOD_ESP_WIFI_BLOBS"] = str(partial)
            assert r.resolve_wifi_blobs_dir(root, None) == partial.resolve()

            # Default repo_root / compiler / wifi_rt / blobs succeeds when env var unset
            os.environ.pop("BLOOD_ESP_WIFI_BLOBS", None)
            default_dir = root / "compiler" / "wifi_rt" / "blobs"
            default_dir.mkdir(parents=True)
            for blob in r.WIFI_BLOBS:
                (default_dir / blob).write_bytes(b"!<arch>\n")
            assert r.resolve_wifi_blobs_dir(root, None) == default_dir.resolve()
    finally:
        if old_env is None:
            os.environ.pop("BLOOD_ESP_WIFI_BLOBS", None)
        else:
            os.environ["BLOOD_ESP_WIFI_BLOBS"] = old_env


def test_wifi_stack_kb_validation_and_lld_cmd() -> None:
    assert r.validate_wifi_stack_kb(16) == 16
    assert r.validate_wifi_stack_kb(64) == 64
    assert r.validate_wifi_stack_kb(256) == 256

    for bad in (-1, 0, 8, 15, 257, 512, True, False):
        try:
            r.validate_wifi_stack_kb(bad)  # type: ignore[arg-type]
            raise AssertionError(f"Expected ValueError for wifi_stack_kb={bad!r}")
        except ValueError:
            pass

    # build_blood_esp32c6 must reject out-of-range wifi_stack_kb immediately
    for bad in (15, 257):
        try:
            r.build_blood_esp32c6(
                pkg_dir=Path("."),
                entry="x.main",
                out_dir=Path("/tmp/unused"),
                name="test",
                wifi=True,
                wifi_stack_kb=bad,
            )
            raise AssertionError(f"Expected ValueError from build_blood_esp32c6 for wifi_stack_kb={bad}")
        except ValueError:
            pass

    rom_paths = [Path("rom") / s for s in r.WIFI_ROM_SCRIPTS]
    group = [Path("app.o"), Path("wifi_osi.o"), Path("wifi_phy_c6.o"), Path("flash_store.o")] + [
        Path("blobs") / b for b in r.WIFI_BLOBS
    ]
    cmd_ld = r.build_wifi_lld_cmd(
        "/usr/bin/ld.lld",
        Path("esp32c6_wifi.ld"),
        rom_paths,
        Path("start_wifi.o"),
        group,
        Path("out.elf"),
        wifi_stack_kb=148,
    )
    assert "-flavor" not in cmd_ld
    assert "--defsym=_wifi_main_stack_size=151552" in cmd_ld
    assert "--start-group" in cmd_ld and "--end-group" in cmd_ld
    for rom_s in r.WIFI_ROM_SCRIPTS:
        assert f"rom/{rom_s}" in cmd_ld

    cmd_rust = r.build_wifi_lld_cmd(
        "/opt/rust/bin/rust-lld",
        Path("esp32c6_wifi.ld"),
        rom_paths,
        Path("start_wifi.o"),
        group,
        Path("out.elf"),
        wifi_stack_kb=64,
    )
    assert cmd_rust[:4] == ["/opt/rust/bin/rust-lld", "-flavor", "gnu", "--gc-sections"]
    assert "--defsym=_wifi_main_stack_size=65536" in cmd_rust


def test_alwaysinline_promotion_regex_safety() -> None:
    sample_ir = '''target datalayout = "e-m:e-p:32:32-i64:64-n32-S128"
target triple = "riscv32-unknown-none-elf"

define internal fastcc i32 @blood$pkg_pkg.hot_hash2d$aaa(i32 %x) noinline #0 section ".iram1.text" align 4 {
entry:
  ret i32 %x
}

define internal fastcc i32 @blood$pkg_pkg.foo.bar$bbb(i32 %x) optsize minsize noinline #0 section ".flash.text" align 2 {
entry:
  ret i32 %x
}

define internal fastcc i32 @blood$pkg_pkg.fooXbar$ccc(i32 %x) noinline #0 section ".iram1.text" align 4 {
entry:
  ret i32 %x
}

define internal fastcc i32 @blood$pkg_pkg.unrelated$ddd(ptr %hot_hash2d) noinline #0 section ".iram1.text" align 4 {
entry:
  ret i32 0
}

define dso_local i32 @c_hot_hash2d(i32 %x) noinline #0 section ".iram1.text" align 4 {
entry:
  ret i32 %x
}

define internal fastcc i32 @blood$pkg_pkg.optnone_hot_hash2d$eee(i32 %x) optnone noinline #0 section ".flash.text" {
entry:
  ret i32 %x
}

attributes #0 = { nounwind }
'''
    # Includes regex metacharacters (`.`, `[`, `.*`, `+`, `$`) and an empty string!
    promoted = r.promote_alwaysinline_functions(
        sample_ir,
        ["hot_hash2d", "foo.bar", "[unclosed", ".*", "", "x+y$"],
    )
    # Exact @blood$ matches promoted from noinline -> alwaysinline
    assert 'define internal fastcc i32 @blood$pkg_pkg.hot_hash2d$aaa(i32 %x) alwaysinline #0 section ".iram1.text" align 4 {' in promoted
    assert 'define internal fastcc i32 @blood$pkg_pkg.foo.bar$bbb(i32 %x) optsize minsize alwaysinline #0 section ".flash.text" align 2 {' in promoted
    # Regex `.` in `foo.bar` and `.*` MUST NOT act as regex wildcards!
    assert 'define internal fastcc i32 @blood$pkg_pkg.fooXbar$ccc(i32 %x) noinline #0 section ".iram1.text" align 4 {' in promoted
    # Parameter name `%hot_hash2d` MUST NOT trigger promotion on `@blood$pkg_pkg.unrelated$ddd`!
    assert 'define internal fastcc i32 @blood$pkg_pkg.unrelated$ddd(ptr %hot_hash2d) noinline #0 section ".iram1.text" align 4 {' in promoted
    # Non-@blood$ symbol MUST NOT be promoted!
    assert 'define dso_local i32 @c_hot_hash2d(i32 %x) noinline #0 section ".iram1.text" align 4 {' in promoted
    # `optnone noinline` MUST stay untouched for LLVM verifier soundness!
    assert 'define internal fastcc i32 @blood$pkg_pkg.optnone_hot_hash2d$eee(i32 %x) optnone noinline #0 section ".flash.text" {' in promoted

    # Promoted IR must pass LLVM's verifier cleanly
    with tempfile.NamedTemporaryFile("w", suffix=".ll", delete=False) as tf:
        tf.write(promoted)
        p = Path(tf.name)
    try:
        res = subprocess.run(["opt", "-passes=verify", "-disable-output", str(p)], capture_output=True, text=True)
        assert res.returncode == 0, f"LLVM verify failed on promoted IR:\n{res.stderr}\nIR:\n{promoted}"
    finally:
        p.unlink(missing_ok=True)


if __name__ == "__main__":
    test_retarget_hot_cold_and_grammar()
    test_retarget_rejects_incompatible_c_abi_and_live_wasm()
    test_hot_callee_propagation_unbounded_and_cross_shard()
    test_entry_extraction_matches_requested_entry()
    test_flash_only_tiering()
    test_lld_command_flavor_handling()
    test_retargeted_ir_passes_llvm_verify()
    test_c_escape_bytes()
    test_resolve_wifi_blobs_dir()
    test_wifi_stack_kb_validation_and_lld_cmd()
    test_alwaysinline_promotion_regex_safety()
    test_nested_scoped_arena_and_wasm_string_end_to_end()
    print("OK: all retarget_rv32 + runtime integration tests passed")
