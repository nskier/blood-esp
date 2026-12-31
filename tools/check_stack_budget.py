#!/usr/bin/env python3
"""Lightweight stack-budget regression check for blood-esp RV32IMAC ELFs.

Reads exact compiler-emitted `.stack_sizes` entries (keyed by address to avoid
duplicate `static` symbol collisions) and traverses the direct RV32IMAC call
graph from a configured root (default `_start`).

IMPORTANT SOUNDNESS BOUNDARY:
This tool is a fast regression gate, NOT a full standalone ELF analyzer or
formal WCET/WCSU prover. Every peak estimate is an INCOMPLETE LOWER BOUND when
any reachable function lacks `.stack_sizes` (e.g. precompiled Wi-Fi blobs or
hand-written assembly), makes indirect calls, calls Mask ROM, participates in
recursion/cycles, uses dynamic SP/VLAs, or executes under unmodeled ISR stacks.
"""

from __future__ import annotations

import argparse
import bisect
import json
import re
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

ROM_LO = 0x4000_0000
ROM_HI = 0x4008_0000

RE_SEC = re.compile(
    r"^\s*\[\s*(\d+)\]\s+(\S+)\s+(\S+)\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+\S+\s+(\S*)"
)
RE_SYM = re.compile(
    r"^\s*\d+:\s+([0-9a-fA-F]+)\s+(\d+|0x[0-9a-fA-F]+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s*(.*)$"
)
RE_INSN = re.compile(r"^\s*([0-9a-fA-F]+):\s+([a-z0-9_.]+)(?:\s+(.*))?$")
RE_HEX_TARGET = re.compile(r"0x([0-9a-fA-F]+)")
RE_AUIPC = re.compile(r"^([a-z0-9]+),\s*(0x[0-9a-fA-F]+|-?\d+)$")
RE_JALR = re.compile(r"^([a-z0-9]+),\s*(-?(?:0x[0-9a-fA-F]+|\d+))\(([a-z0-9]+)\)$")
RE_CJALR = re.compile(r"^([a-z0-9]+)$")

DEFAULT_BUDGET_PATH = Path(__file__).resolve().parent / "stack_budgets.json"


def _parse_int(tok: str) -> int:
    return int(tok, 0)


def parse_sections(elf: Path) -> tuple[dict[str, dict[str, Any]], set[int]]:
    out = subprocess.check_output(["llvm-readelf", "-S", "--wide", str(elf)], text=True)
    sections: dict[str, dict[str, Any]] = {}
    exec_indices: set[int] = set()
    for line in out.splitlines():
        m = RE_SEC.match(line)
        if not m:
            continue
        idx = int(m.group(1))
        name = m.group(2)
        addr = int(m.group(4), 16)
        off = int(m.group(5), 16)
        size = int(m.group(6), 16)
        flags = m.group(7)
        sections[name] = {"index": idx, "addr": addr, "offset": off, "size": size, "flags": flags}
        if "X" in flags and size > 0:
            exec_indices.add(idx)
    return sections, exec_indices


