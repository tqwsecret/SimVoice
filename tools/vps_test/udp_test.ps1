# 线路实测（在大陆那台 Windows 上运行）：按通话的节奏向各台机器发 UDP 包，统计丢包、延迟、抖动。
# 每 20 毫秒发一个 172 字节的包（和 G.711 通话的 RTP 一样），默认每台测 60 秒 = 3000 个包（第 4 列可写秒数；写 tcp 则测 TCP 连接延迟）。
# 对端要先跑 udp_echo.py。结果写到同目录 udp_result_<时间>.txt；每台的结果还会借同步终端的心跳地址
# 发一行到主控（只有丢包/延迟数字，主控 nginx 日志里能看到），Mac 上就能直接读，不用你抄。
# 用法：右键「使用 PowerShell 运行」，或 powershell -ExecutionPolicy Bypass -File udp_test.ps1
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$targetsFile = Join-Path $here 'udp_targets.txt'   # 每行：名字 IP 端口（UDP 实测）；或 名字 IP（只 ping）
if (-not (Test-Path $targetsFile)) { Write-Host "缺少 udp_targets.txt"; exit 1 }
$targets = Get-Content $targetsFile -Encoding UTF8 | Where-Object { $_ -match '\S' -and $_ -notmatch '^#' }

# 同步终端的私密心跳地址（从上一级目录的 xd_sync.ps1 读 Key）；读不到就只存本地
$Site = 'https://user.example.test'   # 改成自己的主控地址
$hb = $null
$sync = Join-Path (Split-Path -Parent $here) 'xd_sync.ps1'
if (Test-Path $sync) {
    $m = Select-String -Path $sync -Pattern "^\$Key\s*=\s*'([0-9a-f]+)'" | Select-Object -First 1
    if ($m) { $hb = $Site.TrimEnd('/') + '/v1/winsync-hb/' + $m.Matches[0].Groups[1].Value }
}
$interval = 20
$lines = @()
$lines += "测试时间 " + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + "，电脑 " + $env:COMPUTERNAME
foreach ($t in $targets) {
    $parts = $t -split '\s+'
    $name = $parts[0]; $ip = $parts[1]; $port = $parts[2]; $opt = $parts[3]
    $avg = $null; $p95 = $null; $jit = $null
    $seconds = 60
    if ($opt -match '^\d+$') { $seconds = [int]$opt }
    if ($opt -eq 'tcp') {
        # TCP 连接延迟：连 20 次，每次 2 秒超时，看线路延迟和稳定性（比 ping 可靠，ping 常被限速）
        Write-Host "正在测 TCP $name ($ip`:$port) 20 次..."
        $rt = New-Object System.Collections.Generic.List[double]
        for ($i = 0; $i -lt 20; $i++) {
            $c = New-Object System.Net.Sockets.TcpClient
            $sw0 = [System.Diagnostics.Stopwatch]::StartNew()
            try { $ar = $c.BeginConnect($ip, [int]$port, $null, $null); if ($ar.AsyncWaitHandle.WaitOne(2000) -and $c.Connected) { $rt.Add($sw0.Elapsed.TotalMilliseconds) } } catch {}
            $c.Close(); Start-Sleep -Milliseconds 300
        }
        $total = 20; $got = $rt.Count; $loss = [math]::Round((20 - $got) * 5.0, 0)
        if ($got -gt 1) {
            $avg = [math]::Round(($rt | Measure-Object -Average).Average, 0)
            $p95 = [math]::Round(($rt | Sort-Object)[[int]($got * 0.95) - 1], 0)
            $jit = 0.0; for ($k = 1; $k -lt $got; $k++) { $jit += [math]::Abs($rt[$k] - $rt[$k-1]) }
            $jit = [math]::Round($jit / ($got - 1), 1)
        }
        $line = "{0,-14} {1,-16} TCP{8} 连 {2} 成 {3} 失败 {4}%  平均 {5}ms  P95 {6}ms  抖动 {7}ms" -f $name, $ip, $total, $got, $loss, $avg, $p95, $jit, $port
        Write-Host $line
        $lines += $line
        continue
    }
    if (-not $port) {
        # 只写了 IP：商家测试 IP，只能 ping（ICMP 只能看趋势，不等于 UDP 通话质量）
        Write-Host "正在 ping $name ($ip) 100 次..."
        $pinger = New-Object System.Net.NetworkInformation.Ping
        $rt = New-Object System.Collections.Generic.List[double]
        for ($i = 0; $i -lt 100; $i++) {
            try { $r = $pinger.Send($ip, 800); if ($r.Status -eq 'Success') { $rt.Add($r.RoundtripTime) } } catch {}
            Start-Sleep -Milliseconds 100
        }
        $total = 100; $got = $rt.Count; $loss = 100 - $got
        if ($got -gt 1) {
            $avg = [math]::Round(($rt | Measure-Object -Average).Average, 0)
            $p95 = [math]::Round(($rt | Sort-Object)[[int]($got * 0.95) - 1], 0)
            $jit = 0.0; for ($k = 1; $k -lt $got; $k++) { $jit += [math]::Abs($rt[$k] - $rt[$k-1]) }
            $jit = [math]::Round($jit / ($got - 1), 1)
        }
        $line = "{0,-12} {1,-16} PING 发 {2} 收 {3} 丢包 {4}%  平均 {5}ms  P95 {6}ms  抖动 {7}ms" -f $name, $ip, $total, $got, $loss, $avg, $p95, $jit
        Write-Host $line
        $lines += $line
        if ($hb) { & curl.exe -s -o NUL -m 15 --retry 2 "$hb`?s=pingtest&n=$name&ip=$ip&got=$got&total=$total&loss=$loss&avg=$avg&p95=$p95&jit=$jit" 2>$null }
        continue
    }
    Write-Host "正在测 $name ($ip`:$port) $seconds 秒..."
    $udp = New-Object System.Net.Sockets.UdpClient
    $udp.Client.ReceiveTimeout = 1
    $udp.Connect($ip, [int]$port)
    $total = [int]($seconds * 1000 / $interval)
    $sent = @{}
    $rtts = New-Object System.Collections.Generic.List[double]
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $pad = New-Object byte[] 156
    $ep = New-Object System.Net.IPEndPoint([System.Net.IPAddress]::Any, 0)
    for ($i = 0; $i -lt $total; $i++) {
        $head = [System.Text.Encoding]::ASCII.GetBytes(('XVT1{0:D8}' -f $i))
        $pkt = $head + $pad
        $sent[$i] = $sw.Elapsed.TotalMilliseconds
        [void]$udp.Send($pkt, $pkt.Length)
        $due = ($i + 1) * $interval
        while ($sw.Elapsed.TotalMilliseconds -lt $due) {
            if ($udp.Available -gt 0) {
                $r = $udp.Receive([ref]$ep)
                $seq = [int][System.Text.Encoding]::ASCII.GetString($r, 4, 8)
                if ($sent.ContainsKey($seq)) { $rtts.Add($sw.Elapsed.TotalMilliseconds - $sent[$seq]); $sent.Remove($seq) }
            } else { Start-Sleep -Milliseconds 1 }
        }
    }
    $end = $sw.Elapsed.TotalMilliseconds + 2000
    while ($sw.Elapsed.TotalMilliseconds -lt $end) {
        if ($udp.Available -gt 0) {
            $r = $udp.Receive([ref]$ep)
            $seq = [int][System.Text.Encoding]::ASCII.GetString($r, 4, 8)
            if ($sent.ContainsKey($seq)) { $rtts.Add($sw.Elapsed.TotalMilliseconds - $sent[$seq]); $sent.Remove($seq) }
        } else { Start-Sleep -Milliseconds 5 }
    }
    $udp.Close()
    $got = $rtts.Count
    $loss = [math]::Round(($total - $got) * 100.0 / $total, 1)
    if ($got -gt 1) {
        $sorted = $rtts | Sort-Object
        $avg = [math]::Round(($rtts | Measure-Object -Average).Average, 0)
        $p95 = [math]::Round($sorted[[int]($got * 0.95) - 1], 0)
        $jit = 0.0; for ($k = 1; $k -lt $got; $k++) { $jit += [math]::Abs($rtts[$k] - $rtts[$k-1]) }
        $jit = [math]::Round($jit / ($got - 1), 1)
        $line = "{0,-10} {1,-16} 发 {2} 收 {3} 丢包 {4}%  平均 {5}ms  P95 {6}ms  抖动 {7}ms" -f $name, $ip, $total, $got, $loss, $avg, $p95, $jit
    } else {
        $line = "{0,-10} {1,-16} 发 {2} 收 {3} 丢包 {4}%  （基本不通）" -f $name, $ip, $total, $got, $loss
    }
    Write-Host $line
    $lines += $line
    if ($hb) {
        $q = "s=udptest&n=$name&ip=$ip&got=$got&total=$total&loss=$loss&avg=$avg&p95=$p95&jit=$jit"
        & curl.exe -s -o NUL -m 15 --retry 2 "$hb`?$q" 2>$null
    }
}
$out = Join-Path $here ('udp_result_' + (Get-Date -Format 'yyyyMMdd_HHmm') + '.txt')
$lines | Out-File -FilePath $out -Encoding UTF8
Write-Host "结果已保存：$out"
Write-Host "按回车关闭"; [void](Read-Host)
