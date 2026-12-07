# SimVoice

把一张 4G 手机卡变成自己的私有短信 / 通话网关：板子放在家里通电联网，人在国外用 iPhone 或浏览器收发短信、接打电话。

> SimVoice 是自建方案，不提供托管服务，也不能替代运营商、紧急呼叫或报警电话。使用前请确认当地电信监管和号码使用规则。

## 新手先看

- 不了解这个项目：先看 [项目介绍](doc/项目介绍.md)。
- 想用最简单、最省钱的方式部署：看 [低成本部署指南](doc/低成本部署.md)，里面有一份可以直接发给 TRAE 的提示词。

## 功能

- **短信**：收发、长短信分片、发送状态、按设备分开、回收站。
- **通话**：板子 VoLTE ↔ SIP 桥接，来电通过 VoIP 推送唤醒 iPhone，支持通话录音与转写（可选）。
- **多设备 / 多卡**：一个账号绑定多块板子，App 里按卡选择语音线路。
- **网页版**：同一账号在浏览器里收发短信、拨打电话。
- **多种上网方式**：Wi‑Fi、USB 电脑桥接、4G 自动切换；断线自动恢复。
- **远程运维**：远程升级脚本、诊断日志、定时静音 / 关机、Telegram / APNs 通知。
- **可自建**：服务端只依赖 Python 标准库、Asterisk 和 nginx，一台 VPS 即可跑起来。

## 架构

```text
iPhone App / 网页 ── SIP over WSS + WebRTC ──┐
                                             语音节点（Asterisk，可无限增加）── SIP ── 板子 ── VoLTE ── 对方电话
iPhone App / 网页 ── HTTPS 443 ── 主控 API ──┘        （国内板子可经阿里云中转到节点）
```

- **主控（只有一台）**：任意有公网 HTTPS 访问的 Linux（VPS，或有公网的群晖 / 飞牛），24 小时运行。负责账号鉴权、短信、通话记录、录音、升级、日志、网页版；同时也是一个语音节点（us1）。
- **语音节点**：任意 Linux，`tools/node_install.sh --enroll` 一键加入；可随时增删（主控除外）。
- **中转（可选）**：`tools/relay`，Windows 程序，登录账号后按账号转发「板子 → 中转 → 板子选的节点」。国内板子直连节点不通时，主控会自动让它经中转（一小时后再试直连）。
- **板子**：只维护合宙 **Air8000W**（4G + Wi‑Fi）。Air780EHV / Air780EHN 已停止开发，保留最后稳定版脚本（`air/780-*`），不再发升级包。
- **客户端**：iOS（SwiftUI + 自写 SIP over WebSocket + WebRTC）；网页版；安卓尚未实现。
- **辅助工具**：`tools/bridge`，板子插 USB 借电脑上网、看日志、配 Wi‑Fi；支持 Windows、macOS、群晖、飞牛和普通 Linux。

## 目录

```text
air/8000-china/             Air8000W 板子脚本（唯一在维护的板型）
air/780-*/                  Air780 最后稳定版脚本（冻结，不再更新）
app/ios/                    iOS App（Xcode 工程）
tools/bridge/               辅助工具（USB 桥接 / 日志 / 配 Wi‑Fi）源码和打包脚本
tools/relay/                中转程序（Windows，Go）
tools/*.sh, tools/*.py      部署、节点安装、发布升级包、配置渲染、体检
vps/                        服务端：Python API、Asterisk、nginx、systemd、网页版（路径被服务器自动更新使用，不要改名）
config/                     统一配置模板（真实配置 config.local.jsonc 不进仓库）
doc/                        说明文档；doc/HANDOFF.md 是给接手开发者（人或 AI）的接续文档
```

## 快速开始

### 0. 准备

- 一块受支持的板子，以及一张能收发短信 / 通话的 SIM 卡。
- 一台 Linux VPS（Asterisk + nginx），一个可解析的域名和 TLS 证书。
- 编译 iOS App 需要 macOS、Xcode 和 Apple 开发者账号。
- 烧录板子使用合宙官方 Luatools（本项目不分发该工具和底层固件）。

### 1. 生成本地配置

