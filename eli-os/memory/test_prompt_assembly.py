#!/usr/bin/env python3
"""The brain-stack files are UTF-8, whatever the machine's own encoding is."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import prompt_assembly


class EncodingTests(unittest.TestCase):
    def test_the_files_read_the_same_on_a_machine_with_another_encoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "workflows").mkdir()
            index = Path(tmp) / "workflows" / "workflow_index.json"
            index.write_bytes('"caf\u00e9 \u2192"'.encode("utf-8"))
            code = "import sys, prompt_assembly as p; print(ascii([p.load_index(sys.argv[1]), p._read(*sys.argv[1:])]))"
            env = {k: v for k, v in os.environ.items() if k != "PYTHONUTF8"}
            env.update(LC_ALL="C", PYTHONCOERCECLOCALE="0")
            run = subprocess.run([sys.executable, "-X", "utf8=0", "-c", code, tmp, "workflows/workflow_index.json"], env=env,
                                 capture_output=True, encoding="utf-8", timeout=60, cwd=prompt_assembly.HERE)
            self.assertEqual((run.stdout.strip(), run.stderr), (ascii(["caf\u00e9 \u2192", '"caf\u00e9 \u2192"']), ""))


if __name__ == "__main__":
    unittest.main()
