from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

BACKUP_DIRECTORY_SUFFIX = ".dataset-audit-studio-backups"


def backup_root(source_root: Path, task_id: str) -> Path:
    root = source_root.resolve(strict=True)
    if not task_id or Path(task_id).name != task_id or task_id in {".", ".."}:
        raise ValueError("Invalid rewrite backup task ID")
    target = root.parent / f".{root.name}{BACKUP_DIRECTORY_SUFFIX}" / task_id
    if target.resolve(strict=False) != target:
        raise ValueError("Rewrite backup directory must not redirect the original files")
    return target


def rewrite_preview_digest(
    *,
    task_id: str,
    config_hash: str,
    config_revision: int,
    curated_sample_ids: tuple[str, ...],
    paths: tuple[Path, ...],
    source_root: Path,
    verified_hashes: dict[Path, str] | None = None,
    progress: Callable[[], None] | None = None,
) -> str:
    root = source_root.resolve(strict=True)
    entries = []
    for path in _validated_paths(root, paths, progress):
        digest = _sha256(path, progress)
        if verified_hashes is not None:
            verified_hashes[path] = digest
        entries.append([path.relative_to(root).as_posix(), digest, path.stat().st_size])
    payload = {
        "task_id": task_id,
        "config_hash": config_hash,
        "config_revision": config_revision,
        "curated_sample_ids": sorted(curated_sample_ids),
        "files": entries,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def execute_rewrite(
    source_root: Path,
    task_id: str,
    paths: tuple[Path, ...],
    *,
    backup_enabled: bool,
    verified_hashes: dict[Path, str] | None = None,
    progress: Callable[[], None] | None = None,
) -> dict[str, object]:
    if backup_enabled is not True:
        raise ValueError("backup_enabled must be true for rewrite")
    root = source_root.resolve(strict=True)
    files = _validated_paths(root, paths, progress)
    if not files:
        return {"deleted_files": 0, "backup_path": None}

    created = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    destination = backup_root(root, task_id) / created
    manifest = destination / "manifest.json"
    originals = destination / "files"
    entries = []
    for path in files:
        relative = path.relative_to(root).as_posix()
        entries.append(
            {
                "relative_path": relative,
                "sha256": (
                    verified_hashes[path] if verified_hashes is not None
                    else _sha256(path, progress)
                ),
            }
        )
    payload: dict[str, object] = {
        "version": 2,
        "task_id": task_id,
        "source_root": str(root),
        "created_at": created,
        "state": "moving",
        "files": entries,
    }
    # Persist the entire intent before the first move. During recovery file
    # locations reveal the committed prefix without rewriting an O(n) journal
    # after every file. User data never shares a directory with the journal.
    destination.mkdir(parents=True, exist_ok=False)
    originals.mkdir()
    _write_manifest(manifest, payload)
    moved: list[tuple[Path, Path]] = []
    try:
        for entry, source in zip(entries, files, strict=True):
            if progress:
                progress()
            target = originals / entry["relative_path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                raise FileExistsError(f"Backup path already occupied: {target}")
            shutil.move(str(source), str(target))
            moved.append((source, target))
            if _sha256(target, progress) != entry["sha256"]:
                raise RuntimeError(f"Rewrite target changed after preview: {source}")
        payload["state"] = "active"
        _write_manifest(manifest, payload)
    except Exception:
        # Never discard the only surviving copy on an incomplete rollback.
        for source, target in reversed(moved):
            if target.is_file() and not source.exists() and not source.is_symlink():
                source.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(target), str(source))
        if all(not target.exists() and source.is_file() for source, target in moved):
            payload["state"] = "rolled_back"
            _write_manifest(manifest, payload)
        raise
    return {"deleted_files": len(files), "backup_path": str(destination)}


def restore_latest_backup(source_root: Path, task_id: str) -> dict[str, object]:
    root = source_root.resolve(strict=True)
    candidates = sorted(backup_root(root, task_id).glob("*/manifest.json"), reverse=True)
    for manifest in candidates:
        if _is_active_backup(manifest, root, task_id):
            return _restore_backup_manifest(root, manifest)
    raise FileNotFoundError("No active rewrite backup exists for this task")


def restore_backup(
    source_root: Path,
    task_id: str,
    backup_path: Path,
) -> dict[str, object]:
    root = source_root.resolve(strict=True)
    destination = backup_path.resolve(strict=True)
    destination.relative_to(backup_root(root, task_id).resolve(strict=False))
    manifest = destination / "manifest.json"
    if not manifest.is_file() or not _is_active_backup(manifest, root, task_id):
        raise ValueError("Rewrite backup is not active for this source root")
    return _restore_backup_manifest(root, manifest)


def _validated_paths(
    source_root: Path, paths: tuple[Path, ...], progress: Callable[[], None] | None = None
) -> tuple[Path, ...]:
    result: dict[str, Path] = {}
    for path in paths:
        if progress:
            progress()
        resolved = path.resolve(strict=True)
        resolved.relative_to(source_root)
        if not resolved.is_file() or path.is_symlink() or resolved != path.absolute():
            raise ValueError(f"Rewrite target must be a regular source file: {resolved}")
        key = str(resolved).casefold()
        if key in result and result[key] != resolved:
            raise ValueError(f"Rewrite targets conflict: {resolved}")
        result[key] = resolved
    return tuple(result[key] for key in sorted(result))


def _safe_relative(value: str) -> Path:
    path = Path(value)
    if not path.parts or path.anchor or ".." in path.parts:
        raise ValueError("Rewrite backup has an unsafe relative path")
    return path


def _is_active_backup(manifest: Path, source_root: Path, task_id: str) -> bool:
    if manifest.resolve(strict=True) != manifest or manifest.is_symlink():
        raise ValueError("Rewrite backup manifest must be a regular file")
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    return (
        payload.get("state") in {"active", "moving", "restoring"}
        and payload.get("source_root") == str(source_root)
        and payload.get("task_id") == task_id
    )


def _restore_backup_manifest(source_root: Path, manifest: Path) -> dict[str, object]:
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    entries = payload.get("files")
    version = payload.get("version")
    if not isinstance(entries, list) or version not in (1, 2):
        raise ValueError("Rewrite backup manifest is invalid")
    originals = manifest.parent / "files" if version == 2 else manifest.parent
    interrupted = payload["state"] in {"moving", "restoring"}
    seen: set[str] = set()
    planned: list[tuple[dict[str, object], Path, Path]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Rewrite backup entry is invalid")
        if version == 1 and entry.get("moved") is not True:
            continue
        relative = _safe_relative(str(entry.get("relative_path", "")))
        key = relative.as_posix().casefold()
        if key in seen:
            raise ValueError("Duplicate backup destination")
        seen.add(key)
        source = originals / relative
        target = source_root / relative
        if source.resolve() != source or target.resolve() != target or source == manifest:
            raise ValueError("Rewrite backup has an unsafe path")
        if (
            interrupted and not source.exists() and target.is_file()
            and _sha256(target) == entry.get("sha256")
        ):
            continue
        if target.exists():
            raise FileExistsError(f"Cannot restore over existing source file: {target}")
        if not source.is_file() or _sha256(source) != entry.get("sha256"):
            raise RuntimeError(
                f"Rewrite backup file is missing or changed: {relative.as_posix()}"
            )
        planned.append((entry, source, target))

    restored: list[tuple[dict[str, object], Path, Path]] = []
    try:
        payload["state"] = "restoring"
        _write_manifest(manifest, payload)
        for entry, source, target in planned:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                raise FileExistsError(f"Cannot restore over existing source file: {target}")
            shutil.move(str(source), str(target))
            restored.append((entry, source, target))
        payload["state"] = "restored"
        _write_manifest(manifest, payload)
    except Exception:
        for _entry, source, target in reversed(restored):
            if target.exists() and not source.exists():
                source.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(target), str(source))
        raise
    return {"restored_files": len(restored), "backup_path": str(manifest.parent)}


def _sha256(path: Path, progress: Callable[[], None] | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            if progress:
                progress()
            digest.update(block)
    return digest.hexdigest()


def _write_manifest(path: Path, payload: dict[str, object]) -> None:
    temporary = path.with_suffix(".json.part")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
