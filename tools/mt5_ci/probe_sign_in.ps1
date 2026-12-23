# Throwaway probe for #760: which ini starts the tester without a sign-in?
$ErrorActionPreference = 'Stop'
$plan = Get-Content parity/mt5/mt5_plan.json -Raw | ConvertFrom-Json
$run = ($plan.runs | Sort-Object index)[0]
$custom = ($plan.symbols | Where-Object { $_.symbol -eq $run.symbol }).custom_symbol
$out = 'parity/mt5/artifact/probe'
New-Item -ItemType Directory -Force -Path $out | Out-Null
$config = Join-Path $env:MT5_HOME 'config'
$saved = Join-Path $env:RUNNER_TEMP 'config-clean'
Copy-Item -Path $config -Destination $saved -Recurse -Force
$bases = Join-Path $env:MT5_HOME 'bases'
$cleanBases = @(Get-ChildItem $bases -Directory | ForEach-Object Name)
Write-Host "clean config: $((Get-ChildItem $saved -File | ForEach-Object Name) -join ', '); bases: $($cleanBases -join ', ')"

function Reset-Terminal {
  Get-Process -Name terminal64,metatester64 -ErrorAction SilentlyContinue | Stop-Process -Force
  Start-Sleep -Seconds 2
  Remove-Item $config -Recurse -Force
  Copy-Item $saved $config -Recurse -Force
  Get-ChildItem $bases -Directory | Where-Object { $_.Name -notin $cleanBases } | Remove-Item -Recurse -Force
}
$l = 'Login=1000001'; $p = 'Password=placeholder'; $s = 'Server=MetaQuotes-Demo'
$variants = [ordered]@{
  'tester_login_only'  = @{ common = @(); tester = @('Login=1000001') }
  'no_server'          = @{ common = @($l, $p) }
  'no_password'        = @{ common = @($l, $s) }
  'unknown_server'     = @{ common = @($l, $p, 'Server=Offline') }
  'loopback_server'    = @{ common = @($l, $p, 'Server=127.0.0.1:1') }
  'dead_proxy'         = @{ common = @($l, $p, $s, 'ProxyEnable=1', 'ProxyType=2', 'ProxyAddress=127.0.0.1:1') }
  'control'            = @{ common = @($l, $p, $s) }
  'no_common_after_control' = @{ common = @(); keep = $true }
}
$rows = @()
foreach ($name in $variants.Keys) {
  $v = $variants[$name]
  if (-not $v.keep) { Reset-Terminal }
  $dir = Join-Path $out $name
  New-Item -ItemType Directory -Force -Path $dir | Out-Null
  $ini = @()
  if ($v.common.Count) { $ini += '[Common]'; $ini += $v.common }
  $ini += @('[Tester]', "Expert=$env:STRATEGY\$env:EA_NAME.ex5", "Symbol=$custom", "Period=$([int]$run.mt5_period)", 'Model=1',
    "FromDate=$($run.from -replace '-', '.')", "ToDate=$($run.to -replace '-', '.')", 'Deposit=100000', 'Currency=USD', 'Leverage=100',
    'Optimization=0', 'ForwardMode=0', 'Visual=0')
  if ($v.tester) { $ini += $v.tester }
  if ($env:SET_NAME) { $ini += "ExpertParameters=$env:SET_NAME" }
  $ini += @("Report=probe_$name", 'ReplaceReport=1', 'ShutdownTerminal=1')
  $iniPath = Join-Path $env:RUNNER_TEMP "probe_$name.ini"
  [IO.File]::WriteAllText($iniPath, ($ini -join "`r`n") + "`r`n", [Text.ASCIIEncoding]::new())
  Copy-Item $iniPath $dir
  Get-ChildItem (Join-Path $env:MT5_HOME 'Tester') -Recurse -Include 'te_trades.csv','te_trace.csv' -ErrorAction SilentlyContinue | Remove-Item -Force
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $begin = Get-Date
  $proc = Start-Process (Join-Path $env:MT5_HOME 'terminal64.exe') -PassThru -ArgumentList @('/portable', "/config:`"$iniPath`"")
  $done = $proc.WaitForExit(120000)
  if (-not $done) { $proc.Kill(); Start-Sleep -Seconds 2 }
  $secs = [int]$sw.Elapsed.TotalSeconds
  $log = Get-ChildItem (Join-Path $env:MT5_HOME 'logs') -Filter '2*.log' | Sort-Object LastWriteTime | Select-Object -Last 1
  $lines = [IO.File]::ReadAllLines($log.FullName, [Text.Encoding]::Unicode)
  $from = 0
  for ($i = 0; $i -lt $lines.Count; $i++) { if ($lines[$i] -match 'x64 build \d+ started') { $from = $i } }
  $lines[$from..($lines.Count - 1)] | Set-Content (Join-Path $dir 'journal.txt') -Encoding utf8
  $trades = Get-ChildItem (Join-Path $env:MT5_HOME 'Tester') -Recurse -Filter 'te_trades.csv' -ErrorAction SilentlyContinue | Select-Object -First 1
  $hash = 'none'
  if ($trades) { Copy-Item $trades.FullName $dir; $hash = (Get-FileHash $trades.FullName).Hash }
  $report = Get-ChildItem $env:MT5_HOME -Recurse -Filter "probe_$name.htm*" -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($report) { Copy-Item $report.FullName $dir }
  $rows += [pscustomobject]@{ variant = $name; seconds = $secs; exited = $done; trades = $hash; report = [bool]$report }
  Write-Host "::group::$name ($secs s, exited=$done, trades=$hash)"
  $lines[$from..($lines.Count - 1)] | Write-Host
  Write-Host '::endgroup::'
}
Reset-Terminal
$rows | Format-Table -AutoSize | Out-String -Width 200 | Write-Host
$rows | ConvertTo-Json | Set-Content (Join-Path $out 'summary.json') -Encoding utf8
