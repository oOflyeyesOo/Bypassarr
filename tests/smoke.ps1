param(
    [switch]$Prewarm,
    [switch]$Auth,
    [switch]$Probe,
    [switch]$Metrics,
    [switch]$Turnstile,
    [string]$PythonImage = 'python:3.13-slim'
)
$ErrorActionPreference = 'Stop'

$baseEnv = @(
    'CHROME_NO_SANDBOX=true',
    'ALLOW_PRIVATE_URLS=true',
    "CHROME_PREWARM=$($Prewarm.IsPresent.ToString().ToLowerInvariant())",
    'MAX_RESPONSE_BYTES=8192',
    'RENDER_ORIGINS=http://127.0.0.1:9021'
)
$offlineScript = Get-Content -Raw (Join-Path $PSScriptRoot 'offline.py')

function Invoke-OfflinePass {
    param(
        [string]$Label,
        [string[]]$ExtraEnv = @(),
        [string[]]$PyArgs = @()
    )
    Write-Host "==> Running offline pass: $Label"
    $runArgs = @(
        'run', '-d',
        '--network', 'none',
        '--cap-drop', 'ALL',
        '--security-opt', 'no-new-privileges',
        '--shm-size', '1g',
        '--memory', '1g',
        '--cpus', '2'
    )
    foreach ($entry in ($baseEnv + $ExtraEnv)) {
        $runArgs += @('-e', $entry)
    }
    $runArgs += 'bypassarr-rs-chrome:local'
    $id = & docker @runArgs
    if ($LASTEXITCODE -ne 0 -or !$id) {
        throw "launch failed ($Label)"
    }
    $id = "$id".Trim()
    try {
        $pyCmd = @(
            'run', '-i', '--rm',
            '--network', "container:$id",
            '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges',
            '--entrypoint', 'python',
            $PythonImage,
            '-'
        ) + $PyArgs
        $offlineScript | & docker @pyCmd
        if ($LASTEXITCODE) {
            docker logs $id 2>&1 | Select-String 'failed: |Error:|panicked' | Select-Object -Last 6
            throw "offline tests failed ($Label)"
        }
    } finally {
        docker rm -f $id | Out-Null
    }
}

Invoke-OfflinePass -Label 'default'

if ($Auth) {
    $token = 'test-offline-token-' + [guid]::NewGuid().ToString('N')
    Invoke-OfflinePass -Label 'auth' -ExtraEnv @("BYPASSARR_API_TOKEN=$token") -PyArgs @('--auth-token', $token)
}

if ($Probe) {
    Invoke-OfflinePass -Label 'probe' -ExtraEnv @(
        'HTTP_PROBE_FIRST=true',
        'HTTP_PROBE_TIMEOUT=5',
        'PROBE_MAX_BODY_BYTES=8192',
        'RESPONSE_CACHE_TTL=60'
    ) -PyArgs @('--probe')
}

if ($Metrics) {
    Invoke-OfflinePass -Label 'metrics' -ExtraEnv @(
        'PROMETHEUS_ENABLED=true',
        'PROMETHEUS_HOST=127.0.0.1',
        'PROMETHEUS_PORT=8192'
    ) -PyArgs @('--metrics-port', '8192')
}

if ($Turnstile) {
    Invoke-OfflinePass -Label 'turnstile' -ExtraEnv @(
        'CAPTCHA_SOLVER=twocaptcha',
        'CAPTCHA_API_KEY=test-key',
        'CAPTCHA_API_URL=http://127.0.0.1:9021/solver',
        'TURNSTILE_CACHE_TTL=60'
    ) -PyArgs @('--turnstile')
}
