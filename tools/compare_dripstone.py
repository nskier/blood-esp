#!/usr/bin/env python3
"""Read-only comparison tool for selective Dripstone -> blood-esp upstreaming.

Compares mapped reusable packages between a local `blood-esp` checkout and a
sibling/specified Dripstone (`bloodcraft-esp`) checkout:
  - net/blood_net  <->  packages/blood_net
  - hal/esp_hal    <->  packages/esp_hal

This tool is strictly READ-ONLY: it never writes to or modifies either repository.
"""

from __future__ import annotations

import argparse
import difflib
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

PACKAGE_MAPPINGS: tuple[tuple[str, str, str], ...] = (
    ("blood_net", "net/blood_net", "packages/blood_net"),
    ("esp_hal", "hal/esp_hal", "packages/esp_hal"),
)

IGNORED_NAMES = {".DS_Store", "__pycache__"}
IGNORED_SUFFIXES = {".pyc", ".o", ".ll", ".bc", ".elf", ".bin"}


@dataclass(frozen=True)
class IntentionalRule:
    rel_key: str  # "<pkg>/<relpath>"
    pattern: re.Pattern[str]
    tag: str


# Known intentional divergences between `blood-esp` and Dripstone (`bloodcraft-esp`).
# Hunks matching these rules are annotated rather than flagged as uncategorized drift.
INTENTIONAL_RULES: tuple[IntentionalRule, ...] = (
    IntentionalRule(
        "blood_net/dhcp.blood",
        re.compile(r"bloodcraft|100,\s*99,\s*114,\s*97,\s*102,\s*116"),
        'exclusion: app-specific DHCP hostname "bloodcraft"',
    ),
    IntentionalRule(
        "blood_net/dhcp.blood",
        re.compile(r"DhcpServer\.new|DhcpClient\.disabled"),
        "blood-esp: @inline small constructors to eliminate NetStack.new %sret shadow temporaries",
    ),
    IntentionalRule(
        "blood_net/eth_arp.blood",
        re.compile(r"ArpTable\.new"),
        "blood-esp: @inline ArpTable.new to eliminate NetStack.new %sret shadow temporary",
    ),
    IntentionalRule(
        "blood_net/tcp.blood",
        re.compile(r"TcpConn\.empty"),
        "blood-esp: @inline TcpConn.empty to eliminate 41 KB NetStack.new %sret shadow temporary",
    ),
    IntentionalRule(
        "blood_net/types.blood",
        re.compile(r"UDP_RX_SLOTS.*12|UDP_PORT_VOICE"),
        "exclusion: voice-sized UDP_RX_SLOTS=12 (+5 KB SRAM) / voice port",
    ),
    IntentionalRule(
        "blood_net/udp.blood",
        re.compile(r"\[UdpSlot;\s*12\]|12 RX|12 slots|Simple Voice Chat|UdpSlot\.empty\(\), UdpSlot\.empty\(\), UdpSlot\.empty\(\)"),
        "exclusion: voice-sized 12-slot UDP RX ring (+5 KB SRAM)",
    ),
    IntentionalRule(
        "blood_net/udp.blood",
        re.compile(r"End-to-end wire check|UdpMockFrameDev|eth_a\.ethertype"),
        "blood-esp: expanded STA off-link ARP wire test",
    ),
    IntentionalRule(
        "blood_net/stack.blood",
        re.compile(r"C2S packets|UDP voice|application packets"),
        "intentional: generic comment wording (no Minecraft/voice jargon)",
    ),
    IntentionalRule(
        "blood_net/net_tests.blood",
        re.compile(r"UDP_RX_SLOTS\s*==\s*12|UDP_PORT_VOICE|chunk tick|all 4 players|retransmit frames count against|UDP_RX_SLOTS queues up to capacity"),
        "exclusion/blood-esp: lean UDP_RX_SLOTS=2 test, generic comments & extra DMA budget test",
    ),
    IntentionalRule(
        "blood_net/README.md",
        re.compile(r"RFC 6298|round-robin|sliding-window"),
        "blood-esp: updated package README",
    ),
    IntentionalRule(
        "esp_hal/crypto.blood",
        re.compile(r"CryptoError|Aes128Session|aes128_clear_keys|rng_read_raw_u32|rng_fill_12|sha256_init|aes128_load_key_hw|aes128_encrypt_block_hw|ctr_inc32"),
        "hardened: linear Aes128Session + timeout errors + key wipe + raw RNG (excludes rng_fill_12 & sha256_init stub)",
    ),
    IntentionalRule(
        "esp_hal/sim.blood",
        re.compile(r"pcr_aes_conf|aes_key|lpperi_rng_data"),
        "blood-esp: zero-heap SimBus backing for PCR/AES/LPPERI registers",
    ),
    IntentionalRule(
        "esp_hal/hal_tests.blood",
        re.compile(r"zero_alloc_crypto_aes_and_rng|CryptoError|Aes128Session|sha256_init|rng_fill_12"),
        "hardened: crypto error, key-wipe, raw-RNG & zero-heap budget tests",
    ),
    IntentionalRule(
        "esp_hal/README.md",
        re.compile(r"Aes128Session|rng_read_raw_u32"),
        "blood-esp: updated package README",
    ),
)


