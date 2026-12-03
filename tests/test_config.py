import json
import logging
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.config import (
    ConfigSecurityError,
    load_active_character_session,
    load_profiles,
)


class TestConfigAndCredentials(unittest.TestCase):
    def test_gitignore_contains_local_credentials(self) -> None:
        gi = Path(".gitignore").read_text(encoding="utf-8")
        self.assertIn("dod_local_credentials.json", gi)

    def test_repo_dod_profiles_has_no_passwords(self) -> None:
        data = load_profiles("dod_profiles.json")
        self.assertIn("profiles", data)
        raw = Path("dod_profiles.json").read_text(encoding="utf-8").lower()
        self.assertNotIn("password", raw)

    def test_rejects_password_inside_dod_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "dod_profiles.json"
            p.write_text(
                json.dumps(
                    {
                        "active_character": "hero",
                        "profiles": {"hero": {"name": "Hero", "password": "oops_leaked_secret"}},
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigSecurityError):
                load_profiles(p)

    def test_loads_credentials_from_local_file_and_never_logs_secret(self) -> None:
        secret = "SuperSecretMUDPassword_98765"
        with tempfile.TemporaryDirectory() as tmp:
            prof_path = Path(tmp) / "dod_profiles.json"
            cred_path = Path(tmp) / "dod_local_credentials.json"
            prof_path.write_text(
                json.dumps(
                    {
                        "active_character": "vamp1",
                        "credentials_file": "dod_local_credentials.json",
                        "trusted_players": ["TrustedAlly"],
                        "profiles": {
                            "vamp1": {
                                "name": "Vlad",
                                "race": "Vampire",
                                "class_name": "Vampire",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            cred_path.write_text(
                json.dumps(
                    {
                        "characters": {
                            "vamp1": {
                                "account_or_name": "Vlad",
                                "password": secret,
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            with self.assertLogs("dod_config", level=logging.INFO) as cm:
                session = load_active_character_session(prof_path)

            self.assertIsNotNone(session)
            assert session is not None
            self.assertEqual(session.profile.name, "Vlad")
            self.assertIn("trustedally", session.trusted_players)
            self.assertIsNotNone(session.credentials)
            assert session.credentials is not None
            self.assertEqual(session.credentials.get_password_for_login(), secret)
            self.assertNotIn(secret, repr(session.credentials))
            self.assertNotIn(secret, str(session.credentials))
            for record in cm.output:
                self.assertNotIn(secret, record)


if __name__ == "__main__":
    unittest.main()