def parse_symbols(
    elf: Path, exec_indices: set[int]
) -> tuple[dict[int, dict[str, Any]], dict[int, str], dict[str, int]]:
    out = subprocess.check_output(["llvm-readelf", "--syms", "--wide", str(elf)], text=True)
    funcs: dict[int, dict[str, Any]] = {}
    rom_syms: dict[int, str] = {}
    linker_syms: dict[str, int] = {}
    interested_linker = {
        "_stack_top",
        "_blood_arena_end",
        "_wifi_heap_end",
        "_wifi_heap_start",
        "_wifi_resolved_stack_size",
        "_bss_end",
        "_data_end",
    }

    for line in out.splitlines():
        m = RE_SYM.match(line)
        if not m:
            continue
        addr = int(m.group(1), 16)
        size = _parse_int(m.group(2))
        stype = m.group(3)
        bind = m.group(4)
        ndx = m.group(6)
        name = m.group(7).strip()
        if not name:
            continue
        if name in interested_linker:
            linker_syms[name] = addr
        if ndx == "ABS":
            if ROM_LO <= addr < ROM_HI:
                rom_syms.setdefault(addr, name)
            continue
        if not ndx.isdigit():
            continue
        sec_idx = int(ndx)
        if sec_idx not in exec_indices:
            continue
        if stype == "FUNC" or (
            stype == "NOTYPE" and (name == "_start" or name.startswith("_irq_") or name.startswith("_swint"))
        ):
            if addr not in funcs or (size > funcs[addr]["size"]) or (
                funcs[addr]["bind"] == "LOCAL" and bind == "GLOBAL"
            ):
                funcs[addr] = {"addr": addr, "size": size, "name": name, "bind": bind, "sec": sec_idx}

    # Infer size for 0-size asm/NOTYPE entries from next symbol in same section.
    by_sec: dict[int, list[int]] = {}
    for addr, info in funcs.items():
        by_sec.setdefault(info["sec"], []).append(addr)
    for addrs in by_sec.values():
        addrs.sort()
        for i, a in enumerate(addrs):
            if funcs[a]["size"] == 0 and i + 1 < len(addrs):
                funcs[a]["size"] = max(2, addrs[i + 1] - a)
    return funcs, rom_syms, linker_syms


def parse_stack_sizes_raw(elf: Path, sections: dict[str, dict[str, Any]]) -> dict[int, int]:
    sec = sections.get(".stack_sizes")
    if sec is None or sec["size"] == 0:
        raise RuntimeError(
            f"{elf}: missing `.stack_sizes` section. Rebuild with blood-esp (llc --stack-size-section / clang -fstack-size-section)."
        )
    data = elf.read_bytes()[sec["offset"] : sec["offset"] + sec["size"]]
    pos = 0
    n = len(data)
    sizes: dict[int, int] = {}
    while pos + 4 <= n:
        addr = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        val = 0
        shift = 0
        while pos < n:
            b = data[pos]
            pos += 1
            val |= (b & 0x7F) << shift
            if (b & 0x80) == 0:
                break
            shift += 7
        if addr != 0:
            sizes[addr] = max(sizes.get(addr, 0), val)
    return sizes


