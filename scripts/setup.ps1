param(
    [switch]$UpdateLocks,
    [switch]$SkipFrontendBuild
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

. (Join-Path $PSScriptRoot "common.ps1")
$paths = Initialize-ProjectEnvironment
$runtimeLock = Get-Content -LiteralPath (Join-Path $paths.ProjectRoot "runtime-lock.json") -Raw | ConvertFrom-Json
$frontend = Join-Path $paths.ProjectRoot "frontend"

function Get-VerifiedArchive {
    param([Parameter(Mandatory = $true)]$Pin)

    $archive = Assert-LocalInstallPath (Join-Path $paths.ProjectRoot ".setup\downloads\$($Pin.asset)")
    [System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($archive)) | Out-Null
    if (Test-Path -LiteralPath $archive -PathType Leaf) {
        if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -eq $Pin.sha256) {
            return $archive
        }
        Write-Warning "Discarding a cached archive with a different SHA-256: $archive"
        Remove-Item -LiteralPath $archive -Force
    }

    $part = "$archive.$([guid]::NewGuid().ToString('N')).part"
    try {
        Write-Host "Downloading $($Pin.url)"
        Invoke-WebRequest -Uri $Pin.url -OutFile $part -UseBasicParsing -TimeoutSec 300
        $hash = (Get-FileHash -LiteralPath $part -Algorithm SHA256).Hash
        if ($hash -ne $Pin.sha256) {
            throw "SHA-256 mismatch for $($Pin.url). Expected $($Pin.sha256), got $hash"
        }
        [System.IO.File]::Move($part, $archive)
    }
    finally {
        if ([System.IO.File]::Exists($part)) { [System.IO.File]::Delete($part) }
    }
    return $archive
}

function Test-PinnedTool {
    param([string]$Directory, [string]$Name, [string]$Version)

    $executable = Join-Path $Directory "$Name.exe"
    if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) { return $false }
    Assert-LocalInstallPath $executable | Out-Null
    if ($Name -eq "node") {
        foreach ($file in @("npm.cmd", "node_modules\npm\bin\npm-cli.js")) {
            $tool = Assert-LocalInstallPath (Join-Path $Directory $file)
            if (-not (Test-Path -LiteralPath $tool -PathType Leaf)) { return $false }
        }
    }
    try {
        $output = & $executable --version
        if ($LASTEXITCODE -ne 0) { return $false }
        if ($Name -eq "node") { return $output -eq "v$Version" }
        return ($output -split '\s+')[1] -eq $Version
    }
    catch { return $false }
}

function Install-PinnedTool {
    param([ValidateSet("uv", "node")][string]$Name, [string]$Directory)

    $pin = $runtimeLock.$Name
    $target = Assert-LocalInstallPath $Directory
    $executable = Join-Path $target "$Name.exe"
    if (Test-PinnedTool $target $Name $pin.version) { return $executable }

    $archive = Get-VerifiedArchive $pin
    $id = [guid]::NewGuid().ToString("N")
    $staging = Assert-LocalInstallPath (Join-Path $paths.ProjectRoot ".setup\extract\$Name-$id")
    $previous = Assert-LocalInstallPath (Join-Path $paths.ProjectRoot ".setup\previous-$Name-$id")
    Write-Host "Installing $Name $($pin.version)"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($archive, $staging)
    $source = $staging
    if ($Name -eq "node") {
        $source = Join-Path $staging ([System.IO.Path]::GetFileNameWithoutExtension($pin.asset))
    }
    if (-not (Test-PinnedTool $source $Name $pin.version)) {
        throw "The verified archive did not contain a working $Name $($pin.version)."
    }

    # Only switch after checking the replacement. Preserve an interrupted or
    # outdated installation and restore it if activation fails.
    if ([System.IO.Directory]::Exists($target)) {
        [System.IO.Directory]::Move($target, $previous)
        Write-Host "Saved the previous runtime at $previous"
    }
    try {
        [System.IO.Directory]::Move($source, $target)
    }
    catch {
        if ([System.IO.Directory]::Exists($previous) -and -not [System.IO.Directory]::Exists($target)) {
            [System.IO.Directory]::Move($previous, $target)
        }
        throw
    }
    if ($source -ne $staging) { [System.IO.Directory]::Delete($staging, $false) }
    return $executable
}

if (-not $UpdateLocks) {
    foreach ($relative in @("uv.lock", "frontend\package-lock.json")) {
        if (-not (Test-Path -LiteralPath (Join-Path $paths.ProjectRoot $relative) -PathType Leaf)) {
            throw "$relative is missing. Restore it from the same checkout before installing."
        }
    }
}
foreach ($directory in @(
    $paths.Runtime, $paths.Venv, $paths.UvCache, $paths.UvPython, $paths.PipCache,
    $paths.NpmCache, (Join-Path $frontend "node_modules")
)) {
    Assert-LocalInstallPath $directory | Out-Null
}
foreach ($directory in @(
    $paths.Runtime, $paths.Models, $paths.Data, $paths.HfHome, $paths.TorchHome,
    $paths.UvCache, $paths.UvPython, $paths.PipCache, $paths.NpmCache
)) {
    [System.IO.Directory]::CreateDirectory($directory) | Out-Null
}

Push-Location -LiteralPath $paths.ProjectRoot
try {
    $uvExe = Install-PinnedTool uv $paths.Uv
    $null = Install-PinnedTool node $paths.Node
    $version = $runtimeLock.python.version
    Write-Host "Installing pinned Python $version into $($paths.UvPython)"
    Invoke-Checked $uvExe python install $version --no-bin --no-registry

    # Let uv select the exact requested managed version and create .venv.
    # Taking the first python.exe on disk can pick an older patch or alias.
    Repair-EditableProjectPath $paths.Venv
    if ($UpdateLocks) {
        Invoke-Checked $uvExe lock --python $version --no-python-downloads
    }
    Invoke-Checked $uvExe sync --locked --group dev --python $version --no-python-downloads
    Repair-EditableProjectPath $paths.Venv
    $python = Join-Path $paths.Venv "Scripts\python.exe"
    Invoke-Checked $python -c "from dataset_audit_studio.runtime import assert_runtime_isolated; assert_runtime_isolated(); print('Python isolation: OK')"

    $npmCmd = Join-Path $paths.Node "npm.cmd"
    Push-Location -LiteralPath $frontend
    try {
        if ($UpdateLocks) {
            Invoke-Checked $npmCmd install --package-lock-only --no-audit --no-fund
        }
        Invoke-Checked $npmCmd ci --include=dev --prefer-offline --no-audit --no-fund
        if (-not $SkipFrontendBuild) {
            Invoke-Checked $npmCmd run build
        }
    }
    finally {
        Pop-Location
    }
}
finally {
    Pop-Location
}

Write-Host "Setup completed with project-local runtimes only. Run start.bat to open the WebUI."