```bash
cp config/config.example.jsonc config/config.local.jsonc
# 编辑 config.local.jsonc：域名、节点、邮箱、板子身份等
python3 tools/configure.py render
```

`config.local.jsonc` 已被 `.gitignore` 排除，不会进入版本库。所有真实密钥只放在这里或服务器的环境变量文件中。

### 2. 部署服务端

把 `vps/opt-simvoice/` 部署到服务器的 `/opt/simvoice/`，按需安装 Asterisk、nginx 和 systemd 单元，并配置环境变量（APNs、TURN、Telegram 等）。

模板和部署脚本见：

- `vps/etc-asterisk/`：Asterisk 配置模板
- `vps/nginx/site.conf.tmpl`：nginx 站点模板
- `vps/systemd/`：systemd 单元
- `tools/deploy_server.sh`、`tools/deploy_node.sh`、`tools/deploy_h5.sh`

### 3. 烧录板子

1. 用 Luatools 安装对应底层固件（Air780EHV / Air780EHN / Air8000）。
2. 选择 `air/<板型>/` 下的全部脚本；只改脚本时点「仅下载脚本」。
3. 新板子第一次烧录可勾「清除 KV」；之后不要勾，否则会清掉身份和 Wi‑Fi 配置。
4. 板子配置由统一配置生成：

```bash
python3 tools/configure.py write-boards      # Air780 系列
python3 tools/make_generic_flash.py air8000w --write-config   # Air8000W 通用身份
```

### 4. 编译 iOS App

用 Xcode 打开 `app/ios/SimVoice.xcodeproj`，设置自己的 Team、Bundle Identifier 和签名，然后编译安装。App 需要的服务器地址、线路后缀等由 `tools/configure.py render` 生成到 `app/ios/Config.generated.xcconfig`。

### 5. 部署网页版

```bash
bash tools/deploy_h5.sh
```

网页版与 App 共用账号和 SIP 线路。

## 配置说明

`config/config.example.jsonc` 是唯一配置模板，包含：

- `site`：站点名称、隐私邮箱、线路域名后缀
- `api`：主控域名、SSH、网页根目录、数据库和固件目录
- `nodes`：主控和语音节点
- `boards`：板型与脚本目录的对应关系
- `server_env`：服务器环境变量模板

改完统一运行：

```bash
python3 tools/configure.py render
python3 tools/configure.py get api.host   # 读取单个值
```

## 安全须知

- **不要提交** `config/config.local.jsonc`、`air/*/config.lua`、服务器环境变量文件和 APNs 私钥。
- 给每台设备、每个 SIP 分机使用独立强密码；不要复用示例值。
- Air8000W 的配网热点默认密码是 `12345678`，部署后请尽快修改或只在可信环境使用。
- 对外只暴露必要的 443 / SIP 端口；Asterisk、数据库和管理接口不要直接暴露公网。
- 建议开启 fail2ban、防火墙和自动安全更新；定期轮换设备 token 和 SIP 密码。
- 本项目不处理紧急呼叫。请勿把它当作唯一通信手段。

发现安全问题请按 [SECURITY.md](SECURITY.md) 私下报告，不要先开公开 issue。

## 测试

```bash
# 服务端
cd vps/opt-simvoice && python3 -m unittest discover -p 'test_*.py'

# 桥接程序
cd tools/bridge/src && python3 -m unittest test_bridge

# 板子脚本的电脑端模拟测试（需要 lua5.3）
for f in tools/tests/test_*.lua; do lua5.3 "$f"; done
```

`tools/check_all.sh` 是作者本机的三端体检脚本，依赖 SSH 和真实部署；普通开发者可以只跑上面的单元测试。

## 许可证

本项目使用 [GNU Affero General Public License v3.0](LICENSE)（AGPL-3.0）。

如果你修改后把它作为网络服务提供给他人使用，AGPL 要求你向使用者提供对应的完整源码。商业使用、二次开发都允许，但必须遵守许可证条款。

第三方组件和证书说明见 [NOTICE.md](NOTICE.md)。

## 参与贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)。提交前请确认没有把真实配置、密钥、域名或个人信息带进仓库。
