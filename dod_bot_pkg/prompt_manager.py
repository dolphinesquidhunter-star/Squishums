"""Prompt & Config Manager for Dawn of Demise (Python 3.10+ stdlib only).

Enforces Part A.3 & Global Rule 2:
- Sends NO config options (-pager, +prompt, +autoexit, +telnetga, etc.)
  until `help config` has been read and the exact options are confirmed.
- Captures and persists the player's original `prompt` and `fprompt` strings
  in SQLite BEFORE making any prompt modifications.
- Supports `#botrestoreprompt` control action from Mudlet to restore the
  exact saved `prompt` and `fprompt` strings.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.parser import strip_ansi

BOT_STANDARD_PROMPT = "[BOT|%h/%Hhp %m/%Mm %b/%Bbp %v/%Vmv %a %x/%X %d Room:%R] >"
BOT_COMBAT_FPROMPT = "<BOTF|%h/%Hhp %m/%Mm %b/%Bbp %v/%Vmv %a %x/%X %d Room:%R Opp:%c>"
BOT_MORTAL_PROMPT = "[BOT|%h/%Hhp %m/%Mm %b/%Bbp %v/%Vmv %a %x/%X %d] >"
BOT_MORTAL_FPROMPT = "<BOTF|%h/%Hhp %m/%Mm %b/%Bbp %v/%Vmv %a %x/%X %d Opp:%c>"
PROMPT_TOKEN_RE = re.compile(r"(%[A-Za-z])")

PROMPT_DISPLAY_RE = re.compile(
    r"^(?:Current\s+(?:fighting\s+)?(?:f)?prompt(?:\s+string)?(?:\s+(?:is(?:\s+currently)?|currently))?(?:\s+set(?:\s+to)?)?|"
    r"Your\s+(?:current\s+)?(?:fighting\s+)?(?:f)?prompt(?:\s+string)?(?:\s+(?:is(?:\s+currently)?|currently))?(?:\s+set(?:\s+to)?)?|"
    r"F?Prompt(?:\s+string)?(?:\s+(?:is(?:\s+currently)?|currently))?(?:\s+set(?:\s+to)?)?)\s*:\s*(.+)$",
    re.IGNORECASE,
)
PROMPT_MULTI_LINE_HEADER_RE = re.compile(
    r"^(?:Your\s+(?:current\s+)?(?:fighting\s+)?(?:f)?prompt(?:\s+string)?(?:\s+(?:is(?:\s+currently)?|currently))?(?:\s+set(?:\s+to)?)?|"
    r"Current\s+(?:fighting\s+)?(?:f)?prompt(?:\s+string)?(?:\s+(?:is(?:\s+currently)?|currently))?(?:\s+set(?:\s+to)?)?)\s*:\s*$",
    re.IGNORECASE,
)
PROMPT_UNSET_RE = re.compile(
    r"^(?:You\s+(?:do\s+not|don't)\s+have\s+a\s+(?:fighting\s+)?(?:f)?prompt(?:\s+set)?|"
    r"You\s+have\s+no\s+(?:fighting\s+)?(?:f)?prompt(?:\s+set)?|"
    r"No\s+(?:fighting\s+)?(?:f)?prompt(?:\s+is)?\s+(?:currently\s+)?set|"
    r"(?:Current\s+)?(?:fighting\s+)?(?:f)?prompt\s+(?:is\s+)?(?:currently\s+)?(?:not\s+set|unset|none|default)|"
    r"\(?\s*(?:default(?:\s+prompt)?|none|unset|not\s+set)\s*\)?)[.!]?$",
    re.IGNORECASE,
)
PROMPT_HELP_TIP_RE = re.compile(
    r"^Type\s+['\"]?help\s+prompt['\"]?\s+for\s+information",
    re.IGNORECASE,
)


@dataclass
class PromptRestoreResult:
    restored: bool
    prompt_restored: Optional[str] = None
    fprompt_restored: Optional[str] = None
    reason: Optional[str] = None


class PromptManager:
    """Manages verified config options, original prompt capture, and #botrestoreprompt."""

    REQUIRED_CONFIG_FLAGS: tuple[str, ...] = ("-pager", "+prompt", "+autoexit", "+telnetga")

    def __init__(self, db: BotDatabase, gate: CommandGate) -> None:
        self.db = db
        self.gate = gate

    # ------------------------------------------------------------------
    # Config option verification against `help config`
    # ------------------------------------------------------------------
    def get_help_config_text(self) -> Optional[str]:
        body = self.db.get_help_topic_body("config")
        if body:
            return body
        cap = self.db.get_command_capture("help config")
        if cap:
            return cap["plain_text"]
        return None

    def get_confirmed_config_options(self) -> set[str]:
        cached = self.db.get_kv("confirmed_config_options")
        if isinstance(cached, list) and cached:
            return {str(x).lower() for x in cached}
        help_text = self.get_help_config_text()
        if not help_text:
            return set()
        return self._extract_options_from_help(help_text)

    def _extract_options_from_help(self, help_text: str) -> set[str]:
        """Extract option keywords actually documented in `help config`."""
        plain = strip_ansi(help_text)
        confirmed: set[str] = set()
        for line in plain.splitlines():
            s = line.strip()
            if not s:
                continue
            # Match +/-option mentions or bulleted/spaced option names in help config
            for m in re.finditer(r"(?:^|\s)[+-]?([a-z][a-z0-9_]{1,20})\b", s, re.IGNORECASE):
                tok = m.group(1).lower()
                if tok in {"pager", "prompt", "autoexit", "telnetga", "telntga", "autosac", "autoloot", "autogold", "autoassist", "brief", "compact", "ansi", "color", "fprompt", "blank", "combine"}:
                    confirmed.add(tok)
        self.db.set_kv("confirmed_config_options", sorted(confirmed))
        return confirmed

    async def load_and_verify_config_help(self) -> set[str]:
        """Read `help config` via CommandGate if not yet captured, and persist confirmed options."""
        existing = self.get_help_config_text()
        if existing:
            return self._extract_options_from_help(existing)

        res = await self.gate.send("help config", cooldown_key="prompt_mgr:help_config")
        if res.outcome != "ok" or not res.lines:
            raise FailedActionError("failed_action: could not read 'help config'")

        raw_ansi = "\n".join(res.lines)
        plain = "\n".join(strip_ansi(l) for l in res.lines)
        self.db.save_command_capture("help config", raw_ansi, plain)
        self.db.upsert_help_topic(
            primary_keyword="config",
            min_level=0,
            aliases=["config"],
            keywords_raw="config",
            body_raw_ansi=raw_ansi,
            body_plain=plain,
        )
        return self._extract_options_from_help(plain)

    @staticmethod
    def _parse_flag_name(flag_expr: str) -> str:
        tok = flag_expr.strip().lower()
        if tok.startswith("config "):
            tok = tok.split(None, 1)[1].strip()
        return tok.lstrip("+-")

    def is_config_option_confirmed(self, flag_expr: str) -> bool:
        """True ONLY if `help config` has been read and documents this option."""
        help_text = self.get_help_config_text()
        if not help_text:
            return False
        base = self._parse_flag_name(flag_expr)
        if not base:
            return False
        confirmed = self.get_confirmed_config_options()
        return base in confirmed

    async def apply_config_option(self, flag_expr: str) -> bool:
        """Send `config <flag>` ONLY after `help config` confirms the option exists."""
        help_text = self.get_help_config_text()
        if not help_text:
            raise FailedActionError(
                f"failed_action: blocked config option '{flag_expr}' — help config has not been read yet"
            )

        base = self._parse_flag_name(flag_expr)
        if not self.is_config_option_confirmed(flag_expr):
            self.db.log_unknown_line(
                raw_ansi=flag_expr,
                plain_text=f"unconfirmed_config_option:{flag_expr}",
                context_mode="prompt_manager",
            )
            raise FailedActionError(
                f"failed_action: config option '{base}' not confirmed in help config"
            )

        clean_flag = flag_expr.strip()
        cmd = clean_flag if clean_flag.lower().startswith("config ") else f"config {clean_flag}"
        res = await self.gate.send(cmd, cooldown_key=f"config:{base}")
        if res.outcome != "ok":
            raise FailedActionError(f"failed_action: '{cmd}' failed ({res.failure_reason})")
        return True

    async def apply_verified_bot_config(
        self, desired_flags: Optional[tuple[str, ...]] = None
    ) -> list[str]:
        """Read `help config`, verify options, and apply only confirmed flags."""
        confirmed = await self.load_and_verify_config_help()
        flags = desired_flags or self.REQUIRED_CONFIG_FLAGS
        applied: list[str] = []
        for flag in flags:
            eff_flag = flag
            if desired_flags is None and flag.lower() == "+telnetga" and "telnetga" not in confirmed and "telntga" in confirmed:
                eff_flag = "+telntga"
            if self.is_config_option_confirmed(eff_flag):
                try:
                    await self.apply_config_option(eff_flag)
                    applied.append(eff_flag)
                except FailedActionError as exc:
                    # Do not abort remaining config / prompt setup if optional telnetga alias is rejected
                    if desired_flags is None and self._parse_flag_name(eff_flag) in ("telnetga", "telntga"):
                        continue
                    raise exc
        return applied

    # ------------------------------------------------------------------
    # Original prompt & fprompt preservation + restoration
    # ------------------------------------------------------------------
    @staticmethod
    def _strip_prompt_quotes(val: str) -> str:
        val = val.strip()
        if (val.startswith("'") and val.endswith("'")) or (
            val.startswith('"') and val.endswith('"')
        ):
            return val[1:-1]
        return val

    @classmethod
    def _extract_prompt_value(cls, lines: list[str]) -> Optional[str]:
        cleaned = [strip_ansi(raw).strip() for raw in lines if strip_ansi(raw).strip()]
        for idx, clean in enumerate(cleaned):
            if PROMPT_HELP_TIP_RE.match(clean):
                continue
            m = PROMPT_DISPLAY_RE.match(clean)
            if m:
                val = cls._strip_prompt_quotes(m.group(1))
                if PROMPT_UNSET_RE.match(val):
                    return "(default prompt)"
                return val
            if PROMPT_MULTI_LINE_HEADER_RE.match(clean):
                for nxt in cleaned[idx + 1 :]:
                    if PROMPT_HELP_TIP_RE.match(nxt):
                        continue
                    val = cls._strip_prompt_quotes(nxt)
                    if PROMPT_UNSET_RE.match(val):
                        return "(default prompt)"
                    return val
                return "(default prompt)"
            if PROMPT_UNSET_RE.match(clean):
                return "(default prompt)"
        # Fallback: single non-empty non-tip line returned by `prompt` / `fprompt`
        non_empty = [
            c
            for c in cleaned
            if not PROMPT_HELP_TIP_RE.match(c) and not PROMPT_MULTI_LINE_HEADER_RE.match(c)
        ]
        if len(non_empty) == 1:
            return cls._strip_prompt_quotes(non_empty[0])
        return None

    @staticmethod
    def _is_tutorial_banner_prompt(raw: Optional[str]) -> bool:
        s = strip_ansi(str(raw or "")).strip().lower()
        return not s or "type help start" in s or s == "<type help start>"

    @staticmethod
    def _prompt_confirmed_bot_format(lines: list[str], last_prompt: str = "") -> bool:
        candidates = [strip_ansi(l).strip() for l in lines if strip_ansi(l).strip()]
        lp = strip_ansi(last_prompt or "").strip()
        all_items = list(candidates) + ([lp] if lp else [])
        for cand in all_items:
            low = cand.lower()
            if "%r" in low or "type help start" in low:
                return False
        for cand in all_items:
            up = cand.upper()
            if up.startswith("[BOT|") or up.startswith("<BOTF|"):
                return True
        if lp:
            return False
        for cand in candidates:
            low = cand.lower()
            if re.search(r"<\d+\s*hp\b", low) or (cand.startswith("<") and cand.endswith(">")):
                return False
        return any(
            c.lower() in ("ok.", "ok", "prompt set.", "fprompt set.", "set.")
            or "prompt set" in c.lower()
            for c in candidates
        )

    def save_original_prompts(
        self, prompt_str: Optional[str], fprompt_str: Optional[str]
    ) -> None:
        st = self.db.get_character_state()
        updates = {}
        cur_p = st.get("prompt_original")
        if prompt_str and not self._is_tutorial_banner_prompt(prompt_str) and (
            not cur_p or self._is_tutorial_banner_prompt(cur_p)
        ):
            updates["prompt_original"] = prompt_str
        if fprompt_str and not st.get("fprompt_original"):
            updates["fprompt_original"] = fprompt_str
        if updates:
            self.db.update_character_vitals(**updates)

    async def capture_original_prompts(self) -> tuple[Optional[str], Optional[str]]:
        """Query current `prompt` and `fprompt` via CommandGate and store originals before modifying."""
        st = self.db.get_character_state()
        orig_p = st.get("prompt_original")
        orig_fp = st.get("fprompt_original")

        if not orig_p or self._is_tutorial_banner_prompt(orig_p):
            orig_p = None
            res_p = await self.gate.send("prompt", cooldown_key="prompt_mgr:inspect_prompt")
            if res_p.outcome == "ok":
                extracted = self._extract_prompt_value(res_p.lines)
                if extracted and not self._is_tutorial_banner_prompt(extracted):
                    orig_p = extracted
                elif len([l for l in (res_p.lines or []) if strip_ansi(l).strip()]) == 0:
                    orig_p = "(default prompt)"
            elif str(res_p.failure_reason or "").strip().lower() in ("huh?", "what?", "huh", "what"):
                lp = strip_ansi(str(st.get("last_prompt") or "")).strip()
                orig_p = (
                    lp
                    if (
                        lp
                        and not self._is_tutorial_banner_prompt(lp)
                        and not lp.upper().startswith("[BOT|")
                        and not lp.upper().startswith("<BOTF|")
                    )
                    else "(default prompt)"
                )
            if not orig_p:
                orig_p = "(default prompt)"
            self.db.update_character_vitals(prompt_original=orig_p)

        if not orig_fp:
            res_fp = await self.gate.send("fprompt", cooldown_key="prompt_mgr:inspect_fprompt")
            if res_fp.outcome == "ok":
                orig_fp = self._extract_prompt_value(res_fp.lines)
                if not orig_fp and len([l for l in (res_fp.lines or []) if strip_ansi(l).strip()]) == 0:
                    orig_fp = "(default prompt)"
            elif str(res_fp.failure_reason or "").strip().lower() in ("huh?", "what?", "huh", "what"):
                orig_fp = "(default prompt)"
            if not orig_fp:
                orig_fp = "(default prompt)"
            self.db.update_character_vitals(fprompt_original=orig_fp)

        return orig_p, orig_fp

    # ------------------------------------------------------------------
    # `help prompt` token verification & mortal-safe vs %r auto-setup
    # ------------------------------------------------------------------
    def get_help_prompt_text(self) -> Optional[str]:
        body = self.db.get_help_topic_body("prompt")
        if body:
            return body
        cap = self.db.get_command_capture("help prompt")
        if cap:
            return cap["plain_text"]
        return None

    @staticmethod
    def parse_help_prompt(help_text: str) -> dict[str, Any]:
        """Parse documented prompt % tokens and whether %r is immortal-only."""
        plain = strip_ansi(help_text)
        tokens: set[str] = set()
        r_immortal_only = False
        for line in plain.splitlines():
            s = line.strip()
            if not s:
                continue
            found = PROMPT_TOKEN_RE.findall(s)
            for tok in found:
                tokens.add(tok)
            if "%r" in found:
                low = s.lower()
                if any(w in low for w in ("immortal", "imm only", "imm-only", "builder", "god")):
                    r_immortal_only = True
        return {
            "tokens": sorted(tokens),
            "r_immortal_only": r_immortal_only,
            "supports_r": "%r" in tokens,
            "supports_style": "%S" in tokens,
            "supports_flags": "%A" in tokens,
        }

    async def load_and_verify_prompt_help(self) -> dict[str, Any]:
        """Read `help prompt` via CommandGate if missing and persist verified token support."""
        existing = self.get_help_prompt_text()
        if not existing:
            res = await self.gate.send("help prompt", cooldown_key="prompt_mgr:help_prompt")
            if res.outcome != "ok" or not res.lines:
                raise FailedActionError("failed_action: could not read 'help prompt'")
            raw_ansi = "\n".join(res.lines)
            plain = "\n".join(strip_ansi(l) for l in res.lines)
            self.db.save_command_capture("help prompt", raw_ansi, plain)
            self.db.upsert_help_topic(
                primary_keyword="prompt",
                min_level=0,
                aliases=["prompt"],
                keywords_raw="prompt",
                body_raw_ansi=raw_ansi,
                body_plain=plain,
            )
            existing = plain

        info = self.parse_help_prompt(existing)
        self.db.set_kv("verified_prompt_tokens", info["tokens"])
        self.db.set_kv("prompt_r_immortal_only", bool(info["r_immortal_only"]))
        return info

    def build_verified_bot_prompts(
        self,
        char_level: int = 1,
        help_info: Optional[dict[str, Any]] = None,
        include_r: Optional[bool] = None,
    ) -> tuple[str, str]:
        """Build bot prompts including Room:%R (or Room:<#%r> when only %r is documented)."""
        info = help_info
        if info is None:
            txt = self.get_help_prompt_text()
            info = self.parse_help_prompt(txt) if txt else {
                "tokens": ["%h", "%H", "%m", "%M", "%b", "%B", "%v", "%V", "%a", "%x", "%X", "%d", "%c", "%R"],
                "r_immortal_only": True,
                "supports_r": False,
                "supports_style": False,
                "supports_flags": False,
            }
        tokens = set(info.get("tokens") or [])
        should_include_r = True if include_r is None else bool(include_r)
        include_style = "%S" in tokens
        include_flags = "%A" in tokens

        core = "%h/%Hhp %m/%Mm %b/%Bbp %v/%Vmv %a %x/%X %d"
        extras: list[str] = []
        if should_include_r:
            if "%R" in tokens:
                extras.append("Room:%R")
            elif "%r" in tokens:
                extras.append("Room:<#%r>")
            else:
                extras.append("Room:%R")
        if include_style:
            extras.append("Style:%S")
        if include_flags:
            extras.append("Flags:%A")
        extra_str = (" " + " ".join(extras)) if extras else ""

        prompt_fmt = f"[BOT|{core}{extra_str}] >"
        fprompt_fmt = f"<BOTF|{core}{extra_str} Opp:%c>"
        return prompt_fmt, fprompt_fmt

    @staticmethod
    def _inspect_r_resolution(lines: list[str], last_prompt: str = "") -> Optional[int | str]:
        """Return resolved integer room vnum, 'unresolved' if %r/%R echoed literally or broke line, or None."""
        candidates = [strip_ansi(l).strip() for l in lines if strip_ansi(l).strip()]
        lp = strip_ansi(last_prompt or "").strip()
        if lp and (lp.upper().startswith("[BOT|") or lp.upper().startswith("<BOTF|")):
            candidates.append(lp)
        for line in candidates:
            if re.search(r"\bRoom:\s*(?:<#(?!-?\d+>)(?:%[rR])?\s*>?|%[rR]\b)", line, re.IGNORECASE):
                return "unresolved"
            if re.search(r"\bRoom:\s*(?:<#)?\s*$", line, re.IGNORECASE):
                return "unresolved"
        for line in candidates:
            m_ok = re.search(r"\bRoom:\s*(?:<#(-?\d+)>|(-?\d+)\b)", line, re.IGNORECASE)
            if m_ok:
                rv_raw = m_ok.group(1) if m_ok.group(1) is not None else m_ok.group(2)
                return int(rv_raw)
        return None

    async def verify_and_enable_bot_prompts(
        self, char_level: Optional[int] = None
    ) -> bool:
        """Verify `help prompt`, save original prompt/fprompt, enable %R/%r prompts, and verify live echo."""
        st = self.db.get_character_state()
        lvl = int(char_level) if char_level is not None else int(st.get("level") or 1)
        info = await self.load_and_verify_prompt_help()
        prompt_fmt, fprompt_fmt = self.build_verified_bot_prompts(char_level=lvl, help_info=info)
        fallback_p, fallback_fp = self.build_verified_bot_prompts(
            char_level=lvl, help_info=info, include_r=False
        )
        self.db.set_kv("active_bot_prompt_format", prompt_fmt)
        self.db.set_kv("active_bot_fprompt_format", fprompt_fmt)
        return await self.set_bot_prompts(
            prompt_fmt,
            fprompt_fmt,
            fallback_prompt_fmt=fallback_p,
            fallback_fprompt_fmt=fallback_fp,
        )

    async def set_bot_prompts(
        self,
        prompt_fmt: str = BOT_STANDARD_PROMPT,
        fprompt_fmt: str = BOT_COMBAT_FPROMPT,
        *,
        fallback_prompt_fmt: Optional[str] = None,
        fallback_fprompt_fmt: Optional[str] = None,
    ) -> bool:
        """Store original prompts first, then apply bot prompts and live-verify %R/%r via CommandGate."""
        orig_p, orig_fp = await self.capture_original_prompts()
        if not orig_p or not orig_fp:
            raise FailedActionError(
                "failed_action: refusing to modify prompts because original prompt/fprompt could not be saved"
            )

        st_before = self.db.get_character_state()
        lp_before = strip_ansi(str(st_before.get("last_prompt") or "")).strip()

        res_p = await self.gate.send(f"prompt {prompt_fmt}", cooldown_key="prompt_mgr:set_prompt")
        res_fp = await self.gate.send(f"fprompt {fprompt_fmt}", cooldown_key="prompt_mgr:set_fprompt")
        if res_p.outcome != "ok" or res_fp.outcome != "ok":
            return False

        def _effective_lp(cand_lp: str) -> str:
            cur = strip_ansi(cand_lp or "").strip()
            if not cur:
                return ""
            up = cur.upper()
            if up.startswith("[BOT|") or up.startswith("<BOTF|"):
                return cur
            if cur != lp_before:
                return cur
            if "%r" in cur.lower() or "type help start" in cur.lower():
                return cur
            return ""

        uses_room_token = any(tok in prompt_fmt or tok in fprompt_fmt for tok in ("%r", "%R"))
        all_lines = list(res_p.lines or []) + list(res_fp.lines or [])
        st_after = self.db.get_character_state()
        lp_after = str(st_after.get("last_prompt") or "")
        if uses_room_token:
            r_status = self._inspect_r_resolution(all_lines, lp_after)
            if isinstance(r_status, int):
                self.db.update_character_vitals(
                    prompt_verified=1,
                    prompt_has_vnum=1,
                    room_vnum=r_status,
                )
                self.db.set_kv("bot_prompt_r_verified", True)
                return True
            if r_status == "unresolved":
                tokens = set(self.db.get_kv("verified_prompt_tokens", []) or [])
                supports_upper_r = (
                    "%R" in tokens
                    or "%R" in str(orig_p or "")
                    or "%R" in str(orig_fp or "")
                )
                if supports_upper_r and ("%r" in prompt_fmt or "%r" in fprompt_fmt):
                    r_p = re.sub(r"Room:<#%r>", "Room:%R", prompt_fmt).replace("%r", "%R")
                    r_fp = re.sub(r"Room:<#%r>", "Room:%R", fprompt_fmt).replace("%r", "%R")
                    res_rp = await self.gate.send(
                        f"prompt {r_p}", cooldown_key="prompt_mgr:set_prompt_upper_r"
                    )
                    res_rfp = await self.gate.send(
                        f"fprompt {r_fp}", cooldown_key="prompt_mgr:set_fprompt_upper_r"
                    )
                    if res_rp.outcome == "ok" and res_rfp.outcome == "ok":
                        r_lines = list(res_rp.lines or []) + list(res_rfp.lines or [])
                        st_r = self.db.get_character_state()
                        r2_status = self._inspect_r_resolution(
                            r_lines, str(st_r.get("last_prompt") or "")
                        )
                        if isinstance(r2_status, int):
                            self.db.set_kv("active_bot_prompt_format", r_p)
                            self.db.set_kv("active_bot_fprompt_format", r_fp)
                            self.db.update_character_vitals(
                                prompt_verified=1,
                                prompt_has_vnum=1,
                                room_vnum=r2_status,
                            )
                            self.db.set_kv("bot_prompt_r_verified", True)
                            return True
                fb_p = fallback_prompt_fmt or re.sub(r"\s*Room:(?:<#%r>|%R)", "", prompt_fmt).strip()
                fb_fp = fallback_fprompt_fmt or re.sub(r"\s*Room:(?:<#%r>|%R)", "", fprompt_fmt).strip()
                res_fb_p = await self.gate.send(
                    f"prompt {fb_p}", cooldown_key="prompt_mgr:set_prompt_fallback"
                )
                res_fb_fp = await self.gate.send(
                    f"fprompt {fb_fp}", cooldown_key="prompt_mgr:set_fprompt_fallback"
                )
                self.db.set_kv("active_bot_prompt_format", fb_p)
                self.db.set_kv("active_bot_fprompt_format", fb_fp)
                self.db.set_kv("bot_prompt_r_verified", False)
                fb_lines = list(res_fb_p.lines or []) + list(res_fb_fp.lines or [])
                st_fb = self.db.get_character_state()
                if (
                    res_fb_p.outcome == "ok"
                    and res_fb_fp.outcome == "ok"
                    and self._prompt_confirmed_bot_format(
                        fb_lines, _effective_lp(str(st_fb.get("last_prompt") or ""))
                    )
                ):
                    self.db.update_character_vitals(prompt_verified=1, prompt_has_vnum=0)
                    return True
                self.db.update_character_vitals(prompt_verified=0, prompt_has_vnum=0)
                return False

        confirmed = self._prompt_confirmed_bot_format(all_lines, _effective_lp(lp_after))
        self.db.update_character_vitals(prompt_verified=1 if confirmed else 0)
        return confirmed

    async def restore_prompts(self) -> PromptRestoreResult:
        """Restore exact original `prompt` and `fprompt` strings (#botrestoreprompt)."""
        st = self.db.get_character_state()
        orig_p = st.get("prompt_original")
        orig_fp = st.get("fprompt_original")
        if not orig_p and not orig_fp:
            return PromptRestoreResult(
                restored=False,
                reason="no_saved_original_prompts",
            )

        restored_p: Optional[str] = None
        restored_fp: Optional[str] = None

        if orig_p:
            p_arg = "default" if orig_p.strip().lower() == "(default prompt)" else orig_p
            res_p = await self.gate.send(f"prompt {p_arg}", cooldown_key="prompt_mgr:restore_prompt")
            if res_p.outcome != "ok":
                return PromptRestoreResult(
                    restored=False,
                    reason=f"prompt_restore_failed:{res_p.failure_reason}",
                )
            restored_p = orig_p

        if orig_fp:
            fp_arg = "default" if orig_fp.strip().lower() == "(default prompt)" else orig_fp
            res_fp = await self.gate.send(
                f"fprompt {fp_arg}", cooldown_key="prompt_mgr:restore_fprompt"
            )
            if res_fp.outcome != "ok":
                return PromptRestoreResult(
                    restored=False,
                    prompt_restored=restored_p,
                    reason=f"fprompt_restore_failed:{res_fp.failure_reason}",
                )
            restored_fp = orig_fp

        self.db.update_character_vitals(prompt_verified=0)
        return PromptRestoreResult(
            restored=True,
            prompt_restored=restored_p,
            fprompt_restored=restored_fp,
        )
