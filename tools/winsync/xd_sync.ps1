# SimVoice 同步（Windows 端，PowerShell 终端里常驻运行）
# 每 15 秒：从主控拉清单 manifest.txt，按 SHA256 对比本地文件，有变化就下载（先下到 .part，校验通过才替换）；
# 然后发一次心跳（主控 nginx 日志里能看到这台电脑在线、最近同步结果）。
# 网络到主控时断时续，所以用 Windows 自带 curl.exe，每次请求自动重试。
# 不上传任何东西；只写 $Root 下清单里列出的文件。
$Key  = '__KEY__'
$Site = '__SITE__'
$Base = "$Site/dl/$Key"
$Hb   = "$Site/v1/winsync-hb/$Key"
$Root = '__ROOT__'
$Host.UI.RawUI.WindowTitle = 'SimVoice 同步（别关）'

function Now { Get-Date -Format 'HH:mm:ss' }
# 下载到文件；成功返回 $true
function Fetch($url, $out) {
    & curl.exe -sS -f -m 60 --connect-timeout 15 --retry 4 --retry-delay 2 --retry-all-errors -o $out $url 2>$null
    return ($LASTEXITCODE -eq 0)
}

Write-Host "$(Now) 同步已启动：$Root"
$lastVer = ''
$mtmp = Join-Path $env:TEMP 'xd_manifest.txt'
while ($true) {
    $status = 'idle'; $ver = ''
    if (Fetch "$Base/manifest.txt?t=$(Get-Random)" $mtmp) {
        $updated = 0; $bad = 0
        foreach ($raw in (Get-Content -LiteralPath $mtmp -Encoding UTF8)) {
            $line = $raw.Trim()
            if (-not $line) { continue }
            if ($line.StartsWith('# v ')) { $ver = $line.Substring(4).Trim(); continue }
            if ($line.StartsWith('#')) { continue }
            $hash, $rel = $line -split '\s+', 2
            if ($rel -match '\.\.' -or $rel.StartsWith('/')) { continue }
            $dst = Join-Path $Root ($rel -replace '/', '\')
            if ((Test-Path -LiteralPath $dst) -and ((Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash -eq $hash.ToUpper())) { continue }
            New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
            $tmp = "$dst.part"
            $url = "$Base/files/" + ((($rel -split '/') | ForEach-Object { [Uri]::EscapeDataString($_) }) -join '/')
            if ((Fetch $url $tmp) -and ((Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash -eq $hash.ToUpper())) {
                Move-Item -Force -LiteralPath $tmp -Destination $dst
                $updated++
                Write-Host "$(Now) 已更新 $rel"
            } else {
                if (Test-Path -LiteralPath $tmp) { Remove-Item -Force -LiteralPath $tmp }
                $bad++
                Write-Host "$(Now) 没下好，稍后重下：$rel"
            }
        }
        if ($bad -gt 0) { $status = "retry-$bad" }
        elseif ($updated -gt 0) { $status = "updated-$updated" }
        else { $status = 'ok' }
        if ($ver -ne $lastVer -and $bad -eq 0) { Write-Host "$(Now) 已是最新：$ver"; $lastVer = $ver }
        # 主控通知删除（带凭据的目录用完要清掉）：只认单层目录名，不允许 .. 或绝对路径。
        $dtmp = Join-Path $env:TEMP 'xd_deleted.txt'
        if (Fetch "$Base/deleted.txt?t=$(Get-Random)" $dtmp) {
            $cleaned = 0
            foreach ($raw in (Get-Content -LiteralPath $dtmp -Encoding UTF8)) {
                $name = $raw.Trim()
                if (-not $name -or $name -eq '.' -or $name -eq '..' -or $name -notmatch '^[A-Za-z0-9._-]+$') { continue }
                $dir = Join-Path $Root $name
                if (Test-Path -LiteralPath $dir) {
                    Remove-Item -Recurse -Force -LiteralPath $dir
                    Write-Host "$(Now) 已删除 $name"
                    $cleaned++
                }
            }
            if ($cleaned -gt 0 -and $bad -eq 0) { $status = "cleaned-$cleaned" }
        }
    } else {
        $status = 'neterr'
        Write-Host "$(Now) 连不上服务器，15 秒后重试"
    }
    & curl.exe -s -o NUL -m 15 --retry 2 --retry-all-errors "$Hb`?s=$status&v=$([Uri]::EscapeDataString($ver))&pc=$env:COMPUTERNAME" 2>$null
    Start-Sleep -Seconds 15
}
