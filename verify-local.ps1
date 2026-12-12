<#
.SYNOPSIS
  Checks the "unverified" leads in the private data repo from THIS computer (direct port 25),
  then commits and pushes the updated CSVs.

.DESCRIPTION
  1. git pull the data repo
  2. free API enrichment (Hunter / GetProspect / Lusha / Apollo) when keys are configured; skipped with -NoEnrich
  2b. with -Collect: browser collectors (your own signed-in Apollo / ContactOut in the Chrome
     started by start-collector-chrome.cmd); skipped with a note when that Chrome is not running
  3. self-test: is port 25 reachable from here? If not, the email check is skipped
     (enrichment results are still saved) and the script exits 1.
  4. EHLO name: LEADFORGE_HELO if set, else this connection's reverse-DNS (PTR) name, else the PC name
  5. leadforge.py --verify-pending --force-smtp
  6. commit + push (skipped with -NoPush)

  API keys: APOLLO_ / HUNTER_ / GETPROSPECT_ / LUSHA_API_KEY_FILE from the environment, else the
  "key_files" entry of agent.config.json ({"APOLLO_API_KEY": "C:/path/to/file", ...}).
  Only file paths are configured; the keys themselves are never printed.

  Do not run this while a GitHub run of the workflow is in progress: both write the same files.

.EXAMPLE
  .\verify-local.ps1
  .\verify-local.ps1 -RetryUnverified -BudgetMinutes 30
#>
param(
  [string]$DataDir = (Join-Path (Split-Path $PSScriptRoot -Parent) 'leadforge-data'),
  [string]$Python = '',
  [int]$BudgetMinutes = 60,
  [switch]$RetryUnverified,
  [switch]$NoEnrich,
  [int]$EnrichMinutes = 20,
  [switch]$Collect,
  [int]$CollectMinutes = 30,
  [switch]$NoPush
)
$ErrorActionPreference = 'Stop'