def extract_direct_calls(
    elf: Path, funcs: dict[int, dict[str, Any]], rom_syms: dict[int, str]
) -> tuple[dict[int, set[int]], dict[int, set[str]], dict[int, int]]:
    out = subprocess.check_output(
        ["llvm-objdump", "-d", "-M", "no-aliases", "--no-show-raw-insn", str(elf)],
        text=True,
    )
    starts = sorted(funcs.keys())
    direct_calls: dict[int, set[int]] = {a: set() for a in starts}
    rom_calls: dict[int, set[str]] = {a: set() for a in starts}
    indirect_counts: dict[int, int] = {a: 0 for a in starts}

    cur_fn: int | None = None
    cur_end = 0
    auipc_regs: dict[str, int] = {}
    recent_ops: list[str] = []

    for line in out.splitlines():
        m = RE_INSN.match(line)
        if not m:
            auipc_regs.clear()
            recent_ops.clear()
            continue
        pc = int(m.group(1), 16)
        op = m.group(2)
        ops = (m.group(3) or "").split("#")[0].split("<")[0].strip()

        if cur_fn is None or not (cur_fn <= pc < cur_end):
            idx = bisect.bisect_right(starts, pc) - 1
            if idx < 0:
                continue
            cand = starts[idx]
            cend = cand + max(funcs[cand]["size"], 2)
            if not (cand <= pc < cend):
                cur_fn = None
                continue
            cur_fn = cand
            cur_end = cend
            auipc_regs.clear()
            recent_ops.clear()

        if op == "auipc":
            am = RE_AUIPC.match(ops)
            if am:
                imm = _parse_int(am.group(2))
                auipc_regs[am.group(1)] = (pc + (imm << 12)) & 0xFFFF_FFFF
        elif op in ("jal", "c.jal", "c.j"):
            hm = RE_HEX_TARGET.search(ops)
            if hm:
                tgt = int(hm.group(1), 16)
                if not (cur_fn <= tgt < cur_end):
                    if tgt in funcs:
                        direct_calls[cur_fn].add(tgt)
                    elif tgt in rom_syms:
                        rom_calls[cur_fn].add(rom_syms[tgt])
            auipc_regs.clear()
        elif op == "jalr":
            jm = RE_JALR.match(ops)
            if jm:
                rd, imm_s, rs1 = jm.group(1), jm.group(2), jm.group(3)
                imm = _parse_int(imm_s)
                if rd == "zero" and rs1 == "ra" and imm == 0:
                    pass  # return
                elif rs1 in auipc_regs:
                    tgt = (auipc_regs[rs1] + imm) & 0xFFFF_FFFF
                    if not (cur_fn <= tgt < cur_end):
                        if tgt in funcs:
                            direct_calls[cur_fn].add(tgt)
                        elif tgt in rom_syms:
                            rom_calls[cur_fn].add(rom_syms[tgt])
                        else:
                            indirect_counts[cur_fn] += 1
                else:
                    # Switch jump-table heuristic: scaled index load right before `jr reg`
                    is_switch = (
                        rd == "zero"
                        and imm == 0
                        and any(r in ("slli", "c.slli") for r in recent_ops[-5:])
                        and any(r in ("lw", "c.lw", "lhu", "lh") for r in recent_ops[-3:])
                    )
                    if not is_switch:
                        indirect_counts[cur_fn] += 1
            auipc_regs.clear()
        elif op in ("c.jalr", "c.jr"):
            cm = RE_CJALR.match(ops)
            rs1 = cm.group(1) if cm else ""
            if op == "c.jr" and rs1 == "ra":
                pass  # return
            else:
                is_switch = (
                    op == "c.jr"
                    and any(r in ("slli", "c.slli") for r in recent_ops[-5:])
                    and any(r in ("lw", "c.lw", "lhu", "lh") for r in recent_ops[-3:])
                )
                if not is_switch:
                    indirect_counts[cur_fn] += 1
            auipc_regs.clear()
        else:
            # Invalidate auipc tracking on writes to that register or branches.
            if op.startswith(("b", "c.b")):
                auipc_regs.clear()
            elif ops:
                dst_reg = ops.split(",")[0].strip()
                auipc_regs.pop(dst_reg, None)

        recent_ops.append(op)
        if len(recent_ops) > 8:
            del recent_ops[:-8]

    return direct_calls, rom_calls, indirect_counts


def tarjan_cycles(nodes: set[int], adj: dict[int, set[int]]) -> list[list[int]]:
    index = 0
    indices: dict[int, int] = {}
    lowlink: dict[int, int] = {}
    stack: list[int] = []
    on_stack: set[int] = set()
    sccs: list[list[int]] = []

    sys.setrecursionlimit(max(sys.getrecursionlimit(), len(nodes) * 4 + 1000))

    def strongconnect(v: int) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, ()):
            if w not in nodes:
                continue
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[int] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1 or v in adj.get(v, ()):
                sccs.append(comp)

    for n in sorted(nodes):
        if n not in indices:
            strongconnect(n)
    return sccs


def infer_linker_stack_bytes(linker_syms: dict[str, int]) -> tuple[int | None, str]:
    top = linker_syms.get("_stack_top")
    if "_wifi_heap_end" in linker_syms and top is not None:
        return max(0, top - linker_syms["_wifi_heap_end"]), "_stack_top - _wifi_heap_end"
    if "_wifi_resolved_stack_size" in linker_syms:
        return linker_syms["_wifi_resolved_stack_size"], "_wifi_resolved_stack_size"
    if "_blood_arena_end" in linker_syms and top is not None:
        return max(0, top - linker_syms["_blood_arena_end"]), "_stack_top - _blood_arena_end (shared SRAM headroom)"
    return None, "unavailable"


