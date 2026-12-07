# 接续文档（HANDOFF）

给接手开发的人或 AI。每完成一个大版本就更新这份文档，只记"现在是什么样、下一步做什么、哪里容易踩坑"。历史细节看 git log。

最后更新：2026-12-07（阶段 1：目录整理 + 语音自动兜底）

---

## 1. 项目一句话

SimVoice 把合宙 4G 板子上的 SIM 卡变成私有短信 / 通话网关：板子放家里，人在国外用 iPhone App 或网页收发短信、接打电话。开源项目（GitHub 公开仓库），**任何密钥、真实配置、烧录包都不能进仓库**。

## 2. 部署结构（目标形态，机主已确认）

| 角色 | 说明 |
|---|---|
| 主控（只有一台） | 任意有公网 HTTPS 的 Linux，24 小时开机。账号、短信、通话记录、录音、升级、日志、网页版、App 接口都在这里。同时也是语音节点 `us1`。Mac / Windows 不能当主控（依赖 Asterisk + systemd） |
| 语音节点（可无限增加） | 任意 Linux，`tools/node_install.sh --enroll` 一键加入（主控上 `tools/enroll_node.sh` 生成带一次性 token 的命令）。端点和凭据由主控同步（`node_sync.py` ↔ `node_ingest.py`） |
| 中转（可选） | `tools/relay`（Go，Windows 程序），必须用账号登录，每 20 秒向主控拿对照表并上报本机 IP；板子 → 中转 → 板子选的节点。Windows 上不能跑节点（没有 Asterisk），要让同一家云当节点就开一台 Linux |
| 辅助工具 | `tools/bridge`：USB 桥接、看板子日志、给板子配 Wi‑Fi；登录后才能拉升级脚本 / 烧录包（目前只有 Windows 版做了登录，见第 5 节） |

现网（机主私有信息，具体地址见本机 `config/config.local.jsonc`，不在仓库里）：主控 us1（美国）、us2/us3（美国节点，计划删除，删之前问机主）、hk（香港节点）、阿里云北京 Windows 中转。

## 3. 目录

```text
air/8000-china/      Air8000W 脚本（唯一在维护的板型）；config.lua 由 tools/make_generic_flash.py air8000w --write-config 生成，不进仓库
air/780-*/           Air780 最后稳定版（2.4.18），冻结：不改、不发升级包；现有 780 板子继续用
app/ios/             iOS App
tools/bridge/        辅助工具源码（Python 核心 + Windows C# / macOS Swift / 群晖 / 飞牛打包）
tools/relay/         中转程序（Go）
tools/*.sh *.py      部署、节点安装、发布升级包（release_fota.py）、配置渲染（configure.py）、体检（check_all.sh）
vps/                 服务端（Python 标准库 + Asterisk + nginx + systemd）、网页版 vps/h5
config/              config.example.jsonc（模板）；config.local.jsonc（真实配置，gitignore）
doc/                 文档；doc/private/ 是机主私有资料（gitignore）
```

**不能改的路径**：`vps/` 和 `tools/*.sh`。主控和所有节点的自动更新（`tools/quick_update.sh`，每 10 分钟 `git pull` 后按这些路径安装）直接用它们，改名会让全部服务器更新失败。也**不能重写 git 历史**（节点用 `git pull`）。

## 4. 开发 / 发布流程

1. 改代码 → `bash tools/check_all.sh --fast`（Lua 检查、服务端 500+ 单测、桥接单测）。
2. `git push origin main`。主控和节点会在 10 分钟内自动更新；要立刻生效：`ssh <主控> systemctl start simvoice-update.service`。**先推送再部署**，手工拷到服务器的文件会被自动更新冲掉。
3. 板子脚本：改 `air/8000-china` → 改 `main.lua` 的 `VERSION` → `python3 tools/release_fota.py air8000 --publish`（所有 Air8000W 共用的升级包）。机主家里那块（预置 Wi‑Fi 的出厂包）要用 `--local-config --imei <IMEI>` 单独发，否则 Wi‑Fi 配置会被冲掉。
4. 机主不在家，**不要提任何需要现场操作的方案**。

