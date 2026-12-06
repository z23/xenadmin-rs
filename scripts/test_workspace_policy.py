#!/usr/bin/env python3
"""Unit tests for scripts/workspace_policy.py."""

from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import workspace_policy as wp


def minimal_root() -> dict:
    return {
        "workspace": {
            "package": {"license": "MIT"},
            "dependencies": {"gpui-kit": {"version": "=0.9.1"}},
            "lints": {
                "rust": {"unsafe_code": "forbid"},
                "clippy": {"dbg_macro": "deny"},
            },
        }
    }


def minimal_members() -> dict[str, dict]:
    return {
        "crates/xenadmin-xapi/Cargo.toml": {
            "package": {"name": "xenadmin-xapi", "license": wp.LGPL_LICENSE},
            "lints": {"workspace": True},
        },
        "crates/xenadmin-process/Cargo.toml": {
            "package": {"name": "xenadmin-process", "license": {"workspace": True}},
            "lints": {
                "rust": {"unsafe_code": "deny"},
                "clippy": {"dbg_macro": "deny"},
            },
        },
        "crates/xenadmin-core/Cargo.toml": {
            "package": {"name": "xenadmin-core", "license": {"workspace": True}},
            "lints": {"workspace": True},
        },
        "crates/xenadmin-ui/Cargo.toml": {
            "package": {"name": "xenadmin-ui", "license": {"workspace": True}},
            "lints": {"workspace": True},
        },
        "crates/xenadmin-desktop/Cargo.toml": {
            "package": {"name": "xenadmin-desktop", "license": {"workspace": True}},
            "dependencies": {"gpui-kit": {"workspace": True}},
            "lints": {
                "rust": {"unsafe_code": "deny"},
                "clippy": {"dbg_macro": "deny"},
            },
        },
    }


def minimal_metadata() -> dict:
    def pkg(pkg_id: str, name: str, deps: list[tuple[str, str | None]] | None = None) -> dict:
        return {
            "id": pkg_id,
            "name": name,
            "dependencies": [
                {"name": dep_name, "kind": kind} for dep_name, kind in (deps or [])
            ],
        }

    def node(pkg_id: str, deps: list[tuple[str, str | None]] | None = None) -> dict:
        return {
            "id": pkg_id,
            "deps": [
                {"pkg": dep_id, "dep_kinds": [{"kind": kind}]}
                for dep_id, kind in (deps or [])
            ],
        }

    return {
        "workspace_members": [
            "ws:xenadmin-xapi",
            "ws:xenadmin-process",
            "ws:xenadmin-core",
            "ws:xenadmin-ui",
            "ws:xenadmin-desktop",
        ],
        "packages": [
            pkg("ws:xenadmin-xapi", "xenadmin-xapi"),
            pkg("ws:xenadmin-process", "xenadmin-process"),
            pkg("ws:xenadmin-core", "xenadmin-core", [("xenadmin-xapi", None), ("xenadmin-process", None)]),
            pkg("ws:xenadmin-ui", "xenadmin-ui", [("xenadmin-core", None), ("prune", None)]),
            pkg("ws:xenadmin-desktop", "xenadmin-desktop", [("xenadmin-ui", None), ("gpui-kit", None)]),
            pkg("ext:prune", "prune"),
            pkg("ext:gpui-kit", "gpui-kit", [("gpui", None)]),
            pkg("ext:gpui", "gpui", [("gpui_macros", None)]),
            pkg("ext:gpui_macros", "gpui_macros"),
        ],
        "resolve": {
            "nodes": [
                node("ws:xenadmin-xapi"),
                node("ws:xenadmin-process"),
                node("ws:xenadmin-core", [("ws:xenadmin-xapi", None), ("ws:xenadmin-process", None)]),
                node("ws:xenadmin-ui", [("ws:xenadmin-core", None), ("ext:prune", None)]),
                node("ws:xenadmin-desktop", [("ws:xenadmin-ui", None), ("ext:gpui-kit", None)]),
                node("ext:prune"),
                node("ext:gpui-kit", [("ext:gpui", None)]),
                node("ext:gpui", [("ext:gpui_macros", None)]),
                node("ext:gpui_macros"),
            ]
        },
    }


