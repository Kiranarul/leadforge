<#
.SYNOPSIS
  Registers this LeadForge folder as the PC agent for the signed-in Windows user, then starts it.

.DESCRIPTION
  No administrator rights needed; everything is written for the current user only:
  1. start link  leadforge-agent://start  (HKCU\Software\Classes\leadforge-agent), so the dashboard's
     "Start PC agent" button can start the agent on this PC. The link takes no parameters: whatever
     a web page puts in it, all it can do is start this agent.
  2. a shortcut in the Startup folder, so the agent starts when you sign in (skip: -NoAutoStart)
  3. HKCU\Software\LeadForge InstallDir, so running the installer again repairs this copy

  -Remove undoes all three and stops the agent. Files and leads stay where they are.

.EXAMPLE
  .\agent-setup.ps1
  .\agent-setup.ps1 -Remove
#>
param([switch]$Remove, [switch]$NoStart, [switch]$NoAutoStart)
$ErrorActionPreference = 'Stop'

$agent = Join-Path $PSScriptRoot 'agent.py'
$linkKey = 'HKCU:\Software\Classes\leadforge-agent'
$appKey = 'HKCU:\Software\LeadForge'
$shortcut = Join-Path ([Environment]::GetFolderPath('Startup')) 'LeadForge PC agent.lnk'

function Get-AgentProcess {
  $pidFile = Join-Path $PSScriptRoot 'agent.pid'
  if (-not (Test-Path $pidFile)) { return $null }
  $id = 0
  if (-not [int]::TryParse((Get-Content $pidFile -Raw).Trim(), [ref]$id)) { return $null }
  # A PID can be reused after a restart of the PC, so check that it is really our script.
  Get-CimInstance Win32_Process -Filter "ProcessId = $id" |
    Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*agent.py*' }
}
function Test-AgentBusy($proc) {
  [bool](Get-CimInstance Win32_Process -Filter "ParentProcessId = $($proc.ProcessId)" |
    Where-Object { $_.CommandLine -like '*verify-local.ps1*' })
}

if ($Remove) {
  foreach ($k in $linkKey, $appKey) { if (Test-Path $k) { Remove-Item $k -Recurse -Force } }
  if (Test-Path $shortcut) { Remove-Item $shortcut -Force }
  $p = Get-AgentProcess
  if ($p) { Stop-Process -Id $p.ProcessId -Force }
  Write-Host 'The PC agent is stopped and no longer starts by itself. Files were kept.'
  exit 0
}

# pythonw.exe has no console window.
$pyw = Join-Path (Split-Path $PSScriptRoot -Parent) '.venv-leadforge\Scripts\pythonw.exe'
if (-not (Test-Path $pyw)) {
  $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
  if (-not $cmd) { Write-Host 'STOPPED: Python was not found. Run the installer from the dashboard (Settings, PC agent).' -ForegroundColor Red; exit 1 }
  $pyw = $cmd.Source
}

New-Item "$linkKey\shell\open\command" -Force | Out-Null
Set-ItemProperty $linkKey -Name '(default)' -Value 'URL:LeadForge PC agent'
Set-ItemProperty $linkKey -Name 'URL Protocol' -Value ''
Set-ItemProperty "$linkKey\shell\open" -Name 'FriendlyAppName' -Value 'LeadForge PC agent'
Set-ItemProperty "$linkKey\shell\open\command" -Name '(default)' -Value "`"$pyw`" `"$agent`" --background"
New-Item $appKey -Force | Out-Null
Set-ItemProperty $appKey -Name 'InstallDir' -Value $PSScriptRoot
Write-Host 'Start button registered.'

if ($NoAutoStart) {
  if (Test-Path $shortcut) { Remove-Item $shortcut -Force }
} else {
  $s = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
  $s.TargetPath = $pyw
  $s.Arguments = "`"$agent`" --background"
  $s.WorkingDirectory = $PSScriptRoot
  $s.Description = 'LeadForge PC agent'
  $s.Save()
  Write-Host 'The agent will start when you sign in to Windows.'
}
if ($NoStart) { exit 0 }

$p = Get-AgentProcess
if ($p -and (Test-AgentBusy $p)) {
  Write-Host 'The agent is checking emails right now, so it was left running. It updates itself afterwards.'
  exit 0
}
if ($p) { Stop-Process -Id $p.ProcessId -Force; Start-Sleep -Seconds 1 }
Start-Process -FilePath $pyw -ArgumentList "`"$agent`"", '--background' -WorkingDirectory $PSScriptRoot
for ($i = 0; $i -lt 15; $i++) {
  Start-Sleep -Seconds 1
  $now = Get-AgentProcess
  if ($now -and (-not $p -or $now.ProcessId -ne $p.ProcessId)) {
    Write-Host 'The PC agent is running.' -ForegroundColor Green
    exit 0
  }
}
Write-Host 'STOPPED: the agent did not start. Last lines of agent.log:' -ForegroundColor Red
$log = Join-Path $PSScriptRoot 'agent.log'
if (Test-Path $log) { Get-Content $log -Tail 5 }
exit 1