@dataclass
class FileComparison:
    pkg: str
    rel_file: str
    blood_esp_rel: str
    dripstone_rel: str
    status: str  # identical | modified | only-in-dripstone | only-in-blood-esp
    added: int
    removed: int
    diff_lines: list[str]
    tags: list[str]
    uncategorized_hunks: int
    total_hunks: int


def git_short_head(repo: Path) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out or "unknown"
    except (OSError, subprocess.CalledProcessError):
        return "not-a-git-repo"


def iter_package_files(root: Path) -> set[str]:
    files: set[str] = set()
    if not root.is_dir():
        return files
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        if any(part in IGNORED_NAMES for part in p.parts):
            continue
        if p.suffix in IGNORED_SUFFIXES:
            continue
        files.add(p.relative_to(root).as_posix())
    return files


def split_hunks(diff_lines: list[str]) -> list[str]:
    hunks: list[list[str]] = []
    cur: list[str] | None = None
    for line in diff_lines:
        if line.startswith("@@"):
            if cur is not None:
                hunks.append(cur)
            cur = [line]
        elif cur is not None:
            cur.append(line)
    if cur is not None:
        hunks.append(cur)
    return ["".join(h) for h in hunks]


def classify_hunks(rel_key: str, diff_lines: list[str]) -> tuple[list[str], int, int]:
    hunks = split_hunks(diff_lines)
    rules = [r for r in INTENTIONAL_RULES if r.rel_key == rel_key]
    tags: list[str] = []
    uncategorized = 0
    for hunk in hunks:
        matched_any = False
        for rule in rules:
            if rule.pattern.search(hunk):
                matched_any = True
                if rule.tag not in tags:
                    tags.append(rule.tag)
        if not matched_any:
            uncategorized += 1
    return tags, uncategorized, len(hunks)


def compare_package(
    blood_esp_root: Path,
    dripstone_root: Path,
    pkg: str,
    be_sub: str,
    ds_sub: str,
) -> list[FileComparison]:
    be_dir = blood_esp_root / be_sub
    ds_dir = dripstone_root / ds_sub
    all_files = sorted(iter_package_files(be_dir) | iter_package_files(ds_dir))
    results: list[FileComparison] = []

    for rel in all_files:
        be_path = be_dir / rel
        ds_path = ds_dir / rel
        be_rel = f"{be_sub}/{rel}"
        ds_rel = f"{ds_sub}/{rel}"
        rel_key = f"{pkg}/{rel}"

        if be_path.is_file() and not ds_path.is_file():
            lines = be_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            results.append(
                FileComparison(
                    pkg=pkg,
                    rel_file=rel,
                    blood_esp_rel=be_rel,
                    dripstone_rel=ds_rel,
                    status="only-in-blood-esp",
                    added=0,
                    removed=len(lines),
                    diff_lines=[],
                    tags=["only in blood-esp"],
                    uncategorized_hunks=0,
                    total_hunks=0,
                )
            )
            continue

        if ds_path.is_file() and not be_path.is_file():
            lines = ds_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            results.append(
                FileComparison(
                    pkg=pkg,
                    rel_file=rel,
                    blood_esp_rel=be_rel,
                    dripstone_rel=ds_rel,
                    status="only-in-dripstone",
                    added=len(lines),
                    removed=0,
                    diff_lines=[],
                    tags=["review: new file in Dripstone"],
                    uncategorized_hunks=1,
                    total_hunks=1,
                )
            )
            continue

        be_text = be_path.read_text(encoding="utf-8", errors="replace")
        ds_text = ds_path.read_text(encoding="utf-8", errors="replace")
        if be_text == ds_text:
            results.append(
                FileComparison(
                    pkg=pkg,
                    rel_file=rel,
                    blood_esp_rel=be_rel,
                    dripstone_rel=ds_rel,
                    status="identical",
                    added=0,
                    removed=0,
                    diff_lines=[],
                    tags=[],
                    uncategorized_hunks=0,
                    total_hunks=0,
                )
            )
            continue

        diff = list(
            difflib.unified_diff(
                be_text.splitlines(keepends=True),
                ds_text.splitlines(keepends=True),
                fromfile=f"blood-esp/{be_rel}",
                tofile=f"dripstone/{ds_rel}",
            )
        )
        added = sum(1 for ln in diff if ln.startswith("+") and not ln.startswith("+++"))
        removed = sum(1 for ln in diff if ln.startswith("-") and not ln.startswith("---"))
        tags, uncat, total_h = classify_hunks(rel_key, diff)
        if uncat > 0:
            tags.append(f"REVIEW: {uncat}/{total_h} uncategorized hunk(s)")

        results.append(
            FileComparison(
                pkg=pkg,
                rel_file=rel,
                blood_esp_rel=be_rel,
                dripstone_rel=ds_rel,
                status="modified",
                added=added,
                removed=removed,
                diff_lines=diff,
                tags=tags,
                uncategorized_hunks=uncat,
                total_hunks=total_h,
            )
        )

    return results


