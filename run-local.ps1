$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvDir = Join-Path $RepoRoot ".venv-lite"
$CoreDir = Join-Path $RepoRoot "applications\platform-core"
$DataDir = Join-Path $RepoRoot "data"
$EnvFile = Join-Path $RepoRoot ".env"

if (-not (Test-Path $DataDir)) {
    New-Item -ItemType Directory -Path $DataDir | Out-Null
}

if (-not (Test-Path (Join-Path $VenvDir "Scripts\python.exe"))) {
    Write-Host "[AI-Team Lite] Creating Python virtual environment (.venv-lite)..." -ForegroundColor Cyan
    python -m venv $VenvDir
    & (Join-Path $VenvDir "Scripts\pip.exe") install -e $CoreDir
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

Write-Host "[AI-Team Lite] Starting Web Command Center at http://127.0.0.1:8000" -ForegroundColor Green
Start-Process "http://127.0.0.1:8000"
Set-Location $CoreDir
& (Join-Path $VenvDir "Scripts\uvicorn.exe") app.main:app --host 127.0.0.1 --port 8000
