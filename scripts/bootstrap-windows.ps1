[CmdletBinding()]
param(
    [int]$ApiPort = 8000,
    [int]$DashboardPort = 3000,
    [switch]$NoBrowser,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repo
$runtime = Join-Path $repo 'tmp\runtime'
$python = Join-Path $repo '.venv\Scripts\python.exe'

function Step([string]$Message) { Write-Host "`n==> $Message" -ForegroundColor Cyan }
function Refresh-Path {
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' +
        [Environment]::GetEnvironmentVariable('Path', 'User') + ';' +
        "$env:LOCALAPPDATA\Microsoft\WinGet\Links;$env:USERPROFILE\.local\bin;$env:APPDATA\npm"
}
function Run([string]$Command, [string[]]$CommandArgs) {
    & $Command @CommandArgs
    if ($LASTEXITCODE -ne 0) { throw "Comando falhou ($LASTEXITCODE): $Command $($CommandArgs -join ' ')" }
}
function Ensure-Tool([string]$Command, [string]$Package) {
    if (Get-Command $Command -ErrorAction SilentlyContinue) { return }
    if (-not (Get-Command winget.exe -ErrorAction SilentlyContinue)) {
        throw "Instale $Package e execute novamente. O winget (App Installer) nao esta disponivel."
    }
    Step "Instalando $Package pelo winget (pode solicitar elevacao)"
    Run 'winget.exe' @('install', '--exact', '--id', $Package, '--source', 'winget', '--accept-package-agreements', '--accept-source-agreements')
    Refresh-Path
    if (-not (Get-Command $Command -ErrorAction SilentlyContinue)) {
        throw "$Package instalado. Reinicie o Windows se solicitado e abra iniciar-app.bat novamente."
    }
}
function Port-Open([int]$Port) {
    return $null -ne (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1)
}
function Docker-Ready {
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & docker.exe info *> $null
        return $LASTEXITCODE -eq 0
    } finally { $ErrorActionPreference = $previousPreference }
}
function Wait-Http([string]$Url, [int]$Seconds = 120) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 5
            if ($response.StatusCode -eq 200) { return }
        } catch { }
        Start-Sleep -Seconds 2
    }
    throw "Servico nao respondeu: $Url. Confira os logs em $runtime."
}
function Set-NewEnvValue([string]$Name, [string]$Value) {
    $file = Join-Path $repo '.env'
    $content = [IO.File]::ReadAllText($file)
    $pattern = '(?m)^' + [regex]::Escape($Name) + '=.*$'
    if ($content -match $pattern) {
        $content = [regex]::Replace($content, $pattern, [System.Text.RegularExpressions.MatchEvaluator]{ param($match) "$Name=$Value" })
    } else { $content += "`r`n$Name=$Value`r`n" }
    [IO.File]::WriteAllText($file, $content, [Text.UTF8Encoding]::new($false))
}

if ($DryRun) {
    Write-Host "SIMULACAO: nenhuma instalacao, arquivo ou servico sera alterado."
    Write-Host "Repositorio: $repo"
    Write-Host '1. Verificar/instalar Node.js, uv, Docker Desktop e Ollama via winget.'
    Write-Host '2. Criar .venv com Python 3.12 e instalar dependencias Python e npm.'
    Write-Host '3. Criar arquivos .env apenas se ausentes, com Qdrant local e Codex CLI.'
    Write-Host '4. Instalar os CLIs ausentes; usar os logins existentes (login inicial manual).'
    Write-Host '5. Iniciar Docker, Qdrant, MongoDB e Ollama; baixar bge-m3 se ausente.'
    Write-Host '6. Tentar iniciar MinIO; falha opcional nao impede a inicializacao.'
    Write-Host "7. Iniciar API :$ApiPort e dashboard :$DashboardPort; verificar HTTP e abrir navegador."
    exit 0
}

