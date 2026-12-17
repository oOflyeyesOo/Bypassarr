# Usage: pwsh bench/bench.ps1 -Url http://localhost:8191/v1 -Label Bypassarr
param(
  [string]$Url = "http://localhost:8191/v1",
  [string]$Target = "https://example.com",
  [int]$Runs = 50,
  [string]$Label = "Bypassarr"
)

$body = '{"cmd":"request.get","url":"' + $Target + '","maxTimeout":60000}'

# Warm up so the first timed request is not the cold one.
1..3 | ForEach-Object {
  curl.exe -s --max-time 90 -o NUL -X POST $Url -H "Content-Type: application/json" -d $body
}

$times = @()
$ok = 0
for ($i = 1; $i -le $Runs; $i++) {
  $script:out = ""
  $ms = (Measure-Command {
    $script:out = curl.exe -s --max-time 90 -X POST $Url -H "Content-Type: application/json" -d $body
  }).TotalMilliseconds
  if ($script:out -match '"status"\s*:\s*"ok"') { $ok++ }
  $times += $ms
}

$sorted = $times | Sort-Object
$mid = [int]($Runs / 2)
$median = if ($Runs % 2) { $sorted[$mid] } else { ($sorted[$mid - 1] + $sorted[$mid]) / 2 }
$p95 = $sorted[[math]::Ceiling(0.95 * $Runs) - 1]
$rate = [math]::Round(100 * $ok / $Runs, 1)

"| $Label | $([math]::Round($median)) ms | $([math]::Round($p95)) ms | - | $rate% |"
