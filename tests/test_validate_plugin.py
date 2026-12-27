"""Unit tests for community plugin validator, Tier-1 .ylr.zip packer, and upgraded desktop Wiki."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from core.plugin_packs import verify_tier1_zip_bytes
from core.wiki import _rich_reference_facts, lookup
from tools.validate_plugin import (
    pack_tier1_zip,
    validate_plugin_dir,
    verify_tier1_zip,
)

ROOT = Path(__file__).resolve().parents[1]


class PluginValidatorAndPackerTests(unittest.TestCase):
    def test_all_four_builtin_games_pass_validation(self) -> None:
        for gid in ("re4_remake", "gta5", "bannerlord2", "slime_rancher2"):
            rep = validate_plugin_dir(ROOT / "games" / gid)
            self.assertTrue(rep.ok, f"{gid} failed validation: {rep.errors}")
            self.assertEqual(rep.game_id, gid)
            self.assertEqual(rep.tier, "tier2_code_review_required")

    def test_tier1_pack_excludes_code_and_verifies_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_zip = Path(tmp) / "slime_rancher2.ylr.zip"
            rep, files = pack_tier1_zip(ROOT / "games" / "slime_rancher2", out_zip)
            self.assertTrue(rep.ok)
            self.assertIn("manifest.json", files)
            self.assertTrue(all(not f.endswith((".py", ".cs", ".dll", ".ps1", ".lua")) for f in files))

            ok, errors, meta = verify_tier1_zip(out_zip)
            self.assertTrue(ok, errors)
            self.assertEqual(meta["tier"], "tier1_data_only")
            self.assertEqual(meta["game_id"], "slime_rancher2")

            # Tampering by injecting a .py file must be rejected by verify_tier1_zip
            tampered = Path(tmp) / "tampered.ylr.zip"
            with zipfile.ZipFile(out_zip, "r") as src, zipfile.ZipFile(tampered, "w") as dst:
                for info in src.infolist():
                    dst.writestr(info, src.read(info.filename))
                dst.writestr("slime_rancher2/evil.py", "print('pwn')")
            ok2, errors2, _ = verify_tier1_zip(tampered)
            self.assertFalse(ok2)
            self.assertTrue(any("严禁包含代码" in e for e in errors2))

            # Zip-slip path traversal must be rejected
            slip = Path(tmp) / "slip.ylr.zip"
            with zipfile.ZipFile(out_zip, "r") as src, zipfile.ZipFile(slip, "w") as dst:
                for info in src.infolist():
                    dst.writestr(info, src.read(info.filename))
                dst.writestr("slime_rancher2/../escape.json", "{}")
            ok3, errors3, _ = verify_tier1_zip(slip)
            self.assertFalse(ok3)
            self.assertTrue(any("路径穿越" in e for e in errors3))

            # Duplicate entry names must be rejected
            dup = Path(tmp) / "dup.ylr.zip"
            with zipfile.ZipFile(out_zip, "r") as src, zipfile.ZipFile(dup, "w") as dst:
                for info in src.infolist():
                    data = src.read(info.filename)
                    dst.writestr(info, data)
                    if info.filename.endswith("manifest.json"):
                        dst.writestr(info.filename, data)
            ok4, errors4, _ = verify_tier1_zip(dup)
            self.assertFalse(ok4)
            self.assertTrue(any("重复路径" in e for e in errors4))

            # Symlink entry must be rejected
            sym = Path(tmp) / "sym.ylr.zip"
            with zipfile.ZipFile(out_zip, "r") as src, zipfile.ZipFile(sym, "w") as dst:
                for info in src.infolist():
                    dst.writestr(info, src.read(info.filename))
                sinfo = zipfile.ZipInfo("slime_rancher2/README.md")
                sinfo.external_attr = (0o120777 << 16)
                dst.writestr(sinfo, "/etc/passwd")
            ok5, errors5, _ = verify_tier1_zip_bytes(sym.read_bytes())
            self.assertFalse(ok5)
            self.assertTrue(any("符号链接" in e or "重复路径" in e for e in errors5))

    def test_missing_chapter_fails_anti_spoiler_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "demo_game"
            (p / "knowledge").mkdir(parents=True)
            (p / "fixtures").mkdir(parents=True)
            (p / "manifest.json").write_text(
                json.dumps({"game_id": "demo_game", "display_name": "Demo", "engine": "Unity"}),
                encoding="utf-8",
            )
            (p / "ui_theme.json").write_text(
                json.dumps(
                    {
                        "theme_id": "demo",
                        "palette": {
                            "background": "#000",
                            "surface": "#111",
                            "border": "#222",
                            "text_primary": "#fff",
                            "text_muted": "#aaa",
                            "accent": "#f90",
                            "warning": "#fa0",
                            "danger": "#f00",
                            "safe": "#0f0",
                        },
                    }
                ),
                encoding="utf-8",
            )
            # Missing integer chapter violates anti-spoiler contract
            (p / "knowledge" / "cards.json").write_text(
                json.dumps([{"card_id": "c1", "title": "开局", "hints": {"direction": "走", "approach": "跑"}}]),
                encoding="utf-8",
            )
            (p / "fixtures" / "demo_replay.json").write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "game_id": "demo_game",
                        "timestamp": "2026-01-01T00:00:00Z",
                        "source": {"adapter": "demo_replay", "transport": "http_push"},
                        "capabilities": {"screen_capture": True},
                        "session": {"mode": "exploration"},
                    }
                ),
                encoding="utf-8",
            )
            rep = validate_plugin_dir(p)
            self.assertFalse(rep.ok)
            self.assertTrue(any("chapter" in e for e in rep.errors))


class UpgradedDesktopWikiSearchTests(unittest.TestCase):
    def test_wiki_searches_story_graph_for_gta5_and_pois_for_bannerlord2(self) -> None:
        # GTA5 story_graph node lookup (chapter 1)
        gta_hits = lookup(ROOT / "games" / "gta5", "引爆金库怎么操作", "approach", 1, spoiler_free=True)
        self.assertTrue(gta_hits)
        self.assertTrue(any("金库" in h for h in gta_hits))

        # Bannerlord2 POI lookup (492 settlements/castles now searchable!)
        bl_hits = lookup(ROOT / "games" / "bannerlord2", "瓦拉戈斯堡在哪", "approach", 1, spoiler_free=True)
        self.assertTrue(bl_hits)
        self.assertTrue(any("瓦拉戈斯" in h for h in bl_hits))

        # Only an explicit walkthrough request can receive detailed steps.
        refs = _rich_reference_facts(ROOT / "games" / "gta5", "摆脱2星通缉开回西米恩车行", "approach", 1, spoiler_free=True)
        self.assertFalse(any("详步" in r for r in refs))
        refs = _rich_reference_facts(ROOT / "games" / "gta5", "摆脱2星通缉开回西米恩车行", "walkthrough", 1)
        self.assertTrue(any("详步" in r for r in refs))


if __name__ == "__main__":
    unittest.main()
