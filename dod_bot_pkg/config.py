"""Configuration & secure local credentials loader (Python 3.10+ stdlib only).

Enforces Global Rule 6 & Part A.4:
- One character at a time.
- Character metadata lives in `dod_profiles.json` (NO passwords/secrets).
- Passwords live ONLY in `dod_local_credentials.json` (listed in `.gitignore`).
- Credentials are never written to logs, repr(), or SQLite.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, Mapping, Optional

logger = logging.getLogger("dod_config")

QUEST_PRIORITY_MIN_LEVEL = 80
VALID_CONNECTION_MODES: frozenset[str] = frozenset({"mudlet"})

KNOWN_CLASSES: tuple[str, ...] = (
    "Mage",
    "Cleric",
    "Thief",
    "Warrior",
    "Vampire",
    "Druid",
    "Ranger",
    "Augurer",
    "Paladin",
    "Assassin",
    "Demon",
    "Angel",
    "Psionicist",
)

# Classes permanently disallowed as remort / dualclass second-class selections
INELIGIBLE_REMORT_CLASSES: frozenset[str] = frozenset({"angel", "demon"})

KNOWN_RACES: tuple[str, ...] = (
    "Human",
    "Dwarf",
    "Elf",
    "Halfling",
    "Pixie",
    "Half-Elf",
    "Half-Ogre",
    "Half-Orc",
    "Half-Troll",
    "Gith",
    "Sea-elf",
    "Drow",
    "Lizardmen",
    "Gnome",
    "Baatezu",
    "Tanarri",
    "Eladrin",
    "Aasimon",
)


class ConfigSecurityError(ValueError):
    """Raised when credentials are placed in dod_profiles.json or invalid config is loaded."""


@dataclass(frozen=True)
class BotConfig:
    host: str = "127.0.0.1"
    port: int = 4765
    bridge_token: str = ""
    mud_host: str = "tdod.org"
    mud_port: int = 4000
    connection_mode: str = "mudlet"
    env_file: Optional[str] = None
    db_path: str = "dod_master.db"
    profiles_path: str = "dod_profiles.json"
    credentials_path: str = "dod_local_credentials.json"
    quest_report_path: str = "docs/quest_report.txt"
    knowledge_report_path: str = "docs/knowledge_report.txt"
    blood_report_path: str = "docs/blood_report.txt"
    supplies_report_path: str = "docs/supplies_report.txt"
    bootstrap_report_path: str = "docs/bootstrap_report.txt"
    catalogue_report_path: str = "docs/catalogue_report.txt"
    mastery_report_path: str = "docs/mastery_report.txt"
    max_mortal_level: int = 100
    remort_auto_enabled: bool = False

    non_combat_min_delay: float = 0.8
    non_combat_max_delay: float = 2.5
    combat_delay: float = 0.0
    idle_keepalive_seconds: float = 240.0

    bp_safety_buffer: int = 15
    blood_low_pct: float = 0.40
    blood_target_pct: float = 0.80
    bp_refill_threshold_pct: float = 0.35
    bp_critical_flee_pct: float = 0.20
    quest_priority_min_level: int = QUEST_PRIORITY_MIN_LEVEL
    ankheg_min_level: int = 25
    ankheg_farm_min_level: int = 30
    ankheg_farm_min_level_default: int = 14
    ankheg_farm_max_level_default: int = 22
    ankheg_farm_min_heals: int = 5
    gorstal_min_level: int = 7
    yigos_min_level: int = 9
    smithy_request_cooldown_sec: float = 30.0
    min_item_stats_for_gear_logic: int = 10
    bootstrap_step_timeout_sec: float = 45.0

    catalogue_min_items_known: int = 40
    catalogue_mob_kill_target: int = 3
    catalogue_mob_coverage_pct: float = 0.80

    leave_keep_level: int = 12
    allow_guard_hunting: bool = False
    knat_gold_floor: int = 50
    knat_min_heal_stock: int = 5
    knat_report_path: str = "docs/knat_report.txt"
    knat_max_refused_attempts: int = 3

    supervisor_report_path: str = "docs/supervisor_report.txt"
    fixes_report_path: str = "docs/fixes_report.txt"
    live_log_path: str = "dod_bot_live.log"
    supervisor_report_interval_sec: float = 900.0
    recovery_hp_pct: float = 0.70
    recovery_res_pct: float = 0.30
    recovery_mv_pct: float = 0.25
    recovery_hysteresis_pct: float = 0.10
    recovery_no_gain_escalate_sec: float = 90.0
    recovery_max_duration_sec: float = 300.0
    progress_window_sec: float = 300.0
    stall_timeout_sec: float = 180.0
    task_blacklist_duration_sec: float = 600.0
    lesson_avoid_fail_threshold: int = 3
    lesson_avoid_duration_sec: float = 1800.0
    lesson_explore_alt_prob: float = 0.10
    fix_promote_successes: int = 2
    fix_demote_failures: int = 3

    cartobot_sync_enabled: bool = True
    # Optional additional pre-populated read-only knowledge sidecar. When unset, BotBrain
    # opens db_path through a second read-only connection and uses that complete
    # operational database as its default persistent knowledge corpus.
    persistent_knowledge_path: Optional[str] = None
    trusted_players: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CharacterProfile:
    profile_id: str
    name: str
    race: Optional[str] = None
    class_name: Optional[str] = None
    preferred_prompt_style: str = "bot"


class CharacterCredentials:
    """Credential container that redacts secrets from all string/repr/log representations."""

    def __init__(self, account_or_name: str, password: str) -> None:
        self.account_or_name = account_or_name
        self._password = password

    def get_password_for_login(self) -> str:
        """Return secret exclusively for immediate socket login transmission."""
        return self._password

    def __repr__(self) -> str:
        return f"CharacterCredentials(account_or_name={self.account_or_name!r}, password='***REDACTED***')"

    def __str__(self) -> str:
        return self.__repr__()


@dataclass
class ActiveCharacterSession:
    profile: CharacterProfile
    credentials: Optional[CharacterCredentials]
    trusted_players: frozenset[str]


def is_placeholder_profile(profile: Optional[CharacterProfile]) -> bool:
    """Return True when profile is missing or still points to ExampleChar placeholder."""
    if profile is None:
        return True
    name_low = str(profile.name or "").strip().lower()
    pid_low = str(profile.profile_id or "").strip().lower()
    return (not name_low) or name_low == "examplechar" or pid_low == "example_char"


def parse_env_file(env_path: str | Path) -> dict[str, str]:
    """Parse key=value pairs from a local .env file without logging secret values."""
    path = Path(env_path)
    if not path.exists() or not path.is_file():
        return {}
    parsed: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].strip()
        parsed[key] = val
    return parsed


def _merged_env(
    env_path: Optional[str | Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    merged: dict[str, str] = {}
    if env_path is not None:
        merged.update(parse_env_file(env_path))
    source_env = os.environ if env is None else env
    for k, v in source_env.items():
        if v is not None:
            merged[str(k)] = str(v)
    return merged


def resolve_bridge_config(
    config: Optional[BotConfig] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Resolve Mudlet bridge host, port, and auth token from config/.env/env (never logs token)."""
    cfg = config or BotConfig()
    default_env_path = (
        Path(cfg.env_file)
        if cfg.env_file
        else (Path(cfg.profiles_path).parent / ".env")
    )
    merged = _merged_env(default_env_path, env=env)
    bridge_host = str(merged.get("DOD_BRIDGE_HOST") or cfg.host or "127.0.0.1").strip() or "127.0.0.1"
    raw_port = str(merged.get("DOD_BRIDGE_PORT") or "").strip()
    bridge_port = int(cfg.port or 4765)
    if raw_port:
        try:
            cand_port = int(raw_port)
            if 1 <= cand_port <= 65535:
                bridge_port = cand_port
        except ValueError:
            pass
    bridge_token = str(merged.get("DOD_BRIDGE_TOKEN") or cfg.bridge_token or "").strip()
    return {
        "host": bridge_host,
        "port": bridge_port,
        "bridge_token": bridge_token,
        "auth_required": bool(bridge_token),
        "env_file": str(default_env_path),
    }


