<# : IssueForge launcher. Double-click it, or run "IssueForge.cmd help".
@echo off
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "& ([scriptblock]::Create([IO.File]::ReadAllText('%~f0'))) %*"
set "RC=%ERRORLEVEL%"
if "%~1"=="" pause
exit /b %RC%
#>
# ---------------------------------------------------------------------------
# IssueForge: start, stop and look after the whole app with one file.
#
#   IssueForge.cmd            start everything and open the dashboard
#   IssueForge.cmd stop       stop it (runs, repositories and settings are kept)
#   IssueForge.cmd restart    restart the app containers
#   IssueForge.cmd update     rebuild the images (after pulling new code)
#   IssueForge.cmd status     show what is running
#   IssueForge.cmd logs       follow the worker and API logs (Ctrl+C to leave)
#   IssueForge.cmd test       run the full test suite in Docker
#
# Needs Docker Desktop. The first start builds the images (about 10 minutes,
# mostly downloading); later starts take seconds.
# ---------------------------------------------------------------------------
$ErrorActionPreference = 'Stop'
$Command = if ($args.Count -gt 0) { "$($args[0])".ToLower() } else { 'start' }
$Compose = @('compose', '-f', 'docker-compose.yml', '-f', 'docker-compose.dev.yml')
$Url = 'http://localhost:8000'

function Say($text, $color = 'Gray') { Write-Host $text -ForegroundColor $color }
function Step($text) { Write-Host ''; Write-Host ">> $text" -ForegroundColor White }
function Fail($text) { Write-Host ''; Write-Host "!! $text" -ForegroundColor Red; exit 1 }

function Invoke-Compose {
    & docker @Compose @args
    if ($LASTEXITCODE -ne 0) { Fail "docker compose $($args -join ' ') failed (exit $LASTEXITCODE)." }
}

function Test-DockerRunning {
    $null = & docker info --format '{{.ServerVersion}}' 2>$null
    return ($LASTEXITCODE -eq 0)
}

function Ensure-Docker {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Fail 'Docker is not installed. Install Docker Desktop from https://www.docker.com/products/docker-desktop/ and run this again.'
    }
    if (Test-DockerRunning) { return }
    Step 'Starting Docker Desktop'
    $exe = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
    if (Test-Path $exe) { Start-Process $exe | Out-Null }
    else { Say 'Open Docker Desktop yourself; waiting for it.' 'Yellow' }
    for ($i = 0; $i -lt 90; $i++) {
        Start-Sleep -Seconds 2
        if (Test-DockerRunning) { Say 'Docker is running.' 'Green'; return }
    }
    Fail 'Docker did not start within 3 minutes. Start Docker Desktop, wait for it to say "running", then run this again.'
}

function New-Secret {
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    return (-join ($bytes | ForEach-Object { $_.ToString('x2') }))
}

function Read-EnvFile {
    $values = @{}
    foreach ($line in Get-Content '.env') {
        if ($line -match '^\s*([A-Z_][A-Z0-9_]*)\s*=\s*(.*)$') {
            $values[$Matches[1]] = $Matches[2].Trim().Trim('"').Trim("'")
        }
    }
    return $values
}

function Set-EnvValue($key, $value) {
    $lines = @(Get-Content '.env')
    $found = $false
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match "^\s*$key\s*=") { $lines[$i] = "$key=$value"; $found = $true }
    }
    if (-not $found) { $lines += "$key=$value" }
    [IO.File]::WriteAllLines((Join-Path $PWD '.env'), [string[]]$lines)
}

