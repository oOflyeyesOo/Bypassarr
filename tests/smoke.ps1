param([switch]$Prewarm, [string]$PythonImage = 'python:3.13-slim')
$ErrorActionPreference = 'Stop'
$id=docker run -d --network none --cap-drop ALL --security-opt no-new-privileges --shm-size 1g --memory 1g --cpus 2 -e CHROME_NO_SANDBOX=true -e ALLOW_PRIVATE_URLS=true -e CHROME_PREWARM=$($Prewarm.IsPresent.ToString().ToLowerInvariant()) -e MAX_RESPONSE_BYTES=8192 -e RENDER_ORIGINS=http://127.0.0.1:9021 bypassarr-rs-chrome:local
if (!$id) {throw 'launch failed'}
try {
 Get-Content -Raw (Join-Path $PSScriptRoot 'offline.py') | docker run -i --rm --network "container:$id" --cap-drop ALL --security-opt no-new-privileges --entrypoint python $PythonImage -
 if ($LASTEXITCODE) {docker logs $id 2>&1 | Select-String 'failed: |Error:|panicked' | Select-Object -Last 4;throw 'offline tests failed'}
} finally {docker rm -f $id | Out-Null}
