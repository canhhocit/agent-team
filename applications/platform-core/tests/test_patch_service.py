import pytest

from app.services.patch_service import (
    PatchApplyError,
    PatchService,
    SearchReplacePatch,
    parse_search_replace_patches,
)


def test_parse_patch_json_keeps_explicit_field_names():
    patches = parse_search_replace_patches(
        '```patch-json\n[{"file_path":"app.py","search_block":"old\\\\n",'
        '"replace_block":"new\\\\n"}]\n```'
    )

    assert patches == [SearchReplacePatch("app.py", "old\\n", "new\\n")]


def test_patch_service_applies_unique_patch_and_creates_new_file(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    existing = source / "app.py"
    existing.write_text("def value():\n    return 1\n", encoding="utf-8")
    patch = SearchReplacePatch(
        file_path="app.py",
        search_block="    return 1\n",
        replace_block="    return 2\n",
    )

    written = PatchService().apply_changes(
        source,
        [patch],
        {"tests/test_value.py": "def test_value():\n    assert True\n"},
    )

    assert set(written) == {"app.py", "tests/test_value.py"}
    assert existing.read_text(encoding="utf-8") == "def value():\n    return 2\n"
    assert (source / "tests" / "test_value.py").is_file()


def test_patch_service_rejects_unmatched_search_without_writing(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    target = source / "app.py"
    original = "def value():\n    return 1\n"
    target.write_text(original, encoding="utf-8")

    with pytest.raises(PatchApplyError, match="matched 0 times"):
        PatchService().apply_changes(
            source,
            [SearchReplacePatch("app.py", "return 3", "return 4")],
            {},
        )

    assert target.read_text(encoding="utf-8") == original


def test_patch_service_rejects_ambiguous_search(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    target = source / "app.py"
    original = "VALUE = 1\nVALUE = 1\n"
    target.write_text(original, encoding="utf-8")

    with pytest.raises(PatchApplyError, match="matched 2 times"):
        PatchService().apply_changes(
            source,
            [SearchReplacePatch("app.py", "VALUE = 1", "VALUE = 2")],
            {},
        )

    assert target.read_text(encoding="utf-8") == original


def test_patch_service_rolls_back_python_syntax_error(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    target = source / "app.py"
    original = "def value():\n    return 1\n"
    target.write_text(original, encoding="utf-8")

    with pytest.raises(PatchApplyError, match="Python syntax error"):
        PatchService().apply_changes(
            source,
            [SearchReplacePatch("app.py", "    return 1\n", "    if:\n")],
            {},
        )

    assert target.read_text(encoding="utf-8") == original


def test_patch_service_blocks_path_traversal(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    outside = tmp_path / "outside.py"

    with pytest.raises(PatchApplyError, match="Disallowed workspace path"):
        PatchService().apply_changes(
            source,
            [],
            {"../outside.py": "print('not written')\n"},
        )

    assert not outside.exists()


def test_patch_service_rolls_back_after_workspace_writer_raises_oserror(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    existing = source / "app.py"
    original = "def value():\n    return 1\n"
    existing.write_text(original, encoding="utf-8")
    new_file = source / "nested" / "new.py"

    def write_then_fail(root, files):
        existing.write_text(files["app.py"], encoding="utf-8")
        new_file.parent.mkdir(parents=True)
        new_file.write_text(files["nested/new.py"], encoding="utf-8")
        raise OSError("simulated disk failure")

    monkeypatch.setattr("app.services.patch_service.write_workspace_files", write_then_fail)

    with pytest.raises(PatchApplyError, match="Could not write workspace changes"):
        PatchService().apply_changes(
            source,
            [SearchReplacePatch("app.py", "return 1", "return 2")],
            {"nested/new.py": "VALUE = 1\n"},
        )

    assert existing.read_text(encoding="utf-8") == original
    assert not new_file.exists()
