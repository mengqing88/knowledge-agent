$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot
$runtimeDir = Join-Path $projectRoot 'data\sanguo-retest-0197cf62'
$projectUrl = 'http://127.0.0.1:18093'
$ollamaUrl = 'http://127.0.0.1:11434'
$embeddingModel = 'qwen3-embedding:0.6b'

function Read-LocalJson([string]$Url) {
    try {
        Invoke-RestMethod -Uri $Url -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
    } catch {
        $null
    }
}

function Wait-ForService([scriptblock]$Probe, [int]$Seconds, [string]$Failure) {
    $timer = [Diagnostics.Stopwatch]::StartNew()
    do {
        if (& $Probe) { return }
        Start-Sleep -Seconds 2
    } while ($timer.Elapsed.TotalSeconds -lt $Seconds)
    throw $Failure
}

function Test-DockerEngine {
    try {
        & docker.exe info --format '{{.ServerVersion}}' 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

try {
    if (-not (Test-Path -LiteralPath (Join-Path $runtimeDir 'team-demo.db') -PathType Leaf)) {
        throw "找不到现有知识库数据库：$runtimeDir"
    }
    if (-not (Test-Path -LiteralPath '.venv\Scripts\python.exe' -PathType Leaf)) {
        throw '请先在项目目录运行 uv sync --frozen。'
    }
    if (-not (Test-Path -LiteralPath 'frontend\dist\index.html' -PathType Leaf)) {
        throw '请先运行 npm.cmd --prefix frontend ci 和 npm.cmd --prefix frontend run build。'
    }

    if (-not (Get-NetTCPConnection -LocalPort 56379 -State Listen -ErrorAction SilentlyContinue)) {
        if (-not (Get-Command docker.exe -ErrorAction SilentlyContinue)) {
            throw '找不到 Docker CLI，项目需要 Docker Desktop 提供 Redis。'
        }
        if (-not (Test-DockerEngine)) {
            if (-not (Get-Process -Name 'Docker Desktop' -ErrorAction SilentlyContinue)) {
                $dockerDesktop = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
                if (-not (Test-Path -LiteralPath $dockerDesktop -PathType Leaf)) {
                    throw '找不到 Docker Desktop。'
                }
                Start-Process -FilePath $dockerDesktop -WindowStyle Hidden
            }
            Write-Host '正在等待 Docker Desktop 启动…'
            Wait-ForService { Test-DockerEngine } 120 'Docker 引擎未就绪，请检查 Docker Desktop。'
        }
        Write-Host '正在启动 Redis…'
        & docker.exe compose up -d --wait --wait-timeout 60 redis
        if ($LASTEXITCODE -ne 0) { throw 'Redis 启动失败，请检查上方 Docker 输出。' }
    }

    if (-not (Read-LocalJson "$ollamaUrl/api/tags")) {
        $ollama = (Get-Command ollama.exe -ErrorAction SilentlyContinue).Source
        if (-not $ollama) {
            $ollama = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'
        }
        if (-not (Test-Path -LiteralPath $ollama -PathType Leaf)) { throw '找不到 Ollama。' }
        Write-Host '正在启动 Ollama…'
        $env:OLLAMA_HOST = '127.0.0.1:11434'
        Start-Process -FilePath $ollama -ArgumentList 'serve' -WindowStyle Hidden
        Wait-ForService { Read-LocalJson "$ollamaUrl/api/tags" } 30 'Ollama 未就绪，请检查 11434 端口。'
    }
    if ($embeddingModel -notin (Read-LocalJson "$ollamaUrl/api/tags").models.name) {
        throw "Ollama 缺少现有知识库使用的模型 $embeddingModel。"
    }

    if (-not (Read-LocalJson "$projectUrl/api/health/live")) {
        $env:EMBEDDING_BASE_URL = "$ollamaUrl/v1"
        $env:EMBEDDING_MODEL = $embeddingModel
        $env:EMBEDDING_DIMENSIONS = '1024'
        $env:EMBEDDING_REVISION = 'qwen3-embedding-0.6b'
        Write-Host '正在启动知识库问答服务…'
        & (Join-Path $PSScriptRoot 'start.ps1') -Demo -RuntimeDir $runtimeDir -Port 18093
    }

    Wait-ForService {
        $ready = Read-LocalJson "$projectUrl/api/health/ready"
        $ready.deployment -eq 'team-local' -and $ready.status -eq 'ok'
    } 45 "项目未就绪，请检查 $runtimeDir 下的 API 和 Celery 日志。"

    Start-Process "$projectUrl/?view=question"
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
