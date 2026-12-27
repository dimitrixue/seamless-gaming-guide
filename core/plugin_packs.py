"""Tier-1 community plugin validation, safe .ylr.zip packing, and runtime installation.

Security guarantees:
- Strict zero-code policy for Tier-1 (.ylr.zip) packages: only whitelisted JSON, image,
  and markdown/text assets are accepted; executables and scripts are rejected.
- Zip-slip, symlink, hidden file, zip-bomb (compressed & uncompressed size + entry count),
  and SHA-256 tamper protections are enforced before extracting into runtime storage.
- Built-in games under games/ cannot be overwritten or deleted via community import/remove.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
import zipfile
import threading
from uuid import uuid4

from core.adapter_base import GameManifest
from core.models import validate_telemetry_dict
from core.runtime_paths import ROOT, RUNTIME

USER_PLUGINS_DIR = RUNTIME / "plugins"
BUILTIN_GAMES_DIR = ROOT / "games"

MAX_ZIP_BYTES = 25 * 1024 * 1024  # 25 MiB compressed upload cap
MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024  # 64 MiB total uncompressed cap
MAX_ZIP_ENTRIES = 500

GAME_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]{1,48}$")
TIER1_DATA_EXTS = frozenset({".json", ".png", ".jpg", ".jpeg", ".webp", ".md", ".txt"})
CODE_OR_BINARY_EXTS = frozenset(
    {
        ".py",
        ".pyc",
        ".pyo",
        ".pyd",
        ".lua",
        ".cs",
        ".csproj",
        ".sln",
        ".dll",
        ".exe",
        ".so",
        ".dylib",
        ".ps1",
        ".bat",
        ".cmd",
        ".sh",
        ".vbs",
        ".js",
        ".ts",
        ".msi",
        ".zip",
    }
)
FORBIDDEN_FILENAMES = frozenset({".env", ".env.local", "id_rsa", "credentials.json"})
REQUIRED_PALETTE_KEYS = (
    "background",
    "surface",
    "border",
    "text_primary",
    "text_muted",
    "accent",
    "warning",
    "danger",
    "safe",
)
TIER1_ALLOWED_PREFIXES = (
    "manifest.json",
    "ui_theme.json",
    "README.md",
    "knowledge/",
    "fixtures/demo_replay.json",
    "fixtures/wiki_tips.json",
    "fixtures/wiki_voices.json",
    "assets/",
)


@dataclass
class ValidationReport:
    game_id: str
    plugin_dir: Path
    tier: str = "tier1_data_only"
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stats: dict[str, int | str] = field(default_factory=dict)
    code_files: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _read_json(path: Path, report: ValidationReport, label: str):
    if not path.is_file():
        report.errors.append(f"缺少必需文件: {label} ({path.name})")
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        report.errors.append(f"{label} JSON 解析失败: {exc}")
        return None


def validate_plugin_dir(plugin_dir: Path) -> ValidationReport:
    plugin_dir = plugin_dir.resolve()
    report = ValidationReport(game_id=plugin_dir.name, plugin_dir=plugin_dir)
    if not plugin_dir.is_dir():
        report.errors.append(f"插件目录不存在: {plugin_dir}")
        return report

    manifest = _read_json(plugin_dir / "manifest.json", report, "manifest.json")
    if isinstance(manifest, dict):
        gid = str(manifest.get("game_id") or "").strip()
        if not GAME_ID_RE.match(gid):
            report.errors.append(
                f"manifest.json 的 game_id 非法: {gid!r}（仅允许小写字母/数字/下划线）"
            )
        elif gid != plugin_dir.name:
            report.errors.append(
                f"manifest.json game_id ({gid}) 与目录名 ({plugin_dir.name}) 不一致"
            )
        else:
            report.game_id = gid
        for req_key in ("display_name", "engine"):
            if not str(manifest.get(req_key) or "").strip():
                report.errors.append(f"manifest.json 缺少字段: {req_key}")
        try:
            GameManifest.model_validate(manifest)
        except Exception as exc:
            report.errors.append(f"manifest.json 契约校验失败: {exc}")
        desktop = manifest.get("desktop")
        if not isinstance(desktop, dict):
            report.warnings.append(
                "manifest.json 建议补充 desktop 元数据（title / description / questions）以优化桌面端展示"
            )
        else:
            questions = desktop.get("questions") or []
            if len(questions) < 3:
                report.warnings.append(
                    f"manifest.json desktop.questions 仅 {len(questions)} 条（建议至少 3 条供随行百科快捷提问）"
                )
        wc = manifest.get("window_capture")
        if not isinstance(wc, dict) or not (wc.get("process_names") or wc.get("window_titles")):
            report.warnings.append(
                "manifest.json 建议配置 window_capture.process_names，便于自动检测游戏运行与降音"
            )
    elif manifest is not None:
        report.errors.append("manifest.json 根节点必须为 JSON 对象")

    theme = _read_json(plugin_dir / "ui_theme.json", report, "ui_theme.json")
    if isinstance(theme, dict):
        if not str(theme.get("theme_id") or "").strip():
            report.errors.append("ui_theme.json 缺少 theme_id")
        palette = theme.get("palette")
        if not isinstance(palette, dict):
            report.errors.append("ui_theme.json 缺少 palette 调色板")
        else:
            missing = [
                k for k in REQUIRED_PALETTE_KEYS if not str(palette.get(k) or "").strip()
            ]
            if missing:
                report.errors.append(
                    f"ui_theme.json palette 缺少字段: {', '.join(missing)}"
                )
    elif theme is not None:
        report.errors.append("ui_theme.json 根节点必须为 JSON 对象")

    kdir = plugin_dir / "knowledge"
    cards = _read_json(kdir / "cards.json", report, "knowledge/cards.json")
    if isinstance(cards, list):
        report.stats["cards"] = len(cards)
        if not cards:
            report.errors.append("knowledge/cards.json 不能为空（至少提供基础攻略卡）")
        seen_ids: set[str] = set()
        for idx, card in enumerate(cards):
            if not isinstance(card, dict):
                report.errors.append(f"cards.json[{idx}] 必须为对象")
                continue
            cid = str(card.get("card_id") or "").strip()
            if not cid:
                report.errors.append(f"cards.json[{idx}] 缺少 card_id")
            elif cid in seen_ids:
                report.errors.append(f"cards.json 存在重复 card_id: {cid}")
            seen_ids.add(cid)
            ch = card.get("chapter")
            if type(ch) is not int or ch < 1:
                report.errors.append(
                    f"cards.json[{cid or idx}] chapter 必须为 >=1 的整数（防剧透门控必需）"
                )
            hints = card.get("hints")
            if (
                not isinstance(hints, dict)
                or not str(hints.get("direction") or "").strip()
                or not str(hints.get("approach") or "").strip()
            ):
                report.errors.append(
                    f"cards.json[{cid or idx}] hints 必须包含非空 direction 与 approach"
                )
    elif cards is not None:
        report.errors.append("knowledge/cards.json 必须为 JSON 数组")

    graph_path = kdir / "story_graph.json"
    if graph_path.is_file():
        raw_graph = _read_json(graph_path, report, "knowledge/story_graph.json")
        nodes = raw_graph.get("nodes") if isinstance(raw_graph, dict) else raw_graph
        if not isinstance(nodes, list):
            report.errors.append(
                "knowledge/story_graph.json 必须为节点数组或含 nodes 数组的对象"
            )
        else:
            report.stats["nodes"] = len(nodes)
            for idx, node in enumerate(nodes):
                if not isinstance(node, dict):
                    report.errors.append(f"story_graph.json[{idx}] 必须为对象")
                    continue
                if type(node.get("chapter")) is not int or node["chapter"] < 1:
                    report.errors.append(
                        f"story_graph.json[{node.get('node_id') or idx}] chapter 必须为 >=1 的整数"
                    )
    else:
        report.stats["nodes"] = 0

    pois_path = kdir / "pois.json"
    if pois_path.is_file():
        pois = _read_json(pois_path, report, "knowledge/pois.json")
        if not isinstance(pois, list):
            report.errors.append("knowledge/pois.json 必须为 JSON 数组")
        else:
            report.stats["pois"] = len(pois)
            for idx, poi in enumerate(pois):
                if not isinstance(poi, dict):
                    report.errors.append(f"pois.json[{idx}] 必须为对象")
                    continue
                if (
                    not str(poi.get("poi_id") or "").strip()
                    or not str(poi.get("name") or "").strip()
                ):
                    report.errors.append(f"pois.json[{idx}] 缺少 poi_id 或 name")
    else:
        report.stats["pois"] = 0

    demo_path = plugin_dir / "fixtures" / "demo_replay.json"
    demo_raw = _read_json(demo_path, report, "fixtures/demo_replay.json")
    if isinstance(demo_raw, dict):
        try:
            frame = validate_telemetry_dict(demo_raw)
            if (
                isinstance(manifest, dict)
                and manifest.get("game_id")
                and frame.game_id != manifest["game_id"]
            ):
                report.errors.append(
                    f"fixtures/demo_replay.json game_id ({frame.game_id}) 与 manifest.json ({manifest['game_id']}) 不一致"
                )
        except Exception as exc:
            report.errors.append(
                f"fixtures/demo_replay.json 未通过 TelemetryFrame v1.0 Schema 校验: {exc}"
            )
    elif demo_raw is not None:
        report.errors.append("fixtures/demo_replay.json 根节点必须为 JSON 对象")

    for path in sorted(plugin_dir.rglob("*")):
        rel = path.relative_to(plugin_dir).as_posix()
        parts = set(path.relative_to(plugin_dir).parts)
        if "__pycache__" in parts or ".git" in parts:
            continue
        if path.is_symlink():
            report.errors.append(f"禁止包含符号链接: {rel}")
            continue
        if not path.is_file():
            continue
        low_name = path.name.lower()
        if low_name in FORBIDDEN_FILENAMES or low_name.endswith(".sqlite3"):
            report.errors.append(f"包含禁止分发的敏感/本机文件: {rel}")
            continue
        ext = path.suffix.lower()
        if ext in CODE_OR_BINARY_EXTS:
            report.code_files.append(rel)

    report.tier = (
        "tier2_code_review_required" if report.code_files else "tier1_data_only"
    )
    report.stats["tier"] = report.tier
    report.stats["code_files"] = len(report.code_files)
    return report


def _is_tier1_packable_rel(rel: str) -> bool:
    posix = PurePosixPath(rel)
    if any(
        part in ("", ".", "..") or part.startswith(".") or part == "__pycache__"
        for part in posix.parts
    ):
        return False
    ext = posix.suffix.lower()
    if ext not in TIER1_DATA_EXTS:
        return False
    return any(
        rel == prefix or (prefix.endswith("/") and rel.startswith(prefix))
        for prefix in TIER1_ALLOWED_PREFIXES
    )


def pack_tier1_zip(
    plugin_dir: Path, output_path: Path
) -> tuple[ValidationReport, list[str]]:
    """Build a safe Tier-1 zero-code .ylr.zip containing only whitelisted JSON/asset files."""
    report = validate_plugin_dir(plugin_dir)
    if not report.ok:
        raise ValueError(
            "插件校验未通过，无法打包：\n" + "\n".join(f"- {e}" for e in report.errors)
        )

    manifest = json.loads((plugin_dir / "manifest.json").read_text(encoding="utf-8"))
    files_to_pack: list[tuple[str, Path]] = []
    for path in sorted(plugin_dir.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(plugin_dir).as_posix()
        if _is_tier1_packable_rel(rel):
            files_to_pack.append((rel, path))

    if not files_to_pack:
        raise ValueError("未找到可打包的 Tier-1 数据文件")

    hashes: dict[str, str] = {}
    packed_rels: list[str] = []
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, path in files_to_pack:
            data = path.read_bytes()
            hashes[rel] = hashlib.sha256(data).hexdigest()
            zf.writestr(f"{report.game_id}/{rel}", data)
            packed_rels.append(rel)
        meta = {
            "format_version": "1.0",
            "tier": "tier1_data_only",
            "game_id": report.game_id,
            "display_name": str(manifest.get("display_name") or report.game_id),
            "engine": str(manifest.get("engine") or ""),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "file_count": len(packed_rels),
            "sha256": hashes,
        }
        zf.writestr(
            "pack_meta.json", json.dumps(meta, ensure_ascii=False, indent=2) + "\n"
        )
    return report, packed_rels


def verify_tier1_zip_bytes(raw_bytes: bytes) -> tuple[bool, list[str], dict]:
    """Verify integrity, path safety, size bounds, zero-code policy, and SHA-256 digests."""
    errors: list[str] = []
    meta: dict = {}
    if not raw_bytes:
        return False, ["压缩包内容为空"], meta
    if len(raw_bytes) > MAX_ZIP_BYTES:
        return False, [f"压缩包超过大小限制（最大 {MAX_ZIP_BYTES // (1024 * 1024)} MB）"], meta

    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                return False, [f"压缩包文件数过多（上限 {MAX_ZIP_ENTRIES}）"], meta
            names = [info.filename for info in infos]
            if len(names) != len(set(names)):
                return False, ["压缩包包含重复路径条目，已拒绝"], meta
            if "pack_meta.json" not in names:
                return False, ["缺少 pack_meta.json 元数据清单（请用 tools/validate_plugin.py --pack-tier1 生成）"], meta
            meta_info = zf.getinfo("pack_meta.json")
            if meta_info.file_size > 2 * 1024 * 1024:
                return False, ["pack_meta.json 体积超限"], {}
            with zf.open(meta_info, "r") as mf:
                meta_raw = mf.read(2 * 1024 * 1024 + 1)
            if len(meta_raw) > 2 * 1024 * 1024:
                return False, ["pack_meta.json 实际解压体积超限"], {}
            meta = json.loads(meta_raw.decode("utf-8"))
            if not isinstance(meta, dict):
                return False, ["pack_meta.json 格式无效"], {}
            if meta.get("tier") != "tier1_data_only":
                errors.append(f"非 Tier-1 纯数据包: tier={meta.get('tier')!r}")
            gid = str(meta.get("game_id") or "")
            if not GAME_ID_RE.match(gid):
                errors.append(f"pack_meta.json game_id 非法: {gid!r}")
            expected_hashes = meta.get("sha256")
            if not isinstance(expected_hashes, dict):
                errors.append("pack_meta.json 缺少 sha256 校验表")
                expected_hashes = {}

            total_uncompressed = 0
            actual_rels: set[str] = set()
            for info in infos:
                name = info.filename
                if name == "pack_meta.json" or name.endswith("/"):
                    continue
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    errors.append(f"禁止包含符号链接条目: {name}")
                    continue
                if (
                    name.startswith("/")
                    or "\\" in name
                    or ":" in name
                    or ".." in PurePosixPath(name).parts
                ):
                    errors.append(f"非法压缩路径（疑似路径穿越）: {name}")
                    continue
                prefix = f"{gid}/"
                if not name.startswith(prefix):
                    errors.append(f"文件不在插件根目录 {prefix} 下: {name}")
                    continue
                rel = name[len(prefix) :]
                ext = PurePosixPath(rel).suffix.lower()
                if ext in CODE_OR_BINARY_EXTS or not _is_tier1_packable_rel(rel):
                    errors.append(f"Tier-1 包严禁包含代码或非白名单文件: {rel}")
                    continue
                if info.file_size > MAX_UNCOMPRESSED_BYTES:
                    errors.append(f"单文件解压体积超限: {rel}")
                    continue
                remaining = MAX_UNCOMPRESSED_BYTES - total_uncompressed
                with zf.open(info, "r") as member:
                    data = member.read(remaining + 1)
                total_uncompressed += len(data)
                if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
                    errors.append("压缩包总解压体积超过 64 MB 限制")
                    break
                digest = hashlib.sha256(data).hexdigest()
                if expected_hashes.get(rel) != digest:
                    errors.append(f"SHA-256 校验失败: {rel}")
                actual_rels.add(rel)

            if type(meta.get("file_count")) is not int or meta["file_count"] != len(actual_rels):
                errors.append("pack_meta.json 文件数量不匹配")
            for req in (
                "manifest.json",
                "ui_theme.json",
                "knowledge/cards.json",
                "fixtures/demo_replay.json",
            ):
                if req not in actual_rels:
                    errors.append(f"压缩包缺少必需文件: {req}")
            if expected_hashes and set(expected_hashes.keys()) != actual_rels:
                missing_from_zip = sorted(set(expected_hashes.keys()) - actual_rels)
                if missing_from_zip:
                    errors.append(
                        f"压缩包缺少清单声明的文件: {', '.join(missing_from_zip[:5])}"
                    )
            if "fixtures/demo_replay.json" in actual_rels and not errors:
                try:
                    validate_telemetry_dict(
                        json.loads(
                            zf.read(f"{gid}/fixtures/demo_replay.json").decode("utf-8")
                        )
                    )
                except Exception as exc:
                    errors.append(f"demo_replay.json Schema 校验失败: {exc}")
    except (OSError, zipfile.BadZipFile, ValueError, UnicodeDecodeError) as exc:
        return False, [f"无法读取压缩包: {exc}"], meta
    return not errors, errors, meta


def verify_tier1_zip(zip_path: Path) -> tuple[bool, list[str], dict]:
    if not zip_path.is_file():
        return False, [f"压缩包不存在: {zip_path}"], {}
    try:
        raw = zip_path.read_bytes()
    except OSError as exc:
        return False, [f"无法读取压缩包: {exc}"], {}
    return verify_tier1_zip_bytes(raw)


# Bounded lock striping keeps install/replace/remove atomic per game across worker threads.
_plugin_locks = [threading.Lock() for _ in range(32)]


def _plugin_lock(gid):
    return _plugin_locks[hash(gid.casefold()) % len(_plugin_locks)]


def _plugin_destination(root: Path, gid: str) -> Path:
    # Resolve an existing parent only. Windows can give missing paths a different
    # namespace prefix while another operation creates the plugin directory.
    dest = root / gid
    if dest.parent != root or dest.is_symlink() or dest.resolve() != dest:
        raise ValueError("非法的插件目录")
    return dest


def install_tier1_zip(
    raw_bytes: bytes,
    *,
    plugins_dir: Path | None = None,
    builtin_games_dir: Path | None = None,
) -> dict:
    """Validate and atomically install a Tier-1 zero-code .ylr.zip into user plugins storage."""
    ok, errors, meta = verify_tier1_zip_bytes(raw_bytes)
    if not ok:
        raise ValueError("；".join(errors[:4]))

    game_id = str(meta["game_id"])
    builtin_root = (builtin_games_dir or BUILTIN_GAMES_DIR).resolve()
    if (builtin_root / game_id / "manifest.json").is_file():
        raise ValueError(f"游戏 ID「{game_id}」为官方内置插件，禁止通过社区包覆盖。")

    with _plugin_lock(game_id):
        root = plugins_dir or USER_PLUGINS_DIR
        root.mkdir(parents=True, exist_ok=True)
        return _install_verified(raw_bytes, meta, root.resolve())


def _install_verified(raw_bytes, meta, target_root):
    game_id = str(meta["game_id"])
    dest_dir = _plugin_destination(target_root, game_id)
    tmp_root = Path(tempfile.mkdtemp(prefix=f".staging_{game_id}_", dir=target_root))
    staged_dir = tmp_root / game_id
    staged_dir.mkdir(parents=True, exist_ok=True)
    backup_dir: Path | None = None
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            prefix = f"{game_id}/"
            for info in zf.infolist():
                name = info.filename
                if name == "pack_meta.json" or name.endswith("/"):
                    continue
                rel = name[len(prefix) :]
                out_file = (staged_dir / rel).resolve()
                out_file.relative_to(staged_dir.resolve())
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_bytes(zf.read(name))

        report = validate_plugin_dir(staged_dir)
        if not report.ok:
            raise ValueError("；".join(report.errors[:4]))
        if report.tier != "tier1_data_only":
            raise ValueError("安全拦截：社区包必须为 Tier-1 纯数据格式，不得包含可执行代码。")

        result = {
            "game_id": game_id,
            "display_name": str(meta.get("display_name") or game_id),
            "file_count": int(meta.get("file_count") or 0),
            "tier": "tier1_data_only",
            "cards": int(report.stats.get("cards") or 0),
            "pois": int(report.stats.get("pois") or 0),
            "nodes": int(report.stats.get("nodes") or 0),
            "path": str(dest_dir),
        }
        if dest_dir.exists():
            backup_dir = target_root / f".backup_{game_id}_{uuid4().hex}"
            dest_dir.rename(backup_dir)
        try:
            staged_dir.rename(dest_dir)
        except Exception:
            if backup_dir and not dest_dir.exists():
                backup_dir.rename(dest_dir)
            raise
        if backup_dir:
            shutil.rmtree(backup_dir, ignore_errors=True)
        return result
    finally:
        if tmp_root.exists():
            shutil.rmtree(tmp_root, ignore_errors=True)


def remove_tier1_plugin(game_id: str, *, plugins_dir: Path | None = None) -> bool:
    """Safely remove a user-imported Tier-1 plugin (never touches built-in games/)."""
    gid = str(game_id or "").strip()
    if not GAME_ID_RE.match(gid):
        raise ValueError("无效的游戏 ID")
    with _plugin_lock(gid):
        root = plugins_dir or USER_PLUGINS_DIR
        if not root.is_dir():
            return False
        target_root = root.resolve()
        dest = _plugin_destination(target_root, gid)
        if not dest.is_dir():
            return False
        retired = target_root / f".removed_{uuid4().hex}"
        dest.rename(retired)
    shutil.rmtree(retired, ignore_errors=True)
    return True
