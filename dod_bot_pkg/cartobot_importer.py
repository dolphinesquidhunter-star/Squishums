"""Cartobot (3)-first source parser and idempotent knowledge importer.

A verified source3 archive or extracted-source manifest is authoritative. The embedded
source_bundle_1 capture is legacy fallback material only. Imported claims retain strict
provenance isolation and are never promoted to empirical or locally verified evidence.
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import re
import time
import zipfile
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.knowledge import (
    ALLOWED_KNOWLEDGE_ORIGINS,
    KnowledgeManager,
    build_claim_identity,
    normalize_conditions,
    normalize_subject,
    sha256_text,
)

CARTOBOT_IMPORTER_VERSION = "cartobot_bundle_importer_v2.5"

DEFAULT_CARTOBOT_ZIP_URL = "https://gangien8000.ngrok.app/cartobot-src.zip"

DEFAULT_CARTOBOT_BUNDLE_PATH = (
    Path(__file__).resolve().parent.parent
    / "public"
    / "assets"
    / "aistudio"
    / "cartobot_source_bundle_1__4dd07eea.txt"
)

_FILE_SECTION_RE = re.compile(
    r"(?:^#{20,}\s*\nFILE:\s*(?P<hash_path>.+?)\s*\n(?:ORIGINAL_SIZE_BYTES:\s*\d+\s*\n)?#{20,}\s*$"
    r"|^={5,}\s*FILE:\s*(?P<eq_path>.+?)\s*={5,}\s*$)",
    re.MULTILINE,
)
_README_PATCH_RE = re.compile(
    r"^\s{0,2}\*\*([^*]+?)\s*\(([^)]+)\)\.?\*\*\s*(.+?)(?=\n\s{0,2}\*\*|\n## |\Z)",
    re.MULTILINE | re.DOTALL,
)
_VNUM_RANGE_RE = re.compile(r"#(\d+)[–-]#?(\d+)")

SOURCE3_MANIFEST_NAME = "source3_manifest.json"


def _git_blob_sha1(data: bytes) -> str:
    """Return the Git blob object SHA-1 for exact, byte-for-byte provenance checks."""
    header = b"blob " + str(len(data)).encode("ascii") + b"\0"
    return hashlib.sha1(header + data).hexdigest()


def _verified_cartobot_3_sources(
    repo_root: Optional[str | Path] = None,
) -> Optional[tuple[Path, dict[str, Any], dict[str, dict[str, Any]]]]:
    """Load extracted Cartobot (3) files only when every manifest fingerprint matches."""
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parent.parent
    manifest_path = root / "cartobot" / SOURCE3_MANIFEST_NAME
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict) or manifest.get("source") != "Cartobot (3)":
        return None
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        return None
    sections: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        rel_text = str(entry.get("path") or "").strip()
        rel_path = Path(rel_text)
        if not rel_text or rel_path.is_absolute() or ".." in rel_path.parts:
            return None
        disk_path = root / rel_path
        try:
            raw = disk_path.read_bytes()
        except OSError:
            return None
        if len(raw) != int(entry.get("bytes") or -1):
            return None
        if _git_blob_sha1(raw) != str(entry.get("git_blob_sha1") or ""):
            return None
        content = raw.decode("utf-8", errors="replace")
        line_count = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
        if line_count != int(entry.get("lines") or -1):
            return None
        rel = rel_path.as_posix()
        sections[rel] = {
            "relpath": rel,
            "content": content,
            "start_line": 1,
            "end_line": max(1, line_count),
            "line_count": line_count,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "disk_path": str(disk_path),
        }
    required = {"cartobot/dodbot.py", "cartobot/README.md"}
    if not required.issubset(sections):
        return None
    return manifest_path, manifest, sections


def _cartobot_3_manifest_bundle_hash(
    manifest_path: Path,
    manifest: dict[str, Any],
    sections: dict[str, dict[str, Any]],
) -> str:
    """Hash the manifest and all verified source3 bytes, independent of legacy bundles."""
    parts = [manifest_path.read_bytes()]
    for rel in sorted(sections):
        disk_path = Path(str(sections[rel]["disk_path"]))
        parts.append(rel.encode("utf-8") + b"\0" + disk_path.read_bytes())
    return hashlib.sha256(b"\0".join(parts)).hexdigest()

# Embedded bundle files that are non-DoD UI/chat/telnet scaffolding or unsafe owner backdoors
EXCLUDED_SCAFFOLDING_FILES: tuple[dict[str, str], ...] = (
    {
        "file": "cartobot/render_map.py",
        "reason": "local_html_svg_map_renderer_non_game_knowledge",
    },
    {
        "file": "cartobot/html_pages.py",
        "reason": "static_html_status_site_generator_non_game_knowledge",
    },
    {
        "file": "cartobot/quotes.py",
        "reason": "flavor_chat_quotes_non_game_knowledge",
    },
    {
        "file": "cartobot/html.sh",
        "reason": "cron_shell_wrapper_for_html_pages",
    },
    {
        "file": "cartobot/dodbot.py::owner_command/CONFIG_telnet_loop",
        "reason": "parallel_bot_infra_and_unrestricted_owner_cmd_excluded_to_preserve_CommandGate",
    },
)


def resolve_cartobot_bundle_path(
    bundle_path: Optional[str | Path] = None,
    *,
    allow_legacy_fallback: bool = False,
) -> Path:
    if bundle_path is not None:
        return Path(bundle_path)
    root_dir = Path(__file__).resolve().parent.parent
    # Prefer the original source3 archive when supplied.
    for zip3_cand in (
        root_dir / "cartobot-src (3).zip",
        Path("cartobot-src (3).zip"),
        root_dir / "cartobot" / "cartobot-src (3).zip",
        Path("cartobot/cartobot-src (3).zip"),
    ):
        if zip3_cand.exists():
            return zip3_cand
    # The checked-in extracted source3 files are authoritative when their manifest matches.
    manifest_path = root_dir / "cartobot" / SOURCE3_MANIFEST_NAME
    if manifest_path.exists():
        if _verified_cartobot_3_sources(root_dir) is None:
            raise ValueError(
                "Cartobot (3) source manifest does not match the extracted files; "
                "refusing to silently import a legacy source bundle"
            )
        return manifest_path
    if not allow_legacy_fallback:
        raise FileNotFoundError(
            "Verified Cartobot (3) sources are unavailable; legacy source (1) bundles "
            "are provenance only. Pass an explicit bundle_path to import historical material."
        )
    if DEFAULT_CARTOBOT_BUNDLE_PATH.exists():
        return DEFAULT_CARTOBOT_BUNDLE_PATH
    alt = Path("public/assets/aistudio/cartobot_source_bundle_1__4dd07eea.txt")
    if alt.exists():
        return alt
    for zip_cand in (
        root_dir / "cartobot" / "cartobot-src (1).zip",
        Path("cartobot/cartobot-src (1).zip"),
        root_dir / "cartobot-src.zip",
        Path("cartobot-src.zip"),
    ):
        if zip_cand.exists():
            return zip_cand
    return DEFAULT_CARTOBOT_BUNDLE_PATH


def cartobot_3_source_status() -> dict[str, Any]:
    """Report source3 archive/extracted-source status separately from legacy fallbacks."""
    root_dir = Path(__file__).resolve().parent.parent
    c3_candidates = (
        root_dir / "cartobot-src (3).zip",
        root_dir / "cartobot" / "cartobot-src (3).zip",
    )
    c3_found = next((p for p in c3_candidates if p.exists()), None)
    if c3_found is not None:
        return {
            "cartobot_3_present": True,
            "cartobot_3_path": str(c3_found),
            "cartobot_3_status": "present",
            "source_mode": "archive",
            "fallback_sources": [],
        }
    verified = _verified_cartobot_3_sources(root_dir)
    if verified is not None:
        manifest_path, manifest, _sections = verified
        return {
            "cartobot_3_present": True,
            "cartobot_3_path": str(manifest_path),
            "cartobot_3_status": "present_as_extracted_sources",
            "source_mode": "extracted_sources",
            "source_commits": manifest.get("source_commits", {}),
            "fallback_sources": [],
        }
    manifest_path = root_dir / "cartobot" / SOURCE3_MANIFEST_NAME
    if manifest_path.exists():
        return {
            "cartobot_3_present": False,
            "cartobot_3_path": str(manifest_path),
            "cartobot_3_status": "manifest_mismatch_blocked",
            "source_mode": "blocked",
            "fallback_sources": [],
        }
    fallbacks: list[str] = []
    for cand in (
        DEFAULT_CARTOBOT_BUNDLE_PATH,
        root_dir / "cartobot" / "cartobot-src (1).zip",
    ):
        if cand.exists():
            fallbacks.append(str(cand))
    return {
        "cartobot_3_present": False,
        "cartobot_3_path": None,
        "cartobot_3_status": "absent_legacy_available_not_active",
        "source_mode": "legacy_available_not_active",
        "fallback_sources": fallbacks,
    }


def compute_cartobot_effective_source_hash(
    bundle_path: Optional[str | Path] = None,
    bundle_hash: Optional[str] = None,
) -> str:
    """Hash the same source and actual disk supplements used by import_cartobot_bundle()."""
    bpath = resolve_cartobot_bundle_path(bundle_path)
    if bpath.name == SOURCE3_MANIFEST_NAME:
        verified = _verified_cartobot_3_sources(bpath.parent.parent)
        if verified is None:
            raise ValueError("Cartobot (3) extracted-source manifest failed verification")
        manifest_path, manifest, sections = verified
        return _cartobot_3_manifest_bundle_hash(manifest_path, manifest, sections)

    if bpath.suffix.lower() == ".zip":
        raw = bpath.read_bytes()
        sections = parse_cartobot_zip_bytes(raw)
        default_hash = hashlib.sha256(raw).hexdigest()
    else:
        raw = bpath.read_bytes() if bpath.exists() else b""
        bundle_text = raw.decode("utf-8", errors="replace")
        sections = split_bundle_sections(bundle_text)
        default_hash = hashlib.sha256(bundle_text.encode("utf-8", errors="replace")).hexdigest()
    base_hash = bundle_hash or default_hash
    root_dir = Path(__file__).resolve().parent.parent
    if bundle_path is None or bpath.resolve() == DEFAULT_CARTOBOT_BUNDLE_PATH.resolve():
        disk_supplements = supplement_sections_from_disk_cartobot(sections)
    else:
        disk_supplements = []
    parts = [f"bundle:{base_hash}"]
    for rel in disk_supplements:
        disk_file = root_dir / rel
        if disk_file.is_file():
            parts.append(f"{rel}:{hashlib.sha256(disk_file.read_bytes()).hexdigest()}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def split_bundle_sections(raw_text: str) -> dict[str, dict[str, Any]]:
    """Split a Cartobot source bundle into `{relpath: {content, start_line, end_line, lines, sha256}}`."""
    sections: dict[str, dict[str, Any]] = {}
    matches = list(_FILE_SECTION_RE.finditer(raw_text))
    if not matches:
        return sections
    for idx, m in enumerate(matches):
        relpath = (m.group("hash_path") or m.group("eq_path") or "").strip()
        body_start = m.end() + 1 if raw_text[m.end() : m.end() + 1] == "\n" else m.end()
        body_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw_text)
        content = raw_text[body_start:body_end]
        start_line = raw_text[:body_start].count("\n") + 1
        line_count = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
        sections[relpath] = {
            "relpath": relpath,
            "content": content,
            "start_line": start_line,
            "end_line": start_line + max(0, line_count - 1),
            "line_count": line_count,
            "sha256": hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest(),
        }
    return sections


def parse_cartobot_zip_bytes(zip_bytes: bytes) -> dict[str, dict[str, Any]]:
    """Parse an in-memory ``cartobot-src.zip`` archive into bundle sections without disk writes."""
    sections: dict[str, dict[str, Any]] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in sorted(zf.infolist(), key=lambda x: x.filename):
            if info.is_dir():
                continue
            fname = info.filename.lstrip("./")
            relpath = fname if fname.startswith("cartobot/") else f"cartobot/{fname}"
            if not fname.endswith((".py", ".md", ".txt", ".sh", ".json")):
                continue
            raw_bytes = zf.read(info.filename)
            content = raw_bytes.decode("utf-8", errors="replace")
            line_count = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
            sections[relpath] = {
                "relpath": relpath,
                "content": content,
                "start_line": 1,
                "end_line": max(1, line_count),
                "line_count": line_count,
                "sha256": hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest(),
            }
    return sections


def supplement_sections_from_disk_cartobot(
    sections: dict[str, dict[str, Any]],
    repo_root: Optional[str | Path] = None,
) -> list[str]:
    """Supplement bundle sections with newer on-disk `/cartobot/` files when more complete than embedded snapshots."""
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parent.parent
    updated: list[str] = []
    for relpath in ("cartobot/dodbot.py", "cartobot/README.md"):
        disk_file = root / relpath
        if not disk_file.is_file():
            continue
        disk_content = disk_file.read_text(encoding="utf-8", errors="replace")
        disk_lines = disk_content.count("\n") + (1 if disk_content and not disk_content.endswith("\n") else 0)
        cur = sections.get(relpath)
        cur_lines = int(cur.get("line_count") or 0) if isinstance(cur, dict) else 0
        if disk_lines > cur_lines:
            sections[relpath] = {
                "relpath": relpath,
                "content": disk_content,
                "start_line": 1,
                "end_line": max(1, disk_lines),
                "line_count": disk_lines,
                "sha256": hashlib.sha256(disk_content.encode("utf-8", errors="replace")).hexdigest(),
                "disk_path": str(disk_file),
            }
            updated.append(relpath)
    return updated


def _safe_eval_expr(
    node: ast.AST,
    env: dict[str, Any],
) -> Any:
    """Safely evaluate Cartobot top-level constant/dict/list/re.compile expressions without exec()."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        raise KeyError(node.id)
    if isinstance(node, ast.UnaryOp):
        val = _safe_eval_expr(node.operand, env)
        if isinstance(node.op, ast.USub):
            return -val
        if isinstance(node.op, ast.UAdd):
            return +val
        raise ValueError(type(node.op).__name__)
    if isinstance(node, ast.BinOp):
        left = _safe_eval_expr(node.left, env)
        right = _safe_eval_expr(node.right, env)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            if isinstance(left, set) and isinstance(right, set):
                return left - right
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        raise ValueError(type(node.op).__name__)
    if isinstance(node, ast.List):
        return [_safe_eval_expr(elt, env) for elt in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_safe_eval_expr(elt, env) for elt in node.elts)
    if isinstance(node, ast.Set):
        return {_safe_eval_expr(elt, env) for elt in node.elts}
    if isinstance(node, ast.Dict):
        return {
            _safe_eval_expr(k, env): _safe_eval_expr(v, env)
            for k, v in zip(node.keys, node.values)
            if k is not None
        }
    if isinstance(node, ast.Attribute):
        # Support <PAT>.pattern (e.g. FOOD_ITEM.pattern) and re.I / re.M
        if isinstance(node.value, ast.Name):
            if node.value.id == "re":
                return f"re.{node.attr}"
            base = env.get(node.value.id)
            if isinstance(base, dict) and node.attr == "pattern" and "pattern" in base:
                return base["pattern"]
        raise ValueError("attribute")
    if isinstance(node, ast.Call):
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "re"
            and node.func.attr == "compile"
            and node.args
        ):
            pat = _safe_eval_expr(node.args[0], env)
            flags = [_safe_eval_expr(a, env) for a in node.args[1:]]
            return {"pattern": pat, "flags": flags}
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "set"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Call)
            and isinstance(node.args[0].func, ast.Attribute)
            and node.args[0].func.attr == "split"
            and isinstance(node.args[0].func.value, ast.Constant)
        ):
            return set(str(node.args[0].func.value.value).split())
        raise ValueError("call")
    raise ValueError(type(node).__name__)


