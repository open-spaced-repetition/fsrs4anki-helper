"""Tests for the writable user-files fallback without starting Anki.

Run from the repository root: python -m unittest discover -s tests -v
"""

import ast
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]


def load_user_files_dir(addons_folder, profile_folder, writable=True):
    source = (ROOT / "utils.py").read_text()
    tree = ast.parse(source)
    nodes = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "user_files_dir"
    ]
    fake_os = NS(access=lambda path, mode: writable, W_OK=os.W_OK)
    mw = NS(
        addonManager=NS(
            addonFromModule=lambda module: module.split(".", maxsplit=1)[0],
            addonsFolder=lambda addon: str(addons_folder),
        ),
        pm=NS(profileFolder=lambda: str(profile_folder)),
    )
    namespace = {
        "os": fake_os,
        "Path": Path,
        "mw": mw,
        "__name__": "test_addon.utils",
    }
    module = ast.Module(body=nodes, type_ignores=[])
    exec(compile(module, "utils.py", "exec"), namespace)
    return namespace["user_files_dir"]


class UserFilesDirTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="fsrs-user-files-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.addons = self.root / "addons21"
        self.addons.mkdir()
        self.profile = self.root / "User 1"
        self.profile.mkdir()

    def test_uses_writable_addon_folder(self):
        user_files_dir = load_user_files_dir(self.addons, self.profile)
        self.assertEqual(user_files_dir(), self.addons / "user_files")
        self.assertTrue((self.addons / "user_files").is_dir())

    def test_falls_back_when_addon_folder_is_read_only(self):
        user_files_dir = load_user_files_dir(self.addons, self.profile, writable=False)
        self.assertEqual(user_files_dir(), self.profile / "user_files")
        self.assertTrue((self.profile / "user_files").is_dir())

    def test_falls_back_when_addon_user_files_cannot_be_created(self):
        (self.addons / "user_files").write_text("not a directory")
        user_files_dir = load_user_files_dir(self.addons, self.profile)
        self.assertEqual(user_files_dir(), self.profile / "user_files")
        self.assertTrue((self.profile / "user_files").is_dir())
