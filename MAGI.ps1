# MAGI 허브 실행 (Windows PowerShell)
# 사용: 우클릭 -> PowerShell로 실행, 또는 터미널에서 .\MAGI.ps1
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
Set-Location -Path $PSScriptRoot

function Find-Python {
    foreach ($cand in @(@("py", "-3"), @("python"), @("python3"))) {
        $cmd = $cand[0]
        if (Get-Command $cmd -ErrorAction SilentlyContinue) {
            try {
                $args = @()
                if ($cand.Count -gt 1) { $args += $cand[1..($cand.Count - 1)] }
                & $cmd @args -c "import sys; assert sys.version_info >= (3, 9)" 2>$null
                if ($LASTEXITCODE -eq 0) { return $cand }
            } catch {}
        }
    }
    return $null
}

$py = Find-Python
if (-not $py) {
    Write-Host "[오류] Python 3.9 이상을 찾을 수 없습니다. https://www.python.org/downloads/ 에서 설치해 주세요." -ForegroundColor Red
    Read-Host "엔터를 누르면 창을 닫습니다"
    exit 1
}

$pyExe = $py[0]
$pyPrefix = if ($py.Count -gt 1) { $py[1..($py.Count - 1)] } else { @() }

$port = 8765
try {
    $cfg = Get-Content -Raw -Encoding UTF8 "config.json" | ConvertFrom-Json
    if ($cfg.port) { $port = [int]$cfg.port }
    if (Test-Path "config.local.json") {
        $local = Get-Content -Raw -Encoding UTF8 "config.local.json" | ConvertFrom-Json
        if ($local.port) { $port = [int]$local.port }
    }
} catch {}

# 허브가 준비되면 브라우저 자동 열기
Start-Job -ScriptBlock {
    param($p)
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$p/" -TimeoutSec 1 | Out-Null
            Start-Process "http://127.0.0.1:$p/"
            break
        } catch {}
    }
} -ArgumentList $port | Out-Null

& $pyExe @pyPrefix "server/magi.py"
$code = $LASTEXITCODE
if ($code -ne 0) {
    Write-Host ""
    Write-Host "MAGI 허브가 오류로 종료되었습니다 (종료 코드 $code)." -ForegroundColor Red
    Read-Host "엔터를 누르면 창을 닫습니다"
}
exit $code