def extract_dodbot_ast_facts(
    dodbot_src: str,
    *,
    section_start_line: int = 1,
) -> dict[str, Any]:
    """Parse `cartobot/dodbot.py` via `ast` and extract literal constants, tables, regexes, and methods."""
    tree = ast.parse(dodbot_src)
    env: dict[str, Any] = {}
    constants: dict[str, Any] = {}
    class_consts: dict[str, Any] = {}
    func_lines: dict[str, tuple[int, int]] = {}

    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            try:
                val = _safe_eval_expr(node.value, env)
                env[name] = val
                if name.isupper() or name in ("CONFIG",):
                    constants[name] = {
                        "value": val,
                        "line": section_start_line + node.lineno - 1,
                        "end_line": section_start_line + getattr(node, "end_lineno", node.lineno) - 1,
                    }
            except Exception:
                pass
        elif isinstance(node, ast.FunctionDef):
            func_lines[node.name] = (
                section_start_line + node.lineno - 1,
                section_start_line + getattr(node, "end_lineno", node.lineno) - 1,
            )
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.Assign) and len(sub.targets) == 1 and isinstance(sub.targets[0], ast.Name):
                    sname = sub.targets[0].id
                    try:
                        sval = _safe_eval_expr(sub.value, env)
                        env[sname] = sval
                        class_consts[f"{node.name}.{sname}"] = {
                            "value": sval,
                            "line": section_start_line + sub.lineno - 1,
                            "end_line": section_start_line + getattr(sub, "end_lineno", sub.lineno) - 1,
                        }
                    except Exception:
                        pass
                elif isinstance(sub, ast.FunctionDef):
                    func_lines[f"{node.name}.{sub.name}"] = (
                        section_start_line + sub.lineno - 1,
                        section_start_line + getattr(sub, "end_lineno", sub.lineno) - 1,
                    )

    return {
        "constants": constants,
        "class_constants": class_consts,
        "functions": func_lines,
    }


def _extract_readme_patches(readme_src: str, *, section_start_line: int = 1) -> list[dict[str, Any]]:
    """Extract dated engineering patch entries (`**Title (date, ref).** body`) from `cartobot/README.md`."""
    patches: list[dict[str, Any]] = []
    for m in _README_PATCH_RE.finditer(readme_src):
        title = re.sub(r"\s+", " ", m.group(1)).strip()
        meta = re.sub(r"\s+", " ", m.group(2)).strip()
        body = re.sub(r"\s+", " ", m.group(3)).strip()
        if len(body) < 25:
            continue
        start_l = section_start_line + readme_src[: m.start()].count("\n")
        end_l = section_start_line + readme_src[: m.end()].count("\n")
        patches.append(
            {
                "title": title,
                "meta": meta,
                "body": body,
                "start_line": start_l,
                "end_line": end_l,
            }
        )
    return patches


