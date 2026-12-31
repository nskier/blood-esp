#!/usr/bin/env python3
"""
blood-esp RV32IMAC LLVM IR Retargeting, Full-LTO & Hot-IRAM/Cold-Flash Optimizer

Pipeline:
  1. Runs `blood build <entry> --release --emit ir --target wasm32-unknown-unknown`
     -> Runs Blood's full frontend: typechecker, ownership, linear types, static
        effect monomorphization, @budget verification, and BIR static proof elision.
  2. Retargets Blood's 32-bit freestanding LLVM IR shards to ESP32-C6 RV32IMAC:
     - Replaces wasm32 triple & datalayout with riscv32-unknown-none-elf (ILP32)
     - Strips x86/arm64 `align 64` function padding -> compact RV32C `align 2`/`align 4`
     - Drops `frame-pointer=non-leaf` -> `frame-pointer=none` (frees s0/fp on RV32!)
     - Lowers `thread_local(...)` to zero-overhead single-core HP globals
     - Applies Automatic Hot-IRAM / Cold-Flash Tiering (`--tiering=auto|flash|iram`):
       * Hot compute loops & kernels -> `.iram1.text` (0-wait-state 160 MHz SRAM, -O3)
       * Cold init/print/trap/main paths -> `.flash.text` (XIP Flash, optsize minsize)
     - Replaces Blood's 97 KB wasm runtime with <64B static `blood_rt_embedded.ll`
       and Full-LTO-inlinable `esp_intrinsics.ll` (single-instruction lw/sw/csrr!)
  3. Links via `llvm-link` -> `opt` (internalize + globaldce + Full-LTO O3) -> `llc`
     (RV32IMAC+Zicsr+Zifencei) -> `rust-lld` (`--gc-sections` + `esp32c6.ld`) ->
     `esptool --chip esp32c6 elf2image`.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, asdict
from pathlib import Path

RV32_DATALAYOUT = 'target datalayout = "e-m:e-p:32:32-i64:64-n32-S128"'
RV32_TRIPLE = 'target triple = "riscv32-unknown-none-elf"'
RV32_CPU = "generic-rv32"
# ESP32-C6 HP Core is a single-issue 4-stage in-order RV32IMAC core. Keeping
# target-cpu=generic-rv32 enforces strict RV32IMAC+Zicsr+Zifencei ISA legality
# while tune-cpu=sifive-e31 activates LLVM's in-order RV32 scheduling model
# (matching C++20 -mtune=sifive-e31 and Rust Opt -C target-cpu=sifive-e31).
RV32_TUNE_CPU = "sifive-e31"
RV32_FEATURES = "+32bit,+a,+c,+i,+m,+relax,+zaamo,+zalrsc,+zca,+zicsr,+zifencei,+zmmul"

WIFI_STACK_MIN_KB = 16
WIFI_STACK_MAX_KB = 256

WIFI_ROM_SCRIPTS = [
    "esp32c6.rom.ld",
    "esp32c6.rom.api.ld",
    "esp32c6.rom.coexist.ld",
    "esp32c6.rom.net80211.ld",
    "esp32c6.rom.pp.ld",
    "esp32c6.rom.phy.ld",
    "esp32c6.rom.heap.ld",
    "esp32c6.rom.rvfp.ld",
    "esp32c6.rom.spiflash.ld",
    "esp32c6.rom.version.ld",
    "additional.ld",
]

WIFI_BLOBS = [
    "libcoexist.a",
    "libcore.a",
    "libespnow.a",
    "libmesh.a",
    "libnet80211.a",
    "libphy.a",
    "libpp.a",
    "libsmartconfig.a",
    "libwapi.a",
    "libwpa_supplicant.a",
    "libprintf.a",
    "libregulatory.a",
]

HOT_LEAF_INTRINSICS = (
    "esp_mmio_read32", "esp_mmio_write32",
    "esp_mmio_read16", "esp_mmio_write16",
    "esp_mmio_read8", "esp_mmio_write8",
    "esp_read_cycles", "esp_reset_cycles",
    "esp_fence", "esp_fence_i",
    "esp_black_box_u32", "esp_black_box_u64", "esp_compiler_barrier",
)

FUNC_NAME_RE = re.compile(r"@(?:\"([^\"]+)\"|([A-Za-z0-9_$.\-]+))\(")
LABEL_DEF_RE = re.compile(r"^([A-Za-z0-9_$.]+):")
BRANCH_LABEL_RE = re.compile(r"label\s+%([A-Za-z0-9_$.]+)")
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
GLOBAL_DEF_PREFIX_RE = re.compile(r"^(@(?:\"[^\"]+\"|[A-Za-z0-9_$.\-]+)\s*=\s*)(.*)$")
CALL_TARGET_RE = re.compile(r"@(?:\"([^\"]+)\"|([A-Za-z0-9_$.\-]+))\(")


def split_define_header(line: str) -> tuple[str, str] | None:
    """
    Parse an LLVM `define ... @name(params...) [attrs...] {` header with balanced
    parentheses so nested param attrs like `ptr byval(i64) align 8` are preserved intact.
    """
    if not line.startswith("define ") or not line.rstrip().endswith("{"):
        return None
    m = FUNC_NAME_RE.search(line)
    if not m:
        return None
    open_paren = m.end() - 1
    depth = 0
    in_quote = False
    close_paren = -1
    for idx in range(open_paren, len(line)):
        ch = line[idx]
        if ch == '"' and (idx == 0 or line[idx - 1] != "\\"):
            in_quote = not in_quote
        elif not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    close_paren = idx
                    break
    if close_paren == -1:
        return None
    brace_idx = line.rfind("{")
    if brace_idx <= close_paren:
        return None
    return line[: close_paren + 1], line[close_paren + 1 : brace_idx]


def strip_global_thread_local(line: str) -> str:
    """
    Strip `thread_local(...)` / `thread_local` ONLY from the linkage/modifier prefix
    of an LLVM global definition — never inside string constants (`c"..."`).
    """
    m = GLOBAL_DEF_PREFIX_RE.match(line)
    if not m:
        return line
    lhs, rhs = m.group(1), m.group(2)
    # Only touch modifiers before `global` / `constant`
    kw_m = re.search(r"\b(global|constant)\b", rhs)
    if not kw_m:
        return line
    prefix = rhs[: kw_m.start()]
    rest = rhs[kw_m.start() :]
    if "thread_local" not in prefix:
        return line
    prefix = re.sub(r"\bthread_local\([^)]*\)\s*", "", prefix)
    prefix = re.sub(r"\bthread_local\s+", "", prefix)
    return f"{lhs}{prefix}{rest}"


def strip_llvm_comments_and_strings(line: str) -> str:
    """
    Strip LLVM comments (`;...`) and byte-array string constants (`c"..."`)
    while preserving quoted identifiers (`@"..."`) so literal strings such as
    `c"@llvm.wasm.test\\00"` or `c"external"` never trigger IR scanners.
    """
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == ";":
            break
        if ch == "c" and i + 1 < n and line[i + 1] == '"':
            i += 2
            while i < n:
                if line[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if line[i] == '"':
                    i += 1
                    break
                i += 1
            out.append('c""')
            continue
        if ch == '"':
            j = i + 1
            while j < n:
                if line[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if line[j] == '"':
                    j += 1
                    break
                j += 1
            out.append(line[i:j])
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_top_level_commas(s: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth_p = depth_b = depth_s = depth_a = 0
    in_q = False
    i = 0
    while i < len(s):
        ch = s[i]
        if in_q:
            cur.append(ch)
            if ch == "\\" and i + 1 < len(s):
                i += 1
                cur.append(s[i])
            elif ch == '"':
                in_q = False
            i += 1
            continue
        if ch == '"':
            in_q = True
            cur.append(ch)
        elif ch == "(":
            depth_p += 1
            cur.append(ch)
        elif ch == ")":
            depth_p -= 1
            cur.append(ch)
        elif ch == "{":
            depth_b += 1
            cur.append(ch)
        elif ch == "}":
            depth_b -= 1
            cur.append(ch)
        elif ch == "[":
            depth_s += 1
            cur.append(ch)
        elif ch == "]":
            depth_s -= 1
            cur.append(ch)
        elif ch == "<":
            depth_a += 1
            cur.append(ch)
        elif ch == ">":
            depth_a -= 1
            cur.append(ch)
        elif ch == "," and depth_p == 0 and depth_b == 0 and depth_s == 0 and depth_a == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


SAFE_C_ABI_TYPES = frozenset({"void", "ptr", "i1", "i8", "i16", "i32", "i64", "float", "double", "..."})

_LLVM_PREFIX_AND_ATTR_WORDS = frozenset({
    "declare", "define", "private", "internal", "available_externally", "linkonce",
    "weak", "common", "appending", "extern_weak", "linkonce_odr", "weak_odr",
    "external", "default", "hidden", "protected", "dllimport", "dllexport",
    "dso_local", "dso_preemptable", "unnamed_addr", "local_unnamed_addr",
    "ccc", "coldcc", "webkit_jscc", "anyregcc", "preserve_mostcc", "preserve_allcc",
    "swiftcc", "tailcc", "noundef", "signext", "zeroext", "inreg", "noalias",
    "nocapture", "nofree", "nest", "returned", "nonnull", "readonly", "writeonly",
    "readnone", "immarg", "swiftself", "swifterror", "dead_on_unwind",
    "dead_on_return", "writable", "nosync", "willreturn", "nofpclass",
    "nneg", "disjoint",
})


def _extract_core_llvm_type(spec: str) -> str:
    """Strip LLVM linkage/visibility/parameter attributes and trailing `%name` to isolate the type."""
    s = spec.strip()
    if not s or s == "...":
        return s
    s = re.sub(r"\s+%(?:\"[^\"]*\"|[A-Za-z0-9_$.-]+)\s*$", "", s).strip()
    s = re.sub(
        r"\b(?:align|dereferenceable|dereferenceable_or_null|range|captures|nofpclass|dead_on_return|initializes|addrspace)\s*\([^)]*\)",
        " ",
        s,
    )
    s = re.sub(r"\b(?:align|alignstack)\s+\d+\b", " ", s)
    tokens: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i].isspace():
            i += 1
            continue
        if s[i] in "{[<":
            start = i
            d_b = d_s = d_a = 0
            while i < n:
                ch = s[i]
                if ch == "{":
                    d_b += 1
                elif ch == "}":
                    d_b -= 1
                elif ch == "[":
                    d_s += 1
                elif ch == "]":
                    d_s -= 1
                elif ch == "<":
                    d_a += 1
                elif ch == ">":
                    d_a -= 1
                i += 1
                if d_b == 0 and d_s == 0 and d_a == 0:
                    break
            tokens.append(s[start:i])
            continue
        start = i
        while i < n and not s[i].isspace():
            i += 1
        tok = s[start:i]
        if tok not in _LLVM_PREFIX_AND_ATTR_WORDS:
            tokens.append(tok)
    return " ".join(tokens).strip()


def validate_c_abi_signature(line: str, is_define: bool = False) -> None:
    """
    Enforce an explicit wasm32<->RV32 ILP32 ABI-compatible type allowlist on ALL
    external C FFI declarations and C-facing definitions (rejecting `byval`/`sret`,
    literal structs/arrays, named `%Type` aggregates, vectors `<N x T>`, `i128`, etc.).
    Internal Blood (`fastcc`, `blood$*`, `__blood_*`) and LLVM (`llvm.*`) signatures are exempt.
    """
    clean = strip_llvm_comments_and_strings(line).strip()
    if is_define:
        if not clean.startswith("define "):
            return
    else:
        if not clean.startswith("declare "):
            return

    m = FUNC_NAME_RE.search(clean)
    if not m:
        return
    fname = m.group(1) or m.group(2) or ""
    if (
        not fname
        or fname.startswith("llvm.")
        or fname.startswith("__blood_")
        or fname.startswith("blood$")
        or fname == "esp_app_main"
    ):
        return

    ret_prefix = clean[: m.start()]
    if re.search(r"\bfastcc\b", ret_prefix):
        return

    open_p = m.end() - 1
    depth = 0
    close_p = -1
    for idx in range(open_p, len(clean)):
        if clean[idx] == "(":
            depth += 1
        elif clean[idx] == ")":
            depth -= 1
            if depth == 0:
                close_p = idx
                break
    if close_p < 0:
        return
    params_inner = clean[open_p + 1 : close_p]
    sig_span = clean[: close_p + 1]

    if re.search(r"\b(?:byval|sret|inalloca|preallocated)\b", sig_span):
        raise RuntimeError(
            f"Unsupported C FFI aggregate ABI in wasm32->RV32 retargeting for @{fname}: "
            f"wasm32 and RV32 ILP32 disagree on byval/sret/inalloca passing (`{line.strip()}`)"
        )

    ret_ty = _extract_core_llvm_type(ret_prefix)
    if ret_ty not in SAFE_C_ABI_TYPES:
        raise RuntimeError(
            f"Unsupported C FFI return type `{ret_ty}` in wasm32->RV32 retargeting for @{fname}: "
            f"only scalar/pointer C ABI types are allowed (`{line.strip()}`)"
        )

    for raw_param in _split_top_level_commas(params_inner):
        pty = _extract_core_llvm_type(raw_param)
        if pty not in SAFE_C_ABI_TYPES:
            raise RuntimeError(
                f"Unsupported C FFI parameter type `{pty}` in wasm32->RV32 retargeting for @{fname}: "
                f"only scalar/pointer C ABI types are allowed (`{line.strip()}`)"
            )


def has_live_wasm_intrinsic_ref(line: str, skip_declare: bool = False) -> bool:
    """Return True only when an actual LLVM IR reference (not a comment or c\"...\" literal) names @llvm.wasm.*."""
    clean = strip_llvm_comments_and_strings(line).strip()
    if skip_declare and clean.startswith("declare "):
        return False
    return bool(re.search(r"@(?:\")?llvm\.wasm\.", clean))


def extract_short_func_name(mangled: str) -> str:
    """Extract the unqualified Blood function name from `@blood$pkg_ns.fn_name$hash`."""
    base = mangled.split("$")
    if len(base) >= 2 and base[0] == "blood":
        qual = base[1]
        if "." in qual:
            return qual.rsplit(".", 1)[1]
        return qual
    return mangled


@dataclass
class BuildStats:
    entry: str
    tiering: str
    opt_level: str
    blood_ir_ms: float
    retarget_ms: float
    lto_opt_ms: float
    codegen_link_ms: float
    total_ms: float
    hot_iram_functions: list[str]
    cold_flash_functions: list[str]
    prover_bounds_traps_in_user_ir: int
    prover_overflow_traps_in_user_ir: int
    elf_path: str
    bin_path: str
    bin_bytes: int
    sections: dict[str, int]


def find_blood_bin() -> str:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    for candidate in [
        shutil.which("blood"),
        os.path.expanduser("~/.blood/bin/blood"),
    ]:
        if candidate and os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError("Could not locate `blood` compiler binary (checked PATH and ~/.blood/bin/blood)")


def find_rust_lld() -> str:
    for candidate in [
        os.environ.get("BLOOD_ESP_LLD"),
        shutil.which("ld.lld"),
    ]:
        if candidate and os.path.isfile(candidate):
            return candidate
    matches = sorted(
        glob.glob(os.path.expanduser("~/.rustup/toolchains/*/lib/rustlib/*/bin/rust-lld"))
    )
    if matches:
        # Prefer stable toolchain if present
        for m in matches:
            if "stable" in m:
                return m
        return matches[0]
    raise FileNotFoundError("Could not locate `ld.lld` or `rust-lld`")


def find_esptool() -> str:
    for candidate in [
        os.environ.get("BLOOD_ESP_ESPTOOL"),
        shutil.which("esptool"),
        shutil.which("esptool.py"),
    ]:
        if candidate and os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError("Could not locate `esptool` or `esptool.py`")


def build_lld_cmd(
    lld_bin: str,
    linker_script: Path,
    inputs: list[Path],
    out_elf: Path,
) -> list[str]:
    cmd = [lld_bin]
    # Only `rust-lld` / `lld` take `-flavor gnu`; `ld.lld` is already GNU-flavored and rejects `-flavor`.
    if not Path(lld_bin).name.startswith("ld.lld"):
        cmd.extend(["-flavor", "gnu"])
    cmd.extend(["--gc-sections", "-T", str(linker_script)])
    cmd.extend(str(p) for p in inputs)
    cmd.extend(["-o", str(out_elf)])
    return cmd


def c_escape_bytes(s: str) -> str:
    """
    Escape a Python string into a safe C double-quoted string literal payload (UTF-8 bytes).
    Uses fixed 3-digit octal escapes for non-printable/non-ASCII bytes so following hex digits
    (e.g. `über`, `caféa`) can never be misparsed as part of an overlong `\\x...` escape.
    """
    out: list[str] = []
    for b in s.encode("utf-8"):
        if b == 0x22:
            out.append('\\"')
        elif b == 0x5C:
            out.append("\\\\")
        elif 0x20 <= b <= 0x7E:
            out.append(chr(b))
        else:
            out.append(f"\\{b:03o}")
    return "".join(out)


def validate_wifi_stack_kb(wifi_stack_kb: int) -> int:
    """Validate Wi-Fi main stack size in KiB (`16 <= wifi_stack_kb <= 256`)."""
    if isinstance(wifi_stack_kb, bool) or not isinstance(wifi_stack_kb, int):
        raise ValueError(
            f"Invalid --wifi-stack-kb={wifi_stack_kb!r}: must be an integer between "
            f"{WIFI_STACK_MIN_KB} and {WIFI_STACK_MAX_KB} KiB"
        )
    if not (WIFI_STACK_MIN_KB <= wifi_stack_kb <= WIFI_STACK_MAX_KB):
        raise ValueError(
            f"Invalid --wifi-stack-kb={wifi_stack_kb}: must be between "
            f"{WIFI_STACK_MIN_KB} and {WIFI_STACK_MAX_KB} KiB"
        )
    return wifi_stack_kb


def resolve_wifi_blobs_dir(repo_root: Path, blobs_dir: Path | None) -> Path:
    """
    Locate and validate the directory containing all 12 Espressif ESP32-C6 Wi-Fi RF `.a` blobs.
    Checks: explicit `blobs_dir` -> `BLOOD_ESP_WIFI_BLOBS` env var -> `repo_root / "compiler" / "wifi_rt" / "blobs"`.
    """
    if blobs_dir is not None:
        candidate = Path(blobs_dir)
    else:
        env_dir = os.environ.get("BLOOD_ESP_WIFI_BLOBS", "").strip()
        if env_dir:
            candidate = Path(env_dir)
        else:
            candidate = repo_root / "compiler" / "wifi_rt" / "blobs"

    missing = [b for b in WIFI_BLOBS if not (candidate / b).is_file()]
    if not candidate.is_dir() or missing:
        missing_str = ", ".join(missing) if missing else "(directory does not exist)"
        raise FileNotFoundError(
            f"Missing ESP32-C6 Wi-Fi RF blob(s) in {candidate}: {missing_str}.\n"
            f"Fetch the Espressif Wi-Fi blobs first by running:\n"
            f"  python3 compiler/wifi_rt/fetch_blobs.py\n"
            f"Or pass --blobs-dir / set BLOOD_ESP_WIFI_BLOBS to a directory containing all {len(WIFI_BLOBS)} .a files."
        )
    return candidate.resolve()


def build_wifi_lld_cmd(
    lld_bin: str,
    linker_script: Path,
    rom_scripts: list[Path],
    start_obj: Path,
    group_inputs: list[Path],
    out_elf: Path,
    wifi_stack_kb: int = 64,
) -> list[str]:
    validate_wifi_stack_kb(wifi_stack_kb)
    cmd = [lld_bin]
    if not Path(lld_bin).name.startswith("ld.lld"):
        cmd.extend(["-flavor", "gnu"])
    cmd.extend([
        "--gc-sections",
        f"--defsym=_wifi_main_stack_size={wifi_stack_kb * 1024}",
        "-T",
        str(linker_script),
    ])
    for rom_ld in rom_scripts:
        cmd.extend(["-T", str(rom_ld)])
    cmd.append(str(start_obj))
    cmd.append("--start-group")
    cmd.extend(str(p) for p in group_inputs)
    cmd.append("--end-group")
    cmd.extend(["-o", str(out_elf)])
    return cmd


_POST_FN_ATTRS_RE = re.compile(r"\b(?:section|comdat|align|gc|prefix|prologue|personality)\b|!")
_FN_ATTR_TOKEN_RE = re.compile(r'"[^"]*"(?:="[^"]*")?|\S+')


def promote_alwaysinline_functions(ir_text: str, alwaysinline_patterns: list[str]) -> str:
    """
    Opt-in post-pass on retargeted user IR shards: promotes matching `@blood$...`
    function definitions from `noinline` to `alwaysinline` (literal substring matching
    against the function name ONLY, immune to regex metacharacters and parameter names).
    """
    pats = [p for p in alwaysinline_patterns if p]
    if not pats:
        return ir_text

    out_lines: list[str] = []
    for line in ir_text.splitlines():
        hdr = split_define_header(line)
        if hdr is None:
            out_lines.append(line)
            continue
        header_prefix, header_attrs = hdr
        fname = extract_func_name(header_prefix)
        if not fname.startswith("blood$") or not any(pat in fname for pat in pats):
            out_lines.append(line)
            continue

        pm = _POST_FN_ATTRS_RE.search(header_attrs)
        if pm:
            fn_attrs_zone = header_attrs[: pm.start()]
            post_zone = header_attrs[pm.start() :].strip()
        else:
            fn_attrs_zone = header_attrs
            post_zone = ""

        tokens = _FN_ATTR_TOKEN_RE.findall(fn_attrs_zone)
        # Preserve LLVM verifier invariant: `optnone` requires `noinline` and forbids `alwaysinline`.
        if "optnone" in tokens:
            out_lines.append(line)
            continue

        grp_tokens = [t for t in tokens if re.fullmatch(r"#\d+", t)]
        other_tokens = [
            t
            for t in tokens
            if not re.fullmatch(r"#\d+", t) and t not in ("noinline", "inlinehint", "alwaysinline")
        ]
        other_tokens.append("alwaysinline")

        tail: list[str] = []
        if other_tokens:
            tail.append(" ".join(other_tokens))
        if grp_tokens:
            tail.append(" ".join(grp_tokens))
        if post_zone:
            tail.append(post_zone)

        tail_s = (" " + " ".join(tail) + " ") if tail else " "
        out_lines.append(f"{header_prefix}{tail_s}{{")

    suffix = "\n" if ir_text.endswith("\n") else ""
    return "\n".join(out_lines) + suffix


def _write_wifi_creds_header(work_dir: Path, sta_ssid: str, sta_pass: str) -> Path:
    """
    Create a `0600`-permission temporary `wifi_creds.h` inside `work_dir` defining
    `BLOOD_WIFI_STA_*` macros (never logs credentials).
    """
    esc_ssid = c_escape_bytes(sta_ssid)
    esc_pass = c_escape_bytes(sta_pass)
    creds_content = (
        "#define BLOOD_WIFI_STA_MODE 1\n"
        f'#define BLOOD_WIFI_STA_SSID "{esc_ssid}"\n'
        f'#define BLOOD_WIFI_STA_PASS "{esc_pass}"\n'
    )
    creds_h = work_dir / "wifi_creds.h"
    fd = os.open(str(creds_h), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        creds_h.unlink(missing_ok=True)
        raise
    try:
        with fh:
            fh.write(creds_content)
    except BaseException:
        creds_h.unlink(missing_ok=True)
        raise
    return creds_h


def _mark_hot_leaf_intrinsics_alwaysinline(ll_text: str) -> str:
    """Mark hot leaf hardware intrinsics `alwaysinline` so MMIO/cycle calls collapse to 1 RV32 instruction."""
    for leaf_sym in HOT_LEAF_INTRINSICS:
        ll_text = re.sub(
            rf"(define\s+dso_local\s+[^\n]*@{leaf_sym}\([^)]*\)[^\n]*?)(#\d+)",
            r"\1alwaysinline \2",
            ll_text,
        )
    return ll_text


def run_cmd(cmd: list[str], cwd: str | None = None, env: dict[str, str] | None = None) -> str:
    res = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(
            f"Command failed (exit {res.returncode}): {' '.join(cmd)}\n"
            f"--- STDOUT ---\n{res.stdout}\n--- STDERR ---\n{res.stderr}"
        )
    return res.stdout


def extract_func_name(header: str) -> str:
    m = FUNC_NAME_RE.search(header)
    if not m:
        return ""
    return m.group(1) or m.group(2) or ""


def body_has_loop_backedge(body_lines: list[str]) -> bool:
    """
    True CFG cycle detection via iterative DFS.
    Immune to non-topological basic block ordering (e.g. Blood if/else merge blocks),
    so straight-line helpers like rotl32/rotr32 are NEVER misclassified as loops.
    """
    adj: dict[str, list[str]] = {}
    order: list[str] = []
    current = "__entry__"
    adj[current] = []
    order.append(current)

    for line in body_lines:
        s = line.strip()
        lm = LABEL_DEF_RE.match(s)
        if lm:
            current = lm.group(1)
            if current not in adj:
                adj[current] = []
                order.append(current)
            continue
        if s.startswith("br ") or s.startswith("switch "):
            for target in BRANCH_LABEL_RE.findall(s):
                adj[current].append(target)

    # Standard 3-color DFS (0=unvisited, 1=visiting/on-stack, 2=done)
    color: dict[str, int] = {}
    for start in order:
        if color.get(start, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        color[start] = 1
        while stack:
            node, idx = stack[-1]
            nbrs = adj.get(node, ())
            if idx < len(nbrs):
                stack[-1] = (node, idx + 1)
                nxt = nbrs[idx]
                c = color.get(nxt, 0)
                if c == 1:
                    return True  # True cycle (loop back-edge)!
                if c == 0:
                    color[nxt] = 1
                    stack.append((nxt, 0))
            else:
                color[node] = 2
                stack.pop()
    return False


def is_cold_heuristic(name: str, attrs: str) -> bool:
    if "cold" in attrs or "noreturn" in attrs:
        return True
    low_full = name.lower()
    if any(tok in low_full for tok in ("__blood_trap", "__blood_blame", "__blood_fail")):
        return True
    short = extract_short_func_name(name).lower()
    if short == "main":
        return True
    cold_tokens = (
        "bench_report",
        "uart_",
        "print",
        "report",
        "init",
        "setup",
        "cold_",
        "flash_",
    )
    return any(tok in short for tok in cold_tokens)


def is_explicit_hot(name: str, iram_patterns: list[str]) -> bool:
    short = extract_short_func_name(name).lower()
    if any(short.startswith(tok) for tok in ("hot_", "iram_", "isr_")):
        return True
    for pat in iram_patterns:
        if pat in name:
            return True
    return False


def transform_function_header(
    header_prefix: str,
    header_attrs: str,
    section: str | None,
    add_minsize: bool,
    force_noinline: bool = False,
) -> str:
    """
    Emit canonical LLVM IR function header grammar:
      define ... @f(...) [fn_attrs] [#group] [section "..."] [comdat...] [align N] {
    """
    attrs = header_attrs

    # Extract trailing clauses that must follow FnAttrs / #N
    comdat_m = re.search(r"\bcomdat(?:\([^)]*\))?", attrs)
    comdat_str = comdat_m.group(0) if comdat_m else ""
    if comdat_m:
        attrs = attrs[:comdat_m.start()] + attrs[comdat_m.end():]

    align_m = re.search(r"\balign\s+(\d+)", attrs)
    align_str = ""
    if align_m:
        old_align = int(align_m.group(1))
        new_align = (4 if section == ".iram1.text" else 2) if old_align >= 64 else old_align
        align_str = f"align {new_align}"
        attrs = attrs[:align_m.start()] + attrs[align_m.end():]

    # Strip any existing section clause
    attrs = re.sub(r'\bsection\s+"[^"]*"', "", attrs)

    # Extract #N attribute group
    grp_m = re.search(r"#\d+", attrs)
    grp_str = grp_m.group(0) if grp_m else ""
    if grp_m:
        attrs = attrs[:grp_m.start()] + attrs[grp_m.end():]

    # Normalize inline / size attributes
    tokens = attrs.split()
    if add_minsize:
        if "optsize" not in tokens:
            tokens.append("optsize")
        if "minsize" not in tokens:
            tokens.append("minsize")
        if "alwaysinline" not in tokens:
            tokens = [t for t in tokens if t != "inlinehint"]
            if "noinline" not in tokens:
                tokens.append("noinline")
    if force_noinline:
        tokens = [t for t in tokens if t not in ("inlinehint", "alwaysinline")]
        if "noinline" not in tokens:
            tokens.append("noinline")

    tail: list[str] = []
    if tokens:
        tail.append(" ".join(tokens))
    if grp_str:
        tail.append(grp_str)
    if section:
        tail.append(f'section "{section}"')
    if comdat_str:
        tail.append(comdat_str)
    if align_str:
        tail.append(align_str)

    tail_s = (" " + " ".join(tail) + " ") if tail else " "
    return f"{header_prefix}{tail_s}{{"


def extract_clang_target_features(ll_text: str) -> str:
    """Read the exact target-features string Clang emits so LLVM Full-LTO inlines seamlessly across C and Blood IR."""
    m = re.search(r'"target-features"="([^"]*)"', ll_text)
    return m.group(1) if m else RV32_FEATURES


def _analyze_user_shard_functions(
    ir_text: str,
    iram_patterns: list[str],
    flash_patterns: list[str],
    noinline_patterns: list[str],
) -> dict[str, dict[str, object]]:
    """Extract function classification metadata and callee edges from one IR shard."""
    lines = ir_text.splitlines()
    n = len(lines)
    i = 0
    recs: dict[str, dict[str, object]] = {}
    while i < n:
        hdr = split_define_header(lines[i])
        if hdr is None:
            i += 1
            continue
        header_prefix, header_attrs = hdr
        fname = extract_func_name(header_prefix)
        body: list[str] = []
        i += 1
        while i < n:
            bline = lines[i]
            body.append(bline)
            i += 1
            if bline.strip() == "}":
                break
        body_text = "\n".join(body)
        force_flash = any(p in fname for p in flash_patterns)
        force_noinline = any(p in fname for p in noinline_patterns)
        explicit_hot = is_explicit_hot(fname, iram_patterns)
        calls_cold_io = ("@esp_uart_" in body_text) or ("@esp_bench_report" in body_text) or ("@ets_printf" in body_text)
        cold = is_cold_heuristic(fname, header_attrs) or calls_cold_io
        has_loop = body_has_loop_backedge(body)
        has_explicit_inline = ("alwaysinline" in header_attrs) or ("inlinehint" in header_attrs)
        is_small_leaf = (
            (((not has_loop) and (len(body) <= 60)) or has_explicit_inline)
            and (not cold)
            and (not force_noinline)
        )
        callees = set(m.group(1) or m.group(2) for m in CALL_TARGET_RE.finditer(body_text))
        recs[fname] = {
            "force_flash": force_flash,
            "force_noinline": force_noinline,
            "explicit_hot": explicit_hot,
            "cold": cold,
            "has_loop": has_loop,
            "has_explicit_inline": has_explicit_inline,
            "is_small_leaf": is_small_leaf,
            "callees": callees,
        }
    return recs


def compute_cross_shard_hot_set(
    user_shard_texts: list[str],
    tiering: str,
    iram_patterns: list[str],
    flash_patterns: list[str],
    noinline_patterns: list[str],
) -> set[str]:
    """
    Compute the full transitive closure of hot user functions across ALL user IR
    shards (unbounded fixed-point BFS, no pass cap and no shard boundary wall).
    """
    if tiering != "auto":
        return set()
    all_recs: dict[str, dict[str, object]] = {}
    for txt in user_shard_texts:
        all_recs.update(_analyze_user_shard_functions(txt, iram_patterns, flash_patterns, noinline_patterns))

    hot_set: set[str] = set()
    queue: list[str] = []
    for fname, rec in all_recs.items():
        if rec["force_flash"]:
            continue
        if rec["explicit_hot"] or ((not rec["cold"]) and rec["has_loop"]):
            hot_set.add(fname)
            queue.append(fname)

    head = 0
    while head < len(queue):
        cur = queue[head]
        head += 1
        rec = all_recs[cur]
        for callee in rec["callees"]:  # type: ignore[attr-defined]
            crec = all_recs.get(callee)
            if not crec or callee in hot_set:
                continue
            if crec["cold"] or crec["force_flash"] or crec["is_small_leaf"]:
                continue
            hot_set.add(callee)
            queue.append(callee)
    return hot_set


def retarget_blood_shard(
    ir_text: str,
    is_user_shard: bool,
    tiering: str,
    iram_patterns: list[str],
    flash_patterns: list[str],
    noinline_patterns: list[str],
    hot_funcs: list[str],
    cold_funcs: list[str],
    target_features: str = RV32_FEATURES,
    force_all_minsize: bool = False,
    cross_shard_hot: set[str] | None = None,
) -> tuple[str, int, int]:
    """Retarget a single Blood LLVM IR shard from wasm32-unknown-unknown to RV32IMAC."""
    bounds_traps = 0
    overflow_traps = 0

    lines = ir_text.splitlines()
    # Pass 1: parse top-level lines and function definitions cleanly with balanced parens
    items: list[tuple[str, object]] = []
    wasm_live_uses: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]

        if line.startswith("target datalayout ="):
            items.append(("raw", RV32_DATALAYOUT))
            i += 1
            continue
        if line.startswith("target triple ="):
            items.append(("raw", RV32_TRIPLE))
            i += 1
            continue
        if line.startswith("attributes #"):
            nl = line
            nl = re.sub(r'"target-cpu"="[^"]*"', f'"target-cpu"="{RV32_CPU}"', nl)
            if '"tune-cpu"=' in nl:
                nl = re.sub(r'"tune-cpu"="[^"]*"', f'"tune-cpu"="{RV32_TUNE_CPU}"', nl)
            elif f'"target-cpu"="{RV32_CPU}"' in nl:
                nl = nl.replace(
                    f'"target-cpu"="{RV32_CPU}"',
                    f'"target-cpu"="{RV32_CPU}" "tune-cpu"="{RV32_TUNE_CPU}"',
                    1,
                )
            nl = re.sub(r'"target-features"="[^"]*"', f'"target-features"="{target_features}"', nl)
            nl = nl.replace('"frame-pointer"="non-leaf"', '"frame-pointer"="none"')
            nl = nl.replace('"frame-pointer"="all"', '"frame-pointer"="none"')
            items.append(("raw", nl))
            i += 1
            continue

        if line.startswith("declare "):
            if "llvm.wasm." in line:
                # Keep wasm intrinsic declarations intact through llvm-link + globaldce;
                # post-DCE verification rejects any live @llvm.wasm.* that survives dead-code elimination.
                items.append(("raw", line))
                i += 1
                continue
            validate_c_abi_signature(line, is_define=False)
            items.append(("raw", line))
            i += 1
            continue

        if line.startswith("@"):
            items.append(("raw", strip_global_thread_local(line)))
            i += 1
            continue

        hdr = split_define_header(line)
        if hdr is not None:
            validate_c_abi_signature(line, is_define=True)
            header_prefix, header_attrs = hdr
            fname = extract_func_name(header_prefix)
            body: list[str] = []
            i += 1
            while i < n:
                bline = lines[i]
                if is_user_shard and has_live_wasm_intrinsic_ref(bline, skip_declare=True):
                    wasm_live_uses.append(f"{fname}: {bline.strip()}")
                if "@llvm.threadlocal.address.p0(" in bline:
                    bline = re.sub(
                        r"call\s+ptr\s+@llvm\.threadlocal\.address\.p0\(\s*ptr(?:\s+(?:nonnull|noundef|align\s+\d+))*\s+(@[^),\s]+)\s*\)",
                        r"getelementptr i8, ptr \1, i32 0",
                        bline,
                    )
                if is_user_shard:
                    if "__blood_trap_bounds" in bline:
                        bounds_traps += 1
                    if "__blood_trap_integer_overflow" in bline:
                        overflow_traps += 1
                body.append(bline)
                i += 1
                if bline.strip() == "}":
                    break
            items.append(("fn", (header_prefix, header_attrs, fname, body)))
            continue

        items.append(("raw", line))
        i += 1

    if wasm_live_uses:
        raise RuntimeError(
            "Unsupported @llvm.wasm.* intrinsic call(s) in RV32 retargeting:\n  "
            + "\n  ".join(wasm_live_uses[:5])
        )

    # Pass 2: deterministic Hot-IRAM / Cold-Flash classification + unbounded hot-callee propagation
    fn_records: dict[str, dict[str, object]] = {}
    for kind, payload in items:
        if kind != "fn":
            continue
        header_prefix, header_attrs, fname, body = payload  # type: ignore[misc]
        body_text = "\n".join(body)
        force_flash = any(p in fname for p in flash_patterns)
        force_noinline = any(p in fname for p in noinline_patterns)
        explicit_hot = is_explicit_hot(fname, iram_patterns)
        calls_cold_io = ("@esp_uart_" in body_text) or ("@esp_bench_report" in body_text) or ("@ets_printf" in body_text)
        cold = is_cold_heuristic(fname, header_attrs) or calls_cold_io
        has_loop = body_has_loop_backedge(body)
        has_explicit_inline = ("alwaysinline" in header_attrs) or ("inlinehint" in header_attrs)
        is_small_leaf = (
            (((not has_loop) and (len(body) <= 60)) or has_explicit_inline)
            and (not cold)
            and (not force_noinline)
        )
        callees = set(m.group(1) or m.group(2) for m in CALL_TARGET_RE.finditer(body_text))
        fn_records[fname] = {
            "force_flash": force_flash,
            "force_noinline": force_noinline,
            "explicit_hot": explicit_hot,
            "cold": cold,
            "has_loop": has_loop,
            "has_explicit_inline": has_explicit_inline,
            "is_small_leaf": is_small_leaf,
            "callees": callees,
            "section": ".flash.text",
            "add_minsize": False,
        }

    for fname, rec in fn_records.items():
        force_flash = bool(rec["force_flash"])
        explicit_hot = bool(rec["explicit_hot"])
        cold = bool(rec["cold"])
        has_loop = bool(rec["has_loop"])
        is_small_leaf = bool(rec["is_small_leaf"])

        if tiering == "flash":
            rec["section"] = ".flash.text"
            rec["add_minsize"] = cold
        elif tiering == "iram":
            if force_flash or cold:
                rec["section"] = ".flash.text"
                rec["add_minsize"] = True
            else:
                rec["section"] = ".iram1.text"
                rec["add_minsize"] = False
        else:  # "auto": Automatic Hot-IRAM / Cold-Flash Tiering
            if force_flash:
                rec["section"] = ".flash.text"
                rec["add_minsize"] = False
            elif explicit_hot:
                rec["section"] = ".iram1.text"
                rec["add_minsize"] = False
            elif cold:
                rec["section"] = ".flash.text"
                rec["add_minsize"] = True
            elif is_user_shard and has_loop:
                rec["section"] = ".iram1.text"
                rec["add_minsize"] = False
            elif is_user_shard and cross_shard_hot is not None and fname in cross_shard_hot and (not is_small_leaf):
                rec["section"] = ".iram1.text"
                rec["add_minsize"] = False
                rec["promoted_hot"] = True
            elif is_small_leaf:
                rec["section"] = ".flash.text"
                rec["add_minsize"] = False
            else:
                rec["section"] = ".flash.text"
                rec["add_minsize"] = True

    # Unbounded fixed-point BFS over callees within this shard (handles standalone calls too)
    if tiering == "auto" and is_user_shard:
        queue = [fn for fn, rec in fn_records.items() if rec["section"] == ".iram1.text"]
        head = 0
        while head < len(queue):
            cur = queue[head]
            head += 1
            for callee in fn_records[cur]["callees"]:  # type: ignore[attr-defined]
                crec = fn_records.get(callee)
                if not crec or crec["section"] == ".iram1.text":
                    continue
                if crec["cold"] or crec["force_flash"] or crec["is_small_leaf"]:
                    continue
                crec["section"] = ".iram1.text"
                crec["add_minsize"] = False
                crec["promoted_hot"] = True
                queue.append(callee)

    out: list[str] = []
    for kind, payload in items:
        if kind == "wasm_decl":
            continue
        if kind == "raw":
            out.append(str(payload))
            continue
        header_prefix, header_attrs, fname, body = payload  # type: ignore[misc]
        rec = fn_records[fname]
        section = str(rec["section"])
        add_minsize = bool(rec["add_minsize"])
        force_noinline = bool(rec["force_noinline"])
        is_small_leaf = bool(rec["is_small_leaf"])
        explicit_hot = bool(rec["explicit_hot"])
        has_loop = bool(rec["has_loop"])
        has_explicit_inline = bool(rec["has_explicit_inline"])
        promoted_hot = bool(rec.get("promoted_hot", False))

        if force_all_minsize and not is_small_leaf:
            add_minsize = True

        # Cross-tier protection: prevent cold .flash.text callers from pulling hot IRAM kernels
        # back into XIP Flash, while keeping `@inline` helpers freely inlineable into IRAM callers.
        if section == ".iram1.text" and is_user_shard:
            if explicit_hot or promoted_hot or (has_loop and not has_explicit_inline):
                force_noinline = True

        if is_user_shard:
            if section == ".iram1.text":
                hot_funcs.append(fname)
            else:
                cold_funcs.append(fname)

        new_header = transform_function_header(
            header_prefix, header_attrs, section, add_minsize, force_noinline=force_noinline
        )
        out.append(new_header)
        out.extend(body)

    return "\n".join(out) + "\n", bounds_traps, overflow_traps


def _global_has_external_linkage(line: str) -> bool:
    """Inspect only the linkage prefix between `=` and `global`/`constant` (never string contents)."""
    m = GLOBAL_DEF_PREFIX_RE.match(line)
    if not m:
        return False
    rhs = m.group(2)
    kw_m = re.search(r"\b(global|constant)\b", rhs)
    if not kw_m:
        return False
    return bool(re.search(r"\bexternal\b", rhs[: kw_m.start()]))


def extract_entry_symbol_and_data(entry_ll: str, entry: str | None = None) -> tuple[str, str]:
    """
    From Blood's 0004-entry.ll:
      - Locate and validate the exact mangled Blood entry function (`@blood$<pkg>_<entry>$<hex>`)
      - Reject missing OR ambiguous matches cleanly
      - Verify its declaration is zero-arg `fastcc` returning `i8` or `void`
      - Preserve all non-external constant/global definitions (parsing linkage separately from string data)
    """
    candidates = re.findall(
        r"call\s+(?:fastcc\s+)?(?:zeroext\s+|noundef\s+)?(i8|void)\s+(@blood\$[^\s(]+)\(\s*\)",
        entry_ll,
    )
    if not candidates:
        raise RuntimeError("Could not find zero-argument Blood entry call target in 0004-entry.ll")

    seen_syms: set[str] = set()
    uniq_candidates: list[tuple[str, str]] = []
    for ret_ty, sym in candidates:
        if sym not in seen_syms:
            seen_syms.add(sym)
            uniq_candidates.append((ret_ty, sym))

    matched: list[tuple[str, str]] = []
    if entry:
        root_ns = entry.split(".", 1)[0]
        exact_re = re.compile(rf"^blood\${re.escape(root_ns)}_{re.escape(entry)}\$[0-9a-f]+$")
        pkg_re = re.compile(rf"^blood\$(?:[A-Za-z0-9]+_)?{re.escape(entry)}\$[0-9a-f]+$")
        pkg_u_re = re.compile(rf"^blood\$[A-Za-z0-9_]+_{re.escape(entry)}\$[0-9a-f]+$")

        exact_hits = [(r, s) for r, s in uniq_candidates if exact_re.match(s[1:])]
        if exact_hits:
            matched = exact_hits
        else:
            pkg_hits = [(r, s) for r, s in uniq_candidates if pkg_re.match(s[1:])]
            if pkg_hits:
                matched = pkg_hits
            else:
                matched = [(r, s) for r, s in uniq_candidates if pkg_u_re.match(s[1:])]

        if not matched:
            avail = ", ".join(s for _, s in uniq_candidates)
            raise RuntimeError(
                f"Entry `{entry}` not found in 0004-entry.ll (found calls: {avail})"
            )
        if len(matched) > 1:
            ambig = ", ".join(s for _, s in matched)
            raise RuntimeError(
                f"Ambiguous entry `{entry}` in 0004-entry.ll (matched multiple symbols: {ambig})"
            )
    else:
        if len(uniq_candidates) > 1:
            ambig = ", ".join(s for _, s in uniq_candidates)
            raise RuntimeError(
                f"Ambiguous entry in 0004-entry.ll without explicit entry name (found: {ambig})"
            )
        matched = uniq_candidates

    ret_ty, entry_sym = matched[0]
    decl_re = re.compile(
        rf"^\s*declare\s+(?:hidden\s+|internal\s+)?fastcc\s+(?:zeroext\s+|noundef\s+)*(i8|void)\s+{re.escape(entry_sym)}\(\s*\)",
        re.MULTILINE,
    )
    dm = decl_re.search(entry_ll)
    if not dm:
        raise RuntimeError(
            f"Unsupported entry declaration for {entry_sym}: expected zero-arg `fastcc` returning `i8` or `void`"
        )
    ret_i8 = dm.group(1) == "i8"

    kept_lines: list[str] = [RV32_DATALAYOUT, RV32_TRIPLE]
    for line in entry_ll.splitlines():
        if line.startswith("@") and "=" in line and not _global_has_external_linkage(line):
            kept_lines.append(strip_global_thread_local(line))

    if ret_i8:
        kept_lines.append(f"declare hidden fastcc noundef i8 {entry_sym}()")
        kept_lines.append(
            f'define dso_local i32 @esp_app_main() section ".flash.text" {{\n'
            f"  %rc = call fastcc noundef i8 {entry_sym}()\n"
            f"  %res = zext i8 %rc to i32\n"
            f"  ret i32 %res\n"
            f"}}\n"
        )
    else:
        kept_lines.append(f"declare hidden fastcc void {entry_sym}()")
        kept_lines.append(
            f'define dso_local i32 @esp_app_main() section ".flash.text" {{\n'
            f"  call fastcc void {entry_sym}()\n"
            f"  ret i32 0\n"
            f"}}\n"
        )
    return entry_sym, "\n".join(kept_lines) + "\n"


def parse_llvm_size(elf_path: str) -> dict[str, int]:
    out = run_cmd(["llvm-size", "-A", elf_path])
    sections: dict[str, int] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("."):
            try:
                sections[parts[0]] = int(parts[1])
            except ValueError:
                pass
    return sections


def build_blood_esp32c6(
    pkg_dir: Path,
    entry: str,
    out_dir: Path,
    name: str,
    tiering: str = "auto",
    opt_level: str = "O3",
    iram_patterns: list[str] | None = None,
    flash_patterns: list[str] | None = None,
    noinline_patterns: list[str] | None = None,
    keep_ir: bool = False,
    opt_label: str | None = None,
    wifi: bool = False,
    wifi_stack_kb: int = 64,
    ap_ssid: str | None = None,
    sta_ssid: str | None = None,
    sta_pass_file: Path | None = None,
    blobs_dir: Path | None = None,
    alwaysinline_patterns: list[str] | None = None,
    app_name: str | None = None,
) -> BuildStats:
    if not SAFE_NAME_RE.match(name) or ".." in name:
        raise ValueError(f"Unsafe artifact --name `{name}`: use only [A-Za-z0-9_.-] without `..`")
    validate_wifi_stack_kb(wifi_stack_kb)
    if sta_pass_file is not None and not sta_ssid:
        raise ValueError("--sta-pass-file requires --sta-ssid")

    t_total_start = time.perf_counter()
    iram_patterns = iram_patterns or []
    flash_patterns = flash_patterns or []
    noinline_patterns = noinline_patterns or []
    alwaysinline_patterns = alwaysinline_patterns or []

    repo_root = Path(__file__).resolve().parents[2]
    rt_dir = repo_root / "compiler" / "rt"
    wifi_rt_dir = repo_root / "compiler" / "wifi_rt"
    resolved_blobs_dir: Path | None = None
    if wifi:
        resolved_blobs_dir = resolve_wifi_blobs_dir(repo_root, blobs_dir)
        if sta_pass_file is not None and not Path(sta_pass_file).is_file():
            raise FileNotFoundError(f"Wi-Fi STA passphrase file not found: {sta_pass_file}")

    blood_bin = find_blood_bin()
    rust_lld = find_rust_lld()
    esptool_bin = find_esptool()

    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix=f".work_{name}_", dir=out_dir))

    try:
        ir_dir = work_dir / "blood_ir"

        # Stage 1: Blood frontend + BIR static proof elision -> LLVM IR shards
        t0 = time.perf_counter()
        env = os.environ.copy()
        env["PATH"] = f"{Path(blood_bin).parent}:{env.get('PATH', '')}"
        run_cmd(
            [
                blood_bin,
                "build",
                entry,
                "--release",
                "--emit",
                "ir",
                "--target",
                "wasm32-unknown-unknown",
                "-o",
                str(ir_dir),
            ],
            cwd=str(pkg_dir),
            env=env,
        )
        t_blood_ir = (time.perf_counter() - t0) * 1000.0

        # Stage 2: Retarget Blood shards to RV32IMAC + Hot-IRAM/Cold-Flash section placement
        t1 = time.perf_counter()
        rv32_ir_dir = work_dir / "rv32_ir"
        rv32_ir_dir.mkdir()

        hot_funcs: list[str] = []
        cold_funcs: list[str] = []
        user_bounds_traps = 0
        user_overflow_traps = 0
        force_all_minsize = opt_level in ("Os", "Oz")

        link_inputs: list[str] = []
        rt_link_inputs: list[str] = []

        if wifi:
            clang_wifi_base = [
                "clang",
                "--target=riscv32-unknown-none-elf",
                "-march=rv32imac_zicsr_zifencei",
                "-mabi=ilp32",
                "-ffreestanding",
                "-nostdlib",
                "-fno-builtin",
                "-fomit-frame-pointer",
                f"-I{wifi_rt_dir}",
            ]
            blood_rt_extra: list[str] = []
            if opt_label:
                blood_rt_extra.append(f'-DBENCH_OPT_LABEL="{c_escape_bytes(opt_label)}"')
            if app_name:
                blood_rt_extra.append(f'-DBLOOD_ESP_APP_NAME="{c_escape_bytes(app_name)}"')
            if ap_ssid:
                blood_rt_extra.append(f'-DBLOOD_WIFI_AP_SSID="{c_escape_bytes(ap_ssid)}"')

            creds_h: Path | None = None
            if sta_ssid:
                sta_pass = ""
                if sta_pass_file is not None:
                    sta_pass = Path(sta_pass_file).read_text(encoding="utf-8").rstrip("\r\n")
                creds_h = _write_wifi_creds_header(work_dir, sta_ssid, sta_pass)
                blood_rt_extra.extend(["-include", str(creds_h)])

            blood_rt_ll = rv32_ir_dir / "blood_rt_wifi.ll"
            try:
                run_cmd(
                    clang_wifi_base
                    + blood_rt_extra
                    + [
                        f"-{opt_level}",
                        "-emit-llvm",
                        "-S",
                        str(wifi_rt_dir / "blood_rt_wifi.c"),
                        "-o",
                        str(blood_rt_ll),
                    ]
                )
            finally:
                if creds_h is not None:
                    creds_h.unlink(missing_ok=True)

            rt_text = blood_rt_ll.read_text()
            clang_features = extract_clang_target_features(rt_text)
            blood_rt_ll.write_text(_mark_hot_leaf_intrinsics_alwaysinline(rt_text))
            rt_link_inputs.append(str(blood_rt_ll))
        else:
            # Compile ESP32-C6 intrinsics & minimal Blood embedded runtime to LLVM IR FIRST
            # so we extract Clang's exact RV32 target-features string for 100% LTO inline compatibility!
            clang_rv32_ir = [
                "clang",
                "--target=riscv32-unknown-none-elf",
                "-march=rv32imac_zicsr_zifencei",
                "-mabi=ilp32",
                f"-{opt_level}",
                "-ffreestanding",
                "-nostdlib",
                "-fno-builtin",
                "-fomit-frame-pointer",
                "-emit-llvm",
                "-S",
                f"-I{rt_dir}",
            ]
            if opt_label:
                clang_rv32_ir.append(f'-DBENCH_OPT_LABEL="{opt_label}"')
            if app_name:
                clang_rv32_ir.append(f'-DBLOOD_ESP_APP_NAME="{c_escape_bytes(app_name)}"')
            esp_intr_ll = rv32_ir_dir / "esp_intrinsics.ll"
            blood_rt_ll = rv32_ir_dir / "blood_rt_embedded.ll"
            run_cmd(clang_rv32_ir + [str(rt_dir / "esp_intrinsics.c"), "-o", str(esp_intr_ll)])
            run_cmd(clang_rv32_ir + [str(rt_dir / "blood_rt_embedded.c"), "-o", str(blood_rt_ll)])
            intr_text = esp_intr_ll.read_text()
            clang_features = extract_clang_target_features(intr_text)

            # Mark hot leaf hardware intrinsics `alwaysinline` in esp_intrinsics.ll so
            # Blood's MMIO read/write and cycle reads ALWAYS collapse to 1 RV32 instruction!
            esp_intr_ll.write_text(_mark_hot_leaf_intrinsics_alwaysinline(intr_text))
            rt_link_inputs.extend([str(esp_intr_ll), str(blood_rt_ll)])

        all_ll_files = sorted(ir_dir.glob("*.ll"))
        shard_entries: list[tuple[Path, str, bool]] = []
        for ll_file in all_ll_files:
            fname = ll_file.name
            if fname.endswith("-rt.ll"):
                continue
            is_user = (
                ("shard_" in fname)
                and ("shard_std_" not in fname)
                and ("const_shard" not in fname)
                and ("glue_shard" not in fname)
            )
            shard_entries.append((ll_file, ll_file.read_text(), is_user))

        cross_shard_hot = compute_cross_shard_hot_set(
            [text for ll_f, text, is_u in shard_entries if is_u and not ll_f.name.endswith("-entry.ll")],
            tiering=tiering,
            iram_patterns=iram_patterns,
            flash_patterns=flash_patterns,
            noinline_patterns=noinline_patterns,
        )

        for ll_file, text, is_user in shard_entries:
            fname = ll_file.name
            if fname.endswith("-entry.ll"):
                _, wrapper_ll = extract_entry_symbol_and_data(text, entry=entry)
                out_ll = rv32_ir_dir / fname
                out_ll.write_text(wrapper_ll)
                link_inputs.append(str(out_ll))
                continue

            new_text, btraps, otraps = retarget_blood_shard(
                text,
                is_user_shard=is_user,
                tiering=tiering,
                iram_patterns=iram_patterns,
                flash_patterns=flash_patterns,
                noinline_patterns=noinline_patterns,
                hot_funcs=hot_funcs,
                cold_funcs=cold_funcs,
                target_features=clang_features,
                force_all_minsize=force_all_minsize,
                cross_shard_hot=cross_shard_hot,
            )
            if is_user:
                user_bounds_traps += btraps
                user_overflow_traps += otraps
                if alwaysinline_patterns:
                    new_text = promote_alwaysinline_functions(new_text, alwaysinline_patterns)
            out_ll = rv32_ir_dir / fname
            out_ll.write_text(new_text)
            link_inputs.append(str(out_ll))

        link_inputs.extend(rt_link_inputs)

        t_retarget = (time.perf_counter() - t1) * 1000.0

        # Stage 3: Full-LTO Merge + Verify + Internalize + GlobalDCE + LLVM 23 Optimizer
        t2 = time.perf_counter()
        linked_bc = work_dir / f"{name}_linked.bc"
        opt_ll = work_dir / f"{name}_opt.ll"
        opt_bc = work_dir / f"{name}_opt.bc"

        run_cmd(["llvm-link", "-o", str(linked_bc)] + link_inputs)

        # Preserve only hardware entry points and app descriptor so ALL dead std/rt code disappears!
        # Division libcalls stay alive through opt so llc can synthesize them if needed, and
        # rust-lld --gc-sections drops unused ESP_FLASH_FN(__*di3) sections at link time.
        if wifi:
            # Note: memcpy/memmove/memset/memcmp resolve from ESP32-C6 Mask ROM in wifi_rt/rom/esp32c6.rom.ld.
            keep_syms = ",".join([
                "esp_app_main",
                "esp_uart_flush",
                "blood_esp_app_desc",
                "__udivdi3",
                "__umoddi3",
                "__divdi3",
                "__moddi3",
            ])
        else:
            keep_syms = ",".join([
                "esp_app_main",
                "esp_early_hw_init",
                "esp_on_cpu_trap",
                "esp_uart_flush",
                "blood_esp_app_desc",
                "memcpy",
                "memmove",
                "memset",
                "memcmp",
                "__udivdi3",
                "__umoddi3",
                "__divdi3",
                "__moddi3",
            ])
        # LLVM 23 removed `default<Oz>` in favor of `default<O2>` + `optsize minsize` attrs
        opt_pass_level = "O2" if opt_level in ("Os", "Oz") else opt_level
        opt_pipeline = f"verify,internalize,globaldce,default<{opt_pass_level}>,globaldce,verify"
        run_cmd([
            "opt",
            f"-internalize-public-api-list={keep_syms}",
            f"-passes={opt_pipeline}",
            str(linked_bc),
            "-o",
            str(opt_bc),
        ])

        # Verify no live @llvm.wasm.* intrinsic references survived internalize+globaldce
        # (string constants and comments are excluded via strip_llvm_comments_and_strings)
        run_cmd(["llvm-dis", str(opt_bc), "-o", str(opt_ll)])
        post_dce_ir = opt_ll.read_text()
        live_wasm = [
            l.strip()
            for l in post_dce_ir.splitlines()
            if has_live_wasm_intrinsic_ref(l, skip_declare=False)
        ]
        if live_wasm:
            raise RuntimeError(
                "Unsupported @llvm.wasm.* intrinsic(s) survived dead-code elimination into live RV32 code:\n  "
                + "\n  ".join(live_wasm[:5])
            )
        if keep_ir:
            (out_dir / f"{name}_opt.ll").write_text(post_dce_ir)
        t_lto_opt = (time.perf_counter() - t2) * 1000.0

        # Stage 4: RV32IMAC Codegen (llc) + Link (rust-lld) + ESP32-C6 Image (esptool)
        t3 = time.perf_counter()
        app_o = work_dir / f"{name}.o"
        elf_path = out_dir / f"{name}.elf"
        bin_path = out_dir / f"{name}.bin"

        llc_opt = "-O3" if opt_level in ("O3", "O2") else "-O2"
        llc_cmd = [
            "llc",
            "-mtriple=riscv32-unknown-none-elf",
            f"-mcpu={RV32_CPU}",
            f"-mattr={RV32_FEATURES}",
            "-relocation-model=static",
            llc_opt,
            "--function-sections",
            "--data-sections",
            "--stack-size-section",
            "--filetype=obj",
        ]
        # ESP32-C6 HP Core microarchitecture: align hot RV32C functions and loop headers
        # to 4-byte fetch boundaries and run post-RA in-order scheduling to hide 1-cycle
        # load-use latency on tight loops.
        if opt_level in ("O3", "O2"):
            llc_cmd.extend(["--align-loops=4", "--align-all-functions=2", "--enable-post-misched=true"])
        llc_cmd.extend([str(opt_bc), "-o", str(app_o)])
        run_cmd(llc_cmd)

        if wifi:
            assert resolved_blobs_dir is not None
            start_o = work_dir / "start_wifi.o"
            wifi_osi_o = work_dir / "wifi_osi.o"
            wifi_phy_o = work_dir / "wifi_phy_c6.o"
            flash_store_o = work_dir / "flash_store.o"

            run_cmd(clang_wifi_base + ["-c", str(wifi_rt_dir / "start_wifi.S"), "-o", str(start_o)])
            for src_name, obj_path in (
                ("wifi_osi.c", wifi_osi_o),
                ("wifi_phy_c6.c", wifi_phy_o),
                ("flash_store.c", flash_store_o),
            ):
                run_cmd(
                    clang_wifi_base
                    + ["-O2", "-ffunction-sections", "-fdata-sections", "-fstack-size-section", "-c", str(wifi_rt_dir / src_name), "-o", str(obj_path)]
                )

            rom_scripts = [wifi_rt_dir / "rom" / rom_ld for rom_ld in WIFI_ROM_SCRIPTS]
            group_inputs = [app_o, wifi_osi_o, wifi_phy_o, flash_store_o] + [
                resolved_blobs_dir / blob for blob in WIFI_BLOBS
            ]
            run_cmd(
                build_wifi_lld_cmd(
                    lld_bin=rust_lld,
                    linker_script=wifi_rt_dir / "esp32c6_wifi.ld",
                    rom_scripts=rom_scripts,
                    start_obj=start_o,
                    group_inputs=group_inputs,
                    out_elf=elf_path,
                    wifi_stack_kb=wifi_stack_kb,
                )
            )
        else:
            start_o = work_dir / "start.o"
            run_cmd([
                "clang",
                "--target=riscv32-unknown-none-elf",
                "-march=rv32imac_zicsr_zifencei",
                "-mabi=ilp32",
                "-ffreestanding",
                "-nostdlib",
                "-c",
                str(rt_dir / "start.S"),
                "-o",
                str(start_o),
            ])
            run_cmd(build_lld_cmd(rust_lld, rt_dir / "esp32c6.ld", [start_o, app_o], elf_path))

        run_cmd([
            esptool_bin,
            "--chip",
            "esp32c6",
            "elf2image",
            "--flash-mode",
            "dio",
            "--flash-freq",
            "80m",
            "--flash-size",
            "16MB",
            "-o",
            str(bin_path),
            str(elf_path),
        ])
        t_codegen_link = (time.perf_counter() - t3) * 1000.0
        t_total = (time.perf_counter() - t_total_start) * 1000.0

        sections = parse_llvm_size(str(elf_path))
        bin_bytes = bin_path.stat().st_size

        return BuildStats(
            entry=entry,
            tiering=tiering,
            opt_level=opt_level,
            blood_ir_ms=round(t_blood_ir, 1),
            retarget_ms=round(t_retarget, 1),
            lto_opt_ms=round(t_lto_opt, 1),
            codegen_link_ms=round(t_codegen_link, 1),
            total_ms=round(t_total, 1),
            hot_iram_functions=hot_funcs,
            cold_flash_functions=cold_funcs,
            prover_bounds_traps_in_user_ir=user_bounds_traps,
            prover_overflow_traps_in_user_ir=user_overflow_traps,
            elf_path=str(elf_path),
            bin_path=str(bin_path),
            bin_bytes=bin_bytes,
            sections=sections,
        )
    finally:
        if not keep_ir:
            shutil.rmtree(work_dir, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Compile a Blood package to native ESP32-C6 RV32IMAC firmware")
    ap.add_argument("pkg_dir", type=Path, help="Path to Blood package directory")
    ap.add_argument("entry", help="Blood entry function (e.g., blinky.main)")
    ap.add_argument("-o", "--out-dir", type=Path, default=Path("build"), help="Output directory")
    ap.add_argument("--name", default="firmware", help="Output base name (.elf/.bin)")
    ap.add_argument("--tiering", choices=["auto", "flash", "iram"], default="auto", help="Hot-IRAM / Cold-Flash tiering mode")
    ap.add_argument("--opt", choices=["O3", "O2", "Os", "Oz"], default="O3", help="LLVM LTO optimization level")
    ap.add_argument("--iram-fn", action="append", default=[], help="Substring pattern forcing functions into .iram1.text")
    ap.add_argument("--flash-fn", action="append", default=[], help="Substring pattern forcing functions into .flash.text")
    ap.add_argument("--noinline-fn", action="append", default=[], help="Substring pattern marking functions noinline")
    ap.add_argument("--alwaysinline-fn", action="append", default=[], help="Substring pattern promoting matching @blood$... functions to alwaysinline")
    ap.add_argument("--keep-ir", action="store_true", help="Keep optimized LLVM IR (.ll) in output directory")
    ap.add_argument("--opt-label", default=None, help="Optional BENCH_OPT_LABEL string passed to C intrinsics")
    ap.add_argument("--wifi", action="store_true", help="Enable bare-metal ESP32-C6 Wi-Fi + QSPI Flash runtime and RF blobs")
    ap.add_argument("--wifi-stack-kb", type=int, default=64, help="Wi-Fi main stack size in KiB (16..256, default 64)")
    ap.add_argument("--ap-ssid", default=None, help="Override default SoftAP SSID (Wi-Fi mode)")
    ap.add_argument("--sta-ssid", default=None, help="Connect in Wi-Fi STA mode to this SSID (Wi-Fi mode)")
    ap.add_argument("--sta-pass-file", type=Path, default=None, help="Path to file containing Wi-Fi STA passphrase (never logged)")
    ap.add_argument("--blobs-dir", type=Path, default=None, help="Directory containing the 12 Espressif ESP32-C6 Wi-Fi RF .a blobs")
    ap.add_argument("--app-name", default=None, help="Optional BLOOD_ESP_APP_NAME string for esp_app_desc_t")
    ap.add_argument("--json", action="store_true", help="Print JSON build report")
    args = ap.parse_args()

    stats = build_blood_esp32c6(
        pkg_dir=args.pkg_dir.resolve(),
        entry=args.entry,
        out_dir=args.out_dir.resolve(),
        name=args.name,
        tiering=args.tiering,
        opt_level=args.opt,
        iram_patterns=args.iram_fn,
        flash_patterns=args.flash_fn,
        noinline_patterns=args.noinline_fn,
        keep_ir=args.keep_ir,
        opt_label=args.opt_label,
        wifi=args.wifi,
        wifi_stack_kb=args.wifi_stack_kb,
        ap_ssid=args.ap_ssid,
        sta_ssid=args.sta_ssid,
        sta_pass_file=args.sta_pass_file.resolve() if args.sta_pass_file else None,
        blobs_dir=args.blobs_dir.resolve() if args.blobs_dir else None,
        alwaysinline_patterns=args.alwaysinline_fn,
        app_name=args.app_name,
    )

    if args.json:
        print(json.dumps(asdict(stats), indent=2))
    else:
        print(f"Built {stats.entry} -> {stats.bin_path} ({stats.bin_bytes} bytes) in {stats.total_ms:.0f} ms")
        print(f"  Timing: blood-ir={stats.blood_ir_ms}ms  retarget={stats.retarget_ms}ms  lto-opt={stats.lto_opt_ms}ms  llc+lld={stats.codegen_link_ms}ms")
        print(f"  Tiering={stats.tiering} ({stats.opt_level}): IRAM hot fns={len(stats.hot_iram_functions)}, Flash cold fns={len(stats.cold_flash_functions)}")
        print(f"  Prover traps in user IR: bounds={stats.prover_bounds_traps_in_user_ir}, overflow={stats.prover_overflow_traps_in_user_ir}")
        for sec, sz in stats.sections.items():
            if sec.startswith((".flash", ".iram", ".dram")):
                print(f"  {sec:16s} {sz:8d} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