def analyze_elf(elf: Path, root_name: str = "_start", top_n: int = 10) -> dict[str, Any]:
    sections, exec_indices = parse_sections(elf)
    funcs, rom_syms, linker_syms = parse_symbols(elf, exec_indices)
    stack_sizes = parse_stack_sizes_raw(elf, sections)
    direct_calls, rom_calls, indirect_counts = extract_direct_calls(elf, funcs, rom_syms)

    root_matches = [a for a, info in funcs.items() if info["name"] == root_name]
    if not root_matches:
        raise RuntimeError(f"Root symbol {root_name!r} not found in executable sections of {elf}")
    root_addr = root_matches[0]

    # BFS reachable set
    reachable: set[int] = set()
    queue = [root_addr]
    while queue:
        u = queue.pop()
        if u in reachable:
            continue
        reachable.add(u)
        for v in direct_calls.get(u, ()):
            if v not in reachable:
                queue.append(v)

    sccs = tarjan_cycles(reachable, direct_calls)
    cyclic_names = [[funcs[a]["name"] for a in comp] for comp in sccs]

    # Longest-path DP breaking cycle back-edges once.
    memo: dict[int, tuple[int, list[int]]] = {}
    visiting: set[int] = set()

    def dfs(u: int) -> tuple[int, list[int]]:
        if u in memo:
            return memo[u]
        visiting.add(u)
        own = stack_sizes.get(u, 0)
        best_child = 0
        best_tail: list[int] = []
        for v in sorted(direct_calls.get(u, ())):
            if v in visiting:
                continue
            c_cost, c_path = dfs(v)
            if c_cost > best_child or (c_cost == best_child and not best_tail and c_path):
                best_child = c_cost
                best_tail = c_path
        visiting.remove(u)
        res = (own + best_child, [u] + best_tail)
        if not visiting:
            memo[u] = res
        return res

    peak_bytes, chain_addrs = dfs(root_addr)
    unknown_funcs = sorted(
        funcs[a]["name"] for a in reachable if a not in stack_sizes
    )
    ind_total = sum(indirect_counts.get(a, 0) for a in reachable)
    rom_list = sorted({r for a in reachable for r in rom_calls.get(a, ())})

    is_incomplete = bool(unknown_funcs or ind_total or cyclic_names or rom_list)
    completeness = "INCOMPLETE_LOWER_BOUND" if is_incomplete else "DIRECT_CALL_GRAPH_ONLY"

    largest = sorted(
        ((sz, funcs[a]["name"] if a in funcs else f"0x{a:08x}", a) for a, sz in stack_sizes.items()),
        key=lambda x: (-x[0], x[1]),
    )[:top_n]
    max_frame_bytes = largest[0][0] if largest else 0
    max_frame_name = largest[0][1] if largest else ""

    linker_bytes, linker_src = infer_linker_stack_bytes(linker_syms)

    return {
        "elf": str(elf),
        "root": root_name,
        "root_addr": f"0x{root_addr:08x}",
        "completeness": completeness,
        "estimated_peak_bytes": peak_bytes,
        "max_frame_bytes": max_frame_bytes,
        "max_frame_func": max_frame_name,
        "linker_stack_bytes": linker_bytes,
        "linker_stack_source": linker_src,
        "reachable_funcs": len(reachable),
        "stack_sizes_entries": len(stack_sizes),
        "unknown_frame_funcs": unknown_funcs,
        "unknown_frame_count": len(unknown_funcs),
        "indirect_calls_count": ind_total,
        "cyclic_sccs": cyclic_names,
        "cycles_count": len(cyclic_names),
        "rom_callees": rom_list,
        "rom_callees_count": len(rom_list),
        "critical_chain": [
            {
                "name": funcs[a]["name"],
                "addr": f"0x{a:08x}",
                "own_frame": stack_sizes.get(a),
                "has_meta": a in stack_sizes,
            }
            for a in chain_addrs
        ],
        "largest_frames": [
            {"name": name, "addr": f"0x{addr:08x}", "frame_bytes": sz}
            for sz, name, addr in largest
        ],
    }


