[CmdletBinding()]
param(
    [string]$RepoPath = "",
    [string]$BindHost = "0.0.0.0",
    [int]$Port = 8001,
    [switch]$Background
)

# Padrão: clone vizinho a este repositório (o mesmo que o docker-compose usa) ou MONKEYOCR_SRC.
if ([string]::IsNullOrWhiteSpace($RepoPath)) {
    if ($env:MONKEYOCR_SRC) {
        $RepoPath = $env:MONKEYOCR_SRC
    }
    else {
        $RepoPath = Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) "MonkeyOCR"
    }
}

$pythonExe = Join-Path $RepoPath ".venv\Scripts\python.exe"

if (-not (Test-Path $RepoPath)) {
    throw "MonkeyOCR repo not found: $RepoPath`nClone it once: git clone https://github.com/Yuliang-Liu/MonkeyOCR `"$RepoPath`"`nOr pass -RepoPath / set MONKEYOCR_SRC. With Docker: docker compose --profile gpu up monkeyocr --build -d"
}

if (-not (Test-Path $pythonExe)) {
    throw "MonkeyOCR venv python not found: $pythonExe`nCreate it inside the MonkeyOCR repo following its README (python -m venv .venv, install the requirements and download the model weights)."
}

if ($Background) {
    $stdoutLog = Join-Path $RepoPath "monkeyocr-api.out.log"
    $stderrLog = Join-Path $RepoPath "monkeyocr-api.err.log"
    Start-Process `
        -FilePath $pythonExe `
        -ArgumentList @("-m", "uvicorn", "api.main:app", "--host", $BindHost, "--port", "$Port") `
        -WorkingDirectory $RepoPath `
        -RedirectStandardOutput $stdoutLog `
        -RedirectStandardError $stderrLog
    Write-Output "MonkeyOCR started in background on http://$BindHost`:$Port"
    Write-Output "Logs: $stdoutLog"
    Write-Output "Logs: $stderrLog"
    exit 0
}

Push-Location $RepoPath
try {
    & $pythonExe -m uvicorn api.main:app --host $BindHost --port $Port
}
finally {
    Pop-Location
}
