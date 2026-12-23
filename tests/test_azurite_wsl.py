import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "azurite_wsl.sh"


class AzuriteWslScriptTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        directory = Path(self.directory.name)
        self.log = directory / "commands"
        executable = directory / "wslc.exe"
        executable.write_text(
            '#!/bin/bash\nprintf "%s\\n" "$*" >> "$WSLC_LOG"\n'
            'if [[ "$1 $2" == "volume list" ]]; then printf "%s" "$WSLC_VOLUMES"; fi\n'
        )
        executable.chmod(0o755)
        self.environment = {
            **os.environ,
            "PATH": str(directory),
            "WSLC_LOG": str(self.log),
            "WSLC_VOLUMES": "chameo_azurite-data\n",
        }

    def test_up_creates_isolated_volume_and_loopback_ports(self):
        subprocess.run(["/bin/bash", str(SCRIPT), "up"], env=self.environment, check=True)
        commands = self.log.read_text().splitlines()
        self.assertEqual(commands[1], "volume create surecall_azurite-data")
        self.assertIn("--name surecall-azurite-wsl", commands[2])
        self.assertIn("-p 127.0.0.1:11002:10002", commands[2])
        self.assertIn("-v surecall_azurite-data:/data", commands[2])

    def test_down_does_not_remove_volume(self):
        subprocess.run(["/bin/bash", str(SCRIPT), "down"], env=self.environment, check=True)
        self.assertEqual(
            self.log.read_text().splitlines(),
            ["container stop surecall-azurite-wsl", "container remove surecall-azurite-wsl"],
        )


if __name__ == "__main__":
    unittest.main()