function Ensure-EnvFile {
    if (-not (Test-Path '.env')) {
        Step 'Creating .env (your settings and keys; it never leaves this machine)'
        Copy-Item '.env.example' '.env'
        Set-EnvValue 'GITHUB_WEBHOOK_SECRET' (New-Secret)
        Set-EnvValue 'AGENT_API_TOKEN' (New-Secret)
        Say 'Fill in ANTHROPIC_API_KEY (or GEMINI_API_KEY), GITHUB_TOKEN and DASHBOARD_PASSWORD,' 'Yellow'
        Say 'save the file, close Notepad, and run IssueForge again.' 'Yellow'
        Start-Process notepad.exe '.env' -Wait
        exit 0
    }
    $envs = Read-EnvFile
    $missing = @()
    if (-not $envs['ANTHROPIC_API_KEY'] -and -not $envs['GEMINI_API_KEY']) { $missing += 'ANTHROPIC_API_KEY or GEMINI_API_KEY' }
    if (-not $envs['GITHUB_TOKEN']) { $missing += 'GITHUB_TOKEN' }
    if (-not $envs['DASHBOARD_PASSWORD'] -and -not $envs['AGENT_API_TOKEN']) { $missing += 'DASHBOARD_PASSWORD' }
    if ($missing.Count -gt 0) {
        Say ("Missing in .env: " + ($missing -join ', ') + '. The app starts, but runs will fail until they are set.') 'Yellow'
    }
    if (-not $envs['AGENT_API_TOKEN']) { Set-EnvValue 'AGENT_API_TOKEN' (New-Secret); Say 'Generated AGENT_API_TOKEN.' }
    if (-not $envs['GITHUB_WEBHOOK_SECRET']) { Set-EnvValue 'GITHUB_WEBHOOK_SECRET' (New-Secret); Say 'Generated GITHUB_WEBHOOK_SECRET.' }
}

function Wait-Ready {
    Step 'Waiting for the app to be ready'
    for ($i = 0; $i -lt 90; $i++) {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "$Url/readyz"
            if ($r.StatusCode -eq 200) { Say 'Ready.' 'Green'; return $true }
        } catch { }
        Start-Sleep -Seconds 2
    }
    Say 'Not ready after 3 minutes. Recent logs:' 'Yellow'
    & docker @Compose logs --tail 30 api migrate
    return $false
}

function Show-Status {
    & docker @Compose ps --format 'table {{.Service}}\t{{.Status}}'
}

switch ($Command) {
    'start' {
        Say 'IssueForge' 'White'
        Ensure-Docker
        Ensure-EnvFile
        $images = & docker images --format '{{.Repository}}' 2>$null
        if (-not ($images -contains 'issueforge-worker') -or -not ($images -contains 'issueforge-api')) {
            Step 'First start: building the images (about 10 minutes, mostly downloads)'
            Invoke-Compose build
        }
        Step 'Starting database, queue, API and worker'
        Invoke-Compose up -d
        if (Wait-Ready) {
            Show-Status
            Step "Opening $Url/dashboard"
            Say 'Sign in with DASHBOARD_PASSWORD from .env.'
            if (-not $env:ISSUEFORGE_NO_BROWSER) { Start-Process "$Url/dashboard" }
            Say ''
            Say 'Running in the background. Stop it with: IssueForge.cmd stop' 'Green'
        } else { exit 1 }
    }
    'stop'    { Ensure-Docker; Step 'Stopping IssueForge'; Invoke-Compose down; Say 'Stopped. Runs, repositories and settings are kept.' 'Green' }
    'restart' { Ensure-Docker; Step 'Restarting the app'; Invoke-Compose restart api worker; $null = Wait-Ready; Show-Status }
    'update'  { Ensure-Docker; Ensure-EnvFile; Step 'Rebuilding images'; Invoke-Compose build; Invoke-Compose up -d; $null = Wait-Ready; Show-Status }
    'status'  { Ensure-Docker; Show-Status }
    'logs'    { Ensure-Docker; & docker @Compose logs -f --tail 50 api worker }
    'test'    {
        Ensure-Docker
        $bash = Join-Path $env:ProgramFiles 'Git\bin\bash.exe'
        if (-not (Test-Path $bash)) { Fail 'The test script needs Git for Windows (Git Bash).' }
        & $bash scripts/test-in-docker.sh
        exit $LASTEXITCODE
    }
    { $_ -in 'help', '-h', '--help', '/?' } {
        Say 'IssueForge.cmd [start|stop|restart|update|status|logs|test]'
        Say '  start    start everything and open the dashboard (the default)'
        Say '  stop     stop it; runs, repositories and settings are kept'
        Say '  restart  restart the API and worker'
        Say '  update   rebuild the images after pulling new code'
        Say '  status   show what is running'
        Say '  logs     follow the API and worker logs'
        Say '  test     run the full test suite in Docker'
    }
    default { Fail "Unknown command '$Command'. Try: IssueForge.cmd help" }
}
