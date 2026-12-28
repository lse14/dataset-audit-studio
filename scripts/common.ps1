Set-StrictMode -Version Latest

$script:ProjectRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))

function Assert-ProjectPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,
        [string]$Label = "Path"
    )

    $rootPrefix = $script:ProjectRoot.TrimEnd('\') + '\'
    $fullPath = [System.IO.Path]::GetFullPath($Path)
    if (-not $fullPath.StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "$Label escapes project root: $fullPath"
    }
    return $fullPath
}

function Initialize-ProjectEnvironment {
    $paths = [ordered]@{
        ProjectRoot = $script:ProjectRoot
        Runtime = Join-Path $script:ProjectRoot ".runtime"
        Venv = Join-Path $script:ProjectRoot ".venv"
        Models = Join-Path $script:ProjectRoot "models"
        Data = Join-Path $script:ProjectRoot "data"
        HfHome = Join-Path $script:ProjectRoot "models\.cache\huggingface"
        TorchHome = Join-Path $script:ProjectRoot "models\.cache\torch"
        UvCache = Join-Path $script:ProjectRoot ".setup\uv-cache"
        UvPython = Join-Path $script:ProjectRoot ".runtime\python"
        PipCache = Join-Path $script:ProjectRoot ".setup\pip-cache"
        PipConfig = Join-Path $script:ProjectRoot "scripts\pip.ini"
        NpmCache = Join-Path $script:ProjectRoot ".setup\npm-cache"
        NpmUserConfig = Join-Path $script:ProjectRoot "frontend\.npmrc"
        PlaywrightBrowsers = Join-Path $script:ProjectRoot ".setup\playwright-browsers"
        Node = Join-Path $script:ProjectRoot ".runtime\node"
        Uv = Join-Path $script:ProjectRoot ".runtime\uv"
    }

    foreach ($entry in $paths.GetEnumerator()) {
        if ($entry.Key -ne "ProjectRoot") {
            Assert-ProjectPath -Path $entry.Value -Label $entry.Key | Out-Null
        }
    }

    # A surrounding activated venv or an npm prefix must not choose the
    # interpreter, source tree or npm installation for this checkout.
    $env:PYTHONHOME = $null
    $env:VIRTUAL_ENV = $null
    $env:UV_PYTHON = $null
    $env:UV_PROJECT = $null
    $env:PYTHONNOUSERSITE = "1"
    $env:PIP_REQUIRE_VIRTUALENV = "1"
    $env:HF_HOME = $paths.HfHome
    $env:TORCH_HOME = $paths.TorchHome
    $env:UV_CACHE_DIR = $paths.UvCache
    $env:UV_PYTHON_INSTALL_DIR = $paths.UvPython
    $env:UV_PROJECT_ENVIRONMENT = $paths.Venv
    $env:UV_MANAGED_PYTHON = "1"
    $env:UV_NO_CONFIG = "1"
    $env:PIP_CACHE_DIR = $paths.PipCache
    $env:PIP_CONFIG_FILE = $paths.PipConfig
    $env:npm_config_prefix = $paths.Node
    $env:npm_config_cache = $paths.NpmCache
    $env:npm_config_userconfig = $paths.NpmUserConfig
    $env:PLAYWRIGHT_BROWSERS_PATH = $paths.PlaywrightBrowsers
    $env:PYTHONPATH = ""

    $localBins = @(
        (Join-Path $paths.Venv "Scripts"),
        $paths.Node,
        $paths.Uv
    )
    $env:PATH = ($localBins + @($env:PATH)) -join [System.IO.Path]::PathSeparator

    return [pscustomobject]$paths
}

function Assert-LocalInstallPath {
    param([Parameter(Mandatory = $true)][string]$Path)

    $full = Assert-ProjectPath -Path $Path -Label "Installation path"
    $current = $full
    while ($current -ne $script:ProjectRoot) {
        if ([System.IO.Directory]::Exists($current) -or [System.IO.File]::Exists($current)) {
            if ([System.IO.File]::GetAttributes($current) -band [System.IO.FileAttributes]::ReparsePoint) {
                throw "Installation path contains a link: $current"
            }
        }
        $current = [System.IO.Path]::GetDirectoryName($current)
    }
    return $full
}

function Repair-EditableProjectPath {
    param([Parameter(Mandatory = $true)][string]$Venv)

    # Python 3.11 reads .pth with the Windows locale even in UTF-8 mode.
    # A path relative to site-packages is ASCII and remains local after a move.
    $file = Join-Path $Venv "Lib\site-packages\_editable_impl_dataset_audit_studio.pth"
    if (-not [System.IO.File]::Exists($file)) { return }
    Assert-LocalInstallPath $file | Out-Null
    $relative = "../../../backend"
    $current = [System.IO.File]::ReadAllText($file).Trim()
    if ($current -eq $relative) { return }
    if ($current -notmatch '^[^\r\n]+[\\/]backend[\\/]?$') {
        throw "Unexpected project import file: $file. Run install.bat after checking this file."
    }
    # The original can be a hard link to uv's wheel cache. Never edit it in place.
    $temp = "$file.$([guid]::NewGuid().ToString('N')).tmp"
    try {
        [System.IO.File]::WriteAllText($temp, $relative + [Environment]::NewLine, [System.Text.Encoding]::ASCII)
        [System.IO.File]::Replace($temp, $file, [System.Management.Automation.Language.NullString]::Value)
    }
    finally {
        if ([System.IO.File]::Exists($temp)) { [System.IO.File]::Delete($temp) }
    }
}

function Get-WebUIArguments {
    param([ValidateRange(1024, 65535)][int]$Port)
    return @("-m", "uvicorn", "dataset_audit_studio.main:app", "--app-dir", "backend",
             "--host", "127.0.0.1", "--port", "$Port")
}

function Get-WebUIProjectRoot {
    param([Parameter(Mandatory = $true)][string]$Url)

    # Windows PowerShell 5.1 decodes JSON without a charset as Latin-1.
    # Read the bytes explicitly so non-ASCII checkouts still match on stop/reuse.
    $response = Invoke-WebRequest -Uri "$Url/api/health" -UseBasicParsing -TimeoutSec 4 -MaximumRedirection 0
    $health = [System.Text.Encoding]::UTF8.GetString($response.RawContentStream.ToArray()) | ConvertFrom-Json
    if ($null -eq $health) { return "" }
    $runtime = $health.PSObject.Properties['runtime']
    if ($null -eq $runtime -or $null -eq $runtime.Value) { return "" }
    $root = $runtime.Value.PSObject.Properties['project_root']
    if ($null -eq $root -or -not [System.IO.Path]::IsPathRooted([string]$root.Value)) { return "" }
    return [System.IO.Path]::GetFullPath([string]$root.Value).TrimEnd('\')
}

function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)]
        [string]$FilePath,
        [Parameter(ValueFromRemainingArguments = $true)]
        [string[]]$Arguments
    )

    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed with exit code ${LASTEXITCODE}: $FilePath $($Arguments -join ' ')"
    }
}
