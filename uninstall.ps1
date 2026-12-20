# codebuddy-baton uninstaller entry point for Windows PowerShell 5.1+ / PowerShell 7+.
# Forwards all arguments to: python scripts\install.py uninstall [args...]
# Requires Python 3.11+. Set CB_BATON_PYTHON to force a specific interpreter.
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Installer = Join-Path $ScriptDir "scripts\install.py"

if (-not (Test-Path -LiteralPath $Installer -PathType Leaf)) {
    [Console]::Error.WriteLine("Error: cannot find $Installer. Run this script inside the complete codebuddy-baton release/source directory.")
    exit 1
}

function Test-PythonCandidate {
    param([string]$Exe, [string[]]$Prefix = @())
    $cmd = Get-Command -Name $Exe -ErrorAction SilentlyContinue
    if ($null -eq $cmd) { return $false }
    try {
        & $Exe @Prefix -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" *> $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

$PythonExe = $null
$PythonPrefix = @()
if ($env:CB_BATON_PYTHON) {
    if (Test-PythonCandidate -Exe $env:CB_BATON_PYTHON) {
        $PythonExe = $env:CB_BATON_PYTHON
    }
} else {
    if (Test-PythonCandidate -Exe "py" -Prefix @("-3")) {
        $PythonExe = "py"
        $PythonPrefix = @("-3")
    }
    if (-not $PythonExe -and (Test-PythonCandidate -Exe "py" -Prefix @("-3.11"))) {
        $PythonExe = "py"
        $PythonPrefix = @("-3.11")
    }
    if (-not $PythonExe) {
        foreach ($name in @("python", "python3")) {
            if (Test-PythonCandidate -Exe $name) { $PythonExe = $name; break }
        }
    }
}

if (-not $PythonExe) {
    [Console]::Error.WriteLine("Error: Python 3.11+ is required. Install Python 3.11 or newer, or set CB_BATON_PYTHON to its interpreter path.")
    exit 2
}

$Rest = @($args)
if ($PythonPrefix.Count -gt 0) {
    & $PythonExe @PythonPrefix -B $Installer uninstall @Rest
} else {
    & $PythonExe -B $Installer uninstall @Rest
}
exit $LASTEXITCODE
