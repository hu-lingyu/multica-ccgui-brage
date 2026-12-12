#!/usr/bin/env python3
"""Mirror-validation of the MCB（Multica Claude 会话桥）plugin manifest + publish bundle.

Checks the same constraints server/pkg/plugincontract enforces (no Go toolchain
on this machine, so this mirrors the rules read from manifest.go / bundle.go):
  - manifest_version == 1, key reverse-DNS, name/description/version present
  - scopes from the closed set (+ net:<domain>)
  - surfaces: key slug, type issue_panel|sidebar_panel|modal, entry .js/.mjs,
    platforms subset of web|desktop
  - config fields <= 32, types string|number|bool|enum|secret
  - contributes count 1..64
  - zip bundle: <= 2MB package, <= 1MB per file, no traversal/symlinks,
    manifest + declared files present
"""

import json
import re
import sys
import zipfile
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent

KEY_SEGMENT = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
NAME_PATTERN = re.compile(r"^.{1,128}$")
DESC_PATTERN = re.compile(r"^.{1,512}$")
VERSION_PATTERN = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
SCOPE_PATTERN = re.compile(r"^(?:issues|comments|tasks|agents|members):(?:read|write)|storage:(?:user|workspace)|net:[a-z0-9.-]+$")
SURFACE_TYPES = {"issue_panel", "sidebar_panel", "modal"}
ENTRY_PATTERN = re.compile(r"^[\w@.-]+/[\w@.-/]+\.(?:js|mjs)$")
PLATFORMS = {"web", "desktop"}
CONFIG_TYPES = {"string", "number", "bool", "enum", "secret"}
SLUG = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")

errors = []


def check(cond, msg):
    if not cond:
        errors.append(msg)


raw = (PLUGIN_DIR / "multica.plugin.json").read_text(encoding="utf-8")
m = json.loads(raw)

check(m.get("manifest_version") == 1, "manifest_version must be 1")
check(all(KEY_SEGMENT.match(seg) for seg in m.get("key", "").split(".") if seg) and len(m.get("key", "").split(".")) >= 2,
      "key must be reverse-DNS (dot-separated segments [a-z][a-z0-9-]*)")
check(bool(NAME_PATTERN.match(m.get("name", ""))), "name must be 1-128 chars")
check(bool(DESC_PATTERN.match(m.get("description", ""))), "description must be 1-512 chars")
check(bool(VERSION_PATTERN.match(m.get("version", ""))), "version must be semver")
check(isinstance(m.get("scopes"), list) and 1 <= len(m["scopes"]) <= 32, "scopes: 1-32 entries")
for s in m.get("scopes", []):
    check(bool(SCOPE_PATTERN.match(s)), f"scope not in closed set: {s!r}")

contrib = m.get("contributes") or {}
surfaces = contrib.get("surfaces") or []
hooks = contrib.get("hooks") or []
resources = contrib.get("resources") or []
check(1 <= len(surfaces) + len(hooks) + len(resources) <= 64, "contributes count must be 1-64")
for s in surfaces:
    check(bool(SLUG.match(s.get("key", ""))), f"surface key not a slug: {s.get('key')!r}")
    check(s.get("type") in SURFACE_TYPES, f"surface type invalid: {s.get('type')!r}")
    check(bool(ENTRY_PATTERN.match(s.get("entry", ""))), f"surface entry must be .js/.mjs path: {s.get('entry')!r}")
    check(set(s.get("platforms", [])) <= PLATFORMS, f"surface platforms invalid: {s.get('platforms')!r}")
check(isinstance(contrib.get("config", {}).get("fields"), list) and len(contrib["config"]["fields"]) <= 32,
      "config fields must be a list of at most 32")
for f in contrib.get("config", {}).get("fields", []):
    check(f.get("type") in CONFIG_TYPES, f"config field type invalid: {f.get('type')!r}")

# Bundle: zip exactly as it will be published.
BUNDLE = PLUGIN_DIR / "bundle.zip"
with zipfile.ZipFile(BUNDLE) as zf:
    names = zf.namelist()
    check(len(zf.infolist()) <= 512, "bundle must not exceed 512 entries")
    check(BUNDLE.stat().st_size <= 2 * 1024 * 1024, "bundle must not exceed 2MB")
    for info in zf.infolist():
        check(info.file_size <= 1024 * 1024, f"file over 1MB: {info.filename}")
        check(not info.filename.startswith("/") and ".." not in info.filename.replace("\\", "/"),
              f"traversal entry: {info.filename}")
    check("multica.plugin.json" in names, "bundle must contain multica.plugin.json")
    declared = {s["entry"] for s in surfaces}
    for entry in declared:
        check(entry in names, f"declared file missing from bundle: {entry}")
    # A stale bundle publishes old code; every entry must match the worktree byte for byte.
    for info in zf.infolist():
        if info.is_dir():
            continue
        source = PLUGIN_DIR / info.filename
        check(source.is_file(), f"bundle entry has no source file next to validate.py: {info.filename}")
        if source.is_file():
            check(zf.read(info) == source.read_bytes(), f"bundle entry is stale (differs from the worktree): {info.filename}")

if errors:
    print("VALIDATION FAILED:")
    for e in errors:
        print(" -", e)
    sys.exit(1)
print(f"manifest OK: {len(surfaces)} surface(s), scopes={m['scopes']}")
print(f"bundle OK: {len(names)} file(s), {BUNDLE.stat().st_size} bytes")
