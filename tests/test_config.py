import json
import logging
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.config import (
    BotConfig,
    ConfigSecurityError,
    enforce_credentials_permissions,
    load_active_character_session,
    load_profiles,
    load_research_character_session,
    resolve_persistent_knowledge_path,
    recover_character_credentials,
    validate_startup_credentials,
)


class TestConfigAndCredentials(unittest.TestCase):
    def test_persistent_knowledge_path_resolution_precedence_and_env_relative_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles = root / "state" / "dod_profiles.json"
            profiles.parent.mkdir()
            cfg = BotConfig(
                profiles_path=str(profiles),
                persistent_knowledge_path="configured/archive.db",
            )
            env_file = profiles.parent / ".env"
            env_file.write_text(
                "DOD_PERSISTENT_KNOWLEDGE_DB=env/archive.db\n",
                encoding="utf-8",
            )
            self.assertEqual(
                resolve_persistent_knowledge_path(cfg),
                profiles.parent / "env" / "archive.db",
            )
            self.assertEqual(
                resolve_persistent_knowledge_path(
                    cfg, env={"DOD_PERSISTENT_KNOWLEDGE_DB": "override.db"}
                ),
                profiles.parent / "override.db",
            )
            self.assertEqual(
                resolve_persistent_knowledge_path(cfg, explicit_path=root / "cli.db"),
                root / "cli.db",
            )
            env_file.unlink()
            self.assertIsNone(
                resolve_persistent_knowledge_path(
                    BotConfig(profiles_path=str(profiles)), env={}
                )
            )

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

    def test_enforce_permissions_and_validate_startup_credentials_isolated(self) -> None:
        secret_active = "ActiveSecret_ABC123!"
        secret_research = "ResearchSecret_XYZ789!"
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            (tdir / ".gitignore").write_text("dod_local_credentials.json\n", encoding="utf-8")
            prof_path = tdir / "dod_profiles.json"
            cred_path = tdir / "dod_local_credentials.json"
            prof_path.write_text(
                json.dumps(
                    {
                        "active_character": "loriska",
                        "research_character": "kaelindra",
                        "credentials_file": "dod_local_credentials.json",
                        "profiles": {
                            "loriska": {"name": "Loriska", "preferred_prompt_style": "bot"},
                            "kaelindra": {
                                "name": "Kaelindra",
                                "race": "Half-Elf",
                                "class_name": "Ranger",
                                "role": "dev_research",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            cred_path.write_text(
                json.dumps({"characters": {"kaelindra": {"account_or_name": "Kaelindra", "password": secret_research}}}),
                encoding="utf-8",
            )
            cred_path.chmod(0o644)

            before = validate_startup_credentials(prof_path, cred_path, env={})
            self.assertTrue(before["credentials_file_exists"])
            self.assertEqual(before["file_mode"], "0o600")
            self.assertTrue(before["permissions_ok"])
            self.assertTrue(before["gitignore_excludes_credentials"])
            self.assertEqual(before["missing_credentials_for"], ["loriska"])
            self.assertFalse(before["all_required_ready"])
            self.assertNotIn(secret_research, json.dumps(before))

            # Recover active character ("loriska") without clobbering research credentials
            rec = recover_character_credentials(
                prof_path,
                cred_path,
                character_id="active",
                password=secret_active,
            )
            self.assertEqual(rec["profile_id"], "loriska")
            self.assertEqual(rec["file_mode"], "0o600")
            self.assertEqual(rec["active_character_preserved"], "loriska")
            self.assertEqual(rec["research_character"], "kaelindra")
            self.assertNotIn(secret_active, json.dumps(rec))

            after = validate_startup_credentials(prof_path, cred_path, env={})
            self.assertTrue(after["all_required_ready"])
            self.assertEqual(after["missing_credentials_for"], [])
            self.assertEqual(enforce_credentials_permissions(cred_path), "0o600")
            serialized = json.dumps(after)
            self.assertNotIn(secret_active, serialized)
            self.assertNotIn(secret_research, serialized)

            act_sess = load_active_character_session(prof_path, cred_path, env={})
            res_sess = load_research_character_session(prof_path, cred_path, env={})
            assert act_sess is not None and act_sess.credentials is not None
            assert res_sess is not None and res_sess.credentials is not None
            self.assertEqual(act_sess.profile.profile_id, "loriska")
            self.assertEqual(act_sess.credentials.get_password_for_login(), secret_active)
            self.assertEqual(res_sess.profile.profile_id, "kaelindra")
            self.assertEqual(res_sess.credentials.get_password_for_login(), secret_research)


if __name__ == "__main__":
    unittest.main()
