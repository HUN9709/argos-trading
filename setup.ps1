# Create a fresh environment for this checkout. Run from Windows PowerShell 5.1+.
[CmdletBinding()]
param(
    [ValidateSet('base', 'dev', 'build', 'cpu', 'cu128')][string]$Profile = 'base',
    [string]$PythonExe,
    [string]$Environment,
    [string]$Wheelhouse
)
$ErrorActionPreference = 'Stop'
$Profile = $Profile.ToLowerInvariant()
$pin = (Get-Content -LiteralPath (Join-Path $PSScriptRoot '.python-version') -Raw).Trim()
$minor = ($pin.Split('.')[0..1] -join '.')
$worker = $Profile -in @('cpu', 'cu128')
$files = switch ($Profile) {
    'base'  { 'requirements.txt' }
    'dev'   { 'requirements-dev.txt' }
    'build' { 'requirements-build.txt' }
    default { 'requirements-rl.txt'; "requirements-rl-$Profile.txt" }
}
foreach ($file in $files) {
    if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $file) -PathType Leaf)) {
        throw "This repository has no $Profile profile. Check README.md."
    }
}
if (-not $Environment) {
    $name = if ($worker -and (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'argos_app.py'))) {
        'local\rl-env'
    } elseif ($Profile -eq 'base') { '.venv' } else { ".venv-$Profile" }
    $Environment = Join-Path $PSScriptRoot $name
}
$target = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Environment)
if (Test-Path -LiteralPath $target) { throw "Existing folder left unchanged. Choose a new -Environment path. $target" }
$source = @()
if ($Wheelhouse) {
    if (-not (Test-Path -LiteralPath $Wheelhouse -PathType Container)) { throw "Wheelhouse not found. $Wheelhouse" }
    $source = @('--no-index', '--find-links', (Resolve-Path -LiteralPath $Wheelhouse).Path)
}
$selector = @()
if (-not $PythonExe) {
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        $PythonExe = 'py.exe'
        $selector = @("-$minor")
    } else { $PythonExe = 'python.exe' }
}
$check = @'
import pathlib, re, sys, sysconfig, tomllib
metadata = tomllib.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))
lo, hi = map(int, re.fullmatch(r'>=3\.(\d+),<3\.(\d+)', metadata['project']['requires-python']).groups())
if not (sys.version_info.major == 3 and lo <= sys.version_info.minor < hi and
        sys.implementation.name == 'cpython' and sysconfig.get_platform() == 'win-amd64'
        and not sysconfig.get_config_var('Py_GIL_DISABLED')):
    sys.exit('Expected Windows x64 CPython within the range specified in pyproject.toml.')
print('Python', sys.version.split()[0], sys.executable)
'@
& $PythonExe @selector -I -B -c $check (Join-Path $PSScriptRoot 'pyproject.toml')
if ($LASTEXITCODE -ne 0) { throw "Use -PythonExe with the path to a full CPython installation ($pin recommended)." }
New-Item -ItemType Directory -Path $target -ErrorAction Stop | Out-Null
& $PythonExe @selector -I -B -m venv $target
if ($LASTEXITCODE -ne 0) { throw 'Could not create a virtual environment.' }
$exe = Join-Path $target 'Scripts\python.exe'
$pip = @('-I', '-B', '-m', 'pip', '--isolated', '--disable-pip-version-check', '--no-input')
foreach ($file in $files) {
    $path = Join-Path $PSScriptRoot $file
    & $exe @pip install --only-binary=:all: @source -r $path
    if ($LASTEXITCODE -ne 0) { throw "Could not install $file. The incomplete environment remains at $target." }
}
& $exe @pip check
if ($LASTEXITCODE -ne 0) { throw 'Installed packages have incompatible requirements.' }
if ($worker) {
    $smoke = if (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'argos_research_lab')) { 'import tzdata' } else { 'import safetensors.torch' }
    & $exe -I -B -c "import torch, numpy, psutil; $smoke; print('PyTorch', torch.__version__)"
    if ($LASTEXITCODE -ne 0) { throw 'Worker import check failed.' }
}
Write-Output "Ready $exe"
