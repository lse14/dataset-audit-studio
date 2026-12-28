import hashlib
import json
import shutil
from pathlib import Path

import pytest
from dataset_audit_studio.export.rewrite import backup_root, execute_rewrite, restore_latest_backup


def test_rewrite_backup_moves_and_restores_files(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    image = source / "artist" / "sample.png"
    image.parent.mkdir()
    image.write_bytes(b"image")
    annotation = image.with_suffix(".txt")
    annotation.write_text("tags", encoding="utf-8")
    latent = image.with_suffix(".npz")
    latent.write_bytes(b"latent")

    result = execute_rewrite(
        source,
        "f2a75e93-52a4-4483-90f9-bc2d9ee96376",
        (image, annotation, latent),
        backup_enabled=True,
    )

    backup = Path(str(result["backup_path"]))
    assert result["deleted_files"] == 3
    assert not image.exists()
    assert (backup / "files" / "artist" / "sample.png").read_bytes() == b"image"

    restored = restore_latest_backup(source, "f2a75e93-52a4-4483-90f9-bc2d9ee96376")

    assert restored["restored_files"] == 3
    assert image.read_bytes() == b"image"
    assert annotation.read_text(encoding="utf-8") == "tags"
    assert latent.read_bytes() == b"latent"


def test_rewrite_without_backup_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    image = source / "sample.png"
    image.write_bytes(b"image")

    with pytest.raises(ValueError, match="backup_enabled"):
        execute_rewrite(source, "task", (image,), backup_enabled=False)
    assert image.read_bytes() == b"image"


def test_old_rewrite_backup_can_still_be_restored(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    directory = backup_root(source, "legacy") / "20240101"
    directory.mkdir(parents=True)
    (directory / "image.png").write_bytes(b"old")
    payload = {
        "version": 1,
        "task_id": "legacy",
        "source_root": str(source.resolve()),
        "state": "active",
        "files": [
            {
                "relative_path": "image.png",
                "moved": True,
                "sha256": hashlib.sha256(b"old").hexdigest(),
            },
            {"relative_path": "unmoved.png", "moved": False},
        ],
    }
    (directory / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")
    assert restore_latest_backup(source, "legacy")["restored_files"] == 1
    assert (source / "image.png").read_bytes() == b"old"


@pytest.mark.parametrize("interrupted", [False, True])
def test_partial_rewrite_never_discards_the_only_copy(tmp_path, monkeypatch, interrupted):
    root = tmp_path / "source"
    root.mkdir()
    a, b = root / "a.png", root / "b.png"
    a.write_bytes(b"original a")
    b.write_bytes(b"original b")
    move = shutil.move

    def stop_at_second_file(src, dst):
        if Path(src) == b:
            if interrupted:
                # An unrelated file appeared in the meantime. Never overwrite it.
                a.write_bytes(b"other")
            raise OSError("storage unavailable")
        return move(src, dst)

    with monkeypatch.context() as context:
        context.setattr(shutil, "move", stop_at_second_file)
        with pytest.raises(OSError, match="storage unavailable"):
            execute_rewrite(root, "test", (a, b), backup_enabled=True)
    if interrupted:
        with pytest.raises(FileExistsError):
            restore_latest_backup(root, "test")
        assert a.read_bytes() == b"other"
        a.rename(root / "conflicting.png")
        assert restore_latest_backup(root, "test")["restored_files"] == 1
    assert (a.read_bytes(), b.read_bytes()) == (b"original a", b"original b")
    with pytest.raises(FileNotFoundError):
        restore_latest_backup(root, "test")
