#!/usr/bin/env python3
"""Enforces workspace architecture, licensing, dependency-pin, and lint invariants.

Reads `cargo metadata --format-version 1 --locked`, workspace/member `Cargo.toml`
manifests, and workspace Rust sources. Fails with an actionable message naming
the fix for any violation.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_GPUI_KIT_FEATURES = frozenset(
    {"gpui-fast", "tree-sitter", "syntect", "speech", "decimal"}
)
UNSAFE_DENY_ALLOWED_CRATES = frozenset({"xenadmin-desktop", "xenadmin-process"})
LGPL_CRATE = "xenadmin-xapi"
LGPL_LICENSE = "LGPL-2.1-only WITH OCaml-LGPL-linking-exception"
DIRECT_XAPI_CONSUMERS = frozenset({"xenadmin-core"})

# Accounted #[allow(unsafe_code)] sites (relative path -> count).
# Keeping exact counts catches both unreviewed growth and stale entries.
EXPECTED_UNSAFE_ALLOWS: dict[str, int] = {
    "crates/xenadmin-process/src/lib.rs": 1,
    "crates/xenadmin-desktop/src/wayland_activate.rs": 3,
    "crates/xenadmin-desktop/src/wayland_keys.rs": 3,
}

TOOLKIT_EXACT = frozenset({"gpui", "rune", "winit", "wayland-client", "wayland-protocols"})
TOOLKIT_PREFIXES = ("gpui-", "gpui_", "rune-", "rune_")
ALLOW_UNSAFE_RE = re.compile(r"#!?\s*\[\s*(?:allow|expect)\s*\([^)]*\bunsafe_code\b[^)]*\)\s*\]")


def is_rune_crate(name: str) -> bool:
    low = name.lower()
    return low == "rune" or low.startswith(("rune-", "rune_"))


def is_toolkit_crate(name: str) -> bool:
    low = name.lower()
    return low in TOOLKIT_EXACT or low.startswith(TOOLKIT_PREFIXES)


def load_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def load_cargo_metadata(repo_root: Path) -> dict[str, Any]:
    proc = subprocess.run(
        ["cargo", "metadata", "--format-version", "1", "--locked"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


def lint_level(entry: Any) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        level = entry.get("level")
        return level if isinstance(level, str) else None
    return None


def normal_transitive_deps(metadata: dict[str, Any], root_name: str) -> set[str]:
    packages_by_id = {pkg["id"]: pkg for pkg in metadata["packages"]}
    nodes_by_id = {node["id"]: node for node in metadata["resolve"]["nodes"]}
    root_ids = [
        pkg["id"]
        for pkg in metadata["packages"]
        if pkg["name"] == root_name and pkg["id"] in metadata["workspace_members"]
    ]
    if len(root_ids) != 1:
        raise RuntimeError(f"expected one workspace package named {root_name!r}, found {len(root_ids)}")
    visited: set[str] = set()
    stack = [root_ids[0]]
    while stack:
        current = stack.pop()
        node = nodes_by_id[current]
        for dep in node.get("deps", []):
            dep_kinds = dep.get("dep_kinds", [])
            # Normal dependencies have kind == None (dev is "dev", build is "build").
            if dep_kinds and not any(k.get("kind") is None for k in dep_kinds):
                continue
            dep_id = dep["pkg"]
            if dep_id not in visited:
                visited.add(dep_id)
                stack.append(dep_id)
    return {packages_by_id[pkg_id]["name"] for pkg_id in visited}


def check_manifests(root_manifest: dict[str, Any], member_manifests: dict[str, dict[str, Any]]) -> list[str]:
    errors: list[str] = []

    ws_lints = root_manifest.get("workspace", {}).get("lints", {})
    if lint_level(ws_lints.get("rust", {}).get("unsafe_code")) != "forbid":
        errors.append(
            "Cargo.toml: [workspace.lints.rust] must set unsafe_code = \"forbid\""
        )
    if lint_level(ws_lints.get("clippy", {}).get("dbg_macro")) != "deny":
        errors.append(
            "Cargo.toml: [workspace.lints.clippy] must set dbg_macro = \"deny\""
        )

    ws_deps = root_manifest.get("workspace", {}).get("dependencies", {})
    gpui_kit = ws_deps.get("gpui-kit")
    gpui_kit_version = gpui_kit if isinstance(gpui_kit, str) else (
        gpui_kit.get("version") if isinstance(gpui_kit, dict) else None
    )
    if not isinstance(gpui_kit_version, str) or not gpui_kit_version.startswith("="):
        errors.append(
            "Cargo.toml: [workspace.dependencies].gpui-kit must be an exact pin (e.g. version = \"=0.9.1\")"
        )
    if isinstance(gpui_kit, dict):
        bad = sorted(set(gpui_kit.get("features", [])) & FORBIDDEN_GPUI_KIT_FEATURES)
        if bad:
            errors.append(
                f"Cargo.toml: gpui-kit enables forbidden feature(s) {', '.join(bad)}; remove them"
            )

    ws_license = root_manifest.get("workspace", {}).get("package", {}).get("license")
    if ws_license != "MIT":
        errors.append(f"Cargo.toml: [workspace.package].license must be \"MIT\", got {ws_license!r}")

    for rel_path, manifest in sorted(member_manifests.items()):
        pkg = manifest.get("package", {})
        name = pkg.get("name", rel_path)

        # License isolation.
        raw_license = pkg.get("license")
        effective_license = (
            ws_license
            if isinstance(raw_license, dict) and raw_license.get("workspace") is True
            else raw_license
        )
        if name == LGPL_CRATE:
            if effective_license != LGPL_LICENSE:
                errors.append(
                    f"{rel_path}: {name} must keep license = {LGPL_LICENSE!r} (got {effective_license!r})"
                )
        elif effective_license != "MIT":
            errors.append(
                f"{rel_path}: {name} must be MIT-licensed (got {effective_license!r}); keep LGPL material inside {LGPL_CRATE}"
            )

        # Lint parity across members.
        lints = manifest.get("lints", {})
        inherits_ws = lints.get("workspace") is True
        if name not in UNSAFE_DENY_ALLOWED_CRATES:
            if not inherits_ws:
                errors.append(
                    f"{rel_path}: {name} must inherit workspace lints via `[lints] workspace = true`"
                )
        else:
            if not inherits_ws:
                unsafe_lvl = lint_level(lints.get("rust", {}).get("unsafe_code"))
                if unsafe_lvl not in ("deny", "forbid"):
                    errors.append(
                        f"{rel_path}: {name} must set `[lints.rust] unsafe_code = \"deny\"` (or \"forbid\")"
                    )
                ws_clippy = ws_lints.get("clippy", {})
                member_clippy = lints.get("clippy", {})
                for lint_name, expected_spec in sorted(ws_clippy.items()):
                    expected_lvl = lint_level(expected_spec)
                    if expected_lvl is None:
                        continue
                    if lint_level(member_clippy.get(lint_name)) != expected_lvl:
                        errors.append(
                            f"{rel_path}: {name} opts out of `[lints] workspace = true` and is missing `[lints.clippy] {lint_name} = \"{expected_lvl}\"`; add `[lints.clippy]\\n{lint_name} = \"{expected_lvl}\"`"
                        )

        # Check forbidden gpui-kit features and direct gpui dependencies in every dependency section.
        for section in ("dependencies", "dev-dependencies", "build-dependencies"):
            deps = manifest.get(section, {})
            if "gpui" in deps:
                errors.append(
                    f"{rel_path}: [{section}] must not depend directly on `gpui`; depend on `gpui-kit` instead"
                )
            kit_spec = deps.get("gpui-kit")
            if isinstance(kit_spec, str):
                if not kit_spec.startswith("="):
                    errors.append(
                        f"{rel_path}: [{section}].gpui-kit must use `workspace = true` or an exact `=` pin"
                    )
            elif isinstance(kit_spec, dict):
                bad = sorted(set(kit_spec.get("features", [])) & FORBIDDEN_GPUI_KIT_FEATURES)
                if bad:
                    errors.append(
                        f"{rel_path}: [{section}].gpui-kit enables forbidden feature(s) {', '.join(bad)}; remove them"
                    )
                if not kit_spec.get("workspace") and not str(kit_spec.get("version", "")).startswith("="):
                    errors.append(
                        f"{rel_path}: [{section}].gpui-kit must use `workspace = true` or an exact `=` pin"
                    )

        for feat_name, feat_values in manifest.get("features", {}).items():
            for item in feat_values:
                if isinstance(item, str) and item.startswith(("gpui-kit/", "gpui-kit?/")):
                    feat = item.split("/", 1)[1]
                    if feat in FORBIDDEN_GPUI_KIT_FEATURES:
                        errors.append(
                            f"{rel_path}: [features].{feat_name} enables forbidden gpui-kit feature {feat!r}; remove it"
                        )

    return errors


def check_metadata(metadata: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    workspace_ids = set(metadata["workspace_members"])
    packages_by_id = {pkg["id"]: pkg for pkg in metadata["packages"]}

    # No Rune crate anywhere in the resolved workspace graph.
    rune_pkgs = sorted({pkg["name"] for pkg in metadata["packages"] if is_rune_crate(pkg["name"])})
    if rune_pkgs:
        errors.append(
            f"workspace dependency graph contains Rune crate(s): {', '.join(rune_pkgs)}; remove them (Gate G5)"
        )

    # xenadmin-ui must remain free of any UI toolkit or desktop crate.
    ui_deps = normal_transitive_deps(metadata, "xenadmin-ui")
    bad_ui = sorted(d for d in ui_deps if is_toolkit_crate(d) or d == "xenadmin-desktop")
    if bad_ui:
        errors.append(
            f"xenadmin-ui normal dependency tree contains UI toolkit/desktop crate(s): {', '.join(bad_ui)}; move toolkit usage into xenadmin-desktop"
        )

    # xenadmin-core must not depend on UI or desktop or any UI toolkit.
    core_deps = normal_transitive_deps(metadata, "xenadmin-core")
    bad_core = sorted(
        d for d in core_deps if is_toolkit_crate(d) or d in ("xenadmin-ui", "xenadmin-desktop")
    )
    if bad_core:
        errors.append(
            f"xenadmin-core normal dependency tree contains UI/toolkit crate(s): {', '.join(bad_core)}"
        )

    # Self-check: xenadmin-desktop actually brings gpui-kit so the toolkit matcher cannot pass empty.
    desktop_deps = normal_transitive_deps(metadata, "xenadmin-desktop")
    if not any(is_toolkit_crate(d) for d in desktop_deps) or "gpui-kit" not in desktop_deps:
        errors.append(
            "guard self-check failed: xenadmin-desktop normal dependency tree does not include gpui-kit"
        )

    # Only xenadmin-core may directly depend on the LGPL crate xenadmin-xapi.
    for pkg_id in workspace_ids:
        pkg = packages_by_id[pkg_id]
        name = pkg["name"]
        direct_normal = {
            dep["name"] for dep in pkg.get("dependencies", []) if dep.get("kind") is None
        }
        if LGPL_CRATE in direct_normal and name not in DIRECT_XAPI_CONSUMERS:
            errors.append(
                f"{name} depends directly on LGPL crate {LGPL_CRATE}; only {', '.join(sorted(DIRECT_XAPI_CONSUMERS))} may depend directly on {LGPL_CRATE}"
            )
        if name == "xenadmin-desktop" and "gpui" in direct_normal:
            errors.append(
                "xenadmin-desktop depends directly on `gpui`; use `gpui-kit` instead"
            )

    return errors


def check_unsafe_allows(repo_root: Path, member_dirs: list[Path]) -> list[str]:
    errors: list[str] = []
    found: dict[str, int] = {}
    for member_dir in member_dirs:
        for rs_file in sorted(member_dir.rglob("*.rs")):
            text = rs_file.read_text(encoding="utf-8")
            count = len(ALLOW_UNSAFE_RE.findall(text))
            if count:
                rel = rs_file.relative_to(repo_root).as_posix()
                found[rel] = count

    for path, count in sorted(found.items()):
        expected = EXPECTED_UNSAFE_ALLOWS.get(path)
        if expected is None:
            errors.append(
                f"{path}: found {count} unreviewed `#[allow(unsafe_code)]` attribute(s); remove unsafe code or document and allowlist it in scripts/workspace_policy.py"
            )
        elif count != expected:
            errors.append(
                f"{path}: expected {expected} `#[allow(unsafe_code)]` attribute(s), found {count}; update scripts/workspace_policy.py if reviewed"
            )

    for path, expected in sorted(EXPECTED_UNSAFE_ALLOWS.items()):
        if path not in found:
            errors.append(
                f"{path}: listed for {expected} `#[allow(unsafe_code)]` attribute(s) in scripts/workspace_policy.py but none exist; remove stale entry"
            )

    return errors


def main(repo_root: Path = REPO_ROOT) -> int:
    root_manifest = load_toml(repo_root / "Cargo.toml")
    member_paths = root_manifest.get("workspace", {}).get("members", [])
    member_manifests = {
        f"{member}/Cargo.toml": load_toml(repo_root / member / "Cargo.toml")
        for member in member_paths
    }
    metadata = load_cargo_metadata(repo_root)

    errors: list[str] = []
    errors.extend(check_manifests(root_manifest, member_manifests))
    errors.extend(check_metadata(metadata))
    errors.extend(check_unsafe_allows(repo_root, [repo_root / m for m in member_paths]))

    if errors:
        for error in errors:
            print(f"workspace_policy: {error}", file=sys.stderr)
        return 1

    print(
        f"workspace_policy: ok ({len(member_paths)} members, "
        f"{sum(EXPECTED_UNSAFE_ALLOWS.values())} accounted unsafe_code allows)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
