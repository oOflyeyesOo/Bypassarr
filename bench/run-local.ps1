# Run one solver container, wait until its API answers, benchmark it, then remove it.
# Usage: pwsh bench/run-local.ps1 -Image ghcr.io/thephaseless/byparr:latest -Label Byparr
param(
  [Parameter(Mandatory)][string]$Image,
  [Parameter(Mandatory)][string]$Label,
  [int]$Runs = 20,
  [string]$Target = "https://example.com",
  [int]$Port = 8191,
  [string[]]$DockerArgs = @(),
  [string[]]$Cmd = @()
)

$name = "bench-" + ($Label.ToLower() -replace '[^a-z0-9]', '-')
docker rm -f $name 2>$null | Out-Null
docker run -d --name $name -p "${Port}:8191" @DockerArgs $Image @Cmd | Out-Null

try {
  $ready = $false
  for ($i = 0; $i -lt 40 -and -not $ready; $i++) {
    Start-Sleep -Seconds 3
    $code = curl.exe -s -o NUL --max-time 5 -w "%{http_code}" "http://localhost:$Port/"
    if ($code -ne "000") { $ready = $true }
  }
  if (-not $ready) { throw "$Label did not answer on port $Port within 2 minutes" }
  & "$PSScriptRoot/bench.ps1" -Url "http://localhost:$Port/v1" -Target $Target -Runs $Runs -Label $Label
} finally {
  docker rm -f $name | Out-Null
}
