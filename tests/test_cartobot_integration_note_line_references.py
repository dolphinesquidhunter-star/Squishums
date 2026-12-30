"""Keep source-(3) function/line references in the integration ledger exact."""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = re.compile(r"`(Bot|WorldMap)\.([A-Za-z_]\w*)`\s+(\d+)[–-](\d+)")


class TestCartobotIntegrationNoteLineReferences(unittest.TestCase):
    def test_every_documented_source_range_matches_source3_ast(self) -> None:
        source = ast.parse((ROOT / "cartobot" / "dodbot.py").read_text(encoding="utf-8"))
        definitions = {}
        for node in source.body:
            if isinstance(node, ast.ClassDef) and node.name in {"Bot", "WorldMap"}:
                for member in node.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        definitions[(node.name, member.name)] = (member.lineno, member.end_lineno)
        notes = (ROOT / "project_knowledge" / "CARTOBOT_INTEGRATION_NOTES.md").read_text(encoding="utf-8")
        references = list(REFERENCE.finditer(notes))
        self.assertGreater(len(references), 0, "No Cartobot source references were checked")
        for match in references:
            key = (match.group(1), match.group(2))
            expected = definitions.get(key)
            actual = (int(match.group(3)), int(match.group(4)))
            with self.subTest(function=f"{key[0]}.{key[1]}"):
                self.assertIsNotNone(expected, f"Unknown source-(3) function: {key}")
                self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
