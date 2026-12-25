"""独立应用包 staging 改名工具测试。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

FPK_DIR = Path(__file__).resolve().parents[1] / "fpk"
_spec = importlib.util.spec_from_file_location("apply_app_id", FPK_DIR / "apply_app_id.py")
apply_app_id = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(apply_app_id)


def test_rewrites_text_preserves_binary_and_is_idempotent(tmp_path):
    script = tmp_path / "run.sh"
    binary = tmp_path / "icon.png"
    script.write_bytes(b"#!/bin/bash\n# fnmusic-ext service\nread -r x <<< 'fnmusic-ext'\n")
    binary.write_bytes(b"\x89PNG\x00fnmusic-ext")

    scanned, changed = apply_app_id.rewrite_paths([tmp_path], "fnmusic-ext-fork")
    assert scanned == 1 and changed == 1
    assert script.read_bytes() == b"#!/bin/bash\n# fnmusic-ext-fork service\nread -r x <<< 'fnmusic-ext-fork'\n"
    assert binary.read_bytes() == b"\x89PNG\x00fnmusic-ext"

    scanned, changed = apply_app_id.rewrite_paths([tmp_path], "fnmusic-ext-fork")
    assert scanned == 1 and changed == 0
    assert b"fork-fork" not in script.read_bytes()


def test_canonical_id_is_a_noop(tmp_path):
    path = tmp_path / "app.txt"
    path.write_bytes(b"fnmusic-ext")
    assert apply_app_id.rewrite_paths([path], "fnmusic-ext") == (1, 0)
    assert path.read_bytes() == b"fnmusic-ext"


def test_renames_service_template_and_stays_idempotent(tmp_path):
    unit = tmp_path / "fnmusic-ext.service"
    unit.write_text(
        "Description=fnmusic-ext service\nExecStart=/bin/systemctl restart fnmusic-ext.service\n",
        encoding="utf-8",
    )
    script = tmp_path / "extend.sh"
    script.write_text("sudo systemctl restart fnmusic-ext.service\n", encoding="utf-8")

    scanned, changed = apply_app_id.rewrite_paths([tmp_path], "fnmusic-ext-fork")
    renamed = tmp_path / "fnmusic-ext-fork.service"
    assert scanned == 2 and changed == 2
    assert not unit.exists() and renamed.is_file()
    assert "fnmusic-ext-fork.service" in renamed.read_text(encoding="utf-8")
    assert "fnmusic-ext-fork.service" in script.read_text(encoding="utf-8")

    assert apply_app_id.rewrite_paths([tmp_path], "fnmusic-ext-fork") == (2, 0)
    assert renamed.is_file() and not unit.exists()
    assert "fnmusic-ext-fork-fork" not in renamed.read_text(encoding="utf-8")


@pytest.mark.parametrize("bad", ["FnmExt", "fnmusic_ext", "-fnmusic", "fnmusic-", "a", ""])
def test_rejects_invalid_app_id(bad):
    with pytest.raises(ValueError):
        apply_app_id.validate_app_id(bad)
