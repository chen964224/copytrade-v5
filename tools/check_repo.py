#!/usr/bin/env python3
"""Offline repo self-check: syntax, local import closure, obvious secrets.

Runs in well under a second and needs no third-party packages.
"""
from __future__ import annotations

import ast
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKIP = {".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"}
THIRD_PARTY = {"pytest", "yaml", "requests", "futu"}

SCAN = [
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("api key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}")),
    ("github token", re.compile(r"\b(?:ghp|gho|ghs)_[A-Za-z0-9]{30,}")),
    ("aws key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("discord token", re.compile(r"[MN][A-Za-z0-9]{23,}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}")),
    ("absolute home path", re.compile(r"/home/[a-z0-9_-]+/")),
]


def py_files():
    for path in ROOT.rglob("*.py"):
        if any(part in SKIP for part in path.relative_to(ROOT).parts):
            continue
        yield path


def index():
    out = {}
    for path in py_files():
        rel = path.relative_to(ROOT).with_suffix("")
        name = ".".join(rel.parts)
        if name.endswith(".__init__"):
            name = name[: -len(".__init__")]
        out[name] = path
    return out


def check_syntax():
    bad = []
    for path in py_files():
        try:
            ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError as exc:
            bad.append(f"{path.relative_to(ROOT)}:{exc.lineno}: {exc.msg}")
    for path in ROOT.rglob("*.json"):
        if any(part in SKIP for part in path.parts):
            continue
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{path.relative_to(ROOT)}: {exc}")
    return bad


def check_imports(idx):
    tops = {name.split(".")[0] for name in idx}
    missing = []
    for path in py_files():
        rel = str(path.relative_to(ROOT))
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    base = rel[:-3].split("/")
                    base = base[:-node.level] if node.level <= len(base) else []
                    names.append(".".join(base + ([node.module] if node.module else [])))
                elif node.module:
                    names.append(node.module)
            elif isinstance(node, ast.Import):
                names.extend(alias.name for alias in node.names)
            for name in names:
                if not name:
                    continue
                top = name.split(".")[0]
                if top in THIRD_PARTY or top in sys.stdlib_module_names or top not in tops:
                    continue
                if name in idx or any(k.startswith(name + ".") for k in idx):
                    continue
                if (ROOT / name.replace(".", "/") / "__init__.py").exists():
                    continue
                missing.append(f"{rel} -> {name}")
    return missing


def check_secrets():
    hits = []
    self_path = pathlib.Path(__file__).resolve()
    for path in list(py_files()) + list(ROOT.rglob("*.json")) + list(ROOT.rglob("*.yml")):
        if path.resolve() == self_path or any(part in SKIP for part in path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for name, pattern in SCAN:
            match = pattern.search(text)
            if match:
                hits.append(f"{path.relative_to(ROOT)}: {name}")
    return hits


def main() -> int:
    idx = index()
    syntax, imports, secrets = check_syntax(), check_imports(idx), check_secrets()
    for label, rows in (("syntax", syntax), ("imports", imports), ("secrets", secrets)):
        print(f"{label}: {len(rows)} problem(s)")
        for row in rows[:20]:
            print("  -", row)
    return 1 if (syntax or imports or secrets) else 0


if __name__ == "__main__":
    sys.exit(main())
