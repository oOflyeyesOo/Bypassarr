#requires -Version 7.0
# Live Servarr connectivity plus a disposable local Newznab fixture.
param(
    [string]$Image = 'bypassarr-release:local',
    [string]$Prowlarr = 'lscr.io/linuxserver/prowlarr:version-3.1.0.5799'
)
$ErrorActionPreference = 'Stop'
$key = [guid]::NewGuid().ToString('N')
$solver = docker run --pull never --rm -d --network bridge --shm-size 1g -e ALLOW_PRIVATE_URLS=true $Image
if ($LASTEXITCODE -ne 0 -or !$solver) { throw 'Could not start test solver' }
try {
    $client = docker run --pull never --rm -d --network "container:$solver" -e "PROWLARR__AUTH__APIKEY=$key" $Prowlarr
    if ($LASTEXITCODE -ne 0 -or !$client) { throw 'Could not start test Prowlarr' }
    try {
        Get-Content -Raw "$PSScriptRoot/docker_prowlarr.py" | docker exec -i -e "TEST_KEY=$key" $solver python -
        if ($LASTEXITCODE -ne 0) { throw 'Prowlarr integration test failed' }
    } finally {
        docker stop -t 4 $client | Out-Null
    }
} finally {
    docker stop -t 3 $solver | Out-Null
}