class WorkspacePolicyTests(unittest.TestCase):
    def test_valid_baseline_passes(self) -> None:
        self.assertEqual(wp.check_manifests(minimal_root(), minimal_members()), [])
        self.assertEqual(wp.check_metadata(minimal_metadata()), [])

    def test_missing_dbg_macro_on_opt_out_member_fails(self) -> None:
        members = minimal_members()
        del members["crates/xenadmin-process/Cargo.toml"]["lints"]["clippy"]
        errors = wp.check_manifests(minimal_root(), members)
        self.assertTrue(any("dbg_macro" in e and "xenadmin-process" in e for e in errors), errors)

    def test_unallowlisted_crate_opting_out_of_workspace_lints_fails(self) -> None:
        members = minimal_members()
        members["crates/xenadmin-core/Cargo.toml"]["lints"] = {
            "rust": {"unsafe_code": "deny"},
            "clippy": {"dbg_macro": "deny"},
        }
        errors = wp.check_manifests(minimal_root(), members)
        self.assertTrue(any("xenadmin-core" in e and "workspace = true" in e for e in errors), errors)

    def test_unpinned_or_forbidden_gpui_kit_features_fail(self) -> None:
        root = minimal_root()
        root["workspace"]["dependencies"]["gpui-kit"] = {"version": "0.9.1", "features": ["gpui-fast"]}
        errors = wp.check_manifests(root, minimal_members())
        self.assertTrue(any("exact pin" in e for e in errors), errors)
        self.assertTrue(any("gpui-fast" in e for e in errors), errors)

        members = minimal_members()
        members["crates/xenadmin-desktop/Cargo.toml"]["dependencies"]["gpui-kit"] = "0.9.1"
        errors = wp.check_manifests(minimal_root(), members)
        self.assertTrue(any("exact `=` pin" in e for e in errors), errors)

        members = minimal_members()
        members["crates/xenadmin-desktop/Cargo.toml"]["features"] = {"extra": ["gpui-kit/syntect"]}
        errors = wp.check_manifests(minimal_root(), members)
        self.assertTrue(any("syntect" in e for e in errors), errors)

        members = minimal_members()
        members["crates/xenadmin-desktop/Cargo.toml"]["features"] = {"extra": ["gpui-kit?/decimal"]}
        errors = wp.check_manifests(minimal_root(), members)
        self.assertTrue(any("decimal" in e for e in errors), errors)

    def test_direct_gpui_dependency_in_desktop_fails(self) -> None:
        members = minimal_members()
        members["crates/xenadmin-desktop/Cargo.toml"]["dependencies"]["gpui"] = "0.2"
        errors = wp.check_manifests(minimal_root(), members)
        self.assertTrue(any("gpui" in e and "gpui-kit" in e for e in errors), errors)

    def test_underscore_toolkit_name_in_ui_fails_while_prune_passes(self) -> None:
        # Regression check for 1c84ac5 (prune false positive) and 11d89bb (gpui_macros).
        meta = minimal_metadata()
        self.assertEqual(wp.check_metadata(meta), [])

        bad = copy.deepcopy(meta)
        for n in bad["resolve"]["nodes"]:
            if n["id"] == "ws:xenadmin-ui":
                n["deps"].append({"pkg": "ext:gpui_macros", "dep_kinds": [{"kind": None}]})
        errors = wp.check_metadata(bad)
        self.assertTrue(any("xenadmin-ui" in e and "gpui_macros" in e for e in errors), errors)

    def test_rune_crate_anywhere_in_graph_fails(self) -> None:
        bad = minimal_metadata()
        bad["packages"].append({"id": "ext:rune_kit", "name": "rune_kit", "dependencies": []})
        bad["resolve"]["nodes"].append({"id": "ext:rune_kit", "deps": []})
        errors = wp.check_metadata(bad)
        self.assertTrue(any("rune_kit" in e for e in errors), errors)

    def test_direct_lgpl_dependency_outside_core_fails(self) -> None:
        bad = minimal_metadata()
        for p in bad["packages"]:
            if p["id"] == "ws:xenadmin-ui":
                p["dependencies"].append({"name": "xenadmin-xapi", "kind": None})
        errors = wp.check_metadata(bad)
        self.assertTrue(any("xenadmin-ui" in e and "xenadmin-xapi" in e for e in errors), errors)

    def test_unsafe_allow_inventory_catches_creep_and_stale_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, count in wp.EXPECTED_UNSAFE_ALLOWS.items():
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("#[allow(unsafe_code)]\n" * count, encoding="utf-8")
            members = [root / "crates/xenadmin-process", root / "crates/xenadmin-desktop"]
            self.assertEqual(wp.check_unsafe_allows(root, members), [])

            extra = root / "crates/xenadmin-desktop/src/new_unsafe.rs"
            extra.write_text("#[allow(unsafe_code)]\nfn f() {}\n", encoding="utf-8")
            errors = wp.check_unsafe_allows(root, members)
            self.assertTrue(any("new_unsafe.rs" in e for e in errors), errors)

            extra.write_text("#[expect(unsafe_code)]\nfn f() {}\n", encoding="utf-8")
            errors = wp.check_unsafe_allows(root, members)
            self.assertTrue(any("new_unsafe.rs" in e for e in errors), errors)

            extra.unlink()
            (root / "crates/xenadmin-process/src/lib.rs").write_text("fn clean() {}\n", encoding="utf-8")
            errors = wp.check_unsafe_allows(root, members)
            self.assertTrue(any("stale" in e and "xenadmin-process/src/lib.rs" in e for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
