<#
.SYNOPSIS
  Checks the "unverified" leads in the private data repo from THIS computer (direct port 25),
  then commits and pushes the updated CSVs.

.DESCRIPTION
  1. git pull the data repo
  2. self-test: is port 25 reachable from here? Stops if not.
  3. EHLO name: LEADFORGE_HELO if set, else this connection's reverse-DNS (PTR) name, else the PC name
  4. leadforge.py --verify-pending --force-smtp
  5. commit + push (skipped with -NoPush)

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

Write-Step 'Checking that port 25 is open from this computer'
& $Python $tool --selftest
if ($LASTEXITCODE -ne 0) { Stop-Run 'Port 25 is blocked from this network. Nothing was changed.' }

if (-not $env:LEADFORGE_HELO) {
  try {
    $ip = (Invoke-RestMethod -Uri 'https://api.ipify.org' -TimeoutSec 10).ToString().Trim()
    $ptr = Resolve-DnsName -Name $ip -Type PTR -DnsOnly -ErrorAction Stop |
      Where-Object { $_.Type -eq 'PTR' } | Select-Object -First 1
    if ($ptr -and $ptr.NameHost) { $env:LEADFORGE_HELO = $ptr.NameHost.TrimEnd('.') }
  } catch { }
}
if ($env:LEADFORGE_HELO) { Write-Host "EHLO name: $($env:LEADFORGE_HELO)" }
else { Write-Host 'EHLO name: this PC name (no reverse-DNS found; some servers may refuse)' }

Write-Step 'Checking emails (this can take a while; polite rate limits apply)'
$cliArgs = @($tool, '--verify-pending', '--out', $outDir, '--force-smtp', '--budget-minutes', $BudgetMinutes)
if ($RetryUnverified) { $cliArgs += '--retry-unverified' }
& $Python @cliArgs
if ($LASTEXITCODE -ne 0) { Stop-Run 'Verification failed; see the messages above. Nothing was pushed.' }

git -C $DataDir add out
git -C $DataDir diff --cached --quiet
if ($LASTEXITCODE -eq 0) { Write-Host 'Nothing changed. Done.' -ForegroundColor Green; exit 0 }
git -C $DataDir commit --quiet -m 'leadforge: local email verification [skip ci]'
if ($LASTEXITCODE -ne 0) { Stop-Run 'git commit failed.' }
if ($NoPush) { Write-Host 'Committed locally (-NoPush). Done.' -ForegroundColor Green; exit 0 }

Write-Step 'Saving results to the private repo'
git -C $DataDir pull --rebase --quiet
if ($LASTEXITCODE -ne 0) {
  git -C $DataDir rebase --abort
  Stop-Run 'A GitHub run changed the same files meanwhile. Your results are committed locally; run: git -C "<data repo>" reset --hard origin/main, then run this script again.'
}
git -C $DataDir push --quiet
if ($LASTEXITCODE -ne 0) { Stop-Run 'git push failed. Your results are committed locally; run the script again later.' }
Write-Host 'Done. Updated leads are in the private repo (valid.csv, new-leads.csv).' -ForegroundColor Green