def evaluate_budget(report: dict[str, Any], budget: dict[str, Any]) -> tuple[bool, list[str]]:
    failures: list[str] = []
    isr_overlay = int(budget.get("isr_overlay_bytes", 0))
    effective_peak = report["estimated_peak_bytes"] + isr_overlay

    if "max_peak_bytes" in budget and budget["max_peak_bytes"] is not None:
        cap = int(budget["max_peak_bytes"])
        if effective_peak > cap:
            failures.append(
                f"estimated peak {effective_peak} B (direct {report['estimated_peak_bytes']} B + ISR {isr_overlay} B) exceeds max_peak_bytes {cap} B"
            )
    if "max_func_frame_bytes" in budget and budget["max_func_frame_bytes"] is not None:
        fcap = int(budget["max_func_frame_bytes"])
        if report["max_frame_bytes"] > fcap:
            failures.append(
                f"largest frame {report['max_frame_bytes']} B ({report['max_frame_func']}) exceeds max_func_frame_bytes {fcap} B"
            )
    if budget.get("check_linker_stack", False):
        lbytes = report["linker_stack_bytes"]
        if lbytes is None:
            failures.append("linker_stack_bytes unavailable for check_linker_stack=true")
        elif effective_peak > lbytes:
            failures.append(
                f"estimated peak {effective_peak} B exceeds linker reserved stack {lbytes} B ({report['linker_stack_source']})"
            )
    if "max_indirect_calls" in budget and budget["max_indirect_calls"] is not None:
        icap = int(budget["max_indirect_calls"])
        if report["indirect_calls_count"] > icap:
            failures.append(
                f"reachable indirect calls {report['indirect_calls_count']} exceeds max_indirect_calls {icap}"
            )
    if "max_cycles" in budget and budget["max_cycles"] is not None:
        ccap = int(budget["max_cycles"])
        if report["cycles_count"] > ccap:
            failures.append(
                f"reachable recursion cycles {report['cycles_count']} exceeds max_cycles {ccap}"
            )
    if "max_unknown_frame_funcs" in budget and budget["max_unknown_frame_funcs"] is not None:
        ucap = int(budget["max_unknown_frame_funcs"])
        if report["unknown_frame_count"] > ucap:
            failures.append(
                f"reachable functions missing .stack_sizes ({report['unknown_frame_count']}) exceeds max_unknown_frame_funcs {ucap}"
            )

    return len(failures) == 0, failures


