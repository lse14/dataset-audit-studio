param(
    [ValidateRange(1024, 65535)]
    [int]$Port = 7865,
    [switch]$NoBrowser
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

. (Join-Path $PSScriptRoot "common.ps1")
$paths = Initialize-ProjectEnvironment
$projectRoot = $paths.ProjectRoot
$python = Join-Path $paths.Venv "Scripts\python.exe"
$npm = Join-Path $paths.Node "npm.cmd"
$url = "http://127.0.0.1:$Port"

foreach ($tool in @(
    $python, $npm, (Join-Path $paths.Node "node.exe"),
    (Join-Path $paths.Node "node_modules\npm\bin\npm-cli.js"),
    (Join-Path $projectRoot "frontend\node_modules\.bin\tsc.cmd"),
    (Join-Path $projectRoot "frontend\node_modules\.bin\vite.cmd")
)) {
    if (-not (Test-Path -LiteralPath $tool -PathType Leaf)) {
        throw "Missing project dependency: $tool. Run .\install.bat and retry."
    }
}
Repair-EditableProjectPath $paths.Venv

Push-Location -LiteralPath $projectRoot
try {
    Invoke-Checked $npm --prefix frontend run build
}
finally {
    Pop-Location
}

function Get-WebUIState {
    # An occupied port with a failed HTTP check is not a free port. Do not
    # start another worker (and touch its database) just to learn it cannot bind.
    $network = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties()
    $listeners = @($network.GetActiveTcpListeners() | Where-Object {
        $_.Port -eq $Port -and $_.Address.ToString() -in @("127.0.0.1", "0.0.0.0", "::")
    })
    if ($listeners.Count -eq 0) { return "absent" }
    try {
        $reported = Get-WebUIProjectRoot -Url $url
    }
    catch {
        return "foreign"
    }
    if ([string]::Equals($reported, $projectRoot.TrimEnd('\'), [System.StringComparison]::OrdinalIgnoreCase)) {
        return "ready"
    }
    return "foreign"
}

function Open-ProjectWebUI {
    Write-Host "Dataset Audit Studio is ready at $url"
    Write-Host "Use .\stop_webui.bat $Port to stop it."
    if (-not $NoBrowser) {
        try { Start-Process -FilePath $url }
        catch { Write-Warning "Could not open the browser. Visit $url manually." }
    }
}

$state = Get-WebUIState
if ($state -eq "ready") {
    Open-ProjectWebUI
    exit 0
}
if ($state -eq "foreign") {
    throw "Port $Port is in use by another application or checkout. Choose a free port, e.g. .\start.bat -Port 7866"
}

$logs = Assert-LocalInstallPath (Join-Path $projectRoot ".setup\logs")
[System.IO.Directory]::CreateDirectory($logs) | Out-Null
$stdout = Assert-LocalInstallPath (Join-Path $logs "webui-$Port.out.log")
$stderr = Assert-LocalInstallPath (Join-Path $logs "webui-$Port.err.log")
Write-Host "Starting $url. Startup diagnostics: $stderr"
# Pass paths separately. Start-Process flattens ArgumentList, which used to
# split the absolute PowerShell script path at the first space.
$launch = @{
    FilePath = $python
    ArgumentList = (Get-WebUIArguments -Port $Port)
    WorkingDirectory = $projectRoot
    WindowStyle = "Hidden"
    RedirectStandardOutput = $stdout
    RedirectStandardError = $stderr
    PassThru = $true
}
$process = Start-Process @launch

# A large, existing task database may need time to build indexes on upgrade.
$timer = [System.Diagnostics.Stopwatch]::StartNew()
while ($timer.Elapsed.TotalSeconds -lt 300) {
    Start-Sleep -Milliseconds 500
    $state = Get-WebUIState
    if ($state -eq "ready") {
        Open-ProjectWebUI
        exit 0
    }
    if ($state -eq "foreign") {
        throw "Port $Port was taken by another service while starting. See $stderr"
    }
    if ($process.HasExited) {
        Get-Content -LiteralPath $stderr -Tail 15 -ErrorAction SilentlyContinue | Write-Host
        throw "WebUI exited with code $($process.ExitCode). Check $stderr or run .\install.bat to repair the environment."
    }
}

throw "WebUI is still starting after 5 minutes. Check $stderr before retrying."
