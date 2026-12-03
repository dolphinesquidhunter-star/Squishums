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
from pathlib import Path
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


def load_local_credentials(
    credentials_path: str | Path,
) -> dict[str, CharacterCredentials]:
    path = Path(credentials_path)
    if not path.exists():
        logger.info("Local credentials file not found (%s); running without auto-login secrets.", path.name)
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    raw_chars = data.get("characters", {})
    result: dict[str, CharacterCredentials] = {}
    for pid, entry in raw_chars.items():
        if not isinstance(entry, dict):
            continue
        acct = str(entry.get("account_or_name") or pid)
        pw = str(entry.get("password") or "")
        if pw:
            result[pid] = CharacterCredentials(account_or_name=acct, password=pw)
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
    env_race = str(merged_env.get("DOD_CHAR_RACE") or "").strip() or None
    env_class = str(merged_env.get("DOD_CHAR_CLASS") or "").strip() or None
    env_prompt_style = str(merged_env.get("DOD_PROMPT_STYLE") or "").strip() or None
    env_trusted = frozenset(
        x.strip().lower() for x in str(merged_env.get("DOD_TRUSTED_PLAYERS") or "").split(",") if x.strip()
    )

    cred_file = credentials_path or pdata.get("credentials_file") or "dod_local_credentials.json"
    if not Path(cred_file).is_absolute():
        cred_file = str(Path(profiles_path).parent / cred_file)
    creds_map = load_local_credentials(cred_file)

    profile: Optional[CharacterProfile] = None
    selected_id: Optional[str] = None
    if profiles:
        selected_id = character_id or pdata.get("active_character")
        if not selected_id or selected_id not in profiles:
            if len(profiles) == 1:
                selected_id = next(iter(profiles))
            else:
                raise ValueError(
                    f"Active character '{selected_id}' not found; rule requires selecting one character at a time."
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
        creds = creds_map.get(env_pid)
        if creds is None:
            for c in creds_map.values():
                if c.account_or_name.strip().lower() == env_char.lower():
                    creds = c
                    break
        if env_pw:
            creds = CharacterCredentials(account_or_name=env_char, password=env_pw)
        trusted = frozenset(
            x.strip().lower() for x in pdata.get("trusted_players", []) if str(x).strip()
        ) | env_trusted
        return ActiveCharacterSession(profile=profile, credentials=creds, trusted_players=trusted)

    if profile is None:
        return None

    creds = creds_map.get(profile.profile_id)
    if creds is None:
        for c in creds_map.values():
            if c.account_or_name.strip().lower() == profile.name.strip().lower():
                creds = c
                break
    if creds is None and env_pw and not is_placeholder_profile(profile):
        if (not env_char) or (env_char.lower() == profile.name.strip().lower()):
            creds = CharacterCredentials(account_or_name=profile.name, password=env_pw)

    trusted = frozenset(
        str(x).strip().lower() for x in pdata.get("trusted_players", []) if str(x).strip()
    ) | env_trusted
    return ActiveCharacterSession(profile=profile, credentials=creds, trusted_players=trusted)
