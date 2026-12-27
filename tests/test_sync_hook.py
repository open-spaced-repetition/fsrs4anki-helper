"""Sync-hook tests without starting Anki.

Run from the repository root: python -m unittest discover -s tests -v
"""

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
FUNCTIONS = {"post_sync_actions_enabled", "create_comparelog", "init_sync_hook"}


def load_sync_hook(reschedule, disperse, db_ids=()):
    """Load the sync-hook functions with a fake config and collection."""
    source = (ROOT / "sync_hook.py").read_text()
    tree = ast.parse(source)
    nodes = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS
    ]

    class Config:
        def load(self):
            self.auto_reschedule_after_sync = reschedule
            self.auto_disperse_after_sync = disperse

    class Hook:
        def __init__(self):
            self.callbacks = []

        def append(self, callback):
            self.callbacks.append(callback)

    queries = []

    class DB:
        def list(self, sql):
            queries.append(sql)
            return list(db_ids)

    events = []

    def review_cid_remote(rids):
        events.append(("review_cid_remote", list(rids)))
        return [1]

    def auto_reschedule(cids, texts):
        events.append(("auto_reschedule", list(cids)))
        return False

    def auto_disperse(cids, texts):
        events.append(("auto_disperse", list(cids)))
        return False

    namespace = {
        "List": list,
        "Config": Config,
        "mw": NS(col=NS(db=DB())),
        "sync_will_start": Hook(),
        "sync_did_finish": Hook(),
        "QTimer": NS(singleShot=lambda *args: events.append(("singleShot", args))),
        "review_cid_remote": review_cid_remote,
        "auto_reschedule": auto_reschedule,
        "auto_disperse": auto_disperse,
        "push_changes": lambda: events.append(("push_changes",)),
    }
    module = ast.Module(body=nodes, type_ignores=[])
    exec(compile(module, "sync_hook.py", "exec"), namespace)
    namespace["queries"] = queries
    namespace["events"] = events
    return namespace


class SyncHookTests(unittest.TestCase):
    def test_enabled_when_either_option_is_on(self):
        for reschedule in (False, True):
            for disperse in (False, True):
                ns = load_sync_hook(reschedule, disperse)
                self.assertEqual(
                    ns["post_sync_actions_enabled"](), reschedule or disperse
                )

    def test_create_comparelog_skips_revlog_scan_when_disabled(self):
        ns = load_sync_hook(False, False, db_ids=[10, 20])
        local_rids = [99]
        ns["create_comparelog"](local_rids)
        self.assertEqual(local_rids, [])
        self.assertEqual(ns["queries"], [])

    def test_create_comparelog_reads_revlog_when_enabled(self):
        for reschedule, disperse in ((True, False), (False, True), (True, True)):
            ns = load_sync_hook(reschedule, disperse, db_ids=[10, 20])
            local_rids = []
            ns["create_comparelog"](local_rids)
            self.assertEqual(local_rids, [10, 20])
            self.assertEqual(ns["queries"], ["SELECT id FROM revlog"])

    def test_sync_hooks_skip_work_when_disabled(self):
        ns = load_sync_hook(False, False, db_ids=[10, 20])
        ns["init_sync_hook"]()
        ns["sync_will_start"].callbacks[0]()
        ns["sync_did_finish"].callbacks[0]()
        self.assertEqual(ns["queries"], [])
        self.assertEqual(ns["events"], [])

    def test_sync_hooks_run_when_enabled(self):
        ns = load_sync_hook(True, False, db_ids=[10, 20])
        ns["init_sync_hook"]()
        ns["sync_will_start"].callbacks[0]()
        ns["sync_did_finish"].callbacks[0]()
        self.assertEqual(ns["queries"], ["SELECT id FROM revlog"])
        self.assertEqual(
            ns["events"],
            [
                ("review_cid_remote", [10, 20]),
                ("auto_reschedule", [1]),
                ("auto_disperse", [1]),
            ],
        )
