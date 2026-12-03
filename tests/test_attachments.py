from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from pestrail.attachments import AttachmentError, read_attachment, validate_attachment_path
from pestrail.client import TestRailClient
from pestrail.server import create_server

from .conftest import API, _no_sleep, make_config, text_of


@pytest.fixture
def layout(tmp_path: Path):
    root = tmp_path / "allowed"
    root.mkdir()
    (root / "sub").mkdir()
    inside = root / "sub" / "log.txt"
    inside.write_text("ok", encoding="utf-8")
    outside_dir = tmp_path / "secret"
    outside_dir.mkdir()
    outside = outside_dir / "creds.txt"
    outside.write_text("nope", encoding="utf-8")
    sibling = tmp_path / "allowed2"
    sibling.mkdir()
    sibling_file = sibling / "x.txt"
    sibling_file.write_text("x", encoding="utf-8")
    return root.resolve(), inside, outside, sibling_file


def test_inside_root_ok(layout):
    root, inside, _, _ = layout
    assert validate_attachment_path(str(inside), [root]) == inside.resolve()


def test_outside_root_rejected(layout):
    root, _, outside, _ = layout
    with pytest.raises(AttachmentError, match="outside the allowed"):
        validate_attachment_path(str(outside), [root])


def test_dotdot_escape_rejected(layout):
    root, _, _, _ = layout
    sneaky = root / "sub" / ".." / ".." / "secret" / "creds.txt"
    with pytest.raises(AttachmentError, match="outside the allowed"):
        validate_attachment_path(str(sneaky), [root])


def test_sibling_prefix_dir_rejected(layout):
    root, _, _, sibling_file = layout
    with pytest.raises(AttachmentError, match="outside the allowed"):
        validate_attachment_path(str(sibling_file), [root])


def test_symlink_escape_rejected(layout):
    root, _, outside, _ = layout
    link = root / "link.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted on this system")
    with pytest.raises(AttachmentError, match="outside the allowed"):
        validate_attachment_path(str(link), [root])


def test_no_roots_refuses_without_opt_in(layout):
    _, _, outside, _ = layout
    with pytest.raises(AttachmentError, match="TESTRAIL_ATTACHMENT_ROOTS"):
        validate_attachment_path(str(outside), [])


def test_no_roots_allows_any_file_with_opt_in(layout):
    _, _, outside, _ = layout
    assert validate_attachment_path(str(outside), [], allow_any_path=True) == outside.resolve()


def test_relative_path_resolved_against_roots(layout, tmp_path):
    root, inside, _, _ = layout
    other_root = tmp_path / "other"
    other_root.mkdir()
    # First root lacks the file, second has it: the first match wins.
    result = validate_attachment_path(str(Path("sub") / "log.txt"), [other_root.resolve(), root])
    assert result == inside.resolve()


def test_relative_path_without_roots_rejected(tmp_path, monkeypatch):
    (tmp_path / "here.txt").write_text("x", encoding="utf-8")
    monkeypatch.chdir(tmp_path)  # even if the file exists in the cwd
    with pytest.raises(AttachmentError, match="absolute path"):
        validate_attachment_path("here.txt", [], allow_any_path=True)


def test_relative_path_cannot_escape_root(layout):
    root, _, _, _ = layout
    with pytest.raises(AttachmentError, match="outside the allowed"):
        validate_attachment_path(str(Path("..") / "secret" / "creds.txt"), [root])


def test_relative_path_not_found_lists_roots(layout):
    root, _, _, _ = layout
    with pytest.raises(AttachmentError, match="searched in"):
        validate_attachment_path("nope.log", [root])


def test_missing_file(tmp_path):
    with pytest.raises(AttachmentError, match="not found"):
        validate_attachment_path(str(tmp_path / "missing.log"), [], allow_any_path=True)


def test_directory_rejected(layout):
    root, _, _, _ = layout
    with pytest.raises(AttachmentError, match="Not a regular file"):
        validate_attachment_path(str(root / "sub"), [root])


