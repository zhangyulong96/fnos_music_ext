#!/usr/bin/env python3
"""Rename fnmusic-ext to an independent App Center id in staged package files and paths."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

CANONICAL_APP_ID = "fnmusic-ext"
BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".ttf", ".otf",
    ".xz", ".gz", ".zip", ".tar", ".tgz", ".jar", ".wheel", ".whl", ".so", ".dylib",
    ".dll", ".exe", ".bin", ".class", ".pyc", ".db", ".sqlite", ".sqlite3", ".mp3",
    ".mp4", ".flac", ".ogg",
}


def validate_app_id(value: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,47}", value) or value.endswith("-"):
        raise ValueError("app id 需为小写字母开头，只含小写字母、数字和连字符，长度 2..48")
    return value


def rewrite_paths(paths: list[Path], app_id: str) -> tuple[int, int]:
    app_id = validate_app_id(app_id)
    old = CANONICAL_APP_ID.encode("utf-8")
    new = app_id.encode("utf-8")
    changed = scanned = 0

    def visit(path: Path) -> None:
        nonlocal changed, scanned
        if path.is_symlink():
            return
        if path.is_dir():
            for child in sorted(path.rglob("*")):
                if child.is_file() and not child.is_symlink():
                    visit(child)
            return
        if not path.is_file() or path.suffix.lower() in BINARY_SUFFIXES:
            return
        scanned += 1
        data = path.read_bytes()
        rename_unit = path.name == "fnmusic-ext.service" and app_id != CANONICAL_APP_ID

        def rename_service_template() -> None:
            if not rename_unit:
                return
            destination = path.with_name(f"{app_id}.service")
            if destination.exists():
                raise ValueError(f"无法重命名 unit 模板，目标已存在: {destination}")
            path.rename(destination)

        if b"\x00" in data[:4096] or old not in data:
            rename_service_template()
            return
        if app_id != CANONICAL_APP_ID and new in data:
            # 已改名的文件再次处理时跳过；同时混有两套 id 则说明构建输入有歧义。
            if old not in data.replace(new, b""):
                rename_service_template()
                return
            raise ValueError(f"文件同时包含 {CANONICAL_APP_ID} 与 {app_id}: {path}")
        updated = data.replace(old, new)
        if updated != data:
            path.write_bytes(updated)
            changed += 1
        # 文件内容中的 unit 名已经替换；模板文件名也必须同步，否则 fork 包的
        # takeover render-unit 会仍去找 fnmusic-ext.service 而报 FileNotFoundError。
        rename_service_template()

    for root in paths:
        visit(root)
    return scanned, changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="独立应用包阶段：替换暂存文件中的应用标识")
    parser.add_argument("--app-id", required=True, help="目标 App Center 应用名，例如 fnmusic-ext-fork")
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args(argv)
    try:
        scanned, changed = rewrite_paths(args.paths, args.app_id)
    except (OSError, ValueError) as exc:
        print(f"[app-id] {exc}", file=sys.stderr)
        return 2
    print(f"[app-id] {args.app_id}: 检查 {scanned} 个文本文件，改名 {changed} 个")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
