param(
    [int]$Samples = 30,
    [int]$Warmup = 3,
    [string]$PythonImage = 'python:3.13-slim'
)
$ErrorActionPreference = 'Stop'

$commonEnv = @(
    'RENDER_ORIGINS=http://127.0.0.1:9021',
    'ALLOW_PRIVATE_URLS=true',
    'CHROME_NO_SANDBOX=true',
    'PORT=8191',
    'WARM_POOL_SIZE=1'
)

$offlineScript = Get-Content -Raw (Join-Path $PSScriptRoot 'offline.py')

function Invoke-BenchmarkMode {
    param(
        [string]$Mode,
        [string[]]$ExtraEnv
    )

    Write-Host "==> Benchmark mode: $Mode (samples=$Samples warmup=$Warmup)"
    $runArgs = @(
        'run', '-d',
        '--network', 'none',
        '--cap-drop', 'ALL',
        '--security-opt', 'no-new-privileges',
        '--shm-size', '1g',
        '--memory', '1g',
        '--cpus', '2'
    )
    foreach ($entry in ($commonEnv + $ExtraEnv)) {
        $runArgs += @('-e', $entry)
    }
    $runArgs += 'bypassarr-rs-chrome:local'

    $id = & docker @runArgs
    if ($LASTEXITCODE -ne 0 -or -not $id) {
        throw "service container launch failed ($Mode)"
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
            '-',
            '--benchmark',
            '--benchmark-mode', $Mode,
            '--samples', "$Samples",
            '--warm-up', "$Warmup"
        )
        $offlineScript | & docker @pyCmd
        if ($LASTEXITCODE -ne 0) {
            throw "benchmark failed ($Mode)"
        }
    } finally {
        docker rm -f $id | Out-Null
    }
}

Invoke-BenchmarkMode -Mode 'browser' -ExtraEnv @('HTTP_PROBE_FIRST=false', 'RESPONSE_CACHE_TTL=0')
Invoke-BenchmarkMode -Mode 'probe' -ExtraEnv @('HTTP_PROBE_FIRST=true', 'RESPONSE_CACHE_TTL=0')
Invoke-BenchmarkMode -Mode 'cache' -ExtraEnv @('HTTP_PROBE_FIRST=true', 'RESPONSE_CACHE_TTL=60')

Write-Host "==> Benchmark complete"