## 5. 路线图（机主 2026-12-07 的需求，按顺序做）

- [x] 阶段 1：目录整理（bridge → tools/bridge，node_win → tools/relay，docs → doc），删本地编译产物和旧备份；写本文档。
- [x] 语音自动兜底：国内板子直连节点 3 分钟连不上 → 自动经中转连同一个节点；一小时后再试直连（`server.py` 的 `check_relay_fallback`，真板演练通过）。家用烧录包默认香港直连。
- [x] Air8000W 2.4.19：Wi‑Fi 主机名改成 `SimVoice` + MAC 后 4 位（路由器里显示）。**还没发布升级包**（见第 6 节）。
- [ ] 阶段 2：一键删除节点（删除时把选了它的卡迁回 us1；`retired_voice_hosts` + `nodes.json`）。
- [ ] 阶段 3：iOS App 修复：登出按钮无效；打开 App 先闪"不在线"（握手完成前不要显示离线）；拨号时（未接通）就能开外放，接通后不能自动关掉。精简没用的功能（**先列清单给机主确认再删**）。App 显示 `relay_fallback`（"已自动经中转"）。
- [ ] 阶段 4：网页版补全，做到和 App 一样能配全部内容：线路 / 中转选择、Wi‑Fi、定时关机、升级、重启、诊断日志、设备改名 / 转让 / 移除、测速。现在网页版只有短信、通话、联系人、通知、账号。
- [ ] 阶段 5：辅助工具统一登录规则（macOS / 群晖 / 飞牛 / Linux 版补上）：不登录只能桥接、看日志、配 Wi‑Fi；登录后才能下载升级脚本和烧录包。
- [ ] 以后：中转程序出 Linux 版（Go 交叉编译，去掉 Windows 专有的 GUI / 计划任务部分）；控制通道也走香港（板子 `api_route.lua` 从「直连 / 阿里云」两条改成「香港 → 阿里云 → 直连」列表，需要发升级包）。

## 6. 当前待办 / 已知问题

- Air8000W 2.4.19（主机名）已提交但未发布升级包。`wlan.hostname` 在 Air8000 固件上是否生效没有真机验证：发布后看板子日志里的 `WIFI HOSTNAME` 行和路由器设备列表。
- 780 国内版底层固件 `LuatOS-SoC_V2054_Air780EHV_13_DTMF.soc`（DTMF 补丁版，gitignore）2026-12-07 整理时被误删，本机已没有；需要从 Dropbox 的「已删除文件」恢复到 `air/`。加拿大版 `...Air780EHN_13.soc` 已找回。
- 网店、翻墙等和本项目无关的服务也跑在香港节点上（443 由 nginx 按 SNI 分流），**不要动香港节点上非 SimVoice 的东西**。

## 7. 关键代码位置

| 功能 | 位置 |
|---|---|
| 板子心跳 / 长轮询、下发 SIP 地址 | `vps/opt-simvoice/server.py` 的 `/v1/device/poll`，`sip_target()` |
| 线路切换与 3 分钟回退 | `check_route_switch`、`select_voice_route` |
| 国内直连兜底（经中转） | `check_relay_fallback`，常量 `RELAY_FALLBACK_AFTER/RETRY` |
| 中转对照表 / 节点媒体地址 | `relay_map`、`relay_endpoints` |
| 节点同步 | `vps/opt-simvoice/node_sync.py`（节点侧）、`node_ingest.py`（主控侧） |
| 板子连主控的线路选择 | `air/8000-china/api_route.lua` |
| 板子 Wi‑Fi | `air/8000-china/wifi_link.lua`、`wifi_setup.lua` |
| 下载区 / 临时分享链接 | `server.py` 的 downloads、`download_share.py`、`tools/downloads.sh` |
