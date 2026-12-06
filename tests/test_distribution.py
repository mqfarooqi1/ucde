"""The MCP Registry entry and package metadata stay in step with the code they describe."""

import json
from pathlib import Path
import re
import tomllib
import unittest

import ucde
from ucde.cli import _parser


ROOT = Path(__file__).resolve().parents[1]
REGISTRY_NAME = "io.github.mqfarooqi1/ucde"


class DistributionMetadataTests(unittest.TestCase):
    def setUp(self):
        self.server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
        self.project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.package, = self.server["packages"]

    def test_registry_entry_names_this_package_at_its_current_version(self):
        self.assertEqual(self.server["name"], REGISTRY_NAME)
        self.assertEqual(self.server["version"], ucde.__version__)
        self.assertEqual(
            (self.package["registryType"], self.package["identifier"], self.package["version"]),
            ("pypi", self.project["name"], ucde.__version__),
        )
        self.assertEqual(self.package["transport"], {"type": "stdio"})

    def test_registry_launch_uses_the_tested_sdk_and_a_command_the_cli_accepts(self):
        runtime, = self.package["runtimeArguments"]
        self.assertEqual([runtime["value"]], self.project["optional-dependencies"]["mcp"])
        database, command = self.package["packageArguments"]
        self.assertEqual((database["name"], database["format"], command["value"]), ("--db", "filepath", "mcp"))
        # Registry clients pass a named argument as --flag=value, followed by the positional command.
        args = _parser().parse_args([f"{database['name']}=/absolute/path/evidence.db", command["value"]])
        self.assertEqual((args.command, args.db), ("mcp", Path("/absolute/path/evidence.db")))

    def test_readme_carries_the_registry_ownership_marker(self):
        # The registry checks the published PyPI description for this exact name.
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertRegex(readme, rf"mcp-name: {re.escape(REGISTRY_NAME)}(?![\w./-])")

    def test_support_path_uses_discussions_and_publishes_no_email(self):
        general = "https://github.com/mqfarooqi1/ucde/discussions/new?category=general"
        for name in ("SUPPORT.md", "README.md"):
            text = (ROOT / name).read_text(encoding="utf-8")
            with self.subTest(file=name):
                self.assertIn(general, text)
                self.assertNotRegex(text, r"[\w.+-]+@[\w-]+\.[\w.-]+")
        contact = (ROOT / ".github" / "ISSUE_TEMPLATE" / "config.yml").read_text(encoding="utf-8")
        self.assertIn("name: Paid support and services", contact)
        self.assertIn("url: https://github.com/mqfarooqi1/ucde/blob/main/SUPPORT.md", contact)

    def test_registry_description_fits_the_schema_limit(self):
        # The 2025-12-11 server schema caps ServerDetail.description at 100 characters.
        self.assertLessEqual(len(self.server["description"]), 100)
        self.assertIn("receipts", self.server["description"])

    def test_readme_lists_every_mcp_tool(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in ("search_evidence", "evidence_history", "export_evidence_packet", "replay_evidence_packet"):
            self.assertIn(f"| `{name}` |", readme)


if __name__ == "__main__":
    unittest.main()