def _build_extracted_records(
    bundle_text: str,
    sections: dict[str, dict[str, Any]],
    *,
    include_legacy_source1_records: bool = True,
) -> list[dict[str, Any]]:
    """Build complete, exact, provenance-preserving knowledge records from parsed bundle sections."""
    dod_sec = sections.get("cartobot/dodbot.py", {})
    readme_sec = sections.get("cartobot/README.md", {})
    dod_src = str(dod_sec.get("content") or "")
    readme_src = str(readme_sec.get("content") or "")
    dod_start = int(dod_sec.get("start_line") or 1)
    readme_start = int(readme_sec.get("start_line") or 1)

    parsed_ast = extract_dodbot_ast_facts(dod_src, section_start_line=dod_start) if dod_src else {
        "constants": {},
        "class_constants": {},
        "functions": {},
    }
    consts = parsed_ast["constants"]
    cconsts = parsed_ast["class_constants"]
    funcs = parsed_ast["functions"]

    def _cval(key: str, default: Any = None) -> Any:
        if key in consts:
            return consts[key]["value"]
        if key in cconsts:
            return cconsts[key]["value"]
        return default

    def _cline(key: str, fallback: str = "") -> str:
        entry = consts.get(key) or cconsts.get(key)
        if entry:
            return f"L{entry['line']}-{entry['end_line']}"
        if key in funcs:
            s, e = funcs[key]
            return f"L{s}-{e}"
        return fallback

    records: list[dict[str, Any]] = []

    def add(
        import_key: str,
        *,
        domain: str,
        subject: str,
        predicate: str,
        source_text: str,
        knowledge_origin: str,
        source_file: str,
        source_lines: str,
        effects: Optional[dict[str, Any]] = None,
        conditions: Optional[dict[str, Any]] = None,
        costs: Optional[dict[str, Any]] = None,
        restrictions: Optional[dict[str, Any]] = None,
        prerequisites: Optional[list[Any]] = None,
        is_ambiguous: bool = False,
        ambiguity_reason: Optional[str] = None,
    ) -> None:
        origin = knowledge_origin if knowledge_origin in ALLOWED_KNOWLEDGE_ORIGINS else "unverified"
        records.append(
            {
                "import_key": import_key,
                "domain": domain,
                "subject": subject,
                "predicate": predicate,
                "source_text": source_text.strip(),
                "knowledge_origin": origin,
                "source_file": source_file,
                "source_lines": source_lines,
                "effects": effects or {},
                "conditions": conditions or {},
                "costs": costs or {},
                "restrictions": restrictions or {},
                "prerequisites": prerequisites or [],
                "is_ambiguous": is_ambiguous,
                "ambiguity_reason": ambiguity_reason,
            }
        )

    # ------------------------------------------------------------------
    # 1. Currency, Economy, Shops & Banking (parsed directly from dodbot.py AST)
    # ------------------------------------------------------------------
    coin_val = _cval("COIN_VALUE", {"cp": 1, "sp": 10, "ep": 50, "gp": 100, "pp": 500})
    add(
        "cb_ast_coin_values",
        domain="currency",
        subject="currency exchange",
        predicate="coin_conversion_scale",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=_cline("COIN_VALUE", "L151"),
        source_text=(
            f"Cartobot DoD coinage table COIN_VALUE (reconciled with HELP MONEY '5 GP = 1 PP' and HELP EXCHANGE): "
            f"1 gp={coin_val.get('gp', 100)} cp, 1 ep={coin_val.get('ep', 50)} cp, "
            f"1 sp={coin_val.get('sp', 10)} cp, 1 cp={coin_val.get('cp', 1)} cp, "
            f"and 1 pp={coin_val.get('pp', 500)} cp (5 gp)."
        ),
        effects={
            "coin_value_cp": {k: v for k, v in coin_val.items() if len(k) <= 10},
            "coin_words": _cval("COIN_WORD", {}),
            "reconciled_pp": 500,
            "verified_against": ["HELP MONEY", "HELP EXCHANGE"],
        },
        is_ambiguous=False,
    )

    add(
        "cb_ast_shop_reserve_and_bank_keep",
        domain="banking",
        subject="shop reserve and bank purse",
        predicate="currency_thresholds",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=f"{_cline('SHOP_RESERVE', 'L178')}, {_cline('BANK_KEEP', 'L225')}",
        source_text=(
            f"Always hold back SHOP_RESERVE={_cval('SHOP_RESERVE', 100)} cp for food/ferries before buying gear or scrolls; "
            f"banking retains BANK_KEEP={_cval('BANK_KEEP', 300)} cp in purse and deposits surplus via banker NPCs ({_cval('BANK_RE', {}).get('pattern', '')}). "
            "Bank balance parser must slice strictly after 'In the bank :' in `gold` output."
        ),
        effects={
            "shop_reserve_cp": int(_cval("SHOP_RESERVE", 100)),
            "bank_keep_cp": int(_cval("BANK_KEEP", 300)),
            "bank_npc_pattern": _cval("BANK_RE", {}).get("pattern"),
            "gold_bank_marker": "In the bank :",
            "shared_regional_accounts": True,
        },
    )

    dod_shop_pat = _cval("DOD_SHOP_LINE", {}).get("pattern", "")
    shop_line_pat = _cval("SHOP_LINE", {}).get("pattern", "")
    add(
        "cb_ast_shop_list_formats",
        domain="shop",
        subject="shop list format",
        predicate="output_parsing_pattern",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=f"{_cline('SHOP_LINE', 'L260')}, {_cline('DOD_SHOP_LINE', 'L262')}",
        source_text=(
            "DoD shops print native list format `31 A healing potion ......... [8 cp 3 sp]` "
            "(level, item name, dot leader, bracketed multi-unit coin price) in addition to bracket `[Lv Price] Item` form. "
            "Disambiguate duplicate shop item keywords with `N.keyword` or unique token."
        ),
        effects={
            "dod_shop_line_regex": dod_shop_pat,
            "legacy_shop_line_regex": shop_line_pat,
            "disambiguate_nth_keyword": True,
        },
    )

    wants_val = _cval("WANTS", [])
    add(
        "cb_ast_consumable_stock_targets",
        domain="supplies",
        subject="supply stock targets",
        predicate="desired_inventory_counts",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=_cline("WANTS", "L160"),
        source_text=(
            "Cartobot desired persistent supply kit WANTS: 1 bag of holding, 4 scrolls of return/recall "
            "(matching scroll.*return|scroll.*recall, keeping 1 in open inventory and stowing extras in bag), "
            "1 scroll of flying (for sewer pit escape), and 3 scrolls of identify."
        ),
        effects={
            "wants": [list(x) for x in wants_val] if wants_val else [],
            "id_trip_gap_sec": int(_cval("ID_GAP", 1800)),
            "keep_one_return_scroll_in_hand": True,
            "stow_scrolls_in_bag_avoid_5_slot_cap": True,
        },
    )

    # ------------------------------------------------------------------
    # 2. Prompt Format, Movement, Navigation, Safety Thresholds & Constants
    # ------------------------------------------------------------------
    add(
        "cb_ast_prompt_and_room_format",
        domain="command_format",
        subject="DoD prompt and title config",
        predicate="command_configuration",
        knowledge_origin="documented",
        source_file="cartobot/dodbot.py",
        source_lines=f"{_cline('PROMPT', 'L60')}, {_cline('FPROMPT', 'L61')}",
        source_text=(
            f"DoD prompt format `{_cval('PROMPT', '%R<%h/%Hhp %v/%Vmv %Xtnl>')}` and fighting prompt "
            f"`{_cval('FPROMPT', '%R<%h/%Hhp %v/%Vmv %c>')}` emit room vnum <#vnum>, HP/MV, TNL XP, and foe condition %c. "
            "`title` command is truncated to 50 characters on DoD."
        ),
        effects={
            "prompt": _cval("PROMPT"),
            "fprompt": _cval("FPROMPT"),
            "vnum_regex": _cval("VNUM_RE", {}).get("pattern"),
            "title_max_chars": 50,
            "room_sig_includes_exits": True,
        },
    )

    add(
        "cb_ast_navigation_and_quarantine_thresholds",
        domain="threshold",
        subject="navigation patrol search and quarantine thresholds",
        predicate="timing_and_margin_constants",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=_cline("SEARCH_GAP", "L230-257"),
        source_text=(
            f"Exact timing and safety margins: SEARCH_GAP={_cval('SEARCH_GAP', 600)}s, "
            f"SEARCH_PASSES={_cval('SEARCH_PASSES', 3)}, PATROL_GAP={_cval('PATROL_GAP', 1800)}s, "
            f"PAID_PATROL_GAP={_cval('PAID_PATROL_GAP', 480)}s, PORTAL_GAP={_cval('PORTAL_GAP', 7200)}s, "
            f"QUARANTINE_SLACK={_cval('QUARANTINE_SLACK', 2)}, REOPEN_MARGIN={_cval('REOPEN_MARGIN', 2)}, "
            f"MAULED_SLACK={_cval('MAULED_SLACK', 6)} (4 on <=15s flee), FLEE_SLACK={_cval('FLEE_SLACK', 1)}, "
            f"SURVIVAL_TRIPS={sorted(_cval('SURVIVAL_TRIPS', []))}, death-in-expired-avoid_range closes +12 levels."
        ),
        effects={
            "search_gap_sec": int(_cval("SEARCH_GAP", 600)),
            "search_passes": int(_cval("SEARCH_PASSES", 3)),
            "patrol_gap_sec": int(_cval("PATROL_GAP", 1800)),
            "paid_patrol_gap_sec": int(_cval("PAID_PATROL_GAP", 480)),
            "portal_gap_sec": int(_cval("PORTAL_GAP", 7200)),
            "quarantine_slack": int(_cval("QUARANTINE_SLACK", 2)),
            "reopen_margin": int(_cval("REOPEN_MARGIN", 2)),
            "mauled_death_slack": int(_cval("MAULED_SLACK", 6)),
            "mauled_flee_slack": 4,
            "flee_slack": int(_cval("FLEE_SLACK", 1)),
            "reopen_too_soon_slack": 12,
            "survival_trips": sorted(str(x) for x in _cval("SURVIVAL_TRIPS", [])),
        },
    )

    add(
        "cb_ast_mainland_stay_and_brave_dry",
        domain="strategy",
        subject="mainland stay fence and brave dry hysteresis",
        predicate="multi_region_progression_strategy",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=_cline("HOME_ROOM", "L235-252"),
        source_text=(
            f"Home side (#{_cval('HOME_ROOM', '1730')} Magical Room + sewers) vs Mainland fence anchored at "
            f"#{_cval('MAINLAND_ANCHOR', '16928')} (Blackmoor Fountain, reverse-BFS reachable rooms). "
            f"Sails after HOME_DRY_GAP={_cval('HOME_DRY_GAP', 7200)}s without a { _cval('BRAVE_PAID_XP', 3000) } XP kill; "
            f"mainland stay ends after MAINLAND_GAP={_cval('MAINLAND_GAP', 4500)}s dry, MAINLAND_MAX={_cval('MAINLAND_MAX', 28800)}s cap "
            f"(short cooldown MAINLAND_MAX_REST={_cval('MAINLAND_MAX_REST', 1200)}s), MAINLAND_FLEES={_cval('MAINLAND_FLEES', 3)} flees "
            f"(cooldown MAINLAND_REST={_cval('MAINLAND_REST', 10800)}s), or favor below floor (no cooldown). "
            f"Brave areas go dry after BRAVE_DRY_GAP={_cval('BRAVE_DRY_GAP', 7200)}s and rest BRAVE_DRY_REST={_cval('BRAVE_DRY_REST', 21600)}s."
        ),
        effects={
            "home_room_vnum": str(_cval("HOME_ROOM", "1730")),
            "mainland_anchor_vnum": str(_cval("MAINLAND_ANCHOR", "16928")),
            "brave_paid_xp": int(_cval("BRAVE_PAID_XP", 3000)),
            "home_dry_gap_sec": int(_cval("HOME_DRY_GAP", 7200)),
            "mainland_gap_sec": int(_cval("MAINLAND_GAP", 4500)),
            "mainland_max_sec": int(_cval("MAINLAND_MAX", 28800)),
            "mainland_rest_sec": int(_cval("MAINLAND_REST", 10800)),
            "mainland_max_rest_sec": int(_cval("MAINLAND_MAX_REST", 1200)),
            "mainland_flees_limit": int(_cval("MAINLAND_FLEES", 3)),
            "brave_dry_gap_sec": int(_cval("BRAVE_DRY_GAP", 7200)),
            "brave_dry_rest_sec": int(_cval("BRAVE_DRY_REST", 21600)),
            "dry_voyage_enabled": bool(_cval("DRY_VOYAGE", False)),
            "home_to_mainland_oneway": "#16835 west -> #1716",
        },
    )

    add(
        "cb_ast_interactive_triggers_gates_and_move_refusals",
        domain="navigation",
        subject="interactive triggers gates pits and lag guards",
        predicate="movement_and_trigger_rules",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=f"{_cline('GATE_RE', 'L143-147')}, {_cline('Bot.move', 'L1170-1308')}",
        source_text=(
            f"Room trigger extraction: GATE_RE ({_cval('GATE_RE', {}).get('pattern', '')}) tries `open <gate>`; "
            f"TYPE_RE scans `Type CMD to ...` while skipping TYPE_SKIP={sorted(str(x) for x in _cval('TYPE_SKIP', set()))}. "
            f"Pit climb slip cues CHANCE_FAIL ({_cval('CHANCE_FAIL', {}).get('pattern', '')}) require fly spell/scroll of flying "
            "(NEVER recite return scroll for pit exit) or climb>=50%. Do NOT block exits on 1-2 silent replies during server lag; "
            "guard <#vnum> mismatch on laggy 'cannot go that way', and keep hidden_doors cache for reset doors."
        ),
        effects={
            "gate_pattern": _cval("GATE_RE", {}).get("pattern"),
            "type_skip_commands": sorted(str(x) for x in _cval("TYPE_SKIP", set())),
            "chance_fail_pattern": _cval("CHANCE_FAIL", {}).get("pattern"),
            "silent_move_refusals_before_block": 4,
            "walked_exit_refusals_before_block": 3,
            "pit_scroll_must_exclude": ["return", "recall", "identify"],
        },
    )

    # ------------------------------------------------------------------
    # 3. Combat Mechanics, Consider Table, Add-Phase & Damage Descriptions
    # ------------------------------------------------------------------
    exp_phrases = _cval("Bot.EXP_PHRASES", [])
    str_phrases = _cval("Bot.STR_PHRASES", [])
    add(
        "cb_ast_consider_phrases_and_kill_level",
        domain="combat_mechanic",
        subject="consider phrase scoring and kill level",
        predicate="consider_evaluation_formula",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=f"{_cline('Bot.EXP_PHRASES', 'L1392-1421')}, {_cline('kill_level', 'L411-443')}",
        source_text=(
            "Exact DoD `consider` two-part scoring (`con = exp_score + str_score`, order-sensitive specific-first): "
            f"EXP_PHRASES ({len(exp_phrases)} tiers -3..+5) and STR_PHRASES ({len(str_phrases)} tiers -3..+4). "
            "Conservative unrecognised text is treated as dangerous (con=6). Estimated kill_level uses player level + con, "
            "with brave areas relaxing to wins >= flees + deaths."
        ),
        effects={
            "exp_phrases": [[p, v] for p, v in exp_phrases],
            "str_phrases": [[p, v] for p, v in str_phrases],
            "unrecognised_default_con": 6,
            "strong_bystander_min_con": 6,
        },
    )

    add(
        "cb_ast_combat_add_phase_defender_and_flee",
        domain="combat_mechanic",
        subject="combat add_phase defender and nearly dead rules",
        predicate="combat_flee_and_target_switching",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=f"{_cline('FOE_NEARLY_DEAD', 'L65-67')}, {_cline('Bot.fight_loop', 'L2271-2498')}",
        source_text=(
            f"Flee & add rules: round_worst safety multiplier 2.5x normally; if a secondary mob joins/continues after primary dies (add_phase), "
            f"in good-prey defender rooms (#10552) flee immediately, otherwise reset round_worst and allow add_phase thresholds (25% HP, 3.0x worst round). "
            f"Suppress flee on FOE_NEARLY_DEAD (`{_cval('FOE_NEARLY_DEAD', {}).get('pattern', '')}`) when HP > 1.5*round_worst and HP > 15% (or after a failed flee) to save favor & ~38k-150k flee XP. "
            f"Stun cues (`{_cval('STUN_RE', {}).get('pattern', '')}`) hold combat active for STUN_HOLD={_cval('STUN_HOLD', 12)}s."
        ),
        effects={
            "foe_nearly_dead_pattern": _cval("FOE_NEARLY_DEAD", {}).get("pattern"),
            "stun_hold_sec": int(_cval("STUN_HOLD", 12)),
            "add_phase_flee_hp_pct": 0.25,
            "add_phase_worst_mult": 3.0,
            "normal_worst_mult": 2.5,
            "finish_worst_mult": 1.5,
            "finish_min_hp_pct": 0.15,
            "disarm_recovery": ["get <weapon>", "wield <weapon>"],
        },
    )

    add(
        "cb_ast_mob_classification_and_bystanders",
        domain="mob_behavior",
        subject="never attack harmless bystanders and good prey hints",
        predicate="mob_filtering_rules",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=_cline("NEVER_ATTACK", "L94-112"),
        source_text=(
            f"Mob targeting exclusions: NEVER_ATTACK (`{_cval('NEVER_ATTACK', {}).get('pattern', '')}` including Hilorex, Gurg, Oleidon, "
            f"skills master/guildmaster, mischievous rats); HARMLESS_BYSTANDER (`{_cval('HARMLESS_BYSTANDER', {}).get('pattern', '')}`); "
            f"GOOD_HINT (`{_cval('GOOD_HINT', {}).get('pattern', '')}`) identifies alignment-lowering prey (only huntable under align-lowering / good-prey rules); "
            f"GUARD_RE (`{_cval('GUARD_RE', {}).get('pattern', '')}`). Skip rooms with 5+ mobs when wounded or strong bystander present."
        ),
        effects={
            "never_attack_pattern": _cval("NEVER_ATTACK", {}).get("pattern"),
            "harmless_bystander_pattern": _cval("HARMLESS_BYSTANDER", {}).get("pattern"),
            "good_hint_pattern": _cval("GOOD_HINT", {}).get("pattern"),
            "guard_pattern": _cval("GUARD_RE", {}).get("pattern"),
            "overcrowded_mob_count": 5,
        },
    )

    # ------------------------------------------------------------------
    # 4. Survival: Mental State, Hallucinations, Fumbles, Food, Water, Light
    # ------------------------------------------------------------------
    mental_lines = _cval("MENTAL_LINES", [])
    add(
        "cb_ast_mental_state_scale_and_tend_mind",
        domain="survival",
        subject="mental state scale and tend_mind",
        predicate="mental_state_prose_and_recovery",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=f"{_cline('MENTAL_LINES', 'L210-220')}, {_cline('Bot.tend_mind', 'L3002-3058')}",
        source_text=(
            f"Complete 22-step SMAUG mental_state prose scale MENTAL_LINES from -100 ('You are completely messed up') to +100 ('You are a Supreme Entity', hitroll -7). "
            "tend_mind triggers at |mental| >= 20 until <= 10 by filling BOTH food and water (refill every 15m) then resting in a haven, "
            "backing off 1h after 2h with no improvement; if race trouble is active at positive alignment, hunt alignment-lowering prey instead of resting."
        ),
        effects={
            "mental_lines": [[p, v] for p, v in mental_lines],
            "tend_start_abs": 20,
            "tend_stop_abs": 10,
            "supreme_entity_hitroll_penalty": -7,
            "refill_interval_sec": 900,
            "stall_limit_sec": 7200,
            "backoff_sec": 3600,
        },
    )

    halluc_pat = _cval("HALLUC_RE", {}).get("pattern", "")
    fumble_pat = _cval("FUMBLE_RE", {}).get("pattern", "")
    add(
        "cb_ast_hallucinations_and_fumbles",
        domain="survival",
        subject="hallucinations and shunned favor fumbles",
        predicate="perception_freeze_and_action_retry",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=f"{_cline('FUMBLE_RE', 'L179-191')}",
        source_text=(
            f"Exact SMAUG hallucination cues HALLUC_RE (`{halluc_pat[:260]}...`) including fake floor objects "
            "('your left hand', 'the solution to cold fusion', 'your gravestone', 'an event horizen', 'the thermodynamic quantity entropy') "
            "freeze room title/exits/contents updates for 600s. Shunned-favor fumbles FUMBLE_RE (`"
            f"{fumble_pat}`) retry up to 4x; 'In your dreams' / sleep collapse recovers with `wake` + `stand`."
        ),
        effects={
            "halluc_pattern": halluc_pat,
            "fumble_pattern": fumble_pat,
            "halluc_freeze_sec": 600,
            "fumble_max_retries": 4,
        },
    )

    blind_foods = _cval("Bot.BLIND_FOODS", ())
    add(
        "cb_ast_food_water_and_dark_room_eating",
        domain="survival",
        subject="food water lights and dark room blind operations",
        predicate="sustenance_and_light_management",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=f"{_cline('HUNGRY_RE', 'L221-224')}, {_cline('FOOD_ITEM', 'L277-284')}, {_cline('Bot.BLIND_FOODS', 'L4489-4508')}",
        source_text=(
            "Exact hunger/thirst cues match `You are really hungry.`, `starving to death`, `DYING of THIRST`, `parched`. "
            "Food pickup checks FLOOR_FOOD whole words so NPCs (`fisherman`, `beggar`, `troll`, `appears`, `piece`) are ignored; "
            "edible SMAUG corpse scraps SCRAP (`heart`, `leg`, `ear`, `tail`, `liver`, etc.) are eaten free. "
            "NEVER eat `(Magical)` items, weapons, or coins. In pitch dark (inventory/bag hidden), try `eat <kw>` then `get <kw> bag` across BLIND_FOODS; "
            "soft-skip unfound shop foods for 10m rather than marking permanent inedible. Water excludes `blood|corpse|acid|lava|poison`. "
            "Torches burn ~20m, lanterns ~30m; keep spare lanterns in bag, halt walk immediately on LIGHT_OUT_RE, fetch spare blind if dark, and hunt coin mobs if < fare+35cp."
        ),
        effects={
            "hungry_pattern": _cval("HUNGRY_RE", {}).get("pattern"),
            "starving_pattern": _cval("STARVING_RE", {}).get("pattern"),
            "thirsty_pattern": _cval("THIRSTY_RE", {}).get("pattern"),
            "parched_pattern": _cval("PARCHED_RE", {}).get("pattern"),
            "food_item_pattern": _cval("FOOD_ITEM", {}).get("pattern"),
            "shop_food_pattern": _cval("SHOP_FOOD", {}).get("pattern"),
            "scrap_pattern": _cval("SCRAP", {}).get("pattern"),
            "water_src_pattern": _cval("WATER_SRC", {}).get("pattern"),
            "water_exclude_pattern": _cval("WATER_EXCLUDE", {}).get("pattern"),
            "blind_foods": list(blind_foods),
            "light_item_pattern": _cval("LIGHT_ITEM", {}).get("pattern"),
            "light_out_pattern": _cval("LIGHT_OUT_RE", {}).get("pattern"),
            "torch_duration_min": 20,
            "lantern_duration_min": 30,
        },
    )

    # ------------------------------------------------------------------
    # 5. Equipment Scoring, Slots, Skills & Deity/Favor Mechanics
    # ------------------------------------------------------------------
    slots_val = _cval("SLOTS", {})
    add(
        "cb_ast_equipment_slots_and_scoring",
        domain="equipment_rule",
        subject="equipment slots gear_score and weapon_score",
        predicate="identify_scoring_and_wear_rules",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=f"{_cline('SLOTS', 'L194-203')}, {_cline('Bot.weapon_score', 'L3312-3437')}",
        source_text=(
            f"15 wear locations SLOTS (finger/neck/wrist hold 2, others 1; `light` is a wear slot; GEARED={_cval('GEARED', 9)}). "
            "DoD `compare` considers AC only, causing huge MV/hitroll losses (boots +100mv vs thongs +10mv; Staff +25mv/-10ac vs +1 wis stone). "
            "Use `id_verdict` via `gear_score`: hitroll*4, damroll*4, str*3, dex*2, con*2, hp*0.3, mv*0.15, ac*-0.6, armor*0.6, luck*1, wis/int*0.5, cha*0.3, mana*0.05, other*0.2; "
            "`weapon_score` = avg_damage + damroll + hitroll/2 (matching `hit roll` and `damage roll` aliases). "
            "Check `worth` hitroll before/after swap and roll back + record `unwearable` on any hitroll loss or 'won't fit overtop'."
        ),
        effects={
            "slots": {k: [v[0], v[1]] for k, v in slots_val.items()} if isinstance(slots_val, dict) else {},
            "geared_min_count": int(_cval("GEARED", 9)),
            "gear_score_weights": {
                "hitroll": 4.0,
                "damroll": 4.0,
                "str": 3.0,
                "dex": 2.0,
                "con": 2.0,
                "hp": 0.3,
                "mv": 0.15,
                "ac": -0.6,
                "armor": 0.6,
                "luck": 1.0,
                "wis": 0.5,
                "int": 0.5,
                "cha": 0.3,
                "mana": 0.05,
                "other": 0.2,
            },
            "weapon_score_formula": "avg_damage + damroll + hitroll / 2",
            "id_affect_pattern": _cval("ID_AFFECT", {}).get("pattern"),
        },
    )

    favor_ranks = _cval("FAVOR_RANKS", [])
    add(
        "cb_ast_deity_favor_ranks_and_costs",
        domain="deity_favor",
        subject="deity favor ranks and supplication costs",
        predicate="favor_scale_and_alignment_rules",
        knowledge_origin="cartobot_tested",
        source_file="cartobot/dodbot.py",
        source_lines=f"{_cline('FAVOR_RANKS', 'L175-177')}",
        source_text=(
            f"Complete 17-tier DoD favor rank ladder FAVOR_RANKS ({' < '.join(favor_ranks)}) spanning -2500..+2500 (~300/step, ignored=0). "
            "Observed costs: supplicate recall/corpse ~450 favor, deity switch `devote none` + `devote <new>` costs ~1000 favor plus blindness curse. "
            "Recommended band: favor_floor='honored', favor_target='loved'; pause braving/unsticking/sewer-only hunting while farming favor via easy kill+sacrifice. "
            "SMAUG rule: if player alignment differs by >650 from deity alignment, every favor event turns into -2 (~-4 per kill+sac under Tecklai for neutral Half-Troll); neutral deity Aer'isalia fits balanced play."
        ),
        effects={
            "favor_ranks": list(favor_ranks),
            "favor_range": [-2500, 2500],
            "step_approx": 300,
            "supplicate_cost_approx": 450,
            "switch_deity_cost_approx": 1000,
            "recommended_floor": "honored",
            "recommended_target": "loved",
            "deity_align_mismatch_threshold": 650,
            "deity_align_mismatch_penalty_per_event": -2,
        },
    )

    combat_skills = _cval("COMBAT_SKILLS", [])
    practice_order = _cval("PRACTICE_ORDER", [])
    add(
        "cb_ast_skills_and_training_mechanics",
        domain="skill",
        subject="combat skills training cap and pummel vs kick",
        predicate="skill_training_and_selection_rules",
        knowledge_origin="documented",
        source_file="cartobot/dodbot.py",
        source_lines=f"{_cline('COMBAT_SKILLS', 'L89-93')}, {_cline('Bot.handle_practice', 'L4610-4696')}",
        source_text=(
            f"Skill practice priority: wielded weapon's `Weapon type:` skill FIRST (0% gives -5 hitroll and never grows by use), then PRACTICE_ORDER={practice_order}. "
            "Trainer stops at ~17% (20% of warrior adept), remaining growth is by use. Refresh `practice` every 30m. "
            "Round attack skill: from L30+, pummel deals flat min(level, 40) vs kick's 1..level; pick higher of skill_pct*expected_dmg with 33% pummel share while training. "
            "Frenzy gives +5% HP/MV, +3 STR, -1 DEX for level ticks (1200s ok / 120s fail cooldown). Climb >= 50% crosses pits."
        ),
        effects={
            "combat_skills": list(combat_skills),
            "practice_order": list(practice_order),
            "trainer_cap_pct_warrior": 17,
            "trainer_cap_adept_ratio": 0.20,
            "zero_skill_hitroll_penalty": -5,
            "pummel_min_level": 30,
            "pummel_max_dmg": 40,
            "pummel_training_share": 0.33,
            "frenzy_cooldown_ok_sec": 1200,
            "frenzy_cooldown_fail_sec": 120,
            "climb_safe_pct": 50,
        },
    )

    if include_legacy_source1_records:
        add(
            "cb_ast_smaug_alignment_pull_inferred",
            domain="combat_mechanic",
            subject="alignment pull estimator",
            predicate="victim_alignment_estimator",
            knowledge_origin="inferred",
            source_file="cartobot/dodbot.py",
            source_lines=_cline("Bot.victim_align", "L2014-2084"),
            source_text=(
                "Cartobot inferred SMAUG alignment formula: from pre-kill alignment B (<1000) and observed delta d, "
                "estimated victim alignment is B - 500 - 20*d (scaled by 1/4 when B < 350). Used by align_raise "
                "to avoid exceeding align_max=220 (soft target align_soft=150)."
            ),
            effects={
                "formula": "B - 500 - 20 * d",
                "low_align_threshold": 350,
                "low_align_scale": 0.25,
                "align_soft": 150,
                "align_max": 220,
            },
            is_ambiguous=True,
            ambiguity_reason="inferred_smaug_alignment_formula_requires_live_DoD_verification",
        )

    # ------------------------------------------------------------------
    # 6. Exact World Vnums, Shops, Prices, Transportation, Area Hazards & Mobs
    #    (extracted from dodbot.py & README.md)
    # ------------------------------------------------------------------
    world_facts: list[dict[str, Any]] = [
        {
            "key": "cb_world_home_isle_hubs",
            "domain": "world_area",
            "subject": "Myrlith Home Isle Hubs (#2 #1716 #1729 #1730 #1731 #1732)",
            "predicate": "named_hub_rooms_and_services",
            "origin": "cartobot_tested",
            "lines": "README L7230-7245",
            "text": (
                "Named home-isle hubs: #2 Limbo (escape: wake, stand, myrlith), #1716 Underground Hideout "
                "(Avatar of Hilorex healer, fountain water, conjures food for 1 cp via `say I need food`), "
                "#1729 Training Room (Oleidon trainer), #1730 Magical Room (recall_room landing), "
                "#1731 armour chest room (regear kit), #1732 Gurg blacksmith (`say I need a weapon`)."
            ),
            "effects": {
                "limbo_vnum": 2,
                "hilorex_vnum": 1716,
                "trainer_vnum": 1729,
                "recall_vnum": 1730,
                "chest_vnum": 1731,
                "gurg_vnum": 1732,
                "hilorex_food_cost_cp": 1,
            },
        },
        {
            "key": "cb_world_blackmoor_shops_and_services",
            "domain": "shop",
            "subject": "Blackmoor Shops Bank and Anchor (#16835 #16894 #16905 #16907 #16928 #16946 #17013 #17015)",
            "predicate": "named_shops_prices_and_vnums",
            "origin": "cartobot_tested",
            "lines": "README L7252-7400, L8125-8190",
            "text": (
                "Blackmoor (#16800-#17059) locations & prices: #16835 Stone Building (Breaker the Bouncer throws non-members west -> #1716; guard room-title mismatch), "
                "#16894 First Bank of Blackmoor (Dracos banker), #16905 Crobins First Defense (L24-L28 progressive armor, fullplate ~100-330 cp), "
                "#16907 weapon shop (L24 bastard sword), #16928 Blackmoor Fountain (MAINLAND_ANCHOR), #16946 light shop (torches/lanterns 1-3 cp), "
                "#17013 Mystic Scribe (scroll of identify 20 cp, scroll of return 23 cp, scroll of flying 16 cp), "
                "#17015 Brilath's Wondery (bag of holding 70 cp)."
            ),
            "effects": {
                "area_range": [16800, 17059],
                "shops": {
                    "16905": {"name": "Crobins First Defense", "items": {"fullplate": 100}},
                    "16907": {"name": "Blackmoor Weapon Shop", "items": {"bastard sword": 24}},
                    "16946": {"name": "Blackmoor Light Shop", "items": {"lantern_or_torch_cp": [1, 3]}},
                    "17013": {"name": "Mystic Scribe", "items": {"scroll of identify": 20, "scroll of return": 23, "scroll of flying": 16}},
                    "17015": {"name": "Brilath's Wondery", "items": {"bag of holding": 70}},
                },
                "fountain_vnum": 16928,
                "bank_vnum": 16894,
                "bouncer_vnum": 16835,
            },
        },
        {
            "key": "cb_world_mistwood_aaralae_knat_arravale_shops",
            "domain": "shop",
            "subject": "Mistwood Aaralae Knat and Arravale shops and banks",
            "predicate": "regional_shops_and_banks",
            "origin": "cartobot_tested",
            "lines": "README L7253-7390, L8261",
            "text": (
                "Regional DoD shops & banks: #14116 Aaralae Chateau light shop (1-3 cp); #90824 & #90825 Mistwood shops "
                "(elven longsword, chainmail, helm of valor, shield), #90830 Mistwood light shop (1-3 cp); "
                "#80059 Knat Depository (Laris the Banker, Knat Town #80000-#80061 is peaceful_areas); #21162 Arravale shop sells scrolls of return."
            ),
            "effects": {
                "light_shops": [16946, 14116, 90830],
                "mistwood_gear_shops": [90824, 90825],
                "knat_bank_vnum": 80059,
                "arravale_scroll_shop_vnum": 21162,
            },
        },
        {
            "key": "cb_world_ferries_and_portals",
            "domain": "transportation",
            "subject": "Myrlith-Blackmoor ferries and Erian airship portal",
            "predicate": "fares_duration_and_routing_rules",
            "origin": "cartobot_tested",
            "lines": "README L7283-7310",
            "text": (
                "Transportation routes: (1) Myrlith Pier (#2200/#2202/#2282): Drarec sails to Blackmoor for 50 cp (`give 50 cp drarec`); "
                "ship zone 'Maidens Voyage - Part 1' has peaceful crew (voyage_min_level ~16). "
                "(2) Blackmoor Pier: Umeaf sails back to Myrlith Isle for 1 ep (=50 cp). Crossing takes ~60-130s (up to 600s); send `look` to stir on 'The brow sentry wakes you' until 'We have docked.' "
                "(3) Erian's clearing `ENTER` portal boards the airship to Scotia (airdock #30080-#30087 open, school #30000-#30079 deadly)."
            ),
            "effects": {
                "drarec_vnum": 2282,
                "drarec_fare_cp": 50,
                "umeaf_fare_cp": 50,
                "ship_area": "Maidens Voyage - Part 1",
                "airship_portal_dest": "Scotia",
                "stir_cmd": "look",
            },
        },
        {
            "key": "cb_world_sewer_special_rooms",
            "domain": "world_area",
            "subject": "Rock Tunnel Sewers (#90629 #90666 #90691) and Knat Corridor",
            "predicate": "brave_area_and_special_rooms",
            "origin": "cartobot_tested",
            "lines": "README L7422-7425, L7977-7996",
            "text": (
                "Rock Tunnel Sewers (reachable from Knat south corridor #80000->#80001->#80008->#80013 down) is a brave_area (wraiths, lizardmen, rat ghosts, slimes). "
                "Special rooms: #90691 'The Beginning of The End' (one-way drop landing, no-recall), #90629 pit (climb skill or hidden scroll of flying; never use return scroll as flight), "
                "#90666 two-skeletons hazard. Avoid slimes (high flee rate), NEVER attack mischievous rats (coin theft while sleeping + sleep fever), and exit brave_areas via scroll of return below 50% HP."
            ),
            "effects": {
                "knat_sewer_corridor": [80000, 80001, 80008, 80013],
                "norecall_landing_vnum": 90691,
                "pit_vnum": 90629,
                "skeleton_hazard_vnum": 90666,
                "avoid_mobs": ["slime creature", "mischievous rat"],
                "brave_exit_hp_pct": 0.50,
            },
        },
        {
            "key": "cb_world_gear_drops_and_hunt_landmarks",
            "domain": "loot_and_gear",
            "subject": "Cartobot verified gear drop sources and notable rooms",
            "predicate": "named_mob_drops_and_rooms",
            "origin": "cartobot_tested",
            "lines": "README L7260-7265, L8179, dodbot.py",
            "text": (
                "Notable mob loot & special rooms: nomadic wanderers (#3915-#3920) drop Staff of the Wanderer (+25 mv, -10 ac); "
                "goblin chieftain (#2794) drops war axe; mysterious native (#2255) drops war spear; Gorstal drops iron helmet & black key (#1690 east Yigos); "
                "hobgoblin sergeants drop wooden buckler (shield) & dirty brown tunic (about body); orc sergeants drop ring mail; warleader drops scale; "
                "#5139 giant ants + 4 goblins + Ned Shankshaft crowd; #10552 Southern Plains little girl/boy with `older lady` (~90 dmg/rd defender) & harmless `traveling merchant`; "
                "#18000-#18071 lower High Magus Tower kitchen/servants/cook/clerk safe & 6-18k XP around L30; #16311 dark Upper Reaches; #16369 Apshai empty wall cave."
            ),
            "effects": {
                "staff_of_wanderer_vnums": [3915, 3920],
                "goblin_chieftain_vnum": 2794,
                "mysterious_native_vnum": 2255,
                "good_prey_room_vnum": 10552,
                "lower_magus_tower_safe_range": [18000, 18071],
            },
        },
    ]

    if include_legacy_source1_records:
        for wf in world_facts:
            add(
                wf["key"],
                domain=wf["domain"],
                subject=wf["subject"],
                predicate=wf["predicate"],
                knowledge_origin=wf["origin"],
                source_file="cartobot/README.md",
                source_lines=wf["lines"],
                source_text=wf["text"],
                effects=wf["effects"],
            )

    # Named avoid_ranges & lethal hazards from README / Cartobot config history
    avoid_hazards: list[tuple[str, str, int, int, int, str, str]] = [
        ("cb_hazard_scotia_paladin", "Scotia Paladin School", 30000, 30079, 45, "Grayknight attacks on sight with paladin students; deaths at L9/L13/L21/L29. Airdock #30080-#30087 stays open.", "README L7373, L8028"),
        ("cb_hazard_rat_burrows_tunnels", "Myrlith Rat Burrows (Bachla'naer)", 4552, 4565, 16, "Roaming rats of Bachla'naer chase across rooms (#4552/#4558/#4559/#4563); caused repeated flees & deaths.", "README L7356, L7376"),
        ("cb_hazard_rat_pack", "Myrlith Rat Burrows (The Pack / Kadishar)", 4566, 4569, 30, "Kadishar pack leader ambushes on sight; killed L18 and mauled L26.", "README L7378, L7970"),
        ("cb_hazard_rat_queen", "Myrlith Rat Burrows (Queen Triara)", 4577, 4587, 30, "Queen Triara spells force repeated ~38k XP flees through L21; closed to L30.", "README L7379, L7970"),
        ("cb_hazard_shadow_guardian", "Lost Civilization Shadow Guardian", 249, 249, 16, "Shadow guardian under Lost Civilization temple (#249); killed bot at L14, L20, L23 on reopen.", "README L7343, L7385"),
        ("cb_hazard_knat_town", "Town of Knat", 80000, 80061, 16, "Peaceful town; guards hunt bot if townsfolk attacked. 4-room south corridor (#80000,#80001,#80008,#80013) leads to sewers.", "README L7386"),
        ("cb_hazard_vanisias_vengeance", "Vanisias Vengeance (Blackmoor Pier Ship)", 9600, 9699, 32, "Crew aggro on sight, disarm, and burst 390->44 HP in 6s / killed from 434 HP at L33.", "README L7393, L8232"),
        ("cb_hazard_blackmoor_beggar", "Town of Blackmoor (Beggar)", 16800, 17059, 18, "Persistent memory beggar ('Alas, we meet again') hunts & mauls ~35 HP/rd.", "README L7396"),
        ("cb_hazard_fields_of_jihad", "Fields of the Jihad", 5629, 5660, 34, "Wandering shade deals ~283 dmg/round; #5656 'A Grassy Knoll' mimics Garden #5512; #5631 is no-recall.", "README L7400, L8030, L8161"),
        ("cb_hazard_draywin", "Misty Grove of Draywin", 7000, 7199, 32, "Pier kobold #7044 (~215 dmg/rd), covered bridge #7121, and gnoll fighter #7090 (249 dmg burst).", "README L7403, L7964"),
        ("cb_hazard_sanctuary_lake", "Sanctuary Lake Water Rooms", 9733, 9768, 999, "Deep water (#9742/#9743) drains 115 MV in 2 ticks -> drowning death; also drow pack #9768 & add room #9726.", "README L7405, L8147"),
        ("cb_hazard_orc_holdings", "Orc Holdings & Ogre Football & Smith", 3100, 3198, 35, "Ogre rock-hurlers (#3177-#3179, 150 dmg/pass), drunken smith (#3141 stun), curse/blind at #3168, large alignment swing.", "README L7419, L8081"),
        ("cb_hazard_valley_of_rose", "Valley of the Rose", 4968, 5082, 34, "Wandering Vampyr Lord deals ~227 dmg in one round (#4977).", "README L7425, L8030"),
        ("cb_hazard_perawindale", "Perawindale / Tamwich Camp", 14100, 14148, 33, "Tamwichian foot soldiers & knights attack on sight (#14104/#14107); unarmed corpse run killed bot.", "README L7427, L8029"),
        ("cb_hazard_magus_checkpoint", "High Magus Tower Checkpoint", 18072, 18094, 41, "Sentinels (#18074) aggro on sight, disarm, trip, blind & 1-round kill through L29.", "README L7431, L8028"),
        ("cb_hazard_old_citadel", "Old Citadel Ruins", 1197, 1299, 34, "Mek ('Intruder Alert!!') deals ~265 dmg in opening round.", "README L7434, L8030"),
        ("cb_hazard_becklineon_castle", "Becklineon Castle", 70100, 70199, 35, "Castle guards attack on sight, disarm, and 1-round kill from full HP.", "README L7436"),
        ("cb_hazard_tunnels_orborlon", "Tunnels under Orborlon (Cave Fisher)", 1000, 1011, 35, "Dark tunnels; cave fisher (#1001/#1006/#1008/#1050/#1051) forced flees at L25/L27/L30 and death.", "README L7998, L8085, L8104"),
        ("cb_hazard_crow_marsh", "Crow Marsh & Northwoods Boar", 21082, 21088, 31, "Shifting exit (#21087->#21084), no-recall, roaming crow caused 6 flees; adjacent #21071/#21072 bristle boar & #21010/#21012 Sarit no-recall.", "README L7421, L8013, L8181"),
    ]
    if include_legacy_source1_records:
        for hkey, hsubj, v_lo, v_hi, until_lvl, htext, hlines in avoid_hazards:
            add(
                hkey,
                domain="world_hazard",
                subject=hsubj,
                predicate="avoid_range_and_hazard_profile",
                knowledge_origin="cartobot_tested",
                source_file="cartobot/README.md",
                source_lines=hlines,
                source_text=f"{hsubj} (#{v_lo}-#{v_hi}, avoided through L{until_lvl}): {htext}",
                effects={
                    "vnum_min": v_lo,
                    "vnum_max": v_hi,
                    "avoid_until_level": until_lvl,
                    "recommended_avoid": True,
                    "effective_reopen_level": until_lvl + int(_cval("REOPEN_MARGIN", 2)),
                },
            )

    # Current source (3) facts replace the older source1 world/hazard claims.
    # These use fresh import keys and current source3 line references so the
    # historical claims remain inactive while current facts stay searchable.
    if not include_legacy_source1_records:
        add(
            "cb3_world_blackmoor_mystic_scribe_scrolls",
            domain="shop",
            subject="Blackmoor Mystic Scribe (#17013)",
            predicate="scroll_shop_inventory_and_prices",
            knowledge_origin="cartobot_tested",
            source_file="cartobot/README.md",
            source_lines="L133-140",
            source_text=(
                "The Mystic Scribe at #17013 sells scroll of identify for 20 cp, "
                "scroll of return for 23 cp, and scroll of flying for 16 cp."
            ),
            effects={
                "vnum": 17013,
                "vnum_min": 17013,
                "vnum_max": 17013,
                "shops": {"17013": {"name": "Mystic Scribe", "items": {
                    "scroll of identify": 20, "scroll of return": 23, "scroll of flying": 16
                }}},
            },
        )
        add(
            "cb3_world_hilorex_food_and_water",
            domain="service",
            subject="Avatar of Hilorex (#1716)",
            predicate="home_isle_food_water_and_healing",
            knowledge_origin="cartobot_tested",
            source_file="cartobot/README.md",
            source_lines="L440-442, L844",
            source_text=(
                "Hilorex at #1716 provides food for 1 cp, water, and healing; Cartobot "
                "uses this room to refill before travel and long hunts."
            ),
            effects={"vnum": 1716, "vnum_min": 1716, "vnum_max": 1716, "food_cost_cp": 1, "provides_water": True, "healer": True},
        )
        source3_hazards = [
            ("cb3_hazard_sanctuary_lake_water_rooms", "Sanctuary Lake water rooms", 9733, 9768, 999, 1001, "L375-376, L411-416", "Deep water in #9742/#9743 caused drowning; the water rooms are shut for good."),
            ("cb3_hazard_scotia_paladin_school", "Scotia Paladin School", 30000, 30079, 50, 53, "L1584", "The paladin school stays closed through L50 and reopens at L53; the separate airdock remains the travel destination."),
            ("cb3_hazard_fields_of_jihad", "Fields of the Jihad", 5629, 5660, 99, 101, "L1588", "The L93 shade in the Garden makes the Fields of the Jihad unsafe; the area is shut to L99."),
            ("cb3_hazard_garden_knoll_to_jihad", "Garden grassy knoll to the Fields of the Jihad", 5512, 5512, 99, 101, "L1251, L1588", "The winds-of-change knoll #5512 drops characters into the closed Fields of the Jihad and is shut with that range."),
            ("cb3_hazard_tunnel_shore_underground_lake", "Tunnel shore and underground lake", 1087, 1089, 99, 101, "L1588", "The shore and underground lake are a dead end with no mobs; a drowning death led to the range being shut to L99."),
            ("cb3_hazard_draywin", "Draywin / Misty Grove", 7000, 7199, 99, 101, "L373, L1303", "Draywin was reopened too early; its adjacent areas are now shut until L99 after repeated deaths."),
            ("cb3_hazard_becklineon_castle", "Becklineon Castle", 70100, 70199, 99, 101, "L406, L1303", "Becklineon Castle guards mauled Cartobot at L51; the castle is shut until L99."),
            ("cb3_hazard_old_citadel", "Old Citadel Ruins", 1197, 1299, 99, 101, "L404, L1303", "Old Citadel is one of the adjacent high-level areas now shut until L99."),
            ("cb3_hazard_valley_of_rose", "Valley of the Rose", 4968, 5082, 99, 101, "L395, L1303", "The Valley of the Rose is one of the adjacent high-level areas now shut until L99."),
            ("cb3_hazard_perawindale", "Perawindale and Tamwich camp", 14100, 14148, 99, 101, "L397, L1303", "Perawindale and the Tamwich camp are shut until L99 after repeated dangerous encounters."),
            ("cb3_hazard_high_magus_checkpoint", "High Magus Tower checkpoint", 18072, 18094, 99, 101, "L401, L1596", "The checkpoint sentinels disarm, blind, and can kill in one round; the tower range is shut to L99."),
            ("cb3_hazard_crow_marsh", "Crow Marsh shuffled no-recall rooms", 21082, 21088, 999, 1001, "L1151, L1259", "Crow Marsh is a shuffled maze with no-recall rooms; every reset changes its exits, so the range is shut for good."),
            ("cb3_hazard_sands_of_fire_before_l46", "Sands of Fire before L46", 6300, 6499, 45, 46, "L1578, L1612", "The Sands of Fire become viable at L46; aggressive trolls and lamia caused repeated flees before the hp and entry-gate fixes."),
            ("cb3_hazard_orc_holdings_until_l35", "Orc Holdings until L35", 3100, 3198, 35, 37, "L1051", "Orc Holdings was closed until L35 because its rooms paid no experience and included dangerous ogre and smith encounters."),
        ]
        for hkey, hsubj, v_lo, v_hi, until_lvl, reopen_lvl, hlines, htext in source3_hazards:
            add(
                hkey,
                domain="world_hazard",
                subject=hsubj,
                predicate="current_source3_avoid_range_and_hazard_profile",
                knowledge_origin="cartobot_tested",
                source_file="cartobot/README.md",
                source_lines=hlines,
                source_text=f"{hsubj} (#{v_lo}-#{v_hi}, avoid through L{until_lvl}): {htext}",
                effects={
                    "vnum_min": v_lo,
                    "vnum_max": v_hi,
                    "avoid_until_level": until_lvl,
                    "recommended_avoid": True,
                    "effective_reopen_level": reopen_lvl,
                    "source_generation": 3,
                },
            )
        add(
            "cb3_documented_flood_guard",
            domain="command_format",
            subject="server flood guard",
            predicate="repeat_command_throttle",
            knowledge_origin="documented",
            source_file="cartobot/README.md",
            source_lines="L1634-1637",
            source_text=(
                "The server warns 'PUT A LID ON IT' after the same command is repeated 10 times; "
                "Cartobot throttles identical commands to one every 5 seconds."
            ),
            effects={"repeat_trigger_count": 10, "repeat_delay_seconds": 5, "server_warning": "PUT A LID ON IT"},
        )
        add(
            "cb3_documented_victim_alignment_estimator",
            domain="combat_mechanic",
            subject="victim alignment estimator",
            predicate="median_alignment_estimate_from_kill_history",
            knowledge_origin="documented",
            source_file="cartobot/dodbot.py",
            source_lines=_cline("Bot.victim_align", "L2668-2683"),
            source_text=(
                "victim_align estimates a mob's alignment from recorded alignment-change events: "
                "median(at + divisor * change), using divisor 4 when |at| <= 350 and 20 otherwise; "
                "estimates clipped at +/-1000 are excluded."
            ),
            effects={
                "estimator": "median(at + divisor * change)",
                "divisor_when_abs_at_most_350": 4,
                "divisor_when_abs_at_greater_350": 20,
                "exclude_clipped_estimates_at_abs_1000": True,
            },
        )

    # ------------------------------------------------------------------
    # 7. All Named Operational Strategy & Exception Patches in README.md
    # ------------------------------------------------------------------
    patches = _extract_readme_patches(readme_src, section_start_line=readme_start)
    for idx, p in enumerate(patches, start=1):
        slug = re.sub(r"[^a-z0-9]+", "_", p["title"].lower()).strip("_")[:48]
        v_ranges = [[int(a), int(b)] for a, b in _VNUM_RANGE_RE.findall(p["body"])]
        add(
            f"cb_readme_patch_{idx:02d}_{slug}",
            domain="progression",
            subject=p["title"],
            predicate="cartobot_operational_rule_and_exception",
            knowledge_origin="cartobot_tested",
            source_file="cartobot/README.md",
            source_lines=f"L{p['start_line']}-{p['end_line']}",
            source_text=f"{p['title']} ({p['meta']}): {p['body']}",
            effects={
                "patch_title": p["title"],
                "patch_meta": p["meta"],
                "vnum_ranges": v_ranges,
            },
        )

    # Legacy source1 notes are retained only when explicitly importing that historical bundle.
    if include_legacy_source1_records:
        add(
            "cb_documented_flood_guard",
            domain="command_format",
            subject="server flood guard",
            predicate="command_repeat_throttle",
            knowledge_origin="documented",
            source_file="cartobot/README.md",
            source_lines="L8265-8269",
            source_text=(
                "DoD answers command flooding with 'PUT A LID ON IT'; sending the same command >=10 consecutive times requires throttling/lockout."
            ),
            effects={"repeat_trigger_count": 10, "server_warning": "PUT A LID ON IT"},
        )
        add(
            "cb_unverified_regional_bank_tax_and_crowmarsh_closure",
            domain="banking",
            subject="regional bank syntax and Crow Marsh L36 closure",
            predicate="unverified_or_proposed_rule",
            knowledge_origin="unverified",
            source_file="cartobot/README.md",
            source_lines="L8182-8183, dodbot.py L5806",
            source_text=(
                "Unverified / unconfirmed in Cartobot: exact regional bank deposit/withdraw fee percentages across towns, "
                "and a proposed Crow Marsh (#21082-#21088) L36 closure that remained pending user approval."
            ),
            effects={"requires_live_verification": True, "proposed_crow_marsh_until_level": 36},
            is_ambiguous=True,
            ambiguity_reason="unverified_regional_bank_fees_and_unconfirmed_crow_marsh_cap",
        )

    # ------------------------------------------------------------------
    # 8. 2026-12-17 Cartobot Source Delta (cartobot-src.zip / Areas / Combat / Movement)
    # ------------------------------------------------------------------
    bribe_links = _cval("BRIBE_LINKS", {})
    delta_2026_records: list[dict[str, Any]] = [
        {
            "key": "cb_2026_12_17_bribe_links_tredric_bareb",
            "domain": "transportation",
            "subject": "Tredric Bareb bribe link #17031 <-> #1931",
            "predicate": "bribe_gate_bypass",
            "origin": "cartobot_tested",
            "lines": _cline("BRIBE_LINKS", "cartobot-src.zip"),
            "text": (
                "Cartobot BRIBE_LINKS passage rule: Tredric / Bareb links Blackmoor South Gate (#17031) "
                "<-> Eastern Meadow/Myrlith approach (#1931) via coin bribe when carrying fare coins."
            ),
            "effects": {
                "bribe_links": bribe_links if isinstance(bribe_links, dict) else {"17031_1931": ["Tredric", "Bareb"]},
                "vnum_pair": [17031, 1931],
                "npcs": ["Tredric", "Bareb"],
            },
        },
        {
            "key": "cb_2026_12_17_willowland_shadowwood_traps",
            "domain": "world_hazard",
            "subject": "Willowland and Shadow Wood (#10042-#10130)",
            "predicate": "traps_hazards_and_vahlkarian_camp",
            "origin": "cartobot_tested",
            "lines": "cartobot-src.zip (shadowwood.are / Willowland)",
            "text": (
                "Willowland / shadowwood.are (#10042-#10130) contains snare/pit traps, aggressive Vahlkarian camp defenders, "
                "and high-burst forest hazards requiring conservative avoid/level gating."
            ),
            "effects": {
                "vnum_min": 10042,
                "vnum_max": 10130,
                "vnum_ranges": [[10042, 10130]],
                "area": "Willowland",
                "zone_file": "shadowwood.are",
                "subhazards": ["traps", "Vahlkarian camp"],
                "recommended_avoid": True,
            },
        },
        {
            "key": "cb_2026_12_17_is_mob_line_exact_start",
            "domain": "parser_rule",
            "subject": "is_mob_line exact start matching",
            "predicate": "mob_line_false_positive_filter",
            "origin": "cartobot_tested",
            "lines": _cline("is_mob_line", "cartobot-src.zip"),
            "text": (
                "Mob presence detection `is_mob_line()` uses exact line-start matching (or leading aura prefix) "
                "against known mob strings so player names, tells, and room prose substrings never trigger false targets."
            ),
            "effects": {"exact_start_match": True, "prevents_prose_false_targets": True},
        },
        {
            "key": "cb_2026_12_17_kill_cap_and_stay_pay_xp",
            "domain": "combat_mechanic",
            "subject": "mob kill queue CAPPED_KILLS ROTATE_NEAR HARD_CAP STAY_PAY_XP",
            "predicate": "xp_rotation_and_kill_cap_thresholds",
            "origin": "cartobot_tested",
            "lines": f"{_cline('CAPPED_KILLS', 'cartobot-src.zip')}",
            "text": (
                f"Cartobot kill-rotation thresholds: CAPPED_KILLS={int(_cval('CAPPED_KILLS', 9))}, "
                f"ROTATE_NEAR={int(_cval('ROTATE_NEAR', 5))}, HARD_CAP={int(_cval('HARD_CAP', 13))}, "
                f"and STAY_PAY_XP={int(_cval('STAY_PAY_XP', 30000))} XP minimum to stay in zone vs rotating targets."
            ),
            "effects": {
                "capped_kills": int(_cval("CAPPED_KILLS", 9)),
                "rotate_near": int(_cval("ROTATE_NEAR", 5)),
                "hard_cap": int(_cval("HARD_CAP", 13)),
                "stay_pay_xp": int(_cval("STAY_PAY_XP", 30000)),
            },
        },
        {
            "key": "cb_2026_12_17_crowd_flee_wet_room_one_round_hit",
            "domain": "combat_mechanic",
            "subject": "crowd flee HIT_BY_RE WET_ROOM and ONE_ROUND_HIT",
            "predicate": "multi_attacker_and_burst_safety",
            "origin": "cartobot_tested",
            "lines": _cline("HIT_BY_RE", "cartobot-src.zip"),
            "text": (
                "Multi-attacker combat guard `HIT_BY_RE` triggers early crowd flee at `crowd_flee_hp=0.8` (80% HP) "
                "when taking hits from multiple attackers; `ONE_ROUND_HIT` logs high opening-round bursts; "
                "`WET_ROOM` marks water/wet terrain hazards requiring swim/fly/move checks."
            ),
            "effects": {
                "crowd_flee_hp": float(_cval("CROWD_FLEE_HP", 0.8) if _cval("CROWD_FLEE_HP") is not None else 0.8),
                "hit_by_pattern": _cval("HIT_BY_RE", {}).get("pattern") if isinstance(_cval("HIT_BY_RE"), dict) else None,
                "wet_room_pattern": _cval("WET_ROOM", {}).get("pattern") if isinstance(_cval("WET_ROOM"), dict) else None,
                "one_round_hit_tracked": True,
            },
        },
        {
            "key": "cb_2026_12_17_burnable_light_step_away_and_shut_rest",
            "domain": "survival",
            "subject": "BURNABLE_LIGHT step_away and shut room rest guard",
            "predicate": "light_chase_and_rest_safety",
            "origin": "cartobot_tested",
            "lines": _cline("BURNABLE_LIGHT", "cartobot-src.zip"),
            "text": (
                "`BURNABLE_LIGHT` tracks timed burnable light sources separately from permanent glow items; "
                "`step_away` performs a 2-move retreat to shed chasing mobs/aggressors; "
                "never rest/sleep inside shut or locked rooms where doors block escape."
            ),
            "effects": {
                "burnable_light_tracked": True,
                "step_away_moves": 2,
                "no_rest_in_shut_rooms": True,
            },
        },
        {
            "key": "cb_ast_no_practice_and_practice_cap",
            "domain": "skill",
            "subject": "NO_PRACTICE and PRACTICE_CAP trainer cap",
            "predicate": "non_trainable_tongues_and_cap",
            "origin": "cartobot_tested",
            "lines": f"{_cline('NO_PRACTICE', 'L89')}, {_cline('PRACTICE_CAP', 'L200')}",
            "text": (
                f"Exclude racial/spoken tongues in NO_PRACTICE ({sorted(list(_cval('NO_PRACTICE') or ['common', 'elvish']))}) "
                f"from guildmaster practice loops; trainers cap practical teaching at PRACTICE_CAP={int(_cval('PRACTICE_CAP', 17))}% (adept * 0.2) — "
                "further skill gains come from combat/ability usage."
            ),
            "effects": {
                "no_practice": sorted(list(_cval("NO_PRACTICE") or [
                    "common", "drow", "dwarven", "elvish", "gith", "goblin", "halfling", "ogre", "orcish", "pixie"
                ])),
                "practice_cap": int(_cval("PRACTICE_CAP", 17)),
            },
        },
        {
            "key": "cb_ast_weapon_skill_bonus",
            "domain": "equipment_rule",
            "subject": "weapon_skill_bonusproficiency scoring",
            "predicate": "weapon_proficiency_damage_bonus",
            "origin": "cartobot_tested",
            "lines": _cline("weapon_skill_bonus", "L4419"),
            "text": (
                "SMAUG fight.c weapon_prof_bonus_check gives bonus = (learned - 50) // 10 "
                "(added to hitroll and bonus // 4 to damroll); weapon scoring adds bonus / 2 + bonus // 4."
            ),
            "effects": {
                "formula": "bonus=(learned-50)//10; score_add=bonus/2 + bonus//4",
            },
        },
        {
            "key": "cb_ast_buy_exact_and_food_rules",
            "domain": "command_format",
            "subject": "buy_exact FOOD_SPEND and FLOOR_FOOD",
            "predicate": "exact_quoted_buy_and_food_budget",
            "origin": "cartobot_tested",
            "lines": f"{_cline('FOOD_SPEND', 'L199')}, {_cline('FLOOR_FOOD', 'L368')}, {_cline('buy_exact', 'L4904')}",
            "text": (
                f"Use SMAUG single-quoted multi-word syntax (`buy 'potion cure poison'`) in buy_exact to avoid wrong-item keyword ambiguity; "
                f"limit routine food-stop spending to FOOD_SPEND={int(_cval('FOOD_SPEND', 12))} cp and ignore NPC/speech lines when matching FLOOR_FOOD."
            ),
            "effects": {
                "food_spend_cp": int(_cval("FOOD_SPEND", 12)),
                "buy_exact_quoted_syntax": True,
                "floor_food_npc_exclusion": True,
                "wet_room_no_sleep": True,
                "killtrack_size_formula": "max(2, min(25, (level + 3) * 25 // 100))",
            },
        },
        {
            "key": "cb_disk_wants_poison_light_fly",
            "domain": "supplies",
            "subject": "WANTS supply minimums and POISONED_RE cure triggers",
            "predicate": "poison_cure_lantern_and_fly_stocking",
            "origin": "cartobot_tested",
            "lines": f"{_cline('WANTS', 'L164-177')}, {_cline('POISONED_RE', 'L373')}",
            "text": (
                "Cartobot 8,545L WANTS requires 1 bag of holding, 4 scrolls of return, 3 scrolls of flying (for air approaches), "
                "3 scrolls of identify, 2 potions of cure poison (poison quarters HP regen and deals 6 dmg/tick; bought at #17025 for 16 cp), "
                "and 4 spare lanterns (#16946 for 3 cp). POISONED_RE matches 'You feel very sick' and standalone 'You shiver and suffer'."
            ),
            "effects": {
                "wants": list(_cval("WANTS") or [
                    ("bag of holding", "bag of holding", 1),
                    ("scroll of return", "scroll.*\\b(return|recall)\\b|\\b(return|recall)\\b.*scroll", 4),
                    ("scroll of flying", "scroll.*\\bfly", 3),
                    ("scroll of identify", "scroll.*\\bidentif", 3),
                    ("potion of cure poison", "potion of cure poison", 2),
                    ("lantern", "\\blantern\\b", 4),
                ]),
                "poisoned_pattern": _cval("POISONED_RE", {}).get("pattern") if isinstance(_cval("POISONED_RE"), dict) else "You feel very sick|You shiver and suffer",
            },
        },
        {
            "key": "cb_disk_hit_margin_and_killtrack_100",
            "domain": "combat_mechanic",
            "subject": "HIT_MARGIN burst guard and SMAUG killtrack // 100",
            "predicate": "one_round_burst_safety_and_distinct_killtrack",
            "origin": "cartobot_tested",
            "lines": f"{_cline('HIT_MARGIN', 'L341')}, {_cline('Bot.killtrack_size', 'L2382-2400')}",
            "text": (
                f"Hold off dangerous rooms/mobs until max HP >= HIT_MARGIN ({float(_cval('HIT_MARGIN', 2.5))}) * recorded opening-round burst. "
                "SMAUG pcdata->killed stores distinct mob kinds (each repeating up to 50) sized max(2, min(25, (level + 3) * 25 // 100)) "
                "with LEVEL_AVATAR=100 (e.g. L1=2, L40=10, L50=13, L57=15)."
            ),
            "effects": {
                "hit_margin": float(_cval("HIT_MARGIN", 2.5)),
                "killtrack_size_formula": "max(2, min(25, (level + 3) * 25 // 100))",
                "distinct_mob_ring": True,
            },
        },
        {
            "key": "cb_disk_warmup_and_combat_skills",
            "domain": "skill",
            "subject": "warmup pre-fight buff and COMBAT_SKILLS",
            "predicate": "warmup_cramps_cooldown_and_expiry",
            "origin": "cartobot_tested",
            "lines": f"{_cline('COMBAT_SKILLS', 'L79')}, L6264-6278",
            "text": (
                f"COMBAT_SKILLS ({list(_cval('COMBAT_SKILLS') or ['critical strike', 'pummel', 'frenzy', 'warmup'])}) include pre-fight `warmup` "
                "(+level HP, +1 DEX for level*10 ticks): 'rigorous warm-up' sets 4h cooldown cleared early on 'Your muscles have cooled down'; "
                "'cramps' retries in 60s; other failures retry in 600s."
            ),
            "effects": {
                "combat_skills": list(_cval("COMBAT_SKILLS") or ["critical strike", "pummel", "frenzy", "warmup"]),
                "warmup_success_cooldown_sec": 14400,
                "warmup_cramps_retry_sec": 60,
                "warmup_fail_retry_sec": 600,
            },
        },
        {
            "key": "cb_disk_align_barred_and_negative_hit_dam",
            "domain": "equipment_rule",
            "subject": "align_barred negative hitroll+damroll weapon guard and victim_align",
            "predicate": "alignment_zap_and_weapon_stat_safety",
            "origin": "cartobot_tested",
            "lines": f"{_cline('Bot.align_barred', 'L4635-4645')}, {_cline('Bot.weapon_wanted', 'L4647-4681')}, {_cline('Bot.victim_align', 'L2774-2833')}",
            "text": (
                "Skip hunting or equipping items whose anti-evil/anti-good/anti-neutral flags bar current alignment, and reject weapons whose "
                "hitroll + damroll < 0 in weapon_wanted/id_verdict when already armed. victim_align tracks good-mob kills that swing alignment downward."
            ),
            "effects": {
                "align_barred_check": True,
                "reject_negative_hit_dam_weapons": True,
                "victim_align_tracked": True,
            },
        },
        {
            "key": "cb_disk_worn_pay_stay_rotation",
            "domain": "progression",
            "subject": "WORN_PAY and WORN_MIN_CP mainland zone rotation",
            "predicate": "xp_decay_rotation_threshold",
            "origin": "cartobot_tested",
            "lines": f"{_cline('WORN_PAY', 'L287-288')}, {_cline('Bot.stay_worn', 'L2546-2551')}",
            "text": (
                f"Rotate off a mainland zone once weighted earners pay below WORN_PAY={float(_cval('WORN_PAY', 0.3))} of fresh XP worth, "
                f"requiring at least WORN_MIN_CP={int(_cval('WORN_MIN_CP', 120))} copper on hand or in bank for return travel and scrolls."
            ),
            "effects": {
                "worn_pay": float(_cval("WORN_PAY", 0.3)),
                "worn_min_cp": int(_cval("WORN_MIN_CP", 120)),
            },
        },
        {
            "key": "cb_ast_stomach_potion_cap",
            "domain": "combat_mechanic",
            "subject": "stomach fullness THIRST_CAP POTION_ROOM and combat potion refusal",
            "predicate": "potion_refusal_and_stomach_tracking",
            "origin": "cartobot_tested",
            "lines": (
                f"{_cline('THIRST_CAP', 'L338-345')}, "
                f"{_cline('Bot.stomach_scan', 'L2562-2620')}"
            ),
            "text": (
                f"misc.c do_quaff/do_drink refuses potions ('Your stomach cannot contain any more.') both in combat and out of combat "
                f"at THIRST_CAP={int(_cval('THIRST_CAP', 48))} thirst or 48 fullness. Fountains set thirst to 50 (stored 49) decaying at "
                f"1 pt/{int(_cval('THIRST_DECAY', 210))}s conservative; 'nearing its capacity' indicates >=44; 'You are full.' blocks potions for "
                f"FOOD_BLOCK={int(_cval('FOOD_BLOCK', 280))}s. Require POTION_ROOM={int(_cval('POTION_ROOM', 4))} headroom before potion-assisted rounds, "
                f"never decrement refused potions, and fall through immediately to flee/recovery."
            ),
            "effects": {
                "thirst_cap": int(_cval("THIRST_CAP", 48)),
                "thirst_decay_sec": int(_cval("THIRST_DECAY", 210)),
                "potion_room_min": int(_cval("POTION_ROOM", 4)),
                "food_block_sec": int(_cval("FOOD_BLOCK", 280)),
                "refuses_in_combat_and_ooc": True,
                "fountain_sets_thirst": 50,
            },
        },
        {
            "key": "cb_ast_gear_wear_and_numbered_repair",
            "domain": "equipment_rule",
            "subject": "damage_obj gear wear conditions and numbered multi-copy repair",
            "predicate": "durability_wear_and_numbered_repair",
            "origin": "cartobot_tested",
            "lines": (
                f"{_cline('REPAIR_COND', 'L325-330')}, "
                f"{_cline('Bot.repair_trip', 'L6768-6847')}"
            ),
            "text": (
                "DoD damage_obj can erode armor AC (-1 on >10 dmg hits, scrapped at 0). Repair conditions match REPAIR_COND "
                "(need of repair|badly worn|worthless|almost broken) with REPAIR_BAD severe gating (great need|dire need|badly worn|worthless|almost broken) "
                f"and REPAIR_GAP={int(_cval('REPAIR_GAP', 1200))}s (600s retry when still damaged). Blacksmith Orun (#16948) requires `remove <kw>` "
                "for ALL copies of dual-slot duplicates, `repair <kw>` / `repair 2.<kw>`, then `wear`/`wield`, ignoring ambient room chatter."
            ),
            "effects": {
                "repair_cond_pattern": _cval("REPAIR_COND", {}).get("pattern") if isinstance(_cval("REPAIR_COND"), dict) else "need of repair|badly worn|worthless|almost broken",
                "repair_bad_pattern": _cval("REPAIR_BAD", {}).get("pattern") if isinstance(_cval("REPAIR_BAD"), dict) else "great need|dire need|badly worn|worthless|almost broken",
                "repair_gap_sec": int(_cval("REPAIR_GAP", 1200)),
                "repair_retry_still_damaged_sec": 600,
                "blacksmith_vnum": 16948,
                "numbered_dual_copy_repair": True,
            },
        },
        {
            "key": "cb_ast_warmup_cramps_disambiguation",
            "domain": "skill",
            "subject": "warmup cramps Missvict active vs warm_off disambiguation",
            "predicate": "warmup_already_active_vs_fail",
            "origin": "cartobot_tested",
            "lines": f"{_cline('Bot.warm_up', 'L6636-6671')}",
            "text": (
                "skills.dat emits Missvict ('develop cramps in your side') both when warmup (~40m affect) is already active "
                "and when warmup fails (~5% at 95%). Track warm_off + warm_max HP: after 'Your muscles have cooled down' or when inactive, "
                "cramps retries in 60s; when warmup is already active, cramps waits 3600s to avoid 5s command-lag loops."
            ),
            "effects": {
                "active_cramps_cooldown_sec": 3600,
                "inactive_or_cooled_cramps_retry_sec": 60,
                "warmup_success_cooldown_sec": 14400,
                "tracks_warm_off_and_warm_max": True,
            },
        },
        {
            "key": "cb_ast_move_refusal_and_kill_answer",
            "domain": "navigation",
            "subject": "MOVE_REFUSAL not ready to go ambient fighting guard and scroll food guard",
            "predicate": "move_refusal_and_food_regex_safety",
            "origin": "cartobot_tested",
            "lines": f"{_cline('MOVE_REFUSAL', 'L68-78')}, {_cline('Bot.is_food', 'L6011-6034')}",
            "text": (
                "Treat 'not ready to go' ('You are not ready to go down that path.') as a level/range MOVE_REFUSAL without blocking exits on "
                "ambient room prose containing 'fighting' (e.g. 'Better leave the room before the fighting starts.'). Explicitly exclude "
                "\\bscroll\\b|\\bpotion\\b in food matching so 'scroll' never false-matches 'roll'."
            ),
            "effects": {
                "move_refusal_not_ready_to_go": True,
                "ignore_ambient_fighting_prose": True,
                "exclude_scroll_potion_from_food": True,
            },
        },
        {
            "key": "cb_world_daikomu_and_fillers_l80",
            "domain": "progression",
            "subject": "Ninja Leader #27509 Daikomu and 24-kind Shadow Wood / Kendermore / Temple of the Moon fillers",
            "predicate": "l62_to_l80_xp_rotation_and_taper",
            "origin": "cartobot_tested",
            "lines": f"README L1305-1405; dodbot.py {_cline('Bot.round_scale', 'L2810-2818')}",
            "text": (
                "Ninja Leader (#27509, L80, ~20.3k HP, sentinel/invis in Daikomu NO_MOB entrance #27517 west of Shadow Wood #6185) pays "
                "cap XP at L77 and tapers via fight.c xp_compute (`max(0, min(13, victim_level - player_level + 10)) / 13` in round_scale). "
                "Rotated with 24 filler kinds across Shadow Wood (#6157-#6185), Kendermore (#6108 west, L5-25), and Temple of the Moon (#6003 north, L32-40) "
                "to flush the L77-80 20-slot kill list (filler area-file survey candidates remain unverified until live kills)."
            ),
            "effects": {
                "ninja_leader_vnum": 27509,
                "ninja_room_vnum": 27517,
                "vnum_ranges": [[27509, 27517], [6003, 6185]],
                "round_scale_formula": "max(0, min(13, mob_level - player_level + 10)) / 13",
                "filler_kind_target": 24,
                "blacksmith_orun_vnum": 16948,
            },
        },
    ]
    if include_legacy_source1_records:
        for rec in delta_2026_records:
            add(
                rec["key"],
                domain=rec["domain"],
                subject=rec["subject"],
                predicate=rec["predicate"],
                knowledge_origin=rec["origin"],
                source_file="cartobot/dodbot.py",
                source_lines=rec["lines"],
                source_text=rec["text"],
                effects=rec["effects"],
            )

    if not include_legacy_source1_records:
        add(
            "cb3_world_area_avoid_ranges",
            domain="world_area",
            subject="Cartobot (3) documented area and VNUM avoidance ranges",
            predicate="level_gated_area_avoidance",
            knowledge_origin="cartobot_tested",
            source_file="cartobot/README.md",
            source_lines="L355-407",
            source_text=(
                "Cartobot (3) records explicit area closures by level: Lost Civilization temple shadow guardian (#249) through L16; "
                "Town of Knat (#80000-#80061) through L16; Vanisias Vengeance (#9600-#9699) through L25; Blackmoor (#16800-17059) "
                "through L18; Fields of the Jihad (#5629-5660) through L30; Misty Grove of Draywin (#7000-7199) through L25; "
                "Sanctuary Lake (#9733-9768) permanently; Orc Holdings (#3177-3179) through L25; Valley of the Rose (#4968-5082) "
                "through L25; Perawindale/Tamwich (#14100-14148) through L25; High Magus Tower checkpoint range (#18072-18094) "
                "through L28; Old Citadel Ruins (#1197-1299) through L30; Becklineon Castle (#70100-70199) through L35."
            ),
            effects={
                "avoid_ranges": [
                    {"area": "Lost Civilization temple shadow guardian", "vnum_min": 249, "vnum_max": 249, "avoid_until_level": 16},
                    {"area": "Town of Knat", "vnum_min": 80000, "vnum_max": 80061, "avoid_until_level": 16},
                    {"area": "Vanisias Vengeance", "vnum_min": 9600, "vnum_max": 9699, "avoid_until_level": 25},
                    {"area": "Town of Blackmoor", "vnum_min": 16800, "vnum_max": 17059, "avoid_until_level": 18},
                    {"area": "Fields of the Jihad", "vnum_min": 5629, "vnum_max": 5660, "avoid_until_level": 30},
                    {"area": "Misty Grove of Draywin", "vnum_min": 7000, "vnum_max": 7199, "avoid_until_level": 25},
                    {"area": "Sanctuary Lake", "vnum_min": 9733, "vnum_max": 9768, "permanent": True},
                    {"area": "Orc Holdings ogre football rooms", "vnum_min": 3177, "vnum_max": 3179, "avoid_until_level": 25},
                    {"area": "Valley of the Rose", "vnum_min": 4968, "vnum_max": 5082, "avoid_until_level": 25},
                    {"area": "Perawindale and Tamwich camp", "vnum_min": 14100, "vnum_max": 14148, "avoid_until_level": 25},
                    {"area": "High Magus Tower checkpoint range", "vnum_min": 18072, "vnum_max": 18094, "avoid_until_level": 28},
                    {"area": "Old Citadel Ruins", "vnum_min": 1197, "vnum_max": 1299, "avoid_until_level": 30},
                    {"area": "Becklineon Castle", "vnum_min": 70100, "vnum_max": 70199, "avoid_until_level": 35},
                ],
                "source3_readme_lines": [355, 407],
                "empirical_locally_verified": False,
            },
        )
        add(
            "cb3_transportation_voyage_rules",
            domain="transportation",
            subject="Cartobot (3) ferryman and ship voyage routes",
            predicate="voyage_fare_and_destination_rules",
            knowledge_origin="cartobot_tested",
            source_file="cartobot/README.md",
            source_lines="L253-270",
            source_text=(
                "Cartobot (3) waits until exploration is exhausted and the configured voyage minimum level is reached, pays a known ferryman "
                "(example: give 50 cp drarec for Blackmoor), explores the ship area, and sails only to unmapped areas or areas with reachable "
                "unexplored exits or permitted hunt areas. Umeaf's return passage to Myrlith Isle costs 1 electrum. Trips are rate-limited "
                "to one per 10 minutes per fare and take about one minute."
            ),
            effects={
                "example_blackmoor_fare_cp": 50,
                "myrlith_return_fare_ep": 1,
                "ship_area": "Maidens Voyage - Part 1",
                "voyage_min_level_default": 10,
                "ship_exploration_min_level": 16,
                "per_fare_cooldown_sec": 600,
                "approx_trip_duration_sec": 60,
                "destination_requires_unmapped_or_unexplored_or_permitted_hunt_area": True,
            },
        )
        add(
            "cb3_loot_and_gear_sources",
            domain="loot_and_gear",
            subject="Cartobot (3) item identification, shop stock, mob drops, and gear acquisition",
            predicate="item_source_and_equipment_lifecycle",
            knowledge_origin="cartobot_tested",
            source_file="cartobot/README.md",
            source_lines="L88-116, L160-180, L194-240, L287-299",
            source_text=(
                "Cartobot (3) item records distinguish shop stock and price, mob drops and drop rooms, and floor sightings. It identifies carried/worn "
                "items once, stores type/wear location/level/weight/value/damage/armor/stats, compares candidate gear to worn gear, and acquires upgrades "
                "from known drops, shops, or the home-isle chest/blacksmith. It retains bagged scrolls and protects food, potions, scrolls, and the bag "
                "when dropping excess inventory."
            ),
            effects={
                "item_sources": ["shop", "mob_drop", "floor"],
                "identify_carried_and_worn_items": True,
                "gear_sources": ["mob_drop", "shop", "home_isle_chest", "blacksmith"],
                "protected_inventory_kinds": ["food", "potions", "scrolls", "bag"],
                "source3_readme_lines": [88, 116, 160, 180, 194, 240, 287, 299],
                "empirical_locally_verified": False,
            },
        )

    return records