def matches_file_filter(fc: FileComparison, needle: str) -> bool:
    norm = needle.strip().lstrip("./")
    return norm in {
        fc.rel_file,
        f"{fc.pkg}/{fc.rel_file}",
        fc.blood_esp_rel,
        fc.dripstone_rel,
    }


def main(argv: Sequence[str] | None = None) -> int:
    default_blood_esp = Path(__file__).resolve().parents[1]
    default_dripstone = default_blood_esp.parent / "bloodcraft-esp"

    ap = argparse.ArgumentParser(
        description="Read-only comparison of shared packages between blood-esp and Dripstone (bloodcraft-esp).",
    )
    ap.add_argument(
        "--dripstone",
        type=Path,
        default=default_dripstone,
        help=f"Path to Dripstone (bloodcraft-esp) checkout (default: {default_dripstone})",
    )
    ap.add_argument(
        "--blood-esp",
        type=Path,
        default=default_blood_esp,
        help=f"Path to blood-esp checkout (default: {default_blood_esp})",
    )
    ap.add_argument(
        "--package",
        action="append",
        choices=[m[0] for m in PACKAGE_MAPPINGS],
        help="Restrict comparison to specific mapped package(s).",
    )
    ap.add_argument(
        "--only-changed",
        action="store_true",
        help="Omit identical files from the summary table.",
    )
    ap.add_argument(
        "--diff",
        action="store_true",
        help="Print unified diffs (blood-esp -> dripstone) for non-identical files.",
    )
    ap.add_argument(
        "--file",
        dest="file_filter",
        default=None,
        help="Show unified diff for a specific relative path (e.g. tcp.blood, blood_net/tcp.blood, net/blood_net/tcp.blood).",
    )
    args = ap.parse_args(argv)

    be_root = args.blood_esp.resolve()
    ds_root = args.dripstone.resolve()
    if not be_root.is_dir():
        print(f"error: blood-esp directory not found: {be_root}", file=sys.stderr)
        return 2
    if not ds_root.is_dir():
        print(f"error: Dripstone directory not found: {ds_root}", file=sys.stderr)
        return 2

    selected_pkgs = set(args.package) if args.package else {m[0] for m in PACKAGE_MAPPINGS}
    all_results: list[FileComparison] = []

    print("Dripstone -> blood-esp Package Comparison (READ-ONLY)")
    print(f"  blood-esp : {be_root} (HEAD {git_short_head(be_root)})")
    print(f"  dripstone : {ds_root} (HEAD {git_short_head(ds_root)})")
    print("  delta     : +lines in Dripstone / -lines in blood-esp")
    print()

    for pkg, be_sub, ds_sub in PACKAGE_MAPPINGS:
        if pkg not in selected_pkgs:
            continue
        comps = compare_package(be_root, ds_root, pkg, be_sub, ds_sub)
        all_results.extend(comps)

        counts = {
            "identical": sum(1 for c in comps if c.status == "identical"),
            "modified": sum(1 for c in comps if c.status == "modified"),
            "only-in-dripstone": sum(1 for c in comps if c.status == "only-in-dripstone"),
            "only-in-blood-esp": sum(1 for c in comps if c.status == "only-in-blood-esp"),
        }
        uncat_files = sum(1 for c in comps if c.uncategorized_hunks > 0)
        print(
            f"== {pkg}: {be_sub} <-> {ds_sub} "
            f"(identical={counts['identical']}, modified={counts['modified']}, "
            f"only-in-dripstone={counts['only-in-dripstone']}, "
            f"only-in-blood-esp={counts['only-in-blood-esp']}, "
            f"needs-review={uncat_files}) =="
        )
        for c in comps:
            if args.only_changed and c.status == "identical":
                continue
            delta = "" if c.status == "identical" else f"+{c.added}/-{c.removed}"
            note = f"  [{'; '.join(c.tags)}]" if c.tags else ""
            print(f"  {c.status:18s} {delta:10s} {c.rel_file:22s}{note}")
        print()

    total_uncat = sum(c.uncategorized_hunks for c in all_results)
    if total_uncat == 0:
        print("Summary: 0 uncategorized hunks; all remaining deltas match documented intentional divergences.")
    else:
        print(f"Summary: {total_uncat} uncategorized hunk(s) found — inspect with --diff or --file <path>.")

    show_diff = args.diff or args.file_filter is not None
    if show_diff:
        matched = [
            c
            for c in all_results
            if c.status != "identical"
            and (args.file_filter is None or matches_file_filter(c, args.file_filter))
        ]
        if args.file_filter is not None and not matched:
            print(f"\nNo non-identical file matched --file {args.file_filter!r}.", file=sys.stderr)
            return 1
        for c in matched:
            print()
            if c.status == "modified":
                sys.stdout.writelines(c.diff_lines)
            elif c.status == "only-in-dripstone":
                print(f"--- /dev/null\n+++ dripstone/{c.dripstone_rel} (only in Dripstone, {c.added} lines)")
            elif c.status == "only-in-blood-esp":
                print(f"--- blood-esp/{c.blood_esp_rel} (only in blood-esp, {c.removed} lines)\n+++ /dev/null")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
