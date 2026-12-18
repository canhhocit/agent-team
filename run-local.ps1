param(
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvDir = Join-Path $RepoRoot ".venv-lite"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$CoreDir = Join-Path $RepoRoot "applications\platform-core"
$DataDir = Join-Path $RepoRoot "data"
$EnvFile = Join-Path $RepoRoot ".env"
$Python = (Get-Command python -ErrorAction Stop).Source
$Uv = Get-Command uv -ErrorAction SilentlyContinue

& $Python -c "import sys; assert sys.version_info >= (3, 11), 'Python 3.11+ is required'"
if ($LASTEXITCODE -ne 0) {
    throw "Python 3.11 or newer is required."
}

if (-not (Test-Path $DataDir)) {
    New-Item -ItemType Directory -Path $DataDir | Out-Null
}

if (-not (Test-Path (Join-Path $VenvDir "Scripts\python.exe"))) {
    Write-Host "[AI-Team Lite] Creating Python virtual environment (.venv-lite)..." -ForegroundColor Cyan
    if ($Uv) {
        & $Uv.Source venv $VenvDir --python $Python
        if ($LASTEXITCODE -ne 0) {
            throw "uv could not create the Lite virtual environment."
        }
        & $Uv.Source pip install --no-cache --python (Join-Path $VenvDir "Scripts\python.exe") -e "${CoreDir}[qa]"
    }
    else {
        & $Python -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) {
            throw "Python could not create the Lite virtual environment."
        }
        & (Join-Path $VenvDir "Scripts\python.exe") -m pip install --no-cache-dir -e "${CoreDir}[qa]"
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Lite dependencies could not be installed."
    }
}

& $VenvPython -c "import importlib.util, pathlib, sys; scripts = pathlib.Path(sys.executable).parent; sys.exit(0 if importlib.util.find_spec('pytest') and (scripts / 'ruff.exe').is_file() else 1)" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "[AI-Team Lite] Installing missing QA tools (pytest, ruff)..." -ForegroundColor Cyan
    if ($Uv) {
        & $Uv.Source pip install --no-cache --python $VenvPython -e "${CoreDir}[qa]"
    }
    else {
        & $VenvPython -m pip install --no-cache-dir -e "${CoreDir}[qa]"
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Lite QA dependencies could not be installed."
    }
}

# Load .env if it exists (still works even if .env does not exist yet!)
if (Test-Path $EnvFile) {
    Get-Content $EnvFile | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith("#") -and $line.Contains("=")) {
            $parts = $line.Split("=", 2)
            [Environment]::SetEnvironmentVariable($parts[0].Trim(), $parts[1].Trim(), "Process")
        }
    }
}

if (-not $env:DATABASE_URL) {
    $DbPath = (Join-Path $DataDir "aiteam.db") -replace "\\", "/"
    $env:DATABASE_URL = "sqlite+aiosqlite:///$DbPath"
}
if (-not $env:REDIS_URL) {
    $env:REDIS_URL = ""
}
if (-not $env:MINIO_ENDPOINT) {
    $env:MINIO_ENDPOINT = ""
}
if (-not $env:WORKSPACE_ROOT) {
    $env:WORKSPACE_ROOT = Join-Path $RepoRoot "workspace"
}
if (-not $env:ENV_FILE_PATH) {
    $env:ENV_FILE_PATH = $EnvFile
}
if (-not (Test-Path Env:LITELLM_URL)) {
    $env:LITELLM_URL = ""
}
if (-not $env:CLEANUP_ROOT -or $env:CLEANUP_ROOT -eq ".") {
    $env:CLEANUP_ROOT = $RepoRoot
}
if (-not $env:MAX_CONCURRENT_LLM_REQUESTS) {
    $env:MAX_CONCURRENT_LLM_REQUESTS = "1"
}

Write-Host "[AI-Team Lite] Starting Web Command Center at http://127.0.0.1:8000" -ForegroundColor Green
Set-Location $CoreDir
$Uvicorn = Join-Path $VenvDir "Scripts\uvicorn.exe"
$Server = Start-Process -FilePath $Uvicorn `
    -ArgumentList @("app.main:app", "--host", "127.0.0.1", "--port", "8000", "--workers", "1") `
    -WorkingDirectory $CoreDir -PassThru -NoNewWindow
try {
    $Deadline = (Get-Date).AddSeconds(20)
    $Healthy = $false
    while ((Get-Date) -lt $Deadline) {
        if ($Server.HasExited) {
            throw "AI-Team server exited before becoming healthy (exit code $($Server.ExitCode))."
        }
        try {
            $Health = Invoke-RestMethod -Uri "http://127.0.0.1:8000/health" -TimeoutSec 2
            if ($Health.status -eq "ok") {
                $Healthy = $true
                break
            }
        }
        catch {
            Start-Sleep -Milliseconds 500
        }
    }
    if (-not $Healthy) {
        throw "AI-Team server did not become healthy within 20 seconds."
    }
    if (-not $NoBrowser) {
        Start-Process "http://127.0.0.1:8000"
    }
    Wait-Process -Id $Server.Id
}
finally {
    if (-not $Server.HasExited) {
        Stop-Process -Id $Server.Id
    }
}
