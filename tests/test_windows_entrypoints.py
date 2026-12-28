"""Windows launcher contracts, exercised without installing or starting a worker."""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.requires_windows


def _checkout(tmp_path: Path) -> Path:
    root = tmp_path / "中文 project"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    for filename in (
        "install.bat", "setup.bat", "start.bat", "start_webui.bat", "stop_webui.bat"
    ):
        shutil.copyfile(ROOT / filename, root / filename)
    for filename in ("common.ps1", "launch_webui.ps1", "setup.ps1", "stop_webui.ps1"):
        shutil.copyfile(ROOT / "scripts" / filename, scripts / filename)
    shutil.copyfile(ROOT / "runtime-lock.json", root / "runtime-lock.json")
    return root


def _run(root: Path, filename: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(root / filename), *args],
        cwd=root.parent,
        env={**os.environ, "CI": "1", "PSModulePath": str(root / "wrong-modules")},
        input=b"",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=45,
        check=False,
    )


@pytest.mark.parametrize("name", ["install.bat", "setup.bat", "start.bat", "start_webui.bat"])
def test_batch_entry_forwards_options_and_returns_error_code(tmp_path: Path, name: str) -> None:
    root = _checkout(tmp_path)
    install = name in {"install.bat", "setup.bat"}
    script = "setup.ps1" if install else "launch_webui.ps1"
    args = ["-SkipFrontendBuild"] if install else ["-Port", "8123", "-NoBrowser"]
    (root / "scripts" / script).write_text(
        r"""
param([switch]$SkipFrontendBuild, [int]$Port, [switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
if ((Get-Location).Path -ne (Split-Path -Parent $PSScriptRoot)) { exit 10 }
if ($env:PSModulePath.Contains('wrong-modules')) { exit 11 }
Get-FileHash -LiteralPath $PSCommandPath -Algorithm SHA256 | Out-Null
if ($SkipFrontendBuild -or ($Port -eq 8123 -and $NoBrowser)) { exit 37 }
exit 12
""",
        encoding="ascii",
    )
    result = _run(root, name, *args)
    assert result.returncode == 37, result.stdout


def test_entrypoints_report_missing_inputs_before_install_or_build(tmp_path: Path) -> None:
    root = _checkout(tmp_path)
    install = _run(root, "install.bat")
    assert install.returncode != 0 and b"uv.lock is missing" in install.stdout
    assert not (root / ".runtime").exists()
    start = _run(root, "start.bat", "-NoBrowser")
    assert start.returncode != 0 and b"install.bat" in start.stdout
    assert not (root / "data").exists()


def test_project_import_file_is_relative_without_editing_uv_cache(tmp_path: Path) -> None:
    root = _checkout(tmp_path)
    site = root / ".venv" / "Lib" / "site-packages"
    site.mkdir(parents=True)
    backend = root / "backend"
    backend.mkdir()
    original = str(backend).encode("utf-8") + b"\n"
    cache = tmp_path / "cache.pth"
    cache.write_bytes(original)
    editable = site / "_editable_impl_dataset_audit_studio.pth"
    editable.hardlink_to(cache)
    other = site / "third-party.pth"
    other.write_bytes(b"import dependency\n")
    (root / "scripts" / "launch_webui.ps1").write_text(
        r"""
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "common.ps1")
$paths = Initialize-ProjectEnvironment
Repair-EditableProjectPath $paths.Venv
Repair-EditableProjectPath $paths.Venv
""",
        encoding="ascii",
    )
    result = _run(root, "start.bat")
    assert result.returncode == 0, result.stdout
    assert (site / editable.read_text(encoding="ascii").strip()).resolve() == backend
    assert cache.read_bytes() == original
    assert other.read_bytes() == b"import dependency\n"
    assert not list(site.glob("*.tmp"))


@pytest.mark.parametrize("same_project", [True, False])
def test_launcher_identifies_utf8_health_root_before_reuse(
    tmp_path: Path, same_project: bool
) -> None:
    root = _checkout(tmp_path)
    for filename in (
        ".venv/Scripts/python.exe",
        ".runtime/node/node.exe",
        ".runtime/node/node_modules/npm/bin/npm-cli.js",
        "frontend/node_modules/.bin/tsc.cmd",
        "frontend/node_modules/.bin/vite.cmd",
    ):
        path = root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    (root / ".runtime/node/npm.cmd").write_bytes(b"@echo off\r\nexit /b 0\r\n")
    reported = str(root if same_project else tmp_path / "另一个 project")
    payload = json.dumps({"runtime": {"project_root": reported}}, ensure_ascii=False).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = _run(root, "start.bat", str(server.server_port), "-NoBrowser")
        finally:
            server.shutdown()
            thread.join(5)
    if same_project:
        assert result.returncode == 0 and b"is ready at" in result.stdout, result.stdout
    else:
        assert result.returncode != 0 and b"is in use" in result.stdout, result.stdout
    assert not (root / ".setup").exists()
