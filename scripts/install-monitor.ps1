# Install a self-contained copy and a read-only interactive Windows task.
[CmdletBinding()]
param(
    [ValidateRange(1, 24)][int] $Hours = 2,
    [ValidateRange(1, 200)][int] $MaxPages = 200,
    [string] $Inbox = (Join-Path $env:LOCALAPPDATA 'OSS Sweep\PR-Inbox.html'),
    [switch] $Update,
    [switch] $AutoUpdate
)

$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$taskName = "OSS Sweep PR monitor ($env:USERNAME)"
$root = Join-Path $env:LOCALAPPDATA 'OSS Sweep'
$source = Join-Path (Split-Path -Parent $PSScriptRoot) 'oss_sweep'
$archive = Join-Path $root 'monitor.pyz'
$managed = Join-Path $root 'managed'
$state = Join-Path $root 'monitor'
$python = (Get-Command python.exe).Source
$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
$gh = (Get-Command gh.exe).Source
$Inbox = [IO.Path]::GetFullPath($Inbox)
if ([IO.Path]::GetExtension($Inbox) -ne '.html' -or $Inbox.StartsWith('\\')) {
    throw 'Select a local .html inbox file.'
}
if (!(Test-Path -LiteralPath $pythonw)) { throw 'Select a Python installation with pythonw.exe.' }
& $gh auth status --hostname github.com --active *> $null
if ($LASTEXITCODE) { throw 'Sign in to GitHub CLI on github.com before scheduling the monitor.' }
if (!$Update -and ((Test-Path -LiteralPath $archive) -or (Test-Path -LiteralPath $managed) -or (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue))) {
    throw 'An installation exists. Use -Update to replace the installed monitor and schedule.'
}
[IO.Directory]::CreateDirectory($root) | Out-Null
if ($AutoUpdate) {
    $archive = Join-Path $managed 'oss-sweep.py'
    if (Test-Path -LiteralPath $managed) {
        & $python -I $archive updates enable | Out-Null
        if ($LASTEXITCODE) { throw 'Could not enable the managed launcher.' }
    } else {
        # Use only the trusted checkout next to this script, independent of the caller's directory.
        $bootstrap = 'import sys;sys.path.insert(0,sys.argv[1]);from oss_sweep.managed import install;install(sys.argv[2],sys.argv[3])'
        & $python -I -c $bootstrap (Split-Path -Parent $source) $managed $gh
        if ($LASTEXITCODE) { throw 'Could not install the verified version. The task is unchanged.' }
    }
} else {
$build = @'
from pathlib import Path
import os, sys, tempfile, zipfile
if sys.version_info < (3, 13):
    sys.exit("The monitor requires Python 3.13 or newer.")
source, target, gh = map(Path, sys.argv[1:])
if not (source / "alerts.py").is_file():
    sys.exit("Run this script from an OSS Sweep source distribution.")
with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
    temp = Path(f.name)
try:
    with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for file in sorted(source.glob("*.py")):
            archive.write(file, "oss_sweep/" + file.name)
        archive.writestr("__main__.py", "import os,sys\n"
            + f"os.environ['PATH']={str(gh.parent)!r}+os.pathsep+os.environ['PATH']\n"
            + "from oss_sweep.cli import main\nraise SystemExit(main())\n")
    os.replace(temp, target)
finally:
    temp.unlink(missing_ok=True)
'@
$build | & $python -I - $source $archive $gh
if ($LASTEXITCODE) { throw 'Could not package the local monitor.' }
}
& $python -I $archive monitor --help | Out-Null
if ($LASTEXITCODE) { throw 'Cannot start the installed monitor.' }
$arguments = '-I "{0}" --state-dir "{1}" monitor --max-pages {2} --desktop --inbox "{3}"' -f $archive, $state, $MaxPages, $Inbox
$action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $root
$interval = New-TimeSpan -Hours $Hours
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Add($interval) -RepetitionInterval $interval
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force:$Update -Description 'Read authored GitHub PRs and show one popup for new interventions.' | Out-Null
Get-ScheduledTaskInfo -TaskName $taskName | Select-Object TaskName, NextRunTime
Write-Output "Local inbox at $Inbox"
