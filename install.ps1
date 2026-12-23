# Proxy Atlas bootstrap. Windows PowerShell 5.1; ASCII-only source and messages.
# All application data are stored separately under LOCALAPPDATA\ProxyAtlas.
$ErrorActionPreference = 'Stop'
$installDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $installDir
$venv = Join-Path $installDir '.venv'
$venvPython = Join-Path $venv 'Scripts\python.exe'
$venvPythonw = Join-Path $venv 'Scripts\pythonw.exe'
$versionCheck = 'import sys; sys.exit(0 if (3,10) <= sys.version_info[:2] < (3,15) else 1)'
$script:pythonLauncherVersion = $null
$logDir = Join-Path $env:LOCALAPPDATA 'ProxyAtlas'
if (-not (Test-Path -LiteralPath $logDir -PathType Container)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}
$setupLog = Join-Path $logDir 'setup.log'
function Log-Setup([string]$message) {
    ('{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $message) |
        Out-File -LiteralPath $setupLog -Append -Encoding utf8
}
function Test-Python([string]$exe, [string[]]$extra = @()) {
    if ([string]::IsNullOrWhiteSpace($exe)) { return $null }
    $exe = $exe.Trim('"').Trim()
    if ($exe -match '(?i)\\WindowsApps\\python(?:3)?\.exe$') { return $null }
    try {
        if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { return $null }
        # Some py.exe distributions report a virtualized sys.executable path.
        # Validate the interpreter by executing it, not by testing that reported path.
        # Exit status proves a compatible interpreter actually ran. Do not rely
        # on stdout from sys.executable, or on embedded quotes in PS 5.1 -c args.
        & $exe @extra -c $versionCheck 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { return $exe }
    } catch {
        Log-Setup ('Interpreter rejected: ' + $exe + ' (' + $_.Exception.Message + ')')
    }
    return $null
}
function Find-Python {
    $script:pythonLauncherVersion = $null
    # First check the folder used by the previous release and common default installs.
    $candidates = New-Object 'System.Collections.Generic.List[string]'
    if (Test-Path -LiteralPath $venvPython -PathType Leaf) { $candidates.Add($venvPython) }
    $candidates.Add((Join-Path $env:LOCALAPPDATA 'Programs\ProxyAtlasPython312\python.exe'))
    foreach ($base in @((Join-Path $env:LOCALAPPDATA 'Programs\Python'),
                        (Join-Path $env:LOCALAPPDATA 'Programs'),
                        (Join-Path $env:ProgramFiles 'Python'))) {
        foreach ($name in @('Python314','Python313','Python312','Python311','Python310',
                            'ProxyAtlasPython312')) {
            $candidates.Add((Join-Path (Join-Path $base $name) 'python.exe'))
        }
    }
    foreach ($name in @('python.exe', 'python3.exe')) {
        foreach ($cmd in @(Get-Command $name -All -ErrorAction SilentlyContinue)) {
            if ($cmd -and $cmd.Source) { $candidates.Add($cmd.Source) }
        }
    }
    # PEP 514 registry: an earlier Python installer may ignore TargetDir and
    # reuse its registered location, even when its process reports exit code 0.
    foreach ($regRoot in @('HKCU:\Software\Python', 'HKLM:\Software\Python',
                            'HKLM:\Software\WOW6432Node\Python')) {
        foreach ($distribution in @(Get-ChildItem -Path $regRoot -ErrorAction SilentlyContinue)) {
            foreach ($version in @(Get-ChildItem -LiteralPath $distribution.PSPath -ErrorAction SilentlyContinue)) {
                $installKey = Get-Item -LiteralPath ($version.PSPath + '\InstallPath') -ErrorAction SilentlyContinue
                if (-not $installKey) { continue }
                $explicit = [string]$installKey.GetValue('ExecutablePath', '')
                if ($explicit) { $candidates.Add($explicit) }
                $folder = [string]$installKey.GetValue('', '')
                if ($folder) { $candidates.Add((Join-Path $folder 'python.exe')) }
            }
        }
    }
    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    foreach ($exe in $candidates) {
        if (-not $seen.Add($exe)) { continue }
        $found = Test-Python $exe
        if ($found) {
            Log-Setup ('Using Python: ' + $found)
            return $found
        }
    }
    # py.exe may launch an interpreter whose sys.executable path is virtualized.
    # Keep py.exe and its version selector together when creating the venv.
    $launchers = @(Get-Command 'py.exe' -All -ErrorAction SilentlyContinue |
                   Where-Object { $_ -and $_.Source } | ForEach-Object { $_.Source })
    $systemLauncher = Join-Path $env:WINDIR 'py.exe'
    if (Test-Path -LiteralPath $systemLauncher -PathType Leaf) {
        $launchers += $systemLauncher
    }
    foreach ($launcher in ($launchers | Select-Object -Unique)) {
        foreach ($release in @('-3.12', '-3.13', '-3.11', '-3.10', '-3')) {
            $found = Test-Python -exe $launcher -extra @($release)
            if ($found) {
                $script:pythonLauncherVersion = $release
                Log-Setup ('Using Python launcher: ' + $found + ' ' + $release)
                return $found
            }
        }
    }
    return $null
}
function Request-PythonPath {
    Write-Host 'If Python is already installed in a custom location, enter the full path to python.exe.' -ForegroundColor Yellow
    Write-Host 'Example: C:\Users\YOUR_USER\AppData\Local\Programs\Python\Python312\python.exe'
    $entered = Read-Host 'Python path (press Enter to skip)'
    if ([string]::IsNullOrWhiteSpace($entered)) { return $null }
    $entered = [Environment]::ExpandEnvironmentVariables($entered.Trim().Trim('"'))
    $found = Test-Python $entered
    if (-not $found) {
        Write-Host 'The selected file is missing or is not Python 3.10 through 3.14.' -ForegroundColor Yellow
        return $null
    }
    Log-Setup ('Using manually selected Python: ' + $found)
    return $found
}
function Install-OfficialPython {
    $answer = Read-Host 'Python not found. Download and install official Python 3.12.10 for this user (~26 MB)? [Y/N]'
    if ($answer -notmatch '^(?i:y|yes)$') {
        throw 'Python installation declined. Install it from https://www.python.org/downloads/windows/ and retry.'
    }
    if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') {
        $arch = 'arm64'
    } elseif ([Environment]::Is64BitOperatingSystem) {
        $arch = 'amd64'
    } else {
        $arch = 'win32'
    }
    $file = if ($arch -eq 'win32') { 'python-3.12.10.exe' } else { 'python-3.12.10-' + $arch + '.exe' }
    $url = 'https://www.python.org/ftp/python/3.12.10/' + $file
    $tempFolder = Join-Path $env:TEMP ('ProxyAtlasSetup-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tempFolder | Out-Null
    $installer = Join-Path $tempFolder $file
    $target = Join-Path $env:LOCALAPPDATA 'Programs\ProxyAtlasPython312'
    $pythonLog = Join-Path $logDir 'python-install.log'
    try {
        Write-Host ('Downloading official Python: ' + $url) -ForegroundColor Cyan
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $url -OutFile $installer -UseBasicParsing -ErrorAction Stop
        $signature = Get-AuthenticodeSignature -FilePath $installer
        if ($signature.Status -ne 'Valid' -or -not $signature.SignerCertificate -or
            $signature.SignerCertificate.Subject -notmatch 'Python Software Foundation') {
            throw 'Python installer signature verification failed; installer was not run.'
        }
        Write-Host 'Verified signature. Installing Python for this Windows user...' -ForegroundColor Cyan
        $arguments = @('/quiet', 'InstallAllUsers=0', ('TargetDir="' + $target + '"'),
                       'PrependPath=0', 'Include_pip=1', 'Include_launcher=0',
                       'Include_test=0', 'Shortcuts=0', ('/log "' + $pythonLog + '"'))
        $process = Start-Process -FilePath $installer -ArgumentList $arguments -Wait -PassThru
        Log-Setup ('Python installer exit code: ' + $process.ExitCode)
        if ($process.ExitCode -notin @(0,3010)) {
            throw ('Python installer returned code ' + $process.ExitCode + '. Log: ' + $pythonLog)
        }
        # Do NOT assume the requested TargetDir is where Python was installed.
        $found = Find-Python
        if ($found) { return $found }
        Write-Host 'The installer completed, but no compatible Python was found at registered or common paths.' -ForegroundColor Yellow
        Write-Host ('Python installer log: ' + $pythonLog) -ForegroundColor Yellow
        $found = Request-PythonPath
        if ($found) { return $found }
        throw ('Python installation could not be verified. Run the official Python installer interactively or select python.exe. Log: ' + $pythonLog)
    } finally {
        Remove-Item -LiteralPath $tempFolder -Recurse -Force -ErrorAction SilentlyContinue
    }
}

try {
    Log-Setup 'Proxy Atlas 1.5.4 startup'
    $verified = Test-Python $venvPython
    if (-not $verified) {
        if (Test-Path -LiteralPath $venv -PathType Container) {
            $broken = $venv + '.incomplete-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
            Move-Item -LiteralPath $venv -Destination $broken
            Log-Setup ('Moved incomplete virtual environment to ' + $broken)
        }
        Write-Host 'Proxy Atlas: preparing Python environment...' -ForegroundColor Cyan
        $basePython = Find-Python
        if (-not $basePython) { $basePython = Request-PythonPath }
        if (-not $basePython) { $basePython = Install-OfficialPython }
        $pythonInvokeArgs = @()
        if ($script:pythonLauncherVersion) {
            $pythonInvokeArgs = @($script:pythonLauncherVersion)
        }
        Write-Host ('Python located: ' + $basePython + ' ' + ($pythonInvokeArgs -join ' ')) -ForegroundColor Green
        # For a py.exe launcher, run py -3.x -m venv directly; do not invoke
        # sys.executable as a separate file, since it may not exist on disk.
        & $basePython @pythonInvokeArgs -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw 'Creating the Python virtual environment failed.' }
        $verified = Test-Python $venvPython
        if (-not $verified) { throw 'Python virtual environment could not be started.' }
    }
    & $venvPython -c 'import importlib.util,sys; sys.exit(0 if all(importlib.util.find_spec(n) for n in ("PIL", "pystray")) else 1)'
    if ($LASTEXITCODE -ne 0) {
        Write-Host 'Proxy Atlas: installing desktop and tray dependencies...' -ForegroundColor Cyan
        & $venvPython -m pip install --disable-pip-version-check -r (Join-Path $installDir 'requirements.txt')
        if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed. Check the internet connection.' }
    }
    if (-not (Test-Path -LiteralPath $venvPythonw -PathType Leaf)) {
        throw 'pythonw.exe is missing in the virtual environment.'
    }
    try {
        $desktop = [Environment]::GetFolderPath('DesktopDirectory')
        if (-not $desktop) { throw 'Desktop directory could not be found.' }
        $shortcut = Join-Path $desktop 'Proxy Atlas.lnk'
        $shell = New-Object -ComObject WScript.Shell
        $link = $shell.CreateShortcut($shortcut)
        $link.TargetPath = $venvPythonw
        $link.Arguments = '"' + (Join-Path $installDir 'launcher.pyw') + '"'
        $link.WorkingDirectory = $installDir
        $link.IconLocation = (Join-Path $installDir 'assets\proxy_atlas.ico') + ',0'
        $link.Description = 'Proxy Atlas - desktop proxy manager'
        $link.Save()
        Write-Host ('Desktop shortcut ready: ' + $shortcut) -ForegroundColor Green
        Log-Setup ('Desktop shortcut: ' + $shortcut)
    } catch {
        Write-Warning ('Shortcut creation failed; app can still run: ' + $_.Exception.Message)
        Log-Setup ('Shortcut creation failed: ' + $_.Exception.Message)
    }
    Write-Host 'Proxy Atlas setup complete.' -ForegroundColor Green
    Log-Setup 'Setup complete'
} catch {
    Log-Setup ('Setup failed: ' + $_.Exception.Message)
    Write-Host ('Setup diagnostic log: ' + $setupLog) -ForegroundColor Yellow
    throw
}
