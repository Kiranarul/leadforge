<#
.SYNOPSIS
  Checks the "unverified" leads in the private data repo from THIS computer (direct port 25),
  then commits and pushes the updated CSVs.

.DESCRIPTION
  1. git pull the data repo
  2. free API enrichment (Hunter / GetProspect / Lusha people, Apollo company details) when keys
     are configured; skipped with -NoEnrich
  3. self-test: is port 25 reachable from here? If not, the email check is skipped
     (enrichment results are still saved) and the script exits 1.
  4. EHLO name: LEADFORGE_HELO if set, else this connection's reverse-DNS (PTR) name, else the PC name
  5. leadforge.py --verify-pending --force-smtp
  6. when QUICKEMAILVERIFICATION_API_KEY(_FILE) is configured: leadforge.py --verify-pending
     --verify-api for the rows SMTP could not settle (greylisted, catch-all, port 25 blocked);
     skipped with -NoApiCheck
  7. commit + push (skipped with -NoPush)

  API keys: HUNTER_ / GETPROSPECT_ / LUSHA_ / APOLLO_ / QUICKEMAILVERIFICATION_API_KEY_FILE from the environment, else the
  "key_files" entry of agent.config.json ({"HUNTER_API_KEY": "C:/path/to/file", ...}).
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
  [switch]$NoApiCheck,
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
  & $Python -m pip install --quiet --disable-pip-version-check -r (Join-Path $PSScriptRoot 'requirements.txt') 2>&1 | Out-Null
  if ($LASTEXITCODE -ne 0) { Write-Host 'Note: could not update Python libraries; continuing with what is installed.' }
} catch { Write-Host 'Note: could not update Python libraries; continuing with what is installed.' }
finally { $ErrorActionPreference = $prev }

# Key file paths: environment first, then agent.config.json "key_files" (single path or list of paths).
$cfgPath = Join-Path $PSScriptRoot 'agent.config.json'
$cfgObj = $null
$keyFiles = $null
if (Test-Path $cfgPath) { try { $cfgObj = Get-Content $cfgPath -Raw | ConvertFrom-Json; $keyFiles = $cfgObj.key_files } catch { } }
if (-not $env:LEADFORGE_DASHBOARD_URL -and $cfgObj -and $cfgObj.url) {
  $env:LEADFORGE_DASHBOARD_URL = ([string]$cfgObj.url).TrimEnd('/')
}
if (-not $env:LEADFORGE_AGENT_TOKEN_FILE -and $cfgObj -and $cfgObj.token_file -and (Test-Path ([string]$cfgObj.token_file))) {
  $env:LEADFORGE_AGENT_TOKEN_FILE = [string]$cfgObj.token_file
}
function Set-KeyFilePaths([string]$name, $raw, [bool]$plural = $false) {
  if (-not $raw) { return }
  $items = if ($raw -is [System.Array]) { $raw } else { @($raw) }
  foreach ($item in $items) {
    $p = ([string]$item).Trim()
    if (-not $p -or -not (Test-Path $p)) { continue }
    if ($plural -and -not [Environment]::GetEnvironmentVariable("$($name)S_FILE")) {
      [Environment]::SetEnvironmentVariable("$($name)S_FILE", $p, 'Process')
      continue
    }
    $baseVar = "$($name)_FILE"
    if (-not [Environment]::GetEnvironmentVariable($baseVar)) {
      [Environment]::SetEnvironmentVariable($baseVar, $p, 'Process')
      continue
    }
    $slot = 2
    while ([Environment]::GetEnvironmentVariable("$($name)_$($slot)_FILE") -or [Environment]::GetEnvironmentVariable("$($name)_$($slot)")) {
      $slot++
    }
    [Environment]::SetEnvironmentVariable("$($name)_$($slot)_FILE", $p, 'Process')
  }
}
function Test-AnyKeyEnv([string[]]$names) {
  $allVars = [Environment]::GetEnvironmentVariables('Process')
  foreach ($name in $names) {
    $pat = "^$([regex]::Escape($name))(S|_\d+)?(_FILE)?$"
    foreach ($ek in $allVars.Keys) {
      if (([string]$ek -match $pat) -and [string]$allVars[$ek]) { return $true }
    }
  }
  return $false
}
$keyNames = 'HUNTER_API_KEY', 'GETPROSPECT_API_KEY', 'LUSHA_API_KEY', 'APOLLO_API_KEY'
$checkKey = 'QUICKEMAILVERIFICATION_API_KEY'
foreach ($k in ($keyNames + $checkKey + 'LEADFORGE_IMPORT_TOKEN')) {
  if ($keyFiles) {
    if ($keyFiles.PSObject.Properties.Name -contains $k) { Set-KeyFilePaths $k $keyFiles.$k $false }
    $plural = "$($k)S"
    if ($keyFiles.PSObject.Properties.Name -contains $plural) { Set-KeyFilePaths $k $keyFiles.$plural $true }
  }
}
if (-not $env:LEADFORGE_IMPORT_TOKEN -and $env:LEADFORGE_IMPORT_TOKEN_FILE -and (Test-Path $env:LEADFORGE_IMPORT_TOKEN_FILE)) {
  $env:LEADFORGE_IMPORT_TOKEN = (Get-Content $env:LEADFORGE_IMPORT_TOKEN_FILE -Raw).Trim()
}
if (-not $env:POSTROOM_URL -and $cfgObj -and $cfgObj.postroom_url) {
  $env:POSTROOM_URL = [string]$cfgObj.postroom_url
}
$hasDashKeys = [bool]($env:LEADFORGE_DASHBOARD_URL -and ($env:FINDER_AUTOMATION_TOKEN -or $env:LEADFORGE_AGENT_TOKEN -or ($env:LEADFORGE_AGENT_TOKEN_FILE -and (Test-Path $env:LEADFORGE_AGENT_TOKEN_FILE))))
$apiCheck = (-not $NoApiCheck) -and ($hasDashKeys -or (Test-AnyKeyEnv @($checkKey)))

