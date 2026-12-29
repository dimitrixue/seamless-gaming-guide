"""Community game plugin validator and Tier-1 (.ylr.zip) zero-code packager CLI.

Delegates core validation/packing logic to core.plugin_packs so CLI and desktop runtime
enforce the exact same security and schema rules.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.plugin_packs import (  # noqa: F401
    ValidationReport,
    install_tier1_zip,
    pack_tier1_zip,
    remove_tier1_plugin,
    validate_plugin_dir,
    verify_tier1_zip,
    verify_tier1_zip_bytes,
)


def _print_report(report: ValidationReport) -> None:
    status = "PASS" if report.ok else "FAIL"
    print(
        f"[{status}] {report.game_id} | tier={report.tier} | "
        f"cards={report.stats.get('cards', 0)} pois={report.stats.get('pois', 0)} "
        f"nodes={report.stats.get('nodes', 0)} code_files={report.stats.get('code_files', 0)}"
    )
    for err in report.errors:
        print(f"  ERROR: {err}")
    for warn in report.warnings:
        print(f"  WARN : {warn}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate YinLuRen game plugins and package Tier-1 .ylr.zip packs."
    )
    parser.add_argument("plugin_dir", nargs="?", help="Path to games/<game_id> directory")
    parser.add_argument("--all", action="store_true", help="Validate all games under games/ (default)")
    parser.add_argument(
        "--pack-tier1",
        metavar="OUT_ZIP",
        help="Export a safe Tier-1 zero-code .ylr.zip",
    )
    parser.add_argument(
        "--verify-pack", metavar="IN_ZIP", help="Verify a Tier-1 .ylr.zip package"
    )
    args = parser.parse_args(argv)

    if args.verify_pack:
        ok, errors, meta = verify_tier1_zip(Path(args.verify_pack))
        if ok:
            print(
                f"[PASS] {args.verify_pack} | game_id={meta.get('game_id')} "
                f"files={meta.get('file_count')} tier={meta.get('tier')}"
            )
            return 0
        print(f"[FAIL] {args.verify_pack}")
        for err in errors:
            print(f"  ERROR: {err}")
        return 1

    if args.all or (args.plugin_dir is None and args.pack_tier1 is None):
        games_dir = ROOT / "games"
        targets = sorted(
            p for p in games_dir.iterdir() if p.is_dir() and (p / "manifest.json").is_file()
        )
        if not targets:
            print("未在 games/ 下发现任何插件目录")
            return 1
        all_ok = True
        for target in targets:
            rep = validate_plugin_dir(target)
            _print_report(rep)
            all_ok &= rep.ok
        return 0 if all_ok else 1

    if not args.plugin_dir:
        parser.print_help()
        return 2

    target = Path(args.plugin_dir)
    if args.pack_tier1:
        try:
            rep, files = pack_tier1_zip(target, Path(args.pack_tier1))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        _print_report(rep)
        print(
            f"[PACKED] {args.pack_tier1} ({len(files)} Tier-1 data files; excluded {len(rep.code_files)} code files)"
        )
        return 0

    rep = validate_plugin_dir(target)
    _print_report(rep)
    return 0 if rep.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
