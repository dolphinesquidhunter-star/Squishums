import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.prompt_manager import PromptManager


HELP_CONFIG_FIXTURE = [
    "Syntax: config +/-<option>",
    "Options available:",
    "  pager     - pauses long text output",
    "  prompt    - toggles prompt display",
    "  autoexit  - shows exits automatically",
    "  telnetga  - sends telnet GA after prompt",
    "  autoloot  - automatically loots corpses",
]


class TestPromptManager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "test.db")
        self.db.update_character_vitals(
            room_vnum=1716,
            hp_cur=41,
            resource_cur=58,
            inventory_count=2,
            last_prompt="[41/41hp 58/129m 220/220mv Room: <#1716> ] >",
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_blocks_config_options_until_help_config_read_and_confirmed(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help config":
                return HELP_CONFIG_FIXTURE
            return ["Ok."]

        gate = CommandGate(self.db, transport)
        pm = PromptManager(self.db, gate)

        # Before help config is read, NO config flag may be sent
        for flag in ("-pager", "+prompt", "+autoexit", "+telnetga"):
            with self.assertRaises(FailedActionError):
                asyncio.run(pm.apply_config_option(flag))
        self.assertEqual(sent, [])

        # Now read help config and apply verified flags
        applied = asyncio.run(pm.apply_verified_bot_config())
        self.assertEqual(applied, ["-pager", "+prompt", "+autoexit", "+telnetga"])
        self.assertEqual(sent[0], "help config")
        self.assertIn("config -pager", sent)
        self.assertIn("config +telnetga", sent)

        # Unconfirmed / invented option still blocked & logged to unknown_lines
        with self.assertRaises(FailedActionError):
            asyncio.run(pm.apply_config_option("+totallyfakeopt"))
        self.assertNotIn("config +totallyfakeopt", sent)
        unk = self.db.conn.execute("SELECT plain_text FROM unknown_lines").fetchall()
        self.assertTrue(any("totallyfakeopt" in r["plain_text"] for r in unk))

    def test_stores_original_prompts_and_restores_on_botrestoreprompt(self) -> None:
        sent: list[str] = []
        orig_p = "[%h/%Hhp %m/%Mm %v/%Vmv Room: <#%r> ] >"
        orig_fp = "<%h/%Hhp %m/%Mm %vmv %x/%X %a >[%d]"

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "prompt":
                return [f"Current prompt is: {orig_p}"]
            if cmd == "fprompt":
                return [f"Current fprompt is: {orig_fp}"]
            return ["Prompt set."]

        gate = CommandGate(self.db, transport)
        pm = PromptManager(self.db, gate)

        # Set bot prompts -> must capture originals FIRST
        ok = asyncio.run(pm.set_bot_prompts())
        self.assertTrue(ok)
        st = self.db.get_character_state()
        self.assertEqual(st["prompt_original"], orig_p)
        self.assertEqual(st["fprompt_original"], orig_fp)
        self.assertEqual(st["prompt_verified"], 1)

        # Verify order: inspect before set
        self.assertLess(sent.index("prompt"), sent.index(f"prompt {pm_fmt}" if (pm_fmt := sent[2].replace("prompt ", "", 1)) else ""))
        self.assertTrue(sent[0] == "prompt" and sent[1] == "fprompt")

        # Now trigger restore (simulating #botrestoreprompt)
        res = asyncio.run(pm.restore_prompts())
        self.assertTrue(res.restored)
        self.assertEqual(res.prompt_restored, orig_p)
        self.assertEqual(res.fprompt_restored, orig_fp)
        self.assertIn(f"prompt {orig_p}", sent)
        self.assertIn(f"fprompt {orig_fp}", sent)
        self.assertEqual(self.db.get_character_state()["prompt_verified"], 0)

    def test_multiline_prompt_capture_default_restore_and_upper_r_fallback(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help prompt":
                return [
                    "%h/%H hit points  %m/%M mana  %b/%B blood  %v/%V move",
                    "%R room vnum  %a align  %x/%X xp  %d day/night  %c enemy",
                ]
            if cmd == "prompt":
                return [
                    "Your current prompt string:",
                    "[%h/%Hhp %m/%Mm %v/%Vmv Room: %R] >",
                    "Type 'help prompt' for information on changing your prompt.",
                ]
            if cmd == "fprompt":
                return [
                    "Your current fighting prompt string:",
                    "(default prompt)",
                    "Type 'help prompt' for information on changing your prompt.",
                ]
            if cmd.startswith("prompt ") and "%r" in cmd:
                return [
                    "Ok.",
                    "[BOT|41/41hp 129/129m 0/0bp 220/220mv 0 0/1000 day Room:<#%r>] >",
                ]
            if cmd.startswith("prompt ") and "%R" in cmd:
                return [
                    "Ok.",
                    "[BOT|41/41hp 129/129m 0/0bp 220/220mv 0 0/1000 day Room:<#1716> ] >",
                ]
            return ["Ok."]

        gate = CommandGate(self.db, transport)
        pm = PromptManager(self.db, gate)
        ok = asyncio.run(pm.verify_and_enable_bot_prompts(char_level=3))
        self.assertTrue(ok)
        st = self.db.get_character_state()
        self.assertEqual(st["prompt_original"], "[%h/%Hhp %m/%Mm %v/%Vmv Room: %R] >")
        self.assertEqual(st["fprompt_original"], "(default prompt)")
        self.assertEqual(st["prompt_verified"], 1)
        self.assertEqual(st["prompt_has_vnum"], 1)
        self.assertEqual(st["room_vnum"], 1716)

        restore = asyncio.run(pm.restore_prompts())
        self.assertTrue(restore.restored)
        self.assertIn("prompt [%h/%Hhp %m/%Mm %v/%Vmv Room: %R] >", sent)
        self.assertIn("fprompt default", sent)


if __name__ == "__main__":
    unittest.main()