def run_stack_check(
    elf: Path,
    *,
    example: str | None = None,
    budget_file: Path = DEFAULT_BUDGET_PATH,
    root: str | None = None,
    max_peak: int | None = None,
    max_func: int | None = None,
    isr_overlay_bytes: int | None = None,
    as_json: bool = False,
) -> int:
    budget: dict[str, Any] = {}
    if example is not None:
        data = json.loads(budget_file.read_text(encoding="utf-8"))
        examples = data.get("examples", {})
        if example not in examples:
            print(f"error: example {example!r} not found in {budget_file}", file=sys.stderr)
            return 2
        budget = dict(examples[example])

    if root is not None:
        budget["root"] = root
    if max_peak is not None:
        budget["max_peak_bytes"] = max_peak
    if max_func is not None:
        budget["max_func_frame_bytes"] = max_func
    if isr_overlay_bytes is not None:
        budget["isr_overlay_bytes"] = isr_overlay_bytes

    eff_root = str(budget.get("root", "_start"))
    report = analyze_elf(elf.resolve(), root_name=eff_root)
    passed, failures = evaluate_budget(report, budget)
    isr = int(budget.get("isr_overlay_bytes", 0))
    eff_peak = report["estimated_peak_bytes"] + isr

    out_obj = {
        **report,
        "example": example,
        "budget": budget,
        "isr_overlay_bytes": isr,
        "effective_peak_bytes": eff_peak,
        "passed": passed,
        "failures": failures,
    }

    if as_json:
        print(json.dumps(out_obj, indent=2))
        return 0 if passed else 1

    label = f"example={example}, " if example else ""
    print(f"Stack check: {elf} ({label}root={eff_root})")
    print(
        f"  Status          : {report['completeness']} "
        f"(indirect={report['indirect_calls_count']}, cycles={report['cycles_count']}, "
        f"missing_meta={report['unknown_frame_count']}, rom={report['rom_callees_count']})"
    )
    peak_cap = budget.get("max_peak_bytes")
    peak_tag = f" (budget <= {peak_cap:,} B)" if peak_cap is not None else ""
    peak_ok = "OK" if (peak_cap is None or eff_peak <= int(peak_cap)) else "FAIL"
    print(
        f"  Est. peak stack : {report['estimated_peak_bytes']:,} B + {isr:,} B ISR overlay "
        f"= {eff_peak:,} B{peak_tag}  [{peak_ok}]"
    )
    if report["linker_stack_bytes"] is not None:
        margin = report["linker_stack_bytes"] - eff_peak
        l_ok = "OK" if margin >= 0 else "FAIL"
        margin_s = f"margin +{margin:,} B" if margin >= 0 else f"overflow {-margin:,} B"
        print(
            f"  Linker stack    : {report['linker_stack_bytes']:,} B ({report['linker_stack_source']}, {margin_s})  [{l_ok}]"
        )
    fcap = budget.get("max_func_frame_bytes")
    f_tag = f" (cap <= {fcap:,} B)" if fcap is not None else ""
    f_ok = "OK" if (fcap is None or report["max_frame_bytes"] <= int(fcap)) else "FAIL"
    print(
        f"  Largest frame   : {report['max_frame_bytes']:,} B {report['max_frame_func']}{f_tag}  [{f_ok}]"
    )
    chain_s = " -> ".join(
        f"{c['name']}({c['own_frame']:,})" if c["has_meta"] else f"{c['name']}(0?)"
        for c in report["critical_chain"]
    )
    print(f"  Critical chain  : {chain_s}")
    if report["cyclic_sccs"]:
        print(f"  Cycles detected : {report['cyclic_sccs']}")
    if failures:
        for f in failures:
            print(f"  [FAIL] {f}")
    print(
        "  NOTE: Incomplete static lower bound from .stack_sizes + direct calls only — "
        "excludes functions lacking .stack_sizes (vendor blobs/asm), indirect calls, "
        "unrolled cycles, dynamic SP/VLAs, Mask ROM calls, and unmodeled ISR depth."
    )
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Lightweight stack-budget regression check for blood-esp ELFs")
    ap.add_argument("elf", type=Path, help="Linked RV32IMAC ELF built with --stack-size-section")
    ap.add_argument("--example", default=None, help="Example key in stack_budgets.json")
    ap.add_argument("--budget", type=Path, default=DEFAULT_BUDGET_PATH, help="Budget JSON manifest")
    ap.add_argument("--root", default=None, help="Root entry symbol (default from budget or _start)")
    ap.add_argument("--max-peak", type=int, default=None, help="Override max_peak_bytes cap")
    ap.add_argument("--max-func", type=int, default=None, help="Override max_func_frame_bytes cap")
    ap.add_argument("--isr-overlay-bytes", type=int, default=None, help="Additional ISR overlay reserve")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    args = ap.parse_args(argv)
    return run_stack_check(
        args.elf,
        example=args.example,
        budget_file=args.budget,
        root=args.root,
        max_peak=args.max_peak,
        max_func=args.max_func,
        isr_overlay_bytes=args.isr_overlay_bytes,
        as_json=args.json,
    )


if __name__ == "__main__":
    raise SystemExit(main())