def import_cartobot_bundle(
    target: KnowledgeManager | BotDatabase,
    *,
    bundle_path: Optional[str | Path] = None,
    zip_path: Optional[str | Path] = None,
    zip_bytes: Optional[bytes] = None,
    observed_at_utc: Optional[float] = None,
) -> dict[str, Any]:
    """Parse the Cartobot source bundle or zip archive and idempotently import structured claims.

    Strictly preserves Cartobot provenance (`source_table='cartobot_source_bundle'`,
    `source_type='help'`/`'player'`, NEVER `'empirical'`, and `metadata['verified_locally']=False`).
    Source3-only imports deactivate obsolete legacy-source claims without deleting their provenance;
    empirical facts are never deactivated or overwritten.
    """
    if isinstance(target, KnowledgeManager):
        km = target
    elif isinstance(target, BotDatabase):
        km = KnowledgeManager(target)
    else:
        raise TypeError(f"Expected KnowledgeManager or BotDatabase, got {type(target).__name__}")

    source3_effective_hash: Optional[str] = None
    if zip_bytes is not None:
        bpath = Path(zip_path) if zip_path is not None else Path("cartobot-src.zip")
        bundle_hash = hashlib.sha256(zip_bytes).hexdigest()
        sections = parse_cartobot_zip_bytes(zip_bytes)
        bundle_text = "\n".join(s["content"] for s in sections.values())
    elif zip_path is not None and Path(zip_path).exists():
        bpath = Path(zip_path)
        raw_zip = bpath.read_bytes()
        bundle_hash = hashlib.sha256(raw_zip).hexdigest()
        sections = parse_cartobot_zip_bytes(raw_zip)
        bundle_text = "\n".join(s["content"] for s in sections.values())
    else:
        bpath = resolve_cartobot_bundle_path(bundle_path)
        if not bpath.exists():
            raise FileNotFoundError(f"Cartobot source bundle not found: {bpath}")
        if bpath.name == SOURCE3_MANIFEST_NAME:
            verified = _verified_cartobot_3_sources(bpath.parent.parent)
            if verified is None:
                raise ValueError("Cartobot (3) extracted-source manifest failed verification")
            manifest_path, manifest, sections = verified
            bundle_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            source3_effective_hash = _cartobot_3_manifest_bundle_hash(manifest_path, manifest, sections)
            bundle_text = "\n".join(s["content"] for s in sections.values())
        elif bpath.suffix.lower() == ".zip":
            raw_zip = bpath.read_bytes()
            bundle_hash = hashlib.sha256(raw_zip).hexdigest()
            sections = parse_cartobot_zip_bytes(raw_zip)
            bundle_text = "\n".join(s["content"] for s in sections.values())
        else:
            bundle_text = bpath.read_text(encoding="utf-8", errors="replace")
            bundle_hash = hashlib.sha256(bundle_text.encode("utf-8", errors="replace")).hexdigest()
            sections = split_bundle_sections(bundle_text)

    disk_supplements: list[str] = []
    if zip_bytes is None and zip_path is None:
        if bundle_path is None or (bpath.exists() and bpath.resolve() == DEFAULT_CARTOBOT_BUNDLE_PATH.resolve()):
            disk_supplements = supplement_sections_from_disk_cartobot(sections)

    if source3_effective_hash is not None:
        effective_source_hash = source3_effective_hash
    else:
        effective_parts = [f"bundle:{bundle_hash}"]
        root_dir = Path(__file__).resolve().parent.parent
        for rel in disk_supplements:
            df = root_dir / rel
            if df.exists():
                effective_parts.append(f"{rel}:{hashlib.sha256(df.read_bytes()).hexdigest()}")
        effective_source_hash = hashlib.sha256("|".join(effective_parts).encode("utf-8")).hexdigest()
    c3_status = cartobot_3_source_status()
    if zip_bytes is None and bpath.name == "cartobot-src (3).zip":
        c3_status = {
            "cartobot_3_present": True,
            "cartobot_3_path": str(bpath),
            "cartobot_3_status": "present",
            "fallback_sources": c3_status["fallback_sources"],
        }

    source3_active = bpath.name in (SOURCE3_MANIFEST_NAME, "cartobot-src (3).zip")
    records = _build_extracted_records(
        bundle_text,
        sections,
        include_legacy_source1_records=not source3_active,
    )

    now_f = km._now_epoch(observed_at_utc)
    if now_f is None:
        now_f = time.time()
    prev_ledger = km.db.get_kv("cartobot_bundle_import_ledger")
    prior_hash = prev_ledger.get("bundle_hash") if isinstance(prev_ledger, dict) else None
    existing_cb_by_import_key: dict[str, list[dict[str, Any]]] = {}
    for row in km.db.conn.execute(
        "SELECT id, claim_key, metadata_json FROM knowledge_claims WHERE active = 1 AND source_table = 'cartobot_source_bundle'"
    ).fetchall():
        try:
            rmeta = json.loads(row["metadata_json"] or "{}")
        except Exception:
            rmeta = {}
        ikey = str(rmeta.get("import_key") or "").strip()
        if ikey:
            existing_cb_by_import_key.setdefault(ikey, []).append(
                {"id": int(row["id"]), "claim_key": str(row["claim_key"])}
            )

    created = 0
    unchanged = 0
    superseded = 0
    deactivated_missing_from_source3 = 0
    claim_ids: list[int] = []
    by_category: dict[str, int] = {}
    by_origin: dict[str, int] = {}
    by_import_key: dict[str, int] = {}

    for rec in records:
        origin = rec["knowledge_origin"]
        clean_subj = rec["subject"]
        norm_subj = normalize_subject(clean_subj)
        clean_dom = rec["domain"].lower()
        clean_pred = rec["predicate"].lower()
        norm_cond, scalar = normalize_conditions(rec.get("conditions"))
        src_text = rec["source_text"]
        src_type = "help" if origin == "documented" else "player"
        is_amb = bool(rec.get("is_ambiguous", origin in ("inferred", "unverified")))
        amb_reason = rec.get("ambiguity_reason")
        if is_amb and not amb_reason:
            amb_reason = f"cartobot_{origin}_pending_local_verification"

        ckey, slot, asig = build_claim_identity(
            domain=clean_dom,
            subject=clean_subj,
            predicate=clean_pred,
            claim_summary=src_text,
            conditions=norm_cond,
            effects=rec.get("effects") or {},
            restrictions=rec.get("restrictions") or {},
            applicable_min_level=scalar["applicable_min_level"],
            applicable_max_level=scalar["applicable_max_level"],
        )

        claim = km.db.upsert_knowledge_claim(
            claim_key=ckey,
            conflict_slot_key=slot,
            assertion_sig=asig,
            domain=clean_dom,
            subject=clean_subj,
            norm_subject=norm_subj,
            predicate=clean_pred,
            claim_summary=src_text,
            source_type=src_type,
            source_table="cartobot_source_bundle",
            source_topic=f"cartobot:{origin}",
            source_entity=clean_subj,
            source_text=src_text,
            source_text_hash=sha256_text(src_text),
            source_doc_hash=(effective_source_hash if source3_effective_hash is not None else bundle_hash),
            parser_version=CARTOBOT_IMPORTER_VERSION,
            applicable_class=scalar["applicable_class"],
            applicable_race=scalar["applicable_race"],
            applicable_alignment=scalar["applicable_alignment"],
            applicable_min_level=scalar["applicable_min_level"],
            applicable_max_level=scalar["applicable_max_level"],
            applicable_context=scalar["applicable_context"],
            conditions=norm_cond,
            prerequisites=rec.get("prerequisites") or [],
            costs=rec.get("costs") or {},
            effects=rec.get("effects") or {},
            restrictions=rec.get("restrictions") or {},
            is_ambiguous=is_amb,
            ambiguity_reason=amb_reason,
            metadata={
                "import_key": rec["import_key"],
                "importer_version": CARTOBOT_IMPORTER_VERSION,
                "bundle_path": str(bpath.name),
                "bundle_hash": bundle_hash,
                "effective_source_hash": effective_source_hash,
                "cartobot_source_file": rec["source_file"],
                "source_lines": rec["source_lines"],
                "knowledge_origin": origin,
                "category": clean_dom,
                "verified_locally": False,
            },
            observed_at_utc=now_f,
            supersede_same_topic_revisions=False,
        )
        cid = int(claim["id"])
        # If an updated bundle revision changed this import_key's claim_key, supersede older bundle-only rows
        for prev_row in existing_cb_by_import_key.get(str(rec["import_key"]), []):
            if prev_row["id"] != cid and prev_row["claim_key"] != ckey:
                km.db.conn.execute(
                    "UPDATE knowledge_claims SET active = 0, verification_status = 'superseded', superseded_by_claim_id = ? "
                    "WHERE id = ? AND active = 1 AND source_table = 'cartobot_source_bundle' AND source_type != 'empirical'",
                    (cid, int(prev_row["id"])),
                )
                superseded += 1
        if claim.get("action") == "created":
            created += 1
            km._link_conflicts_for_claim(claim, observed_at_utc=now_f)
        else:
            unchanged += 1
        claim_ids.append(cid)
        by_category[clean_dom] = by_category.get(clean_dom, 0) + 1
        by_origin[origin] = by_origin.get(origin, 0) + 1
        by_import_key[rec["import_key"]] = cid
    if source3_active:
        current_import_keys = set(by_import_key)
        for import_key, prev_rows in existing_cb_by_import_key.items():
            if import_key in current_import_keys:
                continue
            for prev_row in prev_rows:
                cur = km.db.conn.execute(
                    "UPDATE knowledge_claims SET active = 0, verification_status = 'superseded' "
                    "WHERE id = ? AND active = 1 AND source_table = 'cartobot_source_bundle' "
                    "AND source_type != 'empirical'",
                    (int(prev_row["id"]),),
                )
                if cur.rowcount > 0:
                    deactivated_missing_from_source3 += int(cur.rowcount)
    if superseded > 0 or deactivated_missing_from_source3 > 0:
        km.db.conn.commit()

    ledger = {
        "importer_version": CARTOBOT_IMPORTER_VERSION,
        "bundle_path": str(bpath),
        "bundle_name": bpath.name,
        "bundle_hash": bundle_hash,
        "effective_source_hash": effective_source_hash,
        "cartobot_3_present": bool(c3_status["cartobot_3_present"]),
        "cartobot_3_status": c3_status["cartobot_3_status"],
        "cartobot_3_path": c3_status["cartobot_3_path"],
        "active_source3_import": source3_active,
        "fallback_sources": c3_status["fallback_sources"],
        "previous_bundle_hash": prior_hash if prior_hash and prior_hash != bundle_hash else None,
        "imported_at_utc": now_f,
        "embedded_files": {
            k: {
                "start_line": v["start_line"],
                "end_line": v["end_line"],
                "line_count": v["line_count"],
                "sha256": v["sha256"],
            }
            for k, v in sections.items()
        },
        "excluded_scaffolding": [dict(x) for x in EXCLUDED_SCAFFOLDING_FILES],
        "records_extracted": len(records),
        "claims_created_last_run": created,
        "claims_unchanged_last_run": unchanged,
        "claims_superseded_last_run": superseded,
        "claims_deactivated_missing_from_source3_last_run": deactivated_missing_from_source3,
        "disk_supplements": disk_supplements,
        "by_category": dict(sorted(by_category.items())),
        "by_origin": dict(sorted(by_origin.items())),
    }
    km.db.set_kv("cartobot_bundle_import_ledger", ledger)

    return {
        "importer_version": CARTOBOT_IMPORTER_VERSION,
        "bundle_path": str(bpath),
        "bundle_hash": bundle_hash,
        "effective_source_hash": effective_source_hash,
        "cartobot_3_present": bool(c3_status["cartobot_3_present"]),
        "cartobot_3_status": c3_status["cartobot_3_status"],
        "active_source3_import": source3_active,
        "fallback_sources": c3_status["fallback_sources"],
        "previous_bundle_hash": prior_hash if prior_hash and prior_hash != bundle_hash else None,
        "disk_supplements": disk_supplements,
        "records_extracted": len(records),
        "claims_created": created,
        "claims_unchanged": unchanged,
        "claims_superseded": superseded,
        "claims_deactivated_missing_from_source3": deactivated_missing_from_source3,
        "claim_ids": claim_ids,
        "by_category": dict(sorted(by_category.items())),
        "by_origin": dict(sorted(by_origin.items())),
        "by_import_key": by_import_key,
        "excluded_scaffolding": [dict(x) for x in EXCLUDED_SCAFFOLDING_FILES],
    }


