param(
    [int]$Port = 8766,
    [switch]$Tunnel,
    [string]$DataDir = "",
    [string[]]$AllowedSessionId = @()
)

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Py = Join-Path $Root ".venv\Scripts\python.exe"

if (-not (Test-Path $Py)) {
    Write-Error "Virtual environment not found at $Py. Run uv venv + uv pip install first."
    exit 1
}

Write-Host "Starting Walk Voice Bridge on http://127.0.0.1:$Port ..." -ForegroundColor Cyan

if ($Tunnel) {
    $cf = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($cf) {
        Write-Host "Starting Cloudflare Quick Tunnel (HTTPS URL for iPhone Safari)..." -ForegroundColor Green
        $cfgDir = if ($DataDir) { $DataDir } else { Join-Path $Root "data" }
        $emptyCfg = Join-Path $cfgDir "cloudflared_quick.yml"
        New-Item -ItemType Directory -Force -Path (Split-Path $emptyCfg) | Out-Null
        if (-not (Test-Path $emptyCfg)) { Set-Content -Path $emptyCfg -Value "" }
        Start-Process -NoNewWindow -FilePath $cf.Source -ArgumentList "tunnel", "--config", $emptyCfg, "--url", "http://127.0.0.1:$Port"
    } else {
        Write-Warning "cloudflared not found on PATH; running local-only."
    }
}

Push-Location $Root
try {
    $pyArgs = @("-m", "walk_bridge.main", "--host", "127.0.0.1", "--port", "$Port")
    if ($DataDir) {
        $pyArgs += @("--data-dir", $DataDir)
    }
    foreach ($sid in $AllowedSessionId) {
        if ($sid) {
            $pyArgs += @("--allowed-session-id", $sid)
        }
    }
    & $Py @pyArgs
} finally {
    Pop-Location
}
