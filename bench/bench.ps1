# Benchmark one FlareSolverr-compatible solver.
#
# Default mode (plain page, baseline): N timed request.get calls after warm-ups.
# Every response is validated before it counts: HTTP 200, JSON object, status
# "ok", solution object with url, numeric status in 2xx, no recognised
# challenge marker, and a non-empty HTML solution.response. Latency is taken
# only from successful requests, so a
# solver that fails fast cannot look quick. Malformed or missing fields are
# reported as failures, never thrown or skipped.
#
# -Challenges: opt-in, one GET per fixed public educational demo page, no
# warmup, no retries, no login and no form submission. Each response is
# classified PASS / BLOCKED / TIMEOUT / API_ERROR / COOKIE_ONLY / INCONCLUSIVE
# (no false passes: the expected page marker must be present and no challenge
# interstitial indicator may be). A fresh solver container per demo is the
# caller's job (bench/run-local.ps1 -Challenges does this): the two demo URLs
# share the www.scrapingcourse.com netloc, and solvers with a cookie cache
# return cookie-only JSON (no HTML) for a second same-host GET.
#
# Usage:
#   pwsh bench/bench.ps1 -Url http://127.0.0.1:8191/v1 -Label Bypassarr
#   pwsh bench/bench.ps1 -Url http://127.0.0.1:8191/v1 -Label Bypassarr -Challenges
#   pwsh bench/bench.ps1 -Url http://127.0.0.1:8191/v1 -Label Bypassarr -Challenges -Challenge cf-antibot
#requires -Version 7.0
[CmdletBinding()]
param(
  [string]$Url = 'http://127.0.0.1:8191/v1',
  [string]$Target = 'https://example.com',
  [int]$Runs = 20,
  [int]$Warmup = 3,
  [string]$Label = 'Bypassarr',
  [int]$MaxTimeoutMs = 60000,
  [int]$TimeoutSec = 90,
  [double]$MinSuccessRate = 0.9,
  [string]$JsonPath = '',
  [switch]$Challenges,
  [string]$Challenge = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Fixed public demo targets (educational sandbox pages listed for testing).
# Positive markers come from the pages' own content, not from a solver's claim.
$script:Demos = @(
  @{
    Name   = 'cloudflare-challenge'
    Url    = 'https://www.scrapingcourse.com/cloudflare-challenge'
    Marker = 'page text "You bypassed the Cloudflare challenge"'
  },
  @{
    Name   = 'cf-antibot'
    Url    = 'https://www.scrapingcourse.com/login/cf-antibot'
    Marker = 'login form (email + password inputs)'
  }
)

# Specific challenge/block interstitial indicators. Deliberately excludes bare
# "challenge"/"Cloudflare" words: the genuine solved login demo page contains
# "Login Challenge" and a Turnstile api.js script tag, so those would misfire.
$script:BlockPatterns = @(
  @{ Label = 'Just a moment... interstitial'; Pattern = '(?is)<title[^>]*>\s*Just a moment' },
  @{ Label = 'Attention Required block page'; Pattern = '(?is)<title[^>]*>\s*Attention Required' },
  @{ Label = 'Checking your browser interstitial'; Pattern = '(?is)<title[^>]*>\s*Checking your browser' },
  @{ Label = 'cf-browser-verification'; Pattern = '(?i)cf-browser-verification' },
  @{ Label = 'Cloudflare challenge runtime'; Pattern = '(?i)window\._cf_chl_opt' },
  @{ Label = 'challenge stage container'; Pattern = '(?i)id=["'']challenge-(running|stage)["'']' },
  @{ Label = 'Verify you are human prompt'; Pattern = '(?i)Verify you are human' },
  @{ Label = 'Enable JavaScript and cookies to continue'; Pattern = '(?i)Enable JavaScript and cookies to continue' }
)

function Clean-Text([object]$Value, [int]$Max = 100) {
  if ($null -eq $Value) { return '' }
  $t = ([string]$Value) -replace '[\x00-\x1f]+', ' ' -replace '\s+', ' '
  $t = $t.Trim()
  if ($t.Length -gt $Max) { $t = $t.Substring(0, $Max) + '...' }
  return $t
}

# JSONL must never store caller-supplied URLs verbatim: userinfo, paths, queries
# and fragments can carry credentials or tokens. Keep only scheme, host and
# port (or omit the field when it cannot be parsed).
function Get-SafeEndpoint([string]$Raw) {
  if ([string]::IsNullOrWhiteSpace($Raw)) { return '' }
  $u = $null
  if (-not [System.Uri]::TryCreate($Raw, [System.UriKind]::Absolute, [ref]$u)) { return '' }
  if (($u.Scheme -ne 'http' -and $u.Scheme -ne 'https') -or [string]::IsNullOrWhiteSpace($u.Host)) { return '' }
  $port = if ($u.Port -gt 0) { $u.Port } elseif ($u.Scheme -eq 'https') { 443 } else { 80 }
  return "$($u.Scheme)://$($u.Host):$port"
}

# One shared writer for plain-page JSONL records; endpoint fields are sanitized.
function Add-BaselineJsonRecord {
  param(
    [string]$JsonPath, [string]$Label, [string]$Url, [string]$Target,
    [int]$Runs, [int]$Warmup, [int]$Successes, $MedianMs, $P95Ms,
    [double]$SuccessRate, $FailureReasons
  )
  $rec = [ordered]@{ label = $Label }
  $safeUrl = Get-SafeEndpoint $Url
  $safeTarget = Get-SafeEndpoint $Target
  if ($safeUrl) { $rec.url = $safeUrl }
  if ($safeTarget) { $rec.target = $safeTarget }
  $rec.runs = $Runs
  $rec.warmup = $Warmup
  $rec.successes = $Successes
  $rec.failures = $Runs - $Successes
  $rec.medianMs = $MedianMs
  $rec.p95Ms = $P95Ms
  $rec.successRate = $SuccessRate
  $rec.failureReasons = $FailureReasons
  $rec.measuredAt = (Get-Date).ToString('o')
  $rec | ConvertTo-Json -Compress -Depth 5 | Add-Content -Path $JsonPath -Encoding utf8
}

# Exact-key field lookup on data parsed with ConvertFrom-Json -AsHashtable.
# Never throws on missing properties (the old PSCustomObject access did under
# StrictMode: "The property 'response' cannot be found on this object").
function Get-Field([object]$Obj, [string]$Name) {
  if ($Obj -is [System.Collections.IDictionary]) {
    foreach ($k in @($Obj.Keys)) {
      if ([string]$k -ceq $Name) { return @{ Present = $true; Value = $Obj[$k] } }
    }
  }
  return @{ Present = $false; Value = $null }
}

# ConvertFrom-Json default depth is 1024 in PowerShell 7; 100 is far beyond the
# FlareSolverr payload and explicit so a host profile cannot lower it.
function ConvertFrom-JsonSafe([string]$Text) {
  try {
    $v = $Text | ConvertFrom-Json -AsHashtable -Depth 100 -ErrorAction Stop
    return @{ Ok = $true; Value = $v }
  } catch {
    return @{ Ok = $false; Value = $null }
  }
}

function Find-BlockMarker([string]$Html) {
  foreach ($p in $script:BlockPatterns) {
    if ($Html -match $p.Pattern) { return $p.Label }
  }
  return ''
}

function Test-PositiveMarker([string]$DemoName, [string]$Html) {
  if ($DemoName -eq 'cloudflare-challenge') {
    return ($Html -match '(?i)You bypassed the Cloudflare challenge')
  }
  if ($DemoName -eq 'cf-antibot') {
    return (($Html -match '(?is)<input[^>]+type=["'']password["'']') -and
            ($Html -match '(?is)<input[^>]+name=["'']email["'']') -and
            ($Html -match '(?i)<form'))
  }
  return $false
}

# Classifies one API exchange. Never throws. Category:
#   OK          - valid page HTML returned in solution.response
#   COOKIE_ONLY - solver answered "ok" with cookies only (cached fast path), no HTML
#   TIMEOUT     - client or solver-side timeout
#   API_ERROR   - transport/HTTP/JSON/field problem (malformed or missing fields)
function Get-ExchangeVerdict {
  param([int]$HttpCode, [string]$Body, [bool]$TimedOut, [string]$TransportError)
  $r = @{ Category = 'API_ERROR'; Reason = ''; PageStatus = 0; Html = '' }
  if ($TimedOut) { $r.Category = 'TIMEOUT'; $r.Reason = "client timeout after ${TimeoutSec}s"; return $r }
  if ($TransportError) {
    $kind = Clean-Text $TransportError 40
    $r.Reason = if ($kind) { "transport error ($kind)" } else { 'transport error' }
    return $r
  }
  if ($HttpCode -ne 200) {
    $r.Reason = "HTTP $HttpCode from solver"
    # Bypassarr sends structured failures on 500. Retain only known tags.
    if ($HttpCode -eq 500) {
      $failure = ConvertFrom-JsonSafe $Body
      if ($failure.Ok) {
        $message = (Get-Field $failure.Value 'message').Value
        if ($message -is [string] -and $message -cmatch '\[(timeout|js_timeout|busy|captcha_required|turnstile_unsolved|ddos_guard|ip_banned|invalid_url|invalid_proxy)\]') {
          $tag = $Matches[1]
          $r.Reason += " ($tag)"
          if ($tag -in 'timeout', 'js_timeout') { $r.Category = 'TIMEOUT' }
        }
      }
    }
    return $r
  }
  if ([string]::IsNullOrWhiteSpace($Body)) { $r.Reason = 'empty body from solver'; return $r }
  $parsed = ConvertFrom-JsonSafe $Body
  if (-not $parsed.Ok) { $r.Reason = 'non-JSON body from solver'; return $r }
  $doc = $parsed.Value
  if ($doc -isnot [System.Collections.IDictionary]) { $r.Reason = 'malformed: JSON root is not an object'; return $r }

  $st = Get-Field $doc 'status'
  if (-not $st.Present) { $r.Reason = 'malformed: missing status field'; return $r }
  # The solver's message is untrusted text: use it only to tell a timeout (or a
  # cache note) apart, never copy raw error text into output or JSON.
  $msg = Get-Field $doc 'message'
  $msgText = if ($msg.Present -and $null -ne $msg.Value) { Clean-Text $msg.Value 200 } else { '' }
  $isTimeout = ($msgText -match '(?i)timeout|timed out|within the time budget')
  if ([string]$st.Value -ne 'ok') {
    if ($isTimeout) {
      $r.Category = 'TIMEOUT'; $r.Reason = 'solver reported timeout'
    } else {
      # Allowlist fixed labels only: an arbitrary solver status value could
      # carry error details or secrets, so only the known "error" status is
      # reported and everything else is collapsed to a generic label.
      $statusSafe = if ([string]$st.Value -ceq 'error') { 'error' } else { 'unrecognized' }
      $r.Reason = "solver returned status=$statusSafe"
    }
    return $r
  }

  $sol = Get-Field $doc 'solution'
  if (-not $sol.Present -or $sol.Value -isnot [System.Collections.IDictionary]) {
    $r.Reason = 'malformed: missing solution object'; return $r
  }
  $s = $sol.Value

  $ps = Get-Field $s 'status'
  $page = 0
  if (-not $ps.Present -or $null -eq $ps.Value -or -not [int]::TryParse([string]$ps.Value, [ref]$page)) {
    $r.Reason = 'malformed: missing or non-numeric solution.status'; return $r
  }
  $r.PageStatus = $page

  $resp = Get-Field $s 'response'
  $cookies = Get-Field $s 'cookies'
  $ua = Get-Field $s 'userAgent'
  $headers = Get-Field $s 'headers'
  $url = Get-Field $s 'url'

  $htmlOk = ($resp.Present -and $resp.Value -is [string] -and ([string]$resp.Value).Length -gt 0)
  if (-not $htmlOk) {
    if ($resp.Present -and $null -ne $resp.Value -and $resp.Value -isnot [string]) {
      $r.Reason = 'malformed: solution.response is not a string'; return $r
    }
    $cookieList = ($cookies.Present -and $cookies.Value -is [System.Collections.IList])
    $cookieCount = if ($cookieList) { @($cookies.Value).Count } else { 0 }
    if ($cookieList -and ($cookieCount -gt 0 -or $msgText -match '(?i)cached')) {
      $r.Category = 'COOKIE_ONLY'
      $why = if ($cookieCount -gt 0) { "$cookieCount cookie(s) returned" } else { 'solver reported cached cookies' }
      $r.Reason = "cookie-only: no solution.response; $why"
      return $r
    }
    $r.Reason = 'malformed: missing solution.response'
    return $r
  }

  if (-not $url.Present -or $url.Value -isnot [string] -or [string]::IsNullOrWhiteSpace([string]$url.Value)) {
    $r.Reason = 'malformed: missing solution.url'; return $r
  }
  if ($cookies.Present -and $null -ne $cookies.Value -and $cookies.Value -isnot [System.Collections.IList]) {
    $r.Reason = 'malformed: solution.cookies is not an array'; return $r
  }
  if ($ua.Present -and $null -ne $ua.Value -and $ua.Value -isnot [string]) {
    $r.Reason = 'malformed: solution.userAgent is not a string'; return $r
  }
  if ($headers.Present -and $null -ne $headers.Value -and
      $headers.Value -isnot [System.Collections.IDictionary] -and $headers.Value -isnot [System.Collections.IList]) {
    $r.Reason = 'malformed: solution.headers has unexpected type'; return $r
  }

  $r.Category = 'OK'
  $r.Html = [string]$resp.Value
  $r.Reason = ''
  return $r
}

# Turns a verdict into a challenge result. Never throws.
function Get-ChallengeOutcome([string]$DemoName, [hashtable]$Verdict) {
  if ($Verdict.Category -ne 'OK') {
    $cat = switch ($Verdict.Category) {
      'TIMEOUT'     { 'TIMEOUT' }
      'COOKIE_ONLY' { 'COOKIE_ONLY' }
      default       { 'API_ERROR' }
    }
    return @{ Result = $cat; Reason = $Verdict.Reason }
  }
  $html = $Verdict.Html
  $block = Find-BlockMarker $html
  $positive = Test-PositiveMarker $DemoName $html
  $outOfRange = ($Verdict.PageStatus -lt 200 -or $Verdict.PageStatus -ge 300)
  if ($block -and $positive) {
    return @{ Result = 'INCONCLUSIVE'; Reason = "conflicting: expected marker present with block indicator ($block)" }
  }
  if ($block) {
    $suffix = if ($outOfRange) { " (page HTTP $($Verdict.PageStatus))" } else { '' }
    return @{ Result = 'BLOCKED'; Reason = "challenge page: $block$suffix" }
  }
  if ($outOfRange) {
    return @{ Result = 'INCONCLUSIVE'; Reason = "page HTTP $($Verdict.PageStatus) without a recognised challenge marker" }
  }
  if ($positive) { return @{ Result = 'PASS'; Reason = 'expected content present' } }
  # No page title (or any other page text) is copied into output: titles can
  # contain untrusted content, so only the fixed expected-marker description.
  $want = (@($script:Demos | Where-Object { $_.Name -eq $DemoName }) | Select-Object -First 1).Marker
  return @{ Result = 'INCONCLUSIVE'; Reason = "expected marker not found ($want)" }
}

$handler = [System.Net.Http.SocketsHttpHandler]::new()
$handler.AutomaticDecompression = [System.Net.DecompressionMethods]::GZip -bor [System.Net.DecompressionMethods]::Deflate
$client = [System.Net.Http.HttpClient]::new($handler, $true)
$client.Timeout = [TimeSpan]::FromSeconds($TimeoutSec)

function Invoke-SolverRequest([string]$RequestUrl, [string]$PayloadJson) {
  $content = [System.Net.Http.StringContent]::new($PayloadJson, [System.Text.Encoding]::UTF8, 'application/json')
  $sw = [System.Diagnostics.Stopwatch]::StartNew()
  $body = ''; $code = 0; $timedOut = $false; $err = ''
  try {
    $resp = $client.PostAsync($RequestUrl, $content).GetAwaiter().GetResult()
    $code = [int]$resp.StatusCode
    $body = $resp.Content.ReadAsStringAsync().GetAwaiter().GetResult()
  } catch [System.Threading.Tasks.TaskCanceledException] {
    $timedOut = $true
  } catch {
    # Only the exception type is reported; messages can echo remote payloads.
    $err = $_.Exception.GetType().Name
  } finally {
    $sw.Stop()
    $content.Dispose()
  }
  return @{ Ms = $sw.Elapsed.TotalMilliseconds; Body = $body; HttpCode = $code; TimedOut = $timedOut; Error = $err }
}

# returnOnlyCookies=false is explicit: the benchmark needs the page HTML back.
function New-Payload([string]$RequestTarget) {
  return (@{ cmd = 'request.get'; url = $RequestTarget; maxTimeout = $MaxTimeoutMs; returnOnlyCookies = $false } | ConvertTo-Json -Compress)
}

function Invoke-ChallengeMode {
  $demos = if ([string]::IsNullOrWhiteSpace($Challenge)) { $script:Demos } else { @($script:Demos | Where-Object { $_.Name -eq $Challenge }) }
  $demos = @($demos)
  if ($demos.Count -eq 0) {
    $known = ($script:Demos | ForEach-Object { $_.Name }) -join ', '
    Write-Warning "Unknown demo '$Challenge'. Known: $known"
    $script:ExitCode = 2
    return
  }
  $anyFail = $false
  foreach ($demo in $demos) {
    $r = Invoke-SolverRequest -RequestUrl $Url -PayloadJson (New-Payload $demo.Url)
    $v = Get-ExchangeVerdict -HttpCode $r.HttpCode -Body $r.Body -TimedOut $r.TimedOut -TransportError $r.Error
    $outcome = Get-ChallengeOutcome -DemoName $demo.Name -Verdict $v
    "| $Label | $($demo.Name) | $($outcome.Result) | $([Math]::Round($r.Ms)) ms | $($outcome.Reason) |"
    if ($outcome.Result -ne 'PASS') {
      $anyFail = $true
      Write-Warning "$Label $($demo.Name): $($outcome.Result) - $($outcome.Reason)"
    }
    if ($JsonPath) {
      [ordered]@{
        label = $Label; demo = $demo.Name; url = $demo.Url; result = $outcome.Result
        ms = [Math]::Round($r.Ms, 1); httpStatus = $r.HttpCode; pageStatus = $v.PageStatus
        reason = $outcome.Reason; measuredAt = (Get-Date).ToString('o')
      } | ConvertTo-Json -Compress | Add-Content -Path $JsonPath -Encoding utf8
    }
  }
  $script:ExitCode = if ($anyFail) { 1 } else { 0 }
}

function Invoke-BaselineMode {
  $payload = New-Payload $Target

  # Warm-up so the first timed request is not a cold start. Failures here are
  # reported but do not abort: the timed loop is what decides.
  for ($i = 1; $i -le $Warmup; $i++) {
    $w = Invoke-SolverRequest -RequestUrl $Url -PayloadJson $payload
    $wv = Get-ExchangeVerdict -HttpCode $w.HttpCode -Body $w.Body -TimedOut $w.TimedOut -TransportError $w.Error
    if ($wv.Category -ne 'OK') { Write-Warning "$Label warm-up $i/${Warmup}: $($wv.Category) $($wv.Reason)" }
  }

  $okTimes = [System.Collections.Generic.List[double]]::new()
  $reasonCounts = [ordered]@{}
  for ($i = 1; $i -le $Runs; $i++) {
    $r = Invoke-SolverRequest -RequestUrl $Url -PayloadJson $payload
    $v = Get-ExchangeVerdict -HttpCode $r.HttpCode -Body $r.Body -TimedOut $r.TimedOut -TransportError $r.Error
    $ok = $false
    $reason = ''
    if ($v.Category -ne 'OK') {
      $reason = if ($v.Reason) { $v.Reason } else { $v.Category }
    } else {
      $block = Find-BlockMarker $v.Html
      if ($block) {
        $reason = "challenge page: $block"
      } elseif ($v.PageStatus -lt 200 -or $v.PageStatus -ge 300) {
        $reason = "page HTTP $($v.PageStatus)"
      } else {
        $ok = $true
      }
    }
    if ($ok) {
      $okTimes.Add($r.Ms)
    } else {
      if (-not $reasonCounts.Contains($reason)) { $reasonCounts[$reason] = 0 }
      $reasonCounts[$reason]++
    }
  }

  $rate = if ($Runs -gt 0) { [Math]::Round(100.0 * $okTimes.Count / $Runs, 1) } else { 0 }
  $median = $null
  $p95 = $null
  if ($okTimes.Count -gt 0) {
    $sorted = $okTimes.ToArray()
    [Array]::Sort($sorted)
    $n = $sorted.Count
    $median = if ($n % 2 -eq 1) { $sorted[[int](($n - 1) / 2)] } else { ($sorted[[int]($n / 2 - 1)] + $sorted[[int]($n / 2)]) / 2 }
    $idx = [int][Math]::Ceiling(0.95 * $n) - 1
    if ($idx -lt 0) { $idx = 0 }
    if ($idx -ge $n) { $idx = $n - 1 }
    $p95 = $sorted[$idx]
  }

  foreach ($k in $reasonCounts.Keys) { Write-Warning "$Label failure ($($reasonCounts[$k])/$Runs): $k" }

  if ($okTimes.Count -eq 0) {
    Write-Warning "${Label}: no valid page responses out of $Runs - refusing to report a latency"
    "| $Label | FAILED | FAILED | - | 0% |"
    if ($JsonPath) {
      Add-BaselineJsonRecord -JsonPath $JsonPath -Label $Label -Url $Url -Target $Target `
        -Runs $Runs -Warmup $Warmup -Successes 0 -MedianMs $null -P95Ms $null `
        -SuccessRate 0 -FailureReasons $reasonCounts
    }
    $script:ExitCode = 1
    return
  }

  "| $Label | $([Math]::Round($median)) ms | $([Math]::Round($p95)) ms | - | $rate% |"

  if ($JsonPath) {
    Add-BaselineJsonRecord -JsonPath $JsonPath -Label $Label -Url $Url -Target $Target `
      -Runs $Runs -Warmup $Warmup -Successes $okTimes.Count `
      -MedianMs ([Math]::Round($median, 1)) -P95Ms ([Math]::Round($p95, 1)) `
      -SuccessRate $rate -FailureReasons $reasonCounts
  }

  if ($rate -lt ($MinSuccessRate * 100)) {
    Write-Warning "${Label}: success rate $rate% is below the required $([Math]::Round($MinSuccessRate * 100))%"
    $script:ExitCode = 1
    return
  }
  $script:ExitCode = 0
}

# Mode functions write table rows to stdout themselves; the outcome is kept out
# of band in $script:ExitCode so rows are never captured into a return value.
$script:ExitCode = 1
try {
  if ($Challenges -or -not [string]::IsNullOrWhiteSpace($Challenge)) { Invoke-ChallengeMode }
  else { Invoke-BaselineMode }
} catch {
  # Report only the exception type: never echo raw exception text or payloads.
  $errKind = $_.Exception.GetType().Name
  Write-Warning "$Label harness error: $errKind"
  if ($Challenges -or -not [string]::IsNullOrWhiteSpace($Challenge)) {
    $demoName = if ($Challenge) { $Challenge } else { 'all' }
    "| $Label | $demoName | API_ERROR | - | harness error ($errKind) |"
  } else {
    "| $Label | ERROR | ERROR | - | 0% |"
  }
  $script:ExitCode = 1
} finally {
  $client.Dispose()
}
exit $script:ExitCode