def query_imported_cartobot_knowledge(
    target: KnowledgeManager | BotDatabase,
    *,
    category: Optional[str] = None,
    origin: Optional[str] = None,
    vnum: Optional[int] = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Query active Cartobot-imported claims with optional category, provenance origin, or vnum filter."""
    db = target.db if isinstance(target, KnowledgeManager) else target
    claims = db.query_knowledge_claims(
        domain=category.strip().lower() if category else None,
        include_inactive=False,
        include_evidence=False,
        limit=max(1, int(limit)),
    )
    out: list[dict[str, Any]] = []
    want_origin = origin.strip().lower() if origin else None
    for c in claims:
        if c.get("source_table") != "cartobot_source_bundle":
            continue
        meta = c.get("metadata") or {}
        if want_origin and str(meta.get("knowledge_origin") or "").lower() != want_origin:
            continue
        if vnum is not None:
            eff = c.get("effects") or {}
            v_lo = eff.get("vnum_min")
            v_hi = eff.get("vnum_max")
            in_range = v_lo is not None and v_hi is not None and int(v_lo) <= int(vnum) <= int(v_hi)
            in_any_ranges = any(
                isinstance(r, (list, tuple)) and len(r) == 2 and int(r[0]) <= int(vnum) <= int(r[1])
                for r in (eff.get("vnum_ranges") or [])
            )
            in_text = f"#{int(vnum)}" in str(c.get("source_text") or "")
            if not (in_range or in_any_ranges or in_text):
                continue
        out.append(c)
    return out


def get_cartobot_avoid_advisory_for_vnum(
    target: KnowledgeManager | BotDatabase,
    vnum: int,
    *,
    player_level: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Return unverified Cartobot hazard/avoid-range advisories matching `vnum` (plus REOPEN_MARGIN)."""
    hazards = query_imported_cartobot_knowledge(target, category="world_hazard", vnum=vnum, limit=200)
    advisories: list[dict[str, Any]] = []
    for c in hazards:
        eff = c.get("effects") or {}
        until_lvl = eff.get("avoid_until_level")
        eff_reopen = eff.get("effective_reopen_level") or (int(until_lvl) + 2 if until_lvl is not None else None)
        advisory_active = (
            player_level is None
            or eff_reopen is None
            or int(player_level) < int(eff_reopen)
        )
        advisories.append(
            {
                "subject": c["subject"],
                "vnum_min": eff.get("vnum_min"),
                "vnum_max": eff.get("vnum_max"),
                "avoid_until_level": until_lvl,
                "effective_reopen_level": eff_reopen,
                "advisory_active": advisory_active,
                "verified_locally": False,
                "knowledge_origin": (c.get("metadata") or {}).get("knowledge_origin"),
                "source_text": c["source_text"],
            }
        )
    return advisories


def get_cartobot_import_summary(target: KnowledgeManager | BotDatabase) -> dict[str, Any]:
    """Return persisted DB summary of all Cartobot-imported knowledge (across restarts)."""
    db = target.db if isinstance(target, KnowledgeManager) else target
    rows = db.conn.execute(
        """
        SELECT domain, source_type, verification_status, is_ambiguous, metadata_json
        FROM knowledge_claims
        WHERE active = 1 AND source_table = 'cartobot_source_bundle'
        """
    ).fetchall()
    by_cat: dict[str, int] = {}
    by_origin: dict[str, int] = {}
    by_src_type: dict[str, int] = {}
    verified_locally_true = 0
    for r in rows:
        dom = str(r["domain"])
        by_cat[dom] = by_cat.get(dom, 0) + 1
        st = str(r["source_type"])
        by_src_type[st] = by_src_type.get(st, 0) + 1
        try:
            meta = json.loads(r["metadata_json"] or "{}")
        except Exception:
            meta = {}
        org = str(meta.get("knowledge_origin") or "unverified")
        by_origin[org] = by_origin.get(org, 0) + 1
        if meta.get("verified_locally"):
            verified_locally_true += 1
    ledger = db.get_kv("cartobot_bundle_import_ledger")
    return {
        "total_active_cartobot_claims": len(rows),
        "by_category": dict(sorted(by_cat.items())),
        "by_origin": dict(sorted(by_origin.items())),
        "by_source_type": dict(sorted(by_src_type.items())),
        "verified_locally_true_count": verified_locally_true,
        "ledger": ledger,
    }


from dod_bot_pkg.cartobot_web import (  # noqa: E402,F401
    CartobotSyncConfig,
    CartobotSyncManager,
    DEFAULT_CARTOBOT_BASE_URL,
    get_cartobot_area_intelligence,
    import_cartobot_web_snapshot,
    is_town_of_blackmoor,
    load_cartobot_web_cache,
    parse_cartobot_areas_html,
    parse_cartobot_dot_map,
    parse_cartobot_exits_text,
    parse_cartobot_index_html,
    parse_cartobot_items_html,
    parse_cartobot_mobs_html,
    parse_cartobot_vnums_html,
    reconcile_cartobot_with_local,
    sanitize_cartobot_room_flags,
)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Import Cartobot source bundle knowledge into dod_master.db.")
    ap.add_argument("--db", default="dod_master.db", help="Path to SQLite database")
    ap.add_argument("--bundle", default=None, help="Path to Cartobot source bundle text file")
    args = ap.parse_args()

    _db = BotDatabase(args.db)
    try:
        res = import_cartobot_bundle(_db, bundle_path=args.bundle)
        print(json.dumps(res, indent=2, sort_keys=True))
    finally:
        _db.close()