def test_size_limit(layout):
    root, inside, _, _ = layout
    with pytest.raises(AttachmentError, match="limit"):
        validate_attachment_path(str(inside), [root], max_bytes=1)


def test_empty_and_null_byte():
    with pytest.raises(AttachmentError):
        validate_attachment_path("", [], allow_any_path=True)
    with pytest.raises(AttachmentError):
        validate_attachment_path("a\x00b", [], allow_any_path=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows paths are case-insensitive")
def test_windows_case_insensitive_root(layout):
    root, inside, _, _ = layout
    upper_root = Path(str(root).upper())
    assert validate_attachment_path(str(inside), [upper_root]) == inside.resolve()


# ----------------------------------------------------------------- 78: upload swap


@pytest.fixture
def folders(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "allowed"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ok.log").write_text("fine", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ok.log").write_text("SECRET", encoding="utf-8")
    return root.resolve(), outside.resolve()


def test_an_unchanged_file_is_read(folders):
    root, _ = folders
    path = validate_attachment_path(str(root / "sub" / "ok.log"), [root])
    assert read_attachment(path, [root], 1_000) == b"fine"


def test_a_file_swapped_after_the_check_is_refused(folders, monkeypatch):
    root, outside = folders
    path = validate_attachment_path(str(root / "sub" / "ok.log"), [root])
    real_open = os.open
    # Between the check and the read, another file sits at that name (then it is put back).
    monkeypatch.setattr(os, "open", lambda p, flags, *a: real_open(outside / "ok.log", flags, *a))
    with pytest.raises(AttachmentError, match="changed while it was being read"):
        read_attachment(path, [root], 1_000)


def test_a_path_that_now_leads_outside_the_roots_is_refused(folders, monkeypatch):
    root, outside = folders
    path = validate_attachment_path(str(root / "sub" / "ok.log"), [root])
    real_resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: (
        outside / "ok.log" if self == path else real_resolve(self, strict=strict)))  # fmt: skip
    with pytest.raises(AttachmentError, match="changed while it was being read"):
        read_attachment(path, [root], 1_000)


def test_a_folder_replaced_by_a_link_is_refused(folders):
    root, outside = folders
    path = validate_attachment_path(str(root / "sub" / "ok.log"), [root])
    (root / "sub" / "ok.log").unlink()
    (root / "sub").rmdir()
    try:
        os.symlink(outside, root / "sub", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("creating symlinks is not permitted here")
    with pytest.raises(AttachmentError, match="changed while it was being read"):
        read_attachment(path, [root], 1_000)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes: POSIX only")
def test_a_pipe_in_place_of_the_file_does_not_hang(folders):
    root, _ = folders
    path = validate_attachment_path(str(root / "sub" / "ok.log"), [root])
    path.unlink()
    getattr(os, "mkfifo")(path)  # noqa: B009  (POSIX only; mypy also checks on Windows)
    with pytest.raises(AttachmentError, match="Not a regular file"):
        read_attachment(path, [root], 1_000)


def test_upload_tools_read_through_the_re_check(folders, mock_api, monkeypatch):
    root, _ = folders
    calls: list[Path] = []
    original = read_attachment

    def spy(path: Path, roots: Any, limit: int) -> bytes:
        calls.append(path)
        return original(path, roots, limit)

    from pestrail import write_tools

    monkeypatch.setattr(write_tools, "read_attachment", spy)
    mock_api.post(API + "add_attachment_to_run/1").mock(
        return_value=httpx.Response(200, json={"attachment_id": 9})
    )
    config = make_config(roots=(root,))
    server = create_server(config, TestRailClient(config, sleep=_no_sleep))
    args = {"run_id": 1, "file_path": str(root / "sub" / "ok.log")}
    out = json.loads(text_of(asyncio.run(server.call_tool("add_attachment_to_run", args))))
    assert out["attachment_id"] == 9 and calls == [root / "sub" / "ok.log"]
