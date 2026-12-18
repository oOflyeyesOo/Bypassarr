# Run one solver - or the whole local suite - in its own throwaway container,
# wait for its API, benchmark it, then remove only that container.
#
# Default: plain-page baseline (bench/bench.ps1).
# -Challenges: opt-in public demo suite (one GET per fixed ScrapingCourse demo,
# no warmup, no retries). A fresh container is started for every solver+ demo
# pair, because both demo URLs share the www.scrapingcourse.com cookie cache
# domain and a cached fast path returns cookies without the HTML body.
#
# Safety properties:
#   * every container gets a unique name and a label carrying this run's id
#   * the host port is published on 127.0.0.1 only, never 0.0.0.0
#   * cleanup removes a container only after confirming that label, so existing
#     containers (including one already using 8191) are never touched
#   * a missing image is an error, not an implicit pull; pass -Pull to fetch
#   * every solver gets a row: a startup failure prints an explicit ERROR /
#     API_ERROR row instead of silently dropping the solver
#
# Usage:
#   pwsh bench/run-local.ps1 -All
#   pwsh bench/run-local.ps1 -All -Challenges
#   pwsh bench/run-local.ps1 -All -Only Bypassarr,Reclassified -Runs 20
#   pwsh bench/run-local.ps1 -Image bypassarr:latest -Label Bypassarr -Challenges
#   pwsh bench/run-local.ps1 -All -Challenges -DryRun     # print commands only
#requires -Version 7.0
[CmdletBinding(DefaultParameterSetName = 'Single')]
param(
  [Parameter(ParameterSetName = 'Single', Mandatory)][string]$Image,
  [Parameter(ParameterSetName = 'Single', Mandatory)][string]$Label,

  [Parameter(ParameterSetName = 'Suite')][switch]$All,
  [Parameter(ParameterSetName = 'Suite')][string[]]$Only = @('Bypassarr', 'Reclassified', 'Byparr', 'FlareSolverr'),
  [Parameter(ParameterSetName = 'Suite')][hashtable]$ImageOverrides = @{},

  [int]$Runs = 20,
  [int]$Warmup = 3,
  [string]$Target = 'https://example.com',
  [int]$Port = 0,
  [int]$StartupTimeoutSec = 180,
  [string[]]$DockerArgs = @('--shm-size', '1g'),
  [string[]]$Cmd = @(),
  [string]$JsonPath = '',
  [switch]$Pull,
  [switch]$DryRun,
  [switch]$Challenges
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false  # check $LASTEXITCODE ourselves

# pwsh -File passes lists as one token, so accept both "A B" and "A,B" forms.
function Split-ListArg([string[]]$Values) {
  return @($Values | ForEach-Object { $_ -split ',' } |
    ForEach-Object { $_.Trim().Trim("'").Trim('"').Trim() } |
    Where-Object { $_ })
}
$Only = Split-ListArg $Only
$DockerArgs = Split-ListArg $DockerArgs
$Cmd = Split-ListArg $Cmd

function Clean-Detail([object]$Value, [int]$Max = 100) {
  if ($null -eq $Value) { return '' }
  $t = ([string]$Value) -replace '[\x00-\x1f]+', ' ' -replace '\s+', ' '
  $t = $t.Trim()
  if ($t.Length -gt $Max) { $t = $t.Substring(0, $Max) + '...' }
  return $t
}

# Keep in sync with the demo names in bench/bench.ps1.
$script:ChallengeDemos = @('cloudflare-challenge', 'cf-antibot')

# Images the local suite compares. The Reclassified entry is the image whose
# digest the AIOStreams stack pins; pass -ImageOverrides if your tag differs.
$presets = [ordered]@{
  'Bypassarr'    = @{ Image = 'bypassarr:latest'; DockerArgs = @('--shm-size', '1g'); Cmd = @() }
  'Reclassified' = @{ Image = 'ghcr.io/reclassified/flaresolverr:latest'; DockerArgs = @('--shm-size', '1g'); Cmd = @() }
  'Byparr'       = @{ Image = 'ghcr.io/thephaseless/byparr:latest'; DockerArgs = @('--shm-size', '1g'); Cmd = @() }
  'FlareSolverr' = @{ Image = 'ghcr.io/flaresolverr/flaresolverr:latest'; DockerArgs = @('--shm-size', '1g'); Cmd = @() }
}

$script:LastBenchOk = $false

function Get-FreeLoopbackPort {
  $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
  $listener.Start()
  try { return ([System.Net.IPEndPoint]$listener.LocalEndpoint).Port }
  finally { $listener.Stop() }
}

function Get-ContainerSlug([string]$Text) {
  return ($Text.ToLowerInvariant() -replace '[^a-z0-9]+', '-').Trim('-')
}

function Assert-ImagePresent([string]$Ref) {
  & docker image inspect $Ref *> $null
  if ($LASTEXITCODE -ne 0) {
    throw "Image '$Ref' is not present locally. Build it (docker build -t $Ref .) or re-run with -Pull."
  }
}

function Remove-BenchContainer([string]$Id, [string]$RunId) {
  if ([string]::IsNullOrWhiteSpace($Id)) { return }
  $label = (& docker inspect -f '{{ index .Config.Labels "bench.bypassarr.run" }}' $Id 2>$null)
  if ($LASTEXITCODE -ne 0) { return }  # already gone
  if (([string]$label).Trim() -ne $RunId) {
    Write-Warning "refusing to remove container $Id - it was not created by this run"
    return
  }
  & docker rm -f $Id 2>$null | Out-Null
}

# Starts a throwaway container for one solver (and, with -Challenges, one demo),
# benchmarks it, and removes it. Visible output flows to this script's stdout;
# the outcome is left in $script:LastBenchOk. Throws only for startup problems
# (cleanup still runs via finally).
function Invoke-BenchForImage {
  param(
    [Parameter(Mandatory)][string]$ImageRef,
    [Parameter(Mandatory)][string]$Name,
    [string[]]$ExtraDockerArgs = @(),
    [string[]]$Command = @(),
    [switch]$Challenges,
    [string]$Challenge = ''
  )

  $script:LastBenchOk = $false
  $runId = [guid]::NewGuid().ToString('N').Substring(0, 8)
  $containerName = "bench-$(Get-ContainerSlug $Name)-$runId"
  $hostPort = if ($Port -gt 0) { $Port } else { Get-FreeLoopbackPort }

  $createArgs = @(
    'create', '--name', $containerName,
    '--label', 'bench.bypassarr=1',
    '--label', "bench.bypassarr.run=$runId",
    '-p', "127.0.0.1:${hostPort}:8191"
  ) + $ExtraDockerArgs + @($ImageRef) + $Command

  if ($DryRun) {
    "[dry-run] docker $($createArgs -join ' ')"
    if ($Challenges) {
      "[dry-run] pwsh bench/bench.ps1 -Url http://127.0.0.1:$hostPort/v1 -Challenges -Challenge $Challenge -Label $Name"
    } else {
      "[dry-run] pwsh bench/bench.ps1 -Url http://127.0.0.1:$hostPort/v1 -Target $Target -Runs $Runs -Warmup $Warmup -Label $Name"
    }
    $script:LastBenchOk = $true
    return
  }

  Assert-ImagePresent $ImageRef

  $id = ''
  try {
    # Capture stdout only for the id; suppress Docker stderr so raw daemon
    # errors never reach the table, warnings or JSON.
    $id = (& docker @createArgs 2>$null | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) { throw "docker create failed for '$ImageRef' (exit $LASTEXITCODE)" }

    & docker start $id *> $null
    if ($LASTEXITCODE -ne 0) { throw "$Name container failed to start (exit $LASTEXITCODE)" }

    # Wait for the API to accept connections, but fail fast if the container dies.
    $probe = [System.Net.Http.HttpClient]::new()
    $probe.Timeout = [TimeSpan]::FromSeconds(3)
    try {
      $deadline = (Get-Date).AddSeconds($StartupTimeoutSec)
      $ready = $false
      while ((Get-Date) -lt $deadline) {
        $state = (& docker inspect -f '{{.State.Running}}' $id 2>$null | Out-String).Trim()
        if ($state -ne 'true') {
          throw "$Name container stopped before its API came up"
        }
        try {
          [void]$probe.GetAsync("http://127.0.0.1:$hostPort/").GetAwaiter().GetResult()
          $ready = $true
          break
        } catch {
          Start-Sleep -Milliseconds 500
        }
      }
      if (-not $ready) {
        throw "$Name did not answer on 127.0.0.1:$hostPort within ${StartupTimeoutSec}s"
      }
    } finally {
      $probe.Dispose()
    }

    $benchArgs = @{
      Url = "http://127.0.0.1:$hostPort/v1"
      Label = $Name
    }
    if ($Challenges) {
      $benchArgs['Challenges'] = $true
      $benchArgs['Challenge'] = $Challenge
    } else {
      $benchArgs['Target'] = $Target
      $benchArgs['Runs'] = $Runs
      $benchArgs['Warmup'] = $Warmup
    }
    if ($JsonPath) { $benchArgs['JsonPath'] = $JsonPath }
    & "$PSScriptRoot/bench.ps1" @benchArgs
    $script:LastBenchOk = ($LASTEXITCODE -eq 0)
  } finally {
    Remove-BenchContainer -Id $id -RunId $runId
  }
}

function Invoke-PullIfRequested([string]$Ref) {
  if (-not $Pull) { return }
  & docker pull $Ref *> $null
  if ($LASTEXITCODE -ne 0) { throw "docker pull failed for '$Ref' (exit $LASTEXITCODE)" }
}

$anyFailed = $false

if ($PSCmdlet.ParameterSetName -eq 'Suite') {
  $unknown = @($Only | Where-Object { -not $presets.Contains($_) })
  if ($unknown.Count -gt 0) {
    Write-Warning "Unknown solver(s): $($unknown -join ', '). Known: $($presets.Keys -join ', ')"
    exit 1
  }

  if ($Challenges) {
    if (-not $DryRun) {
      '| Setup | Demo | Result | Time | Detail |'
      '| --- | --- | --- | --- | --- |'
    }
    foreach ($solver in $Only) {
      $preset = $presets[$solver]
      $imageRef = if ($ImageOverrides.ContainsKey($solver)) { $ImageOverrides[$solver] } else { $preset.Image }
      $prepErr = ''
      if ($Pull -and -not $DryRun) {
        try { Invoke-PullIfRequested $imageRef } catch { $prepErr = $_.Exception.Message }
      }
      foreach ($demo in $script:ChallengeDemos) {
        if ($prepErr) {
          Write-Warning "$solver $demo failed: $prepErr"
          "| $solver | $demo | API_ERROR | - | pull failed: $(Clean-Detail $prepErr) |"
          $anyFailed = $true
          continue
        }
        try {
          Invoke-BenchForImage -ImageRef $imageRef -Name $solver -ExtraDockerArgs $preset.DockerArgs -Command $preset.Cmd -Challenges -Challenge $demo
          if (-not $script:LastBenchOk) { $anyFailed = $true }
        } catch {
          $msg = Clean-Detail $_.Exception.Message
          Write-Warning "$solver $demo failed: $msg"
          "| $solver | $demo | API_ERROR | - | startup failed: $msg |"
          $anyFailed = $true
        }
      }
    }
  } else {
    if (-not $DryRun) {
      '| Setup | Median solve | p95 solve | - | Success rate |'
      '| --- | --- | --- | --- | --- |'
    }
    foreach ($solver in $Only) {
      $preset = $presets[$solver]
      $imageRef = if ($ImageOverrides.ContainsKey($solver)) { $ImageOverrides[$solver] } else { $preset.Image }
      try {
        Invoke-PullIfRequested $imageRef
        Invoke-BenchForImage -ImageRef $imageRef -Name $solver -ExtraDockerArgs $preset.DockerArgs -Command $preset.Cmd
        if (-not $script:LastBenchOk) { $anyFailed = $true }
      } catch {
        $msg = Clean-Detail $_.Exception.Message
        Write-Warning "$solver failed: $msg"
        "| $solver | ERROR | ERROR | - | 0% |"
        $anyFailed = $true
      }
    }
  }
} else {
  if ($Challenges) {
    if (-not $DryRun) {
      '| Setup | Demo | Result | Time | Detail |'
      '| --- | --- | --- | --- | --- |'
    }
    $prepErr = ''
    if ($Pull -and -not $DryRun) {
      try { Invoke-PullIfRequested $Image } catch { $prepErr = $_.Exception.Message }
    }
    foreach ($demo in $script:ChallengeDemos) {
      if ($prepErr) {
        Write-Warning "${Label} $demo failed: $prepErr"
        "| $Label | $demo | API_ERROR | - | pull failed: $(Clean-Detail $prepErr) |"
        $anyFailed = $true
        continue
      }
      try {
        Invoke-BenchForImage -ImageRef $Image -Name $Label -ExtraDockerArgs $DockerArgs -Command $Cmd -Challenges -Challenge $demo
        if (-not $script:LastBenchOk) { $anyFailed = $true }
      } catch {
        $msg = Clean-Detail $_.Exception.Message
        Write-Warning "${Label} $demo failed: $msg"
        "| $Label | $demo | API_ERROR | - | startup failed: $msg |"
        $anyFailed = $true
      }
    }
  } else {
    try {
      Invoke-PullIfRequested $Image
      Invoke-BenchForImage -ImageRef $Image -Name $Label -ExtraDockerArgs $DockerArgs -Command $Cmd
      if (-not $script:LastBenchOk) { $anyFailed = $true }
    } catch {
      $msg = Clean-Detail $_.Exception.Message
      Write-Warning "${Label} failed: $msg"
      "| $Label | ERROR | ERROR | - | 0% |"
      $anyFailed = $true
    }
  }
}

if ($anyFailed) { exit 1 }
exit 0