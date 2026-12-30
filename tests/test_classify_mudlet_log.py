from __future__ import annotations

import unittest

from scripts.classify_mudlet_log import classify_log_text


class MudletLogDirectionTests(unittest.TestCase):
    def test_prompt_delimited_command_echo_is_paired_with_following_output(self) -> None:
        source = "\n".join(
            [
                "Log session starting at 21:00",
                "help hlist",
                "Syntax: hlist <low> <high>",
                "[BOT|64/64hp 146/146m 240/240mv day Room:<#1730>] >",
                "help movement",
                "Movement help body",
                "[BOT|64/64hp 146/146m 240/240mv day Room:<#1730>] >",
            ]
        )
        result = classify_log_text(source, "GPTR.txt")
        pairs = result["command_response_pairs"]
        self.assertEqual([pair["command_text"] for pair in pairs], ["help hlist", "help movement"])
        self.assertEqual([pair["status"] for pair in pairs], ["paired", "paired"])
        self.assertEqual(result["summary"]["commands_with_response_before_next_prompt"], 2)
        commands = [r for r in result["records"] if r["record_type"] == "command_echo"]
        self.assertTrue(all(r["actor_attribution"] == "unknown_manual_or_bot" for r in commands))

    def test_missing_command_echo_is_kept_unpaired_not_inferred(self) -> None:
        source = "\n".join(
            [
                "[BOT|64/64hp 146/146m 240/240mv day Room:<#1730>] >",
                "",
                "The Avatar of Hilorex utters the word 'nyleav'.",
                "[BOT|64/64hp 146/146m 240/240mv day Room:<#1730>] >",
                "Ok.",
            ]
        )
        result = classify_log_text(source, "kzi.txt")
        self.assertEqual(result["command_response_pairs"], [])
        unpaired = [r for r in result["records"] if r["record_type"] == "unpaired_inbound"]
        self.assertEqual(
            [r["text"] for r in unpaired],
            ["The Avatar of Hilorex utters the word 'nyleav'.", "Ok."],
        )

    def test_application_diagnostics_and_blank_lines_are_metadata(self) -> None:
        source = "\n".join(
            [
                "2026-12-23 22:21:27,372 [INFO] dod_config: running",
                "",
                "[DoD-Bot] KILL SWITCH ENGAGED (#botstop).",
            ]
        )
        result = classify_log_text(source, "LL.txt")
        self.assertEqual(
            [r["direction"] for r in result["records"]],
            ["metadata", "metadata", "metadata"],
        )
        self.assertEqual(result["summary"]["record_type_counts"]["local_diagnostic"], 2)

    def test_initial_session_command_echo_is_recognized(self) -> None:
        result = classify_log_text(
            "Log session starting at 23:05\nslist mage\nSpell 1: magic missile", "skills.txt"
        )
        self.assertEqual(result["command_response_pairs"][0]["command_text"], "slist mage")
        self.assertEqual(result["command_response_pairs"][0]["response_line_count"], 1)

    def test_unrecognized_text_after_prompt_is_not_promoted_to_command(self) -> None:
        result = classify_log_text(
            "[BOT|64/64hp 146/146m day Room:<#1730>] >\nThe Avatar speaks.", "unknown.txt"
        )
        self.assertEqual(result["command_response_pairs"], [])
        self.assertEqual(result["records"][1]["record_type"], "unpaired_inbound")

    def test_config_which_option_is_a_server_prompt_not_an_outbound_command(self) -> None:
        result = classify_log_text(
            "[BOT|64/64hp 146/146m day Room:<#1730>] >\nConfig which option?",
            "kzi.txt",
        )
        self.assertEqual(result["command_response_pairs"], [])
        self.assertEqual(result["records"][1]["direction"], "inbound")
        self.assertEqual(result["records"][1]["record_type"], "unpaired_inbound")


if __name__ == "__main__":
    unittest.main()
