# LeadForge PC agent installer. Public file: it holds no secrets.
# The dashboard (Settings, PC agent) gives the full command with a one-time code. Safe to run again:
# it then updates and repairs the copy that is already on this PC.
param([Parameter(Mandatory = $true)][string]$Code, [Parameter(Mandatory = $true)][string]$Url)
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

function Write-Step([string]$msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Stop-Install([string]$msg) { Write-Host "STOPPED: $msg" -ForegroundColor Red; exit 1 }
function Update-Path {
  $env:PATH = [Environment]::GetEnvironmentVariable('PATH', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('PATH', 'User')
}
function Find-Python {
  foreach ($c in @(@('python'), @('py', '-3'))) {
    if (-not (Get-Command $c[0] -ErrorAction SilentlyContinue)) { continue }
    $pre = @($c | Select-Object -Skip 1)
    try {
      # The Microsoft Store placeholder prints nothing here, so it is skipped.
      $out = & $c[0] @pre -c 'import sys; print(sys.executable if sys.version_info >= (3, 12) else str())'
      if ($LASTEXITCODE -eq 0 -and $out) { return ([string]$out).Trim() }
    } catch { }
  }
  return $null
}
function Install-Tool([string]$label, [string]$id, [string]$site) {
  if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { Stop-Install "$label is needed. Install it from $site, then run this again." }
  Write-Step "Installing $label (Windows may ask for permission)"
  winget install --id $id -e --source winget --accept-source-agreements --accept-package-agreements | Out-Host
  Update-Path
}
function Sync-Repo([string]$repo, [string]$dir, [string]$label) {
  if (Test-Path (Join-Path $dir '.git')) {
    git -C $dir pull --ff-only --quiet
    if ($LASTEXITCODE -ne 0) { Write-Host "Note: could not update $label; using the copy that is here." }
  } else {
    git clone --quiet "https://github.com/$repo.git" $dir
    if ($LASTEXITCODE -ne 0) { Stop-Install "Could not download $label from GitHub ($repo). Sign in with a GitHub account that can open it, then run this again with a new code." }
  }
}

if ($Url -notmatch '^https?://[A-Za-z0-9.:-]+$') { Stop-Install 'The dashboard address is missing. Copy the full command from Settings, PC agent.' }

# Tools first: the code works only once, so it is used after nothing else can be missing.
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Install-Tool 'Git' 'Git.Git' 'https://git-scm.com/download/win' }
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Stop-Install 'Git is installed but not ready yet. Close this window and run the setup again.' }
$python = Find-Python
if (-not $python) { Install-Tool 'Python 3.12' 'Python.Python.3.12' 'https://www.python.org/downloads/'; $python = Find-Python }
if (-not $python) { Stop-Install 'Python is installed but not ready yet. Close this window and run the setup again.' }

Write-Step 'Connecting to the dashboard'
try {
  $body = @{ code = $Code; host = $env:COMPUTERNAME } | ConvertTo-Json -Compress
  $info = Invoke-RestMethod -Method Post -Uri "$Url/api/agent-enroll" -ContentType 'application/json' -Body $body -TimeoutSec 30
} catch { Stop-Install 'The dashboard did not accept the code. It works once and for 15 minutes: press Install again for a new one.' }
foreach ($r in $info.code_repo, $info.data_repo) { if ($r -notmatch '^[\w.-]+/[\w.-]+$') { Stop-Install 'The dashboard sent an unexpected answer.' } }

$app = Join-Path $env:LOCALAPPDATA 'LeadForge\leadforge'
$known = (Get-ItemProperty 'HKCU:\Software\LeadForge' -ErrorAction SilentlyContinue).InstallDir
if ($known -and (Test-Path (Join-Path $known 'agent.py'))) { $app = $known; Write-Host "Updating the copy in $app" }
$root = Split-Path $app -Parent
New-Item -ItemType Directory -Force $root | Out-Null

Write-Step 'Downloading LeadForge'
Sync-Repo $info.code_repo $app 'LeadForge'
$cfgPath = Join-Path $app 'agent.config.json'
$cfg = $null
if (Test-Path $cfgPath) { try { $cfg = Get-Content $cfgPath -Raw | ConvertFrom-Json } catch { } }
if (-not $cfg) { $cfg = New-Object PSObject }

Write-Step 'Saving the connection'
$utf8 = New-Object Text.UTF8Encoding($false)
$tokenFile = [string]$cfg.token_file
if (-not $tokenFile) { $tokenFile = Join-Path $root 'leadforge-secrets\AGENT_TOKEN.txt' }
New-Item -ItemType Directory -Force (Split-Path $tokenFile -Parent) | Out-Null
[IO.File]::WriteAllText($tokenFile, [string]$info.token, $utf8)
$cfg | Add-Member -Force -NotePropertyName url -NotePropertyValue $Url
$cfg | Add-Member -Force -NotePropertyName token_file -NotePropertyValue $tokenFile
[IO.File]::WriteAllText($cfgPath, ($cfg | ConvertTo-Json -Depth 6), $utf8)

Write-Step 'Downloading the private lead data (GitHub may ask you to sign in)'
$data = [string]$cfg.data_dir
if (-not $data) { $data = Join-Path $root 'leadforge-data' }
Sync-Repo $info.data_repo $data 'the lead data'
if (-not (git -C $data config user.email)) {
  git -C $data config user.name 'LeadForge PC agent'
  git -C $data config user.email 'leadforge-agent@localhost'
}

Write-Step 'Preparing Python (a minute or two the first time)'
$venv = Join-Path $root '.venv-leadforge'
$venvPy = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path $venvPy)) {
  & $python -m venv $venv
  if ($LASTEXITCODE -ne 0) { Stop-Install 'Could not create the Python environment.' }
}
& $venvPy -m pip install --quiet --disable-pip-version-check -r (Join-Path $app 'requirements.txt')
if ($LASTEXITCODE -ne 0) { Stop-Install 'Could not install the Python libraries. Check the internet connection and run this again with a new code.' }

Write-Step 'Starting the PC agent'
powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $app 'agent-setup.ps1')
if ($LASTEXITCODE -ne 0) { Stop-Install 'The agent did not start; see the lines above.' }
Write-Host ''
Write-Host 'Done. Go back to the dashboard: the PC agent shows as online within a minute.' -ForegroundColor Green
