# 一次性安装：下载同步脚本到 $Root\xd_sync.ps1，放一个开机自启的 .cmd，然后在新终端窗口里启动它。
$Root  = '__ROOT__'
$Agent = Join-Path $Root 'xd_sync.ps1'
New-Item -ItemType Directory -Force -Path $Root | Out-Null
& curl.exe -sS -f -m 60 --retry 5 --retry-delay 2 --retry-all-errors -o $Agent '__SITE__/dl/__KEY__/xd_sync.ps1'
if ($LASTEXITCODE -ne 0) { Write-Host 'DOWNLOAD-FAILED, run again'; exit 1 }
$startup = [Environment]::GetFolderPath('Startup')
$cmd = "@echo off`r`nstart `"SimVoice sync`" powershell -NoProfile -ExecutionPolicy Bypass -File `"$Agent`"`r`n"
[IO.File]::WriteAllText((Join-Path $startup 'simvoice_sync.cmd'), $cmd, [Text.Encoding]::ASCII)
Start-Process powershell -ArgumentList '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$Agent`""
Write-Host 'INSTALLED'