if (-not $NoEnrich) {
  $anyKey = $hasDashKeys -or (Test-AnyKeyEnv $keyNames)
  if ($anyKey) {
    Write-Step 'Finding more people and company details with free API quotas (Hunter / GetProspect / Lusha / Apollo)'
    & $Python $tool --enrich --out $outDir --budget-minutes $EnrichMinutes
    if ($LASTEXITCODE -ne 0) { Write-Host 'Note: enrichment failed; continuing with the email check.' }
  }
}

Write-Step 'Checking that port 25 is open from this computer'
& $Python $tool --selftest
$portBlocked = $LASTEXITCODE -ne 0
if ($portBlocked) {
  $changed = [bool](git -C $DataDir status --porcelain -- out)
  if (-not $changed -and -not $apiCheck) { Stop-Run 'Port 25 is blocked from this network. Nothing was changed.' }
  if ($apiCheck) { Write-Host 'Port 25 is blocked from this network: emails are checked through the verification API only.' }
  else { Write-Host 'Port 25 is blocked from this network: emails are not checked this time; saving the new people only.' }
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

if ($apiCheck) {
  Write-Step 'Checking the remaining emails through the verification API (free daily allowance)'
  & $Python $tool --verify-pending --verify-api --out $outDir --budget-minutes $BudgetMinutes
  if ($LASTEXITCODE -ne 0) { Write-Host 'Note: the API check failed; continuing with what was checked.' }
}

# Accept-all companies found just now: their published staff addresses go to Postroom's "published" group.
& $Python (Join-Path $PSScriptRoot 'research.py') --out $outDir --published
if ($LASTEXITCODE -ne 0) { Write-Host 'Note: the published list was not refreshed; continuing.' }

git -C $DataDir add out
git -C $DataDir diff --cached --quiet
if ($LASTEXITCODE -eq 0) { Write-Host 'Nothing changed. Done.' -ForegroundColor Green; exit 0 }
$smtpSkipped = $portBlocked -and -not $apiCheck      # no email check of any kind happened
$msg = if ($smtpSkipped) { 'leadforge: new people from enrichment [skip ci]' } elseif ($portBlocked) { 'leadforge: email check through the API [skip ci]' } else { 'leadforge: local email verification [skip ci]' }
git -C $DataDir commit --quiet -m $msg
if ($LASTEXITCODE -ne 0) { Stop-Run 'git commit failed.' }
if ($NoPush) {
  if ($smtpSkipped) { Stop-Run 'New people were committed locally (-NoPush), but port 25 is blocked, so emails were not checked.' }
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
if ($smtpSkipped) { Stop-Run 'New people were saved, but port 25 is blocked from this network, so emails were not checked.' }
$validPath = Join-Path $outDir 'valid.csv'
$syncScript = Join-Path $PSScriptRoot 'postroom_sync.py'
if ((Test-Path $validPath) -and (Test-Path $syncScript) -and $env:POSTROOM_URL -and $env:LEADFORGE_IMPORT_TOKEN) {
  Write-Step 'Syncing verified leads to Postroom CRM'
  & $Python $syncScript $validPath
  if ($LASTEXITCODE -ne 0) { Write-Host 'Note: Postroom sync failed; verify finished and was saved to GitHub.' }
}
Write-Host 'Done. Updated leads are in the private repo (valid.csv, new-leads.csv).' -ForegroundColor Green
