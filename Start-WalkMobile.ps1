param([switch]$ShowLogin, [switch]$Stop, [string]$QrFile, [uri]$BridgeUrl)
$ErrorActionPreference = 'Stop'
if ($QrFile -and (!$BridgeUrl -or !$BridgeUrl.IsAbsoluteUri -or $BridgeUrl.Scheme -ne 'https' -or
    $BridgeUrl.UserInfo -or $BridgeUrl.AbsolutePath -ne '/' -or $BridgeUrl.Query -or $BridgeUrl.Fragment)) {
  throw 'Pass -BridgeUrl with the private HTTPS origin when using -QrFile.'
}
$root = Join-Path $env:LOCALAPPDATA 'WalkVoice'
New-Item -ItemType Directory -Path $root -Force | Out-Null
$file = Join-Path $root 'login.xml'
if (!(Test-Path $file)) {
  $pass = [Guid]::NewGuid().ToString("N").Substring(0,18)
  [pscredential]::new("walk",(ConvertTo-SecureString $pass -AsPlainText -Force)) | Export-Clixml $file
}
$login = Import-Clixml $file
if ($ShowLogin) {
  Write-Host "Username: walk"
  Write-Host "Password:" $login.GetNetworkCredential().Password
  return
}
if ($Stop) {
  $owned = Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match ' -m walk_bridge\.mobile\s*$' -and $_.ExecutablePath -eq "$PSScriptRoot\.venv\Scripts\python.exe" }
  foreach ($proc in $owned) {
    $children = Get-CimInstance Win32_Process -Filter "ParentProcessId=$($proc.ProcessId)" | Where-Object { $_.CommandLine -match ' -m walk_bridge\.mobile\s*$' }
    foreach ($child in $children) { Stop-Process -Id $child.ProcessId }
    if (Get-Process -Id $proc.ProcessId -ErrorAction SilentlyContinue) { Stop-Process -Id $proc.ProcessId }
  }
  return
}
if (Get-NetTCPConnection -LocalPort 18768 -State Listen -ErrorAction SilentlyContinue) { throw 'Walk mobile port already in use.' }
$env:WALK_PHONE_PASSWORD = $login.GetNetworkCredential().Password
$env:WALK_PAIR_KEY = [guid]::NewGuid().ToString("N")
try {
  Start-Process -WindowStyle Hidden -WorkingDirectory $PSScriptRoot -FilePath "$PSScriptRoot\.venv\Scripts\python.exe" -ArgumentList '-m','walk_bridge.mobile' -RedirectStandardError "$root\server.log" -RedirectStandardOutput "$root\app.log"
  Remove-Item Env:WALK_PHONE_PASSWORD
  if ($QrFile) {
    $env:WALK_QR_FILE=$QrFile
    $env:WALK_URL=$BridgeUrl.GetLeftPart([System.UriPartial]::Authority)
    uv run --quiet --no-project --with qrcode --with pillow python -c "import qrcode,os; qrcode.make(os.environ['WALK_URL']+'/pair#'+os.environ['WALK_PAIR_KEY']).save(os.environ['WALK_QR_FILE'])"
  }
} finally {
  Remove-Item Env:WALK_PAIR_KEY,Env:WALK_PHONE_PASSWORD,Env:WALK_QR_FILE,Env:WALK_URL -ErrorAction SilentlyContinue
}