function Write-Step([string]$msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Stop-Run([string]$msg) { Write-Host "STOPPED: $msg" -ForegroundColor Red; exit 1 }

$tool = Join-Path $PSScriptRoot 'leadforge.py'
if (-not $Python) {
  $venv = Join-Path (Split-Path $PSScriptRoot -Parent) '.venv-leadforge\Scripts\python.exe'
  if (Test-Path $venv) { $Python = $venv } else { $Python = 'python' }
}
if (-not (Test-Path (Join-Path $DataDir '.git'))) {
  Stop-Run "Data repo not found at $DataDir. Clone it there: gh repo clone <owner>/leadforge-data `"$DataDir`""
}
$outDir = Join-Path $DataDir 'out'

Write-Step 'Getting the latest leads from the private repo'
git -C $DataDir pull --ff-only --quiet
if ($LASTEXITCODE -ne 0) { Stop-Run 'git pull failed (local changes or a diverged branch in the data repo).' }
if (-not (Test-Path (Join-Path $outDir 'people.csv'))) { Stop-Run 'No out/people.csv yet. Run the GitHub workflow first.' }

# New versions can add libraries; install anything missing (a no-op when all are present).
try {
  $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  $req = if ($Collect) { 'requirements-collect.txt' } else { 'requirements.txt' }
  & $Python -m pip install --quiet --disable-pip-version-check -r (Join-Path $PSScriptRoot $req) 2>&1 | Out-Null
  if ($LASTEXITCODE -ne 0) { Write-Host 'Note: could not update Python libraries; continuing with what is installed.' }
} catch { Write-Host 'Note: could not update Python libraries; continuing with what is installed.' }
finally { $ErrorActionPreference = $prev }

if (-not $NoEnrich) {
  # Key file paths: environment first, then agent.config.json "key_files".
  $cfgPath = Join-Path $PSScriptRoot 'agent.config.json'
  $keyFiles = $null
  if (Test-Path $cfgPath) { try { $keyFiles = (Get-Content $cfgPath -Raw | ConvertFrom-Json).key_files } catch { } }
  $keyNames = 'APOLLO_API_KEY', 'HUNTER_API_KEY', 'GETPROSPECT_API_KEY', 'LUSHA_API_KEY'
  foreach ($k in $keyNames) {
    $var = "$($k)_FILE"
    if (-not [Environment]::GetEnvironmentVariable($var) -and $keyFiles -and $keyFiles.$k) {
      [Environment]::SetEnvironmentVariable($var, [string]$keyFiles.$k, 'Process')
    }
  }
  $anyKey = $false
  foreach ($k in $keyNames) { if ([Environment]::GetEnvironmentVariable($k) -or [Environment]::GetEnvironmentVariable("$($k)_FILE")) { $anyKey = $true } }
  if ($anyKey) {
    Write-Step 'Finding more people with free API quotas (Hunter / GetProspect / Lusha / Apollo)'
    & $Python $tool --enrich --out $outDir --budget-minutes $EnrichMinutes
    if ($LASTEXITCODE -ne 0) { Write-Host 'Note: enrichment failed; continuing with the email check.' }
  }
}

if ($Collect) {
  $cdpPort = if ($env:LEADFORGE_CDP_PORT) { $env:LEADFORGE_CDP_PORT } else { '9222' }
  $cdpUp = $false
  try { Invoke-RestMethod -Uri "http://127.0.0.1:$cdpPort/json/version" -TimeoutSec 3 | Out-Null; $cdpUp = $true } catch { }
  if ($cdpUp) {
    Write-Step 'Finding more people in your signed-in Apollo / ContactOut (collector Chrome)'
    & $Python $tool --collect --out $outDir --budget-minutes $CollectMinutes --cdp-url "http://127.0.0.1:$cdpPort"
    if ($LASTEXITCODE -ne 0) { Write-Host 'Note: the browser collectors failed; continuing with the email check.' }
  } else {
    Write-Host 'Note: the collector Chrome is not running (start-collector-chrome.cmd); browser collectors skipped.'
  }
}

Write-Step 'Checking that port 25 is open from this computer'
& $Python $tool --selftest
$portBlocked = $LASTEXITCODE -ne 0
if ($portBlocked) {
  $changed = [bool](git -C $DataDir status --porcelain -- out)
  if (-not $changed) { Stop-Run 'Port 25 is blocked from this network. Nothing was changed.' }
  Write-Host 'Port 25 is blocked from this network: emails are not checked this time; saving the new people only.'
}

if (-not $portBlocked -and -not $env:LEADFORGE_HELO) {
  try {
    $ip = (Invoke-RestMethod -Uri 'https://api.ipify.org' -TimeoutSec 10).ToString().Trim()
    $ptr = Resolve-DnsName -Name $ip -Type PTR -DnsOnly -ErrorAction Stop |
      Where-Object { $_.Type -eq 'PTR' } | Select-Object -First 1
    if ($ptr -and $ptr.NameHost) { $env:LEADFORGE_HELO = $ptr.NameHost.TrimEnd('.') }
  } catch { }
}
if (-not $portBlocked) {
  if ($env:LEADFORGE_HELO) { Write-Host "EHLO name: $($env:LEADFORGE_HELO)" }
  else { Write-Host 'EHLO name: this PC name (no reverse-DNS found; some servers may refuse)' }

  Write-Step 'Checking emails (this can take a while; polite rate limits apply)'
  $cliArgs = @($tool, '--verify-pending', '--out', $outDir, '--force-smtp', '--budget-minutes', $BudgetMinutes)
  if ($RetryUnverified) { $cliArgs += '--retry-unverified' }
  & $Python @cliArgs
  if ($LASTEXITCODE -ne 0) { Stop-Run 'Verification failed; see the messages above. Nothing was pushed.' }
}

git -C $DataDir add out
git -C $DataDir diff --cached --quiet
if ($LASTEXITCODE -eq 0) { Write-Host 'Nothing changed. Done.' -ForegroundColor Green; exit 0 }
$msg = if ($portBlocked) { 'leadforge: new people from enrichment [skip ci]' } else { 'leadforge: local email verification [skip ci]' }
git -C $DataDir commit --quiet -m $msg
if ($LASTEXITCODE -ne 0) { Stop-Run 'git commit failed.' }
if ($NoPush) {
  if ($portBlocked) { Stop-Run 'New people were committed locally (-NoPush), but port 25 is blocked, so emails were not checked.' }
  Write-Host 'Committed locally (-NoPush). Done.' -ForegroundColor Green; exit 0
}

Write-Step 'Saving results to the private repo'
git -C $DataDir pull --rebase --quiet
if ($LASTEXITCODE -ne 0) {
  git -C $DataDir rebase --abort
  Stop-Run 'A GitHub run changed the same files meanwhile. Your results are committed locally; run: git -C "<data repo>" reset --hard origin/main, then run this script again.'
}
git -C $DataDir push --quiet
if ($LASTEXITCODE -ne 0) { Stop-Run 'git push failed. Your results are committed locally; run the script again later.' }
if ($portBlocked) { Stop-Run 'New people were saved, but port 25 is blocked from this network, so emails were not checked.' }
Write-Host 'Done. Updated leads are in the private repo (valid.csv, new-leads.csv).' -ForegroundColor Green
