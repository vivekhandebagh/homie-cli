# Homie Compute installer for Windows (PowerShell 5.1+).
#
#   irm https://raw.githubusercontent.com/vivekhandebagh/homie-cli/shabd-main/install.ps1 | iex
#
# With your group's secret (no prompts):
#   $env:HOMIE_SECRET = "YOUR_GROUP_SECRET"; irm https://raw.githubusercontent.com/vivekhandebagh/homie-cli/shabd-main/install.ps1 | iex
#
# Run it from an *administrator* PowerShell to also open homie's firewall
# ports; otherwise it prints the commands to do that later.
#
# Environment variables (or -Secret/-Name/-Ref when run as a file):
#   HOMIE_SECRET  group secret        HOMIE_NAME    display name
#   HOMIE_REF     branch to install (default: shabd-main)
#   HOMIE_SOURCE  install from this path or URL instead of GitHub

function Install-Homie {
    param([string[]]$Arguments)

    # Not "Stop": PowerShell 5.1 would treat any native tool writing to stderr
    # (uv progress, docker when stopped) as fatal. Failures are checked by hand.
    $ErrorActionPreference = "Continue"

    $Secret = $env:HOMIE_SECRET
    $Name = $env:HOMIE_NAME
    $Ref = if ($env:HOMIE_REF) { $env:HOMIE_REF } else { "shabd-main" }
    for ($i = 0; $i -lt $Arguments.Count; $i++) {
        switch ($Arguments[$i]) {
            "-Secret" { $Secret = $Arguments[++$i] }
            "-Name"   { $Name = $Arguments[++$i] }
            "-Ref"    { $Ref = $Arguments[++$i] }
        }
    }

    $Repo = "vivekhandebagh/homie-cli"
    $Source = if ($env:HOMIE_SOURCE) { $env:HOMIE_SOURCE } else { "https://github.com/$Repo/archive/refs/heads/$Ref.zip" }
    $SourceUrl = $Source
    if (Test-Path $Source) {
        $Source = (Resolve-Path $Source).Path
        $SourceUrl = "file:///" + ($Source -replace "\\", "/")
    }
    $HomieRoot = Join-Path $HOME ".homie-cli"
    $DiscoveryPort = 5555
    $WorkerPort = 5556

    function Ok($msg)   { Write-Host "  [ok] $msg" -ForegroundColor Green }
    function Warn($msg) { Write-Host "  [!]  $msg" -ForegroundColor Yellow }
    function Fail($msg) { Write-Host "  [x]  $msg" -ForegroundColor Red }
    function Dim($msg)  { Write-Host "       $msg" -ForegroundColor DarkGray }

    function Add-ToUserPath($dir) {
        $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
        if (-not $userPath) { $userPath = "" }
        if (($userPath -split ";") -notcontains $dir) {
            [Environment]::SetEnvironmentVariable("Path", ($userPath.TrimEnd(";") + ";" + $dir).TrimStart(";"), "User")
        }
        if (($env:Path -split ";") -notcontains $dir) { $env:Path = "$env:Path;$dir" }
    }

    # A real Python 3.10+, not the Microsoft Store placeholder in WindowsApps
    function Find-Python {
        $candidates = @()
        if (Get-Command py -ErrorAction SilentlyContinue) { $candidates += ,@("py", "-3") }
        foreach ($exe in @("python3", "python")) {
            $cmd = Get-Command $exe -ErrorAction SilentlyContinue
            if ($cmd -and $cmd.Source -notlike "*\WindowsApps\*") { $candidates += ,@($cmd.Source) }
        }
        foreach ($c in $candidates) {
            try {
                $exe = $c[0]; $rest = @($c | Select-Object -Skip 1)
                $out = & $exe @rest -c "import sys; print(sys.executable if sys.version_info >= (3, 10) else '')" 2>$null
                if ($LASTEXITCODE -eq 0 -and $out) { return $out.Trim() }
            } catch { }
        }
        return $null
    }

    Write-Host ""
    Write-Host "Homie Compute installer" -ForegroundColor Cyan
    Dim "source: $Source"
    Write-Host ""

    # ------------------------------------------------------------ Install
    $python = Find-Python
    $uv = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $uv -and -not $python) {
        Write-Host "No Python 3.10+ found; installing uv (it brings its own Python)..."
        powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex" | Out-Null
        Add-ToUserPath (Join-Path $HOME ".local\bin")
        $uv = Get-Command uv -ErrorAction SilentlyContinue
        if (-not $uv) { Fail "Couldn't install uv. Install Python 3.11 from https://www.python.org/downloads/ (tick 'Add to PATH') and run this again."; return }
    }

    $installedWith = $null
    if ($uv) {
        Write-Host "Installing with uv..."
        & uv tool install --quiet --force --python ">=3.10" "homie-compute @ $SourceUrl"
        if ($LASTEXITCODE -ne 0) { Fail "uv couldn't install homie."; return }
        $binDir = (& uv tool dir --bin).Trim()
        Add-ToUserPath $binDir
        $installedWith = "uv"
    } elseif ($python -and (Get-Command pipx -ErrorAction SilentlyContinue)) {
        Write-Host "Installing with pipx..."
        & pipx install --force --python $python $Source
        if ($LASTEXITCODE -ne 0) { Fail "pipx couldn't install homie."; return }
        & pipx ensurepath | Out-Null
        Add-ToUserPath (Join-Path $HOME ".local\bin")
        $installedWith = "pipx"
    } else {
        $venv = Join-Path $HomieRoot "venv"
        Write-Host "Installing into $venv ..."
        New-Item -ItemType Directory -Force -Path $HomieRoot | Out-Null
        & $python -m venv --clear $venv
        if ($LASTEXITCODE -ne 0) { Fail "Couldn't create a virtual environment."; return }
        $vpy = Join-Path $venv "Scripts\python.exe"
        & $vpy -m pip install --quiet --disable-pip-version-check --upgrade pip
        & $vpy -m pip install --quiet --disable-pip-version-check $Source
        if ($LASTEXITCODE -ne 0) { Fail "pip couldn't install homie."; return }
        # A one-line shim, so only `homie` lands on PATH (not the venv's python)
        $shimDir = Join-Path $HomieRoot "bin"
        New-Item -ItemType Directory -Force -Path $shimDir | Out-Null
        Set-Content -Path (Join-Path $shimDir "homie.cmd") -Encoding ASCII -Value "@`"$venv\Scripts\homie.exe`" %*"
        Add-ToUserPath $shimDir
        $installedWith = "venv"
    }
    Ok "Installed homie ($installedWith)"

    $homie = Get-Command homie -ErrorAction SilentlyContinue
    if (-not $homie) { Fail "Installed, but the homie command isn't on PATH. Open a new PowerShell window and try 'homie doctor'."; return }

    # ------------------------------------------------------------ Docker
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Warn "Docker isn't installed. You can send jobs without it, but sharing this PC needs it:"
        Dim  "https://www.docker.com/products/docker-desktop/  (it sets up WSL2 for you)"
    } else {
        $osType = (& docker info --format "{{.OSType}}" 2>$null)
        if ($LASTEXITCODE -ne 0) {
            Warn "Docker is installed but not running. Start Docker Desktop before 'homie up'."
        } elseif ($osType -ne "linux") {
            Warn "Docker is in Windows-container mode. Right-click the Docker tray icon > 'Switch to Linux containers...'."
        } else {
            Ok "Docker running (Linux containers)"
        }
    }

    # ------------------------------------------------------------ Network + firewall
    $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)

    try {
        $public = @(Get-NetConnectionProfile -ErrorAction Stop | Where-Object { $_.NetworkCategory -eq "Public" })
        foreach ($p in $public) {
            if ($isAdmin) {
                Set-NetConnectionProfile -InterfaceIndex $p.InterfaceIndex -NetworkCategory Private
                Ok "Set network '$($p.InterfaceAlias)' to Private so friends can reach this PC"
            } else {
                Warn "Network '$($p.InterfaceAlias)' is Public, which blocks homie. Make it Private:"
                Dim  "Settings > Network & internet > Wi-Fi > (your network) > Private network"
            }
        }
    } catch { }

    # LAN: private networks only. Tailscale: any profile (Windows often calls
    # the Tailscale adapter Public), but only from Tailscale's own addresses.
    $tailnet = "100.64.0.0/10"
    $rules = @(
        @{ Name = "Homie discovery";           Protocol = "UDP"; Port = $DiscoveryPort; Profile = "Private,Domain"; Remote = "Any" },
        @{ Name = "Homie worker";              Protocol = "TCP"; Port = $WorkerPort;    Profile = "Private,Domain"; Remote = "Any" },
        @{ Name = "Homie discovery Tailscale"; Protocol = "UDP"; Port = $DiscoveryPort; Profile = "Any";            Remote = $tailnet },
        @{ Name = "Homie worker Tailscale";    Protocol = "TCP"; Port = $WorkerPort;    Profile = "Any";            Remote = $tailnet }
    )
    if ($isAdmin) {
        foreach ($r in $rules) {
            if (-not (Get-NetFirewallRule -DisplayName $r.Name -ErrorAction SilentlyContinue)) {
                New-NetFirewallRule -DisplayName $r.Name -Direction Inbound -Protocol $r.Protocol `
                    -LocalPort $r.Port -Action Allow -Profile ($r.Profile -split ",") -RemoteAddress $r.Remote | Out-Null
            }
        }
        Ok "Firewall open for homie on UDP $DiscoveryPort and TCP $WorkerPort (private networks, and Tailscale)"
    } elseif (-not (Get-NetFirewallRule -DisplayName "Homie*" -ErrorAction SilentlyContinue)) {
        Warn "Firewall ports not opened (needs admin). Friends may not see this PC until you do."
        Dim  "Either re-run this installer in an admin PowerShell, or run there:"
        foreach ($r in $rules) {
            Dim "New-NetFirewallRule -DisplayName '$($r.Name)' -Direction Inbound -Protocol $($r.Protocol) -LocalPort $($r.Port) -Action Allow -Profile $($r.Profile) -RemoteAddress $($r.Remote)"
        }
        Dim  "(Or click 'Allow' when Windows asks the first time you run 'homie up'.)"
    }

    # ------------------------------------------------------------ Setup
    Write-Host ""
    $setupArgs = @("setup")
    if ($Name) { $setupArgs += @("--name", $Name) }
    if ($Secret) {
        $setupArgs += @("--secret", $Secret, "--yes")
    }
    & homie @setupArgs

    Write-Host ""
    Write-Host "Done." -ForegroundColor Green -NoNewline
    Write-Host " Open a new PowerShell window, then: 'homie up' to share this PC, 'homie peers' to see who's online."
}

Install-Homie -Arguments $args