try {
    Step 'Verificando ferramentas basicas'
    Ensure-Tool 'node.exe' 'OpenJS.NodeJS.LTS'
    Ensure-Tool 'uv.exe' 'astral-sh.uv'
    Ensure-Tool 'docker.exe' 'Docker.DockerDesktop'
    Ensure-Tool 'ollama.exe' 'Ollama.Ollama'
    $nodeVersion = [version]((& node.exe -p 'process.versions.node').Trim())
    if ($nodeVersion -lt [version]'20.9.0') { throw 'Node.js 20.9+ necessario. Atualize o Node.js LTS e execute novamente.' }
    New-Item -ItemType Directory -Force -Path $runtime | Out-Null

    Step 'Preparando Python 3.12 e dependencias do backend'
    if (-not (Test-Path -LiteralPath $python)) { Run 'uv.exe' @('venv', '--python', '3.12', '.venv') }
    Run $python @('-c', 'import sys; assert sys.version_info >= (3,12), "Recrie .venv com Python 3.12+"')
    Run 'uv.exe' @('pip', 'install', '--python', $python, '-e', '.[dev,providers,storage,retrieval,graphrag]')

    Step 'Preparando dashboard'
    Push-Location (Join-Path $repo 'dashboard')
    try {
        $lockHash = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash([IO.File]::ReadAllBytes((Resolve-Path 'package-lock.json')))).Replace('-', '')
        $stamp = Join-Path $runtime 'npm-lock.sha256'
        if (-not (Test-Path 'node_modules') -or -not (Test-Path $stamp) -or
            (Get-Content -LiteralPath $stamp -Raw).Trim() -ne $lockHash) {
            Run 'npm.cmd' @('ci')
            Set-Content -LiteralPath $stamp -Value $lockHash
        }
    } finally { Pop-Location }

    Step 'Preparando configuracoes (arquivos existentes sao preservados)'
    $createdEnv = -not (Test-Path '.env')
    if ($createdEnv) {
        Copy-Item -LiteralPath '.env.example' -Destination '.env'
        Set-NewEnvValue 'QDRANT_URL' 'http://localhost:6333'
        Set-NewEnvValue 'ALLOW_EXTERNAL_VECTOR_STORE' 'true'
        Set-NewEnvValue 'DEFAULT_PROVIDER' 'codex_cli'
        Set-NewEnvValue 'ALLOW_THIRD_PARTY_LLM' 'true'
        Set-NewEnvValue 'ENABLE_SECOND_OPINION' 'false'
        # These optional sidecars are not required for native PDF text extraction.
        Set-NewEnvValue 'MONKEYOCR_API_URL' ''
        Set-NewEnvValue 'MINIO_ENDPOINT' ''
    }
    if (-not (Test-Path 'dashboard/.env.local')) {
        Copy-Item -LiteralPath 'dashboard/.env.example' -Destination 'dashboard/.env.local'
    }
    foreach ($cli in @(@{ Command = 'codex'; Package = '@openai/codex' }, @{ Command = 'claude'; Package = '@anthropic-ai/claude-code' })) {
        if (-not (Get-Command $cli.Command -ErrorAction SilentlyContinue)) {
            Step "Instalando $($cli.Command)"
            Run 'npm.cmd' @('install', '--global', $cli.Package)
            Refresh-Path
        }
    }
    & codex login status
    if ($LASTEXITCODE -ne 0) { Write-Warning 'Para conversar com a base, execute codex login em um terminal e conclua o login.' }
    Write-Host 'Claude Code: se ainda nao estiver autenticado, execute claude auth login.'
    Write-Host 'Codex e Claude enviam o contexto recuperado aos respectivos servicos na nuvem.'

    Step 'Iniciando Docker Desktop'
    if (-not (Docker-Ready)) {
        $desktop = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
        if (-not (Test-Path $desktop)) { throw 'Abra o Docker Desktop e conclua a configuracao inicial antes de executar novamente.' }
        Start-Process -FilePath $desktop -WindowStyle Hidden
        $deadline = (Get-Date).AddMinutes(3)
        do {
            Write-Host 'Aguardando Docker...'
            Start-Sleep -Seconds 5
            if (Docker-Ready) { break }
        } while ((Get-Date) -lt $deadline)
        if (-not (Docker-Ready)) { throw 'Docker nao iniciou. Confira WSL2/virtualizacao e conclua a configuracao do Docker Desktop.' }
    }
    Run 'docker.exe' @('compose', 'up', '-d', 'qdrant')
    if (-not (Port-Open 27017)) { Run 'docker.exe' @('compose', 'up', '-d', 'mongodb') }
    if (Select-String -LiteralPath '.env' -Pattern '^ENABLE_GRAPHRAG=true\s*$' -Quiet) {
        Run 'docker.exe' @('compose', 'up', '-d', 'neo4j')
    }
    Wait-Http 'http://localhost:6333/collections'
    # MinIO e opcional (as imagens minio/* deixaram de ser publicadas no Docker Hub): so sobe se o .env pedir.
    if (Select-String -LiteralPath '.env' -Pattern '^MINIO_ENDPOINT=\S+' -Quiet) {
        & docker.exe compose up -d minio minio-init
        if ($LASTEXITCODE -ne 0) { Write-Warning 'MinIO indisponivel. Os PDFs originais continuam na pasta local.' }
    } else {
        Write-Host 'MinIO desativado (MINIO_ENDPOINT vazio): os PDFs originais ficam na pasta local.'
    }

    Step 'Preparando embeddings locais (bge-m3)'
    # Porta do Ollama: a do .env (OLLAMA_BASE_URL) ou 11434. O Docker Model Runner (Docker Desktop > Settings > AI >
    # host-side TCP) pode ocupar 127.0.0.1:11434 e responder no lugar do Ollama, tentando baixar "ai/bge-m3" do Docker Hub.
    # Nesse caso o Ollama do projeto sobe numa porta propria (11435) e o .env passa a apontar para ela.
    $ollamaPort = 11434
    $envMatch = Select-String -LiteralPath '.env' -Pattern '^OLLAMA_BASE_URL=https?://[^:/\s]+:(\d+)' | Select-Object -First 1
    if ($envMatch) { $ollamaPort = [int]$envMatch.Matches[0].Groups[1].Value }
    $dockerOnOllamaPort = Get-NetTCPConnection -LocalPort $ollamaPort -State Listen -ErrorAction SilentlyContinue |
        Where-Object { (Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue).ProcessName -like 'com.docker*' } |
        Select-Object -First 1
    if ($dockerOnOllamaPort) {
        $ollamaPort = 11435
        Write-Warning "A porta 11434 esta com o Docker Model Runner. Usando o Ollama na porta $ollamaPort."
    }
    if ($ollamaPort -ne 11434) {
        $env:OLLAMA_HOST = "127.0.0.1:$ollamaPort"
        $env:OLLAMA_BASE_URL = "http://localhost:$ollamaPort"
        Set-NewEnvValue 'OLLAMA_BASE_URL' $env:OLLAMA_BASE_URL
    }
    if (-not (Port-Open $ollamaPort)) {
        Start-Process -FilePath (Get-Command ollama.exe).Source -ArgumentList 'serve' -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $runtime 'ollama.out.log') -RedirectStandardError (Join-Path $runtime 'ollama.err.log')
    }
    Wait-Http "http://localhost:$ollamaPort/api/tags"
    $models = Invoke-RestMethod -Uri "http://localhost:$ollamaPort/api/tags" -TimeoutSec 10
    if (-not (@($models.models | Where-Object { $_.name -match '^bge-m3(:|$)' }).Count)) {
        Run 'ollama.exe' @('pull', 'bge-m3')
    }

    Step 'Iniciando backend e dashboard'
    $env:BACKEND_URL = "http://localhost:$ApiPort"
    & (Join-Path $PSScriptRoot 'start-environment.ps1') -RepoPath $repo -ApiPort $ApiPort -DashboardPort $DashboardPort -SkipInfra -SkipNpmInstall
    Wait-Http "http://localhost:$ApiPort/docs"
    Wait-Http "http://localhost:$DashboardPort"
    Write-Host "`nApp pronto: http://localhost:$DashboardPort" -ForegroundColor Green
    Write-Host "Backend: http://localhost:$ApiPort/docs"
    Write-Host "Logs: $runtime"
    if (-not $NoBrowser) { Start-Process "http://localhost:$DashboardPort" }
    exit 0
} catch {
    Write-Host "`nERRO: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
