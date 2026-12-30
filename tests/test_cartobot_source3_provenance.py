"""Pin the exact authoritative Cartobot source-(3) files in the repository."""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE3_FILES = {
    "cartobot/dodbot.py": (457_969, "55c33865c5026f8f42b7eb7bce53c82b1318ce0746c2399e4795c69e64567a05"),
    "cartobot/README.md": (215_357, "539d838954eaa1e5c8c2599902b4f2bea503889d72bfc8c060a313fd7203c9ca"),
    "cartobot/render_map.py": (8_491, "bad42f0f92d3476ef33d5c2182e782e1d8383f2b78d3f8b9126d142315793fd9"),
    "cartobot/html_pages.py": (12_065, "bcde2be9fbbad3fd2bff895310a62db742f69250dcd7cfc1856526ff37e2b4a8"),
    "cartobot/quotes.py": (7_204, "bb15fe951ab1d5b253a435991f254e80d9fc08c16ee373b2d1a20278c1987b76"),
    "cartobot/html.sh": (63, "4aad128a0fc98b4eb921e56814e611430976d3de2cbb2f7352d396ad176d72dc"),
}


class TestCartobotSource3Provenance(unittest.TestCase):
    def test_all_six_files_match_authoritative_source3_bytes(self) -> None:
        for relative_path, (expected_size, expected_sha256) in SOURCE3_FILES.items():
            with self.subTest(path=relative_path):
                payload = (REPO_ROOT / relative_path).read_bytes()
                self.assertEqual(len(payload), expected_size)
                self.assertEqual(hashlib.sha256(payload).hexdigest(), expected_sha256)


if __name__ == "__main__":
    unittest.main()