def resolve_mud_connection_config(
    config: Optional[BotConfig] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Resolve Mudlet operational connection config (Mudlet is the sole operational path)."""
    cfg = config or BotConfig()
    default_env_path = (
        Path(cfg.env_file)
        if cfg.env_file
        else (Path(cfg.profiles_path).parent / ".env")
    )
    merged = _merged_env(default_env_path, env=env)
    mud_host = str(merged.get("DOD_MUD_HOST") or cfg.mud_host or "tdod.org").strip() or "tdod.org"
    raw_port = str(merged.get("DOD_MUD_PORT") or "").strip()
    mud_port = int(cfg.mud_port or 4000)
    if raw_port:
        try:
            cand_port = int(raw_port)
            if 1 <= cand_port <= 65535:
                mud_port = cand_port
        except ValueError:
            pass
    raw_mode = str(merged.get("DOD_CONNECTION_MODE") or cfg.connection_mode or "mudlet").strip().lower()
    if raw_mode and raw_mode != "mudlet":
        logger.warning(
            "DOD_CONNECTION_MODE=%r ignored for operational bot runtime; Mudlet bridge is the sole operational connection.",
            raw_mode,
        )
    mode = "mudlet"
    return {
        "mud_host": mud_host,
        "mud_port": mud_port,
        "connection_mode": mode,
        "env_file": str(default_env_path),
    }


_WIN_DRIVE_OR_UNC_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
_DB_FILE_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})


def resolve_db_path(
    config: Optional[BotConfig] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    explicit_db_path: Optional[str | Path] = None,
) -> Path:
    """Resolve SQLite database path cleanly: explicit CLI/arg > DOD_DB_PATH (.env/env) > config.db_path."""
    if explicit_db_path is not None and str(explicit_db_path).strip():
        return Path(str(explicit_db_path).strip())
    cfg = config or BotConfig()
    default_env_path = (
        Path(cfg.env_file)
        if cfg.env_file
        else (Path(cfg.profiles_path).parent / ".env")
    )
    base_dir = (
        default_env_path.parent
        if default_env_path.parent and str(default_env_path.parent) not in ("", ".")
        else None
    )
    merged = _merged_env(default_env_path, env=env)
    env_db = str(merged.get("DOD_DB_PATH") or "").strip()
    if env_db:
        if os.name != "nt" and _WIN_DRIVE_OR_UNC_RE.match(env_db):
            win_leaf = PureWindowsPath(env_db).name.strip()
            if win_leaf and Path(win_leaf).suffix.lower() in _DB_FILE_SUFFIXES:
                return (base_dir / win_leaf) if base_dir is not None else Path(win_leaf)
            logger.warning(
                "Ignoring unmappable Windows directory DOD_DB_PATH=%r on POSIX; falling back to %r.",
                env_db,
                cfg.db_path or "dod_master.db",
            )
        else:
            cand = Path(env_db)
            if not cand.is_absolute() and base_dir is not None:
                cand = base_dir / cand
            if cand.is_dir():
                default_name = Path(cfg.db_path or "dod_master.db").name or "dod_master.db"
                return cand / default_name
            return cand
    fallback = Path(cfg.db_path or "dod_master.db")
    if not fallback.is_absolute() and base_dir is not None and (base_dir / fallback).is_file():
        return base_dir / fallback
    return fallback


def resolve_persistent_knowledge_path(
    config: Optional[BotConfig] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    explicit_path: Optional[str | Path] = None,
) -> Optional[Path]:
    """Resolve optional read-only archive DB: CLI > DOD_PERSISTENT_KNOWLEDGE_DB > config."""
    if explicit_path is not None and str(explicit_path).strip():
        return Path(str(explicit_path).strip()).expanduser()
    cfg = config or BotConfig()
    env_path = Path(cfg.env_file) if cfg.env_file else (Path(cfg.profiles_path).parent / ".env")
    base_dir = env_path.parent if str(env_path.parent) not in ("", ".") else None
    merged = _merged_env(env_path, env=env)
    configured = str(
        merged.get("DOD_PERSISTENT_KNOWLEDGE_DB")
        or cfg.persistent_knowledge_path
        or ""
    ).strip()
    if not configured:
        return None
    candidate = Path(configured).expanduser()
    if not candidate.is_absolute() and base_dir is not None:
        candidate = base_dir / candidate
    return candidate


def redact_secrets(text: str, secrets: list[str]) -> str:
    out = text
    for sec in secrets:
        if sec and len(sec) >= 2:
            out = out.replace(sec, "***REDACTED***")
    return out


_LOG_SECRET_KV_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key)\b(\s*[:=]?\s+)(\S+)"
)
_LOG_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def scrub_log_text(text: str, extra_secrets: Optional[list[str]] = None) -> str:
    """Scrub passwords/tokens/non-loopback IPv4 addresses from live logs and reports."""
    out = redact_secrets(str(text or ""), list(extra_secrets or []))
    out = _LOG_SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***REDACTED***", out)
    out = _LOG_IPV4_RE.sub(
        lambda m: m.group(0) if m.group(0) == "127.0.0.1" else "***IP***",
        out,
    )
    return out


def _atomic_write_json(
    path: Path,
    payload: Mapping[str, Any],
    *,
    mode: Optional[int] = None,
) -> None:
    """Atomically write JSON to disk with fsync and optional restrictive POSIX permissions."""
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2) + "\n"
    data = text.encode("utf-8")
    tmp_name = f".{path.name}.{os.getpid()}.{id(payload)}.tmp"
    tmp_path = path.parent / tmp_name
    open_mode = mode if mode is not None else 0o644
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, open_mode)
    try:
        view = memoryview(data)
        written = 0
        while written < len(data):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short_write_during_atomic_json_save")
            written += n
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.close(fd)
    if mode is not None:
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
    os.replace(tmp_path, path)
    if mode is not None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _resolve_credentials_path(
    profiles_path: str | Path,
    credentials_path: Optional[str | Path],
    pdata: Optional[Mapping[str, Any]] = None,
) -> Path:
    """Resolve credentials file path without doubling directory prefixes on relative paths."""
    p_path = Path(profiles_path)
    p_dir = p_path.parent
    has_p_dir = str(p_dir) not in ("", ".")
    if credentials_path is not None and str(credentials_path).strip():
        cand = Path(credentials_path)
        if cand.is_absolute():
            return cand
        # Relative path with explicit directory components (e.g. 'sub/creds.json') is relative to CWD;
        # a bare filename (e.g. 'dod_local_credentials.json') resolves alongside profiles_path when nested.
        if len(cand.parts) > 1 or not has_p_dir:
            return cand
        if cand.exists() and not (p_dir / cand).exists():
            return cand
        return p_dir / cand
    cred_rel = Path(str((pdata or {}).get("credentials_file") or "dod_local_credentials.json"))
    if cred_rel.is_absolute() or len(cred_rel.parts) > 1 or not has_p_dir:
        return cred_rel
    return p_dir / cred_rel


def _match_character_credentials(
    creds_map: Mapping[str, CharacterCredentials],
    *,
    profile_id: Optional[str],
    char_name: Optional[str],
) -> Optional[CharacterCredentials]:
    """Match credentials strictly to one character identity (case-insensitive key or account_or_name)."""
    pid_raw = str(profile_id or "").strip()
    name_raw = str(char_name or "").strip()
    if pid_raw and pid_raw in creds_map:
        return creds_map[pid_raw]
    pid_low = pid_raw.lower()
    name_low = name_raw.lower()
    if pid_low:
        for k, cred in creds_map.items():
            if str(k).strip().lower() == pid_low:
                return cred
    if name_low:
        for cred in creds_map.values():
            if str(cred.account_or_name or "").strip().lower() == name_low:
                return cred
        for k, cred in creds_map.items():
            if str(k).strip().lower() == name_low:
                return cred
    return None


def load_profiles(profiles_path: str | Path) -> dict[str, Any]:
    path = Path(profiles_path)
    if not path.exists():
        return {"active_character": None, "credentials_file": "dod_local_credentials.json", "trusted_players": [], "profiles": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    profiles = data.get("profiles", {})
    for pid, pdata in profiles.items():
        if isinstance(pdata, dict):
            for forbidden in ("password", "pass", "secret", "token"):
                if forbidden in pdata and pdata[forbidden]:
                    raise ConfigSecurityError(
                        f"Profile '{pid}' contains forbidden credential key '{forbidden}'. "
                        "Migrate secrets to gitignored dod_local_credentials.json."
                    )
    return data


def enforce_credentials_permissions(credentials_path: str | Path) -> Optional[str]:
    """Ensure an existing credentials file is restricted to owner read/write (0o600) on POSIX."""
    path = Path(credentials_path)
    if not path.exists() or not path.is_file():
        return None
    try:
        cur_mode = path.stat().st_mode & 0o777
        if (cur_mode & 0o077) != 0 or cur_mode != 0o600:
            os.chmod(path, 0o600)
            cur_mode = path.stat().st_mode & 0o777
        return oct(cur_mode)
    except OSError:
        return None


def load_local_credentials(
    credentials_path: str | Path,
) -> dict[str, CharacterCredentials]:
    path = Path(credentials_path)
    if not path.exists():
        logger.info("Local credentials file not found (%s); running without auto-login secrets.", path.name)
        return {}
    enforce_credentials_permissions(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to parse local credentials file (%s: %s).", path.name, type(exc).__name__)
        return {}
    if not isinstance(data, dict):
        logger.warning("Invalid JSON structure in local credentials file (%s); expected object.", path.name)
        return {}
    raw_chars = data.get("characters", {})
    if not isinstance(raw_chars, dict):
        return {}
    result: dict[str, CharacterCredentials] = {}
    for pid, entry in raw_chars.items():
        if not isinstance(entry, dict):
            continue
        acct = str(entry.get("account_or_name") or pid).strip() or str(pid)
        pw = str(entry.get("password") or "")
        if pw:
            result[str(pid)] = CharacterCredentials(account_or_name=acct, password=pw)
    logger.info("Loaded credentials metadata for %d character key(s) from local config.", len(result))
    return result


def load_active_character_session(
    profiles_path: str | Path = "dod_profiles.json",
    credentials_path: Optional[str | Path] = None,
    character_id: Optional[str] = None,
    *,
    env_path: Optional[str | Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[ActiveCharacterSession]:
    """Load exactly ONE active character profile + local/.env credentials."""
    pdata = load_profiles(profiles_path)
    profiles = pdata.get("profiles", {})

    resolved_env_path = Path(env_path) if env_path is not None else (Path(profiles_path).parent / ".env")
    merged_env = _merged_env(resolved_env_path, env=env)
    env_char = str(merged_env.get("DOD_CHAR_NAME") or "").strip()
    env_pw = str(merged_env.get("DOD_CHAR_PASSWORD") or "")
    env_r_char = str(merged_env.get("DOD_RESEARCH_CHAR_NAME") or "").strip()
    env_r_pw = str(merged_env.get("DOD_RESEARCH_CHAR_PASSWORD") or "")
    env_race = str(merged_env.get("DOD_CHAR_RACE") or "").strip() or None
    env_class = str(merged_env.get("DOD_CHAR_CLASS") or "").strip() or None
    env_prompt_style = str(merged_env.get("DOD_PROMPT_STYLE") or "").strip() or None
    env_trusted = frozenset(
        x.strip().lower() for x in str(merged_env.get("DOD_TRUSTED_PLAYERS") or "").split(",") if x.strip()
    )

    cred_file = _resolve_credentials_path(profiles_path, credentials_path, pdata)
    creds_map = load_local_credentials(cred_file)

    profile: Optional[CharacterProfile] = None
    selected_id: Optional[str] = None
    if profiles:
        req_id = character_id or pdata.get("active_character")
        if req_id == "active" and "active" not in profiles:
            req_id = pdata.get("active_character")
        if req_id and req_id in profiles:
            selected_id = req_id
        elif req_id:
            req_low = str(req_id).strip().lower()
            for pid_cand, raw_cand in profiles.items():
                if str(pid_cand).strip().lower() == req_low or (
                    isinstance(raw_cand, dict) and str(raw_cand.get("name") or "").strip().lower() == req_low
                ):
                    selected_id = str(pid_cand)
                    break
        if not selected_id or selected_id not in profiles:
            if len(profiles) == 1 and not req_id:
                selected_id = next(iter(profiles))
            else:
                raise ValueError(
                    f"Active character '{req_id}' not found; rule requires selecting one character at a time."
                )
        raw_prof = profiles[selected_id]
        profile = CharacterProfile(
            profile_id=selected_id,
            name=str(raw_prof.get("name", selected_id)),
            race=raw_prof.get("race"),
            class_name=raw_prof.get("class_name"),
            preferred_prompt_style=str(raw_prof.get("preferred_prompt_style", "bot")),
        )

    use_env_char = bool(
        env_char
        and env_char.lower() != "examplechar"
        and (profile is None or is_placeholder_profile(profile))
    )

    if use_env_char:
        env_pid = re.sub(r"[^a-z0-9_]+", "_", env_char.lower()).strip("_") or "env_char"
        profile = CharacterProfile(
            profile_id=env_pid,
            name=env_char,
            race=env_race,
            class_name=env_class,
            preferred_prompt_style=env_prompt_style or "bot",
        )
        creds = _match_character_credentials(creds_map, profile_id=env_pid, char_name=env_char)
        if env_pw:
            creds = CharacterCredentials(account_or_name=env_char, password=env_pw)
        trusted = frozenset(
            x.strip().lower() for x in pdata.get("trusted_players", []) if str(x).strip()
        ) | env_trusted
        return ActiveCharacterSession(profile=profile, credentials=creds, trusted_players=trusted)

    if profile is None:
        return None

    creds = _match_character_credentials(
        creds_map,
        profile_id=profile.profile_id,
        char_name=profile.name,
    )
    if creds is None and env_pw and not is_placeholder_profile(profile):
        if (not env_char) or (env_char.lower() == profile.name.strip().lower()):
            creds = CharacterCredentials(account_or_name=profile.name, password=env_pw)
    if creds is None and env_r_pw and not is_placeholder_profile(profile):
        if env_r_char and env_r_char.lower() == profile.name.strip().lower():
            creds = CharacterCredentials(account_or_name=profile.name, password=env_r_pw)
        elif (
            not env_r_char
            and pdata.get("research_character")
            and str(profile.profile_id).lower() == str(pdata.get("research_character")).lower()
            and str(profile.profile_id).lower() != str(pdata.get("active_character") or "").lower()
        ):
            creds = CharacterCredentials(account_or_name=profile.name, password=env_r_pw)

    trusted = frozenset(
        str(x).strip().lower() for x in pdata.get("trusted_players", []) if str(x).strip()
    ) | env_trusted
    return ActiveCharacterSession(profile=profile, credentials=creds, trusted_players=trusted)


def save_research_profile_and_credentials(
    profiles_path: str | Path = "dod_profiles.json",
    credentials_path: Optional[str | Path] = None,
    *,
    profile_id: str,
    char_name: str,
    race: Optional[str] = None,
    class_name: Optional[str] = None,
    preferred_prompt_style: str = "bot",
    password: Optional[str] = None,
    role: str = "dev_research",
    set_as_research_char: bool = True,
    preserve_active_character: bool = True,
) -> dict[str, Any]:
    """Atomically persist local credentials first (0o600), then dedicated research profile (no secrets)."""
    p_path = Path(profiles_path)
    if p_path.exists():
        pdata = load_profiles(p_path)
    else:
        pdata = {
            "active_character": None,
            "credentials_file": "dod_local_credentials.json",
            "trusted_players": [],
            "profiles": {},
        }

    profiles = dict(pdata.get("profiles") or {})
    pid = re.sub(r"[^a-z0-9_]+", "_", str(profile_id or char_name).strip().lower()).strip("_")
    if not pid:
        raise ValueError("Invalid research character profile_id")
    clean_name = str(char_name or "").strip()
    if not clean_name:
        raise ValueError("char_name is required")

    resolved_cred_path = _resolve_credentials_path(p_path, credentials_path, pdata)
    credentials_saved = False
    if password is not None:
        clean_pw = str(password).replace("\r", "").replace("\n", "")
        if not clean_pw:
            raise ValueError("Refusing to persist empty password for character credentials")
        if resolved_cred_path.exists():
            raw_existing = json.loads(resolved_cred_path.read_text(encoding="utf-8"))
            if not isinstance(raw_existing, dict):
                raise ValueError(f"Invalid JSON object in {resolved_cred_path}")
            cdata: dict[str, Any] = dict(raw_existing)
        else:
            cdata = {
                "_comment": "Local gitignored Dawn of Demise character credentials. Never commit real passwords.",
                "characters": {},
            }
        chars = dict(cdata.get("characters") or {})
        chars[pid] = {
            "account_or_name": clean_name,
            "password": clean_pw,
        }
        cdata["characters"] = chars
        _atomic_write_json(resolved_cred_path, cdata, mode=0o600)
        credentials_saved = True

    existing_entry = dict(profiles.get(pid) or {})
    prof_entry: dict[str, Any] = {
        "name": clean_name,
        "preferred_prompt_style": str(preferred_prompt_style or existing_entry.get("preferred_prompt_style") or "bot"),
        "role": str(role or "dev_research"),
    }
    if race:
        prof_entry["race"] = str(race)
    elif existing_entry.get("race"):
        prof_entry["race"] = existing_entry["race"]
    if class_name:
        prof_entry["class_name"] = str(class_name)
    elif existing_entry.get("class_name"):
        prof_entry["class_name"] = existing_entry["class_name"]

    for forbidden in ("password", "pass", "secret", "token"):
        prof_entry.pop(forbidden, None)

    profiles[pid] = prof_entry
    pdata["profiles"] = profiles
    if set_as_research_char:
        pdata["research_character"] = pid
    if not preserve_active_character or not pdata.get("active_character"):
        pdata["active_character"] = pid

    cred_rel = str(pdata.get("credentials_file") or "dod_local_credentials.json")
    if credentials_path is not None and resolved_cred_path.parent == p_path.parent:
        cred_rel = resolved_cred_path.name
    pdata["credentials_file"] = cred_rel

    _atomic_write_json(p_path, pdata)

    return {
        "profile_id": pid,
        "char_name": clean_name,
        "profiles_path": str(p_path),
        "credentials_path": str(resolved_cred_path),
        "credentials_saved": credentials_saved,
        "active_character": pdata.get("active_character"),
        "research_character": pdata.get("research_character"),
    }


def recover_character_credentials(
    profiles_path: str | Path = "dod_profiles.json",
    credentials_path: Optional[str | Path] = None,
    *,
    character_id: Optional[str] = "research",
    password: str,
    char_name: Optional[str] = None,
) -> dict[str, Any]:
    """Persist user-supplied credentials for an existing profile without altering other characters or server passwords."""
    clean_pw = str(password or "").replace("\r", "").replace("\n", "")
    if not clean_pw:
        raise ValueError("Explicit non-empty password is required for credential recovery.")

    p_path = Path(profiles_path)
    pdata = load_profiles(p_path)
    profiles = dict(pdata.get("profiles") or {})

    if character_id == "research":
        req = pdata.get("research_character")
    elif character_id == "active":
        req = pdata.get("active_character")
    else:
        req = character_id or pdata.get("research_character") or pdata.get("active_character")
    req_str = str(req or "").strip()
    selected_id: Optional[str] = None
    if req_str and req_str in profiles:
        selected_id = req_str
    elif req_str:
        req_low = req_str.lower()
        for pid_cand, prof_cand in profiles.items():
            if str(pid_cand).strip().lower() == req_low or (
                isinstance(prof_cand, dict) and str(prof_cand.get("name") or "").strip().lower() == req_low
            ):
                selected_id = str(pid_cand)
                break

    if not selected_id or selected_id not in profiles:
        raise ValueError(f"Character profile '{req_str}' not found in {p_path}.")

    raw_prof = dict(profiles[selected_id] or {})
    resolved_name = str(char_name or raw_prof.get("name") or selected_id).strip()
    if char_name and raw_prof.get("name") and resolved_name.lower() != str(raw_prof["name"]).strip().lower():
        raise ValueError(
            f"Character identity mismatch: requested '{resolved_name}', profile '{selected_id}' expects '{raw_prof['name']}'."
        )
    if is_placeholder_profile(CharacterProfile(profile_id=selected_id, name=resolved_name)):
        raise ValueError("Refusing to store credentials for placeholder ExampleChar profile.")

    resolved_cred_path = _resolve_credentials_path(p_path, credentials_path, pdata)
    if resolved_cred_path.exists():
        raw_existing = json.loads(resolved_cred_path.read_text(encoding="utf-8"))
        if not isinstance(raw_existing, dict):
            raise ValueError(f"Invalid JSON object in {resolved_cred_path}")
        cdata: dict[str, Any] = dict(raw_existing)
    else:
        cdata = {
            "_comment": "Local gitignored Dawn of Demise character credentials. Never commit real passwords.",
            "characters": {},
        }
    chars = dict(cdata.get("characters") or {})
    chars[selected_id] = {
        "account_or_name": resolved_name,
        "password": clean_pw,
    }
    cdata["characters"] = chars
    _atomic_write_json(resolved_cred_path, cdata, mode=0o600)

    loaded = load_local_credentials(resolved_cred_path)
    matched = _match_character_credentials(loaded, profile_id=selected_id, char_name=resolved_name)
    if matched is None or not matched.get_password_for_login():
        raise RuntimeError(f"Credential read-back verification failed for '{selected_id}'.")

    mode_str: Optional[str] = None
    try:
        mode_str = oct(resolved_cred_path.stat().st_mode & 0o777)
    except OSError:
        pass

    return {
        "profile_id": selected_id,
        "char_name": resolved_name,
        "profiles_path": str(p_path),
        "credentials_path": str(resolved_cred_path),
        "credentials_saved": True,
        "file_mode": mode_str,
        "active_character_preserved": pdata.get("active_character"),
        "research_character": pdata.get("research_character"),
    }


def load_research_character_session(
    profiles_path: str | Path = "dod_profiles.json",
    credentials_path: Optional[str | Path] = None,
    character_id: Optional[str] = None,
    *,
    env_path: Optional[str | Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[ActiveCharacterSession]:
    """Load the dedicated research character session strictly without silently substituting another character."""
    pdata = load_profiles(profiles_path)
    profiles = pdata.get("profiles", {}) or {}
    resolved_env_path = Path(env_path) if env_path is not None else (Path(profiles_path).parent / ".env")
    merged_env = _merged_env(resolved_env_path, env=env)
    trusted = frozenset(
        str(x).strip().lower() for x in pdata.get("trusted_players", []) if str(x).strip()
    ) | frozenset(
        x.strip().lower() for x in str(merged_env.get("DOD_TRUSTED_PLAYERS") or "").split(",") if x.strip()
    )

    cred_file = _resolve_credentials_path(profiles_path, credentials_path, pdata)
    creds_map = load_local_credentials(cred_file)

    selected_id = character_id or pdata.get("research_character")
    if selected_id:
        if selected_id not in profiles:
            req_low = str(selected_id).strip().lower()
            matched_pid = None
            for pid_cand, prof_cand in profiles.items():
                if str(pid_cand).strip().lower() == req_low or (
                    isinstance(prof_cand, dict) and str(prof_cand.get("name") or "").strip().lower() == req_low
                ):
                    matched_pid = str(pid_cand)
                    break
            if not matched_pid:
                return None
            selected_id = matched_pid
        raw_prof = profiles[selected_id]
        profile = CharacterProfile(
            profile_id=str(selected_id),
            name=str(raw_prof.get("name", selected_id)),
            race=raw_prof.get("race"),
            class_name=raw_prof.get("class_name"),
            preferred_prompt_style=str(raw_prof.get("preferred_prompt_style", "bot")),
        )
        creds = _match_character_credentials(
            creds_map,
            profile_id=profile.profile_id,
            char_name=profile.name,
        )
        env_r_char = str(merged_env.get("DOD_RESEARCH_CHAR_NAME") or "").strip()
        env_r_pw = str(merged_env.get("DOD_RESEARCH_CHAR_PASSWORD") or "")
        env_char = str(merged_env.get("DOD_CHAR_NAME") or "").strip()
        env_pw = str(merged_env.get("DOD_CHAR_PASSWORD") or "")
        if creds is None and env_r_pw and ((not env_r_char) or env_r_char.lower() == profile.name.strip().lower()):
            creds = CharacterCredentials(account_or_name=profile.name, password=env_r_pw)
        if creds is None and env_pw and env_char and env_char.lower() == profile.name.strip().lower():
            creds = CharacterCredentials(account_or_name=profile.name, password=env_pw)
        return ActiveCharacterSession(profile=profile, credentials=creds, trusted_players=trusted)

    env_r_char = str(merged_env.get("DOD_RESEARCH_CHAR_NAME") or "").strip()
    env_r_pw = str(merged_env.get("DOD_RESEARCH_CHAR_PASSWORD") or "")
    if env_r_char and env_r_char.lower() != "examplechar":
        pid = re.sub(r"[^a-z0-9_]+", "_", env_r_char.lower()).strip("_") or "research_char"
        profile = CharacterProfile(
            profile_id=pid,
            name=env_r_char,
            race=str(merged_env.get("DOD_RESEARCH_CHAR_RACE") or "").strip() or None,
            class_name=str(merged_env.get("DOD_RESEARCH_CHAR_CLASS") or "").strip() or None,
            preferred_prompt_style=str(merged_env.get("DOD_PROMPT_STYLE") or "").strip() or "bot",
        )
        creds = _match_character_credentials(creds_map, profile_id=pid, char_name=env_r_char)
        if env_r_pw:
            creds = CharacterCredentials(account_or_name=env_r_char, password=env_r_pw)
        return ActiveCharacterSession(profile=profile, credentials=creds, trusted_players=trusted)

    return None


def validate_startup_credentials(
    profiles_path: str | Path = "dod_profiles.json",
    credentials_path: Optional[str | Path] = None,
    *,
    env_path: Optional[str | Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Validate local credential storage, permissions, gitignore rules, and per-character readiness.
    Strictly secret-free: never includes passwords or raw env values."""
    p_path = Path(profiles_path)
    pdata = load_profiles(p_path)
    profiles = dict(pdata.get("profiles") or {})
    cred_path = _resolve_credentials_path(p_path, credentials_path, pdata)
    resolved_env_path = Path(env_path) if env_path is not None else (p_path.parent / ".env")

    cred_exists = cred_path.exists() and cred_path.is_file()
    mode_str = enforce_credentials_permissions(cred_path) if cred_exists else None
    creds_map = load_local_credentials(cred_path) if cred_exists else {}

    active_id = str(pdata.get("active_character") or "").strip() or None
    research_id = str(pdata.get("research_character") or "").strip() or None

    merged_env = _merged_env(resolved_env_path, env=env)
    env_r_char = str(merged_env.get("DOD_RESEARCH_CHAR_NAME") or "").strip().lower()
    env_r_pw_present = bool(merged_env.get("DOD_RESEARCH_CHAR_PASSWORD"))
    env_c_char = str(merged_env.get("DOD_CHAR_NAME") or "").strip().lower()
    env_c_pw_present = bool(merged_env.get("DOD_CHAR_PASSWORD"))

    characters: list[dict[str, Any]] = []
    missing_for: list[str] = []
    for pid, raw_prof in profiles.items():
        if not isinstance(raw_prof, dict):
            continue
        char_name = str(raw_prof.get("name") or pid).strip()
        prof_obj = CharacterProfile(
            profile_id=str(pid),
            name=char_name,
            race=raw_prof.get("race"),
            class_name=raw_prof.get("class_name"),
            preferred_prompt_style=str(raw_prof.get("preferred_prompt_style", "bot")),
        )
        matched = _match_character_credentials(creds_map, profile_id=str(pid), char_name=char_name)
        in_file = bool(matched and matched.get_password_for_login())
        in_env = False
        if not in_file and not is_placeholder_profile(prof_obj):
            if env_c_pw_present and (not env_c_char or env_c_char == char_name.lower()):
                if str(pid).lower() == str(active_id or "").lower() or env_c_char == char_name.lower():
                    in_env = True
            if (
                env_r_pw_present
                and str(pid).lower() == str(research_id or "").lower()
                and ((not env_r_char) or env_r_char == char_name.lower())
            ):
                in_env = True
        has_creds = in_file or in_env
        is_active = bool(active_id and str(pid).lower() == active_id.lower())
        is_research = bool(research_id and str(pid).lower() == research_id.lower())
        if not has_creds and (is_active or is_research) and not is_placeholder_profile(prof_obj):
            missing_for.append(str(pid))
        characters.append(
            {
                "profile_id": str(pid),
                "name": char_name,
                "role": raw_prof.get("role") or ("active" if is_active else "profile"),
                "race": raw_prof.get("race"),
                "class_name": raw_prof.get("class_name"),
                "is_active_character": is_active,
                "is_research_character": is_research,
                "has_credentials": has_creds,
                "credential_source": "local_file" if in_file else ("env" if in_env else "missing"),
            }
        )

    gitignore_ok = False
    for gi_cand in (p_path.parent / ".gitignore", Path(".gitignore")):
        if gi_cand.exists():
            try:
                gi_txt = gi_cand.read_text(encoding="utf-8", errors="replace")
                if "dod_local_credentials.json" in gi_txt:
                    gitignore_ok = True
                    break
            except OSError:
                pass

    return {
        "profiles_path": str(p_path),
        "credentials_path": str(cred_path),
        "credentials_file_exists": cred_exists,
        "file_mode": mode_str,
        "permissions_ok": (mode_str == "0o600") if cred_exists else False,
        "gitignore_excludes_credentials": gitignore_ok,
        "active_character": active_id,
        "research_character": research_id,
        "missing_credentials_for": missing_for,
        "all_required_ready": bool((active_id or research_id) and not missing_for),
        "characters": characters,
    }


def switch_active_character_profile(
    profiles_path: str | Path,
    character_id: str,
) -> dict[str, Any]:
    """Atomically switch active_character in dod_profiles.json to a validated existing non-placeholder profile."""
    p_path = Path(profiles_path)
    if not p_path.exists():
        raise FileNotFoundError(f"Profiles file not found: {p_path}")
    pdata = load_profiles(p_path)
    profiles = dict(pdata.get("profiles") or {})
    req = str(character_id or "").strip()
    if not req:
        raise ValueError("character_id is required")

    matched_pid: Optional[str] = None
    if req in profiles:
        matched_pid = req
    else:
        req_low = req.lower()
        for pid, raw_prof in profiles.items():
            if str(pid).strip().lower() == req_low or (
                isinstance(raw_prof, dict) and str(raw_prof.get("name") or "").strip().lower() == req_low
            ):
                matched_pid = str(pid)
                break
    if not matched_pid or not isinstance(profiles.get(matched_pid), dict):
        raise ValueError(f"Unknown character profile '{character_id}'")

    raw_prof = profiles[matched_pid]
    prof_obj = CharacterProfile(
        profile_id=matched_pid,
        name=str(raw_prof.get("name") or matched_pid).strip(),
        race=raw_prof.get("race"),
        class_name=raw_prof.get("class_name"),
        preferred_prompt_style=str(raw_prof.get("preferred_prompt_style", "bot")),
    )
    if is_placeholder_profile(prof_obj):
        raise ValueError(f"Refusing to select placeholder profile '{matched_pid}'")

    previous = pdata.get("active_character")
    updated = dict(pdata)
    updated["active_character"] = matched_pid
    _atomic_write_json(p_path, updated, mode=0o644)
    return {
        "ok": True,
        "previous_active_character": previous,
        "active_character": matched_pid,
        "char_name": prof_obj.name,
        "profiles_path": str(p_path),
    }

