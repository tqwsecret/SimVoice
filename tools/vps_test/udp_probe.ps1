# 测商家测试 IP 的 UDP：对方没跑回声程序，就往没开的 UDP 端口发包，对方回 ICMP「端口不可达」，
# Windows 会把它变成 10054 错误——收到就算 UDP 到了，并记下往返时间。每秒 1 个（服务器对 ICMP 回执有限速）。
# 用法：powershell -ExecutionPolicy Bypass -File udp_probe.ps1
# 把下面的占位地址改成自己的节点，或改用 udp_targets.txt + udp_test.ps1。
$targets = @(
  @('US1', '203.0.113.10', 5090),
  @('US2', '203.0.113.20', 5090)
)
$n = 60
$lines = @()
foreach ($t in $targets) {
    $name = $t[0]; $ip = $t[1]; $port = $t[2]
    Write-Host "UDP probe $name ($ip`:$port) $n ..."
    $rt = New-Object System.Collections.Generic.List[double]
    for ($i = 0; $i -lt $n; $i++) {
        $u = New-Object System.Net.Sockets.UdpClient
        $u.Client.ReceiveTimeout = 900
        $u.Connect($ip, $port)
        $pkt = [System.Text.Encoding]::ASCII.GetBytes(('XVT1{0:D8}' -f $i)) + (New-Object byte[] 156)
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        [void]$u.Send($pkt, $pkt.Length)
        $ep = New-Object System.Net.IPEndPoint([System.Net.IPAddress]::Any, 0)
        try { [void]$u.Receive([ref]$ep); $rt.Add($sw.Elapsed.TotalMilliseconds) }
        catch [System.Net.Sockets.SocketException] {
            if ($_.Exception.ErrorCode -eq 10054) { $rt.Add($sw.Elapsed.TotalMilliseconds) }
        }
        $u.Close()
        $left = 1000 - $sw.Elapsed.TotalMilliseconds
        if ($left -gt 0) { Start-Sleep -Milliseconds ([int]$left) }
    }
    $got = $rt.Count; $loss = [math]::Round(($n - $got) * 100.0 / $n, 0)
    $avg = ''; if ($got -gt 0) { $avg = [math]::Round(($rt | Measure-Object -Average).Average, 0) }
    $line = "{0,-14} {1,-16} UDP{2} sent {3} back {4} loss {5}%  avg {6}ms" -f $name, $ip, $port, $n, $got, $loss, $avg
    Write-Host $line; $lines += $line
}
$out = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) ('udp_probe_' + (Get-Date -Format 'yyyyMMdd_HHmm') + '.txt')
$lines | Out-File -FilePath $out -Encoding UTF8
Write-Host "saved $out"
