# 接续文档（HANDOFF）

给接手开发的人或 AI。**每完成一个大版本就更新这份文档**：改第 5 节路线图的勾、在第 8 节「开发进度」末尾追加一条。只记"现在是什么样、下一步做什么、哪里容易踩坑"。

文档只有 4 份：根目录 `README.md`（给别人用的部署指南）、`doc/产品文档.md`（产品和开发过程）、本文件（接续）、`doc/私密.md`（机主私有：账号、地址、密钥、完整开发历史；gitignore，只在机主 Dropbox）。不要再新建文档。

最后更新：2026-12-07（主控迁新机后：中转 3.1.0、线路换域名、出厂包重打）

---

## 1. 项目一句话

SimVoice 把合宙 4G 板子上的 SIM 卡变成私有短信 / 通话网关：板子放家里，人在国外用 iPhone App 或网页收发短信、接打电话。开源项目（GitHub 公开仓库），**任何密钥、真实配置、烧录包都不能进仓库**。

## 2. 部署结构（目标形态，机主已确认）

| 角色 | 说明 |
|---|---|
| 主控（只有一台） | 任意有公网 HTTPS 的 Linux，24 小时开机。账号、短信、通话记录、录音、升级、日志、网页版、App 接口都在这里。同时也是语音节点 `us1`。Mac / Windows 不能当主控（依赖 Asterisk + systemd） |
| 语音节点（可无限增加） | 任意 Linux，`vps/scripts/node_install.sh --enroll` 一键加入（主控上 `vps/scripts/enroll_node.sh` 生成带一次性 token 的命令）。端点和凭据由主控同步（`node_sync.py` ↔ `node_ingest.py`） |
| 中转（可选） | `tools/relay`（Go，Windows 程序），必须用账号登录，每 20 秒向主控拿对照表并上报本机 IP；板子 → 中转 → 板子选的节点。3.1.0 起还转板子的控制通道（TCP 13801 → 主控 18443，原样透传，每条连接重新解析主控域名；安装 / 启动时自动删掉以前手工配的 netsh portproxy）。拿对照表不复用连接，服务器地址是橙云时自动改走直连域名；主控也拒绝把 Cloudflare IP 记成中转机。Windows 上不能跑节点（没有 Asterisk），要让同一家云当节点就开一台 Linux |
| 辅助工具 | `tools/bridge`：USB 桥接、看板子日志、给板子配 Wi‑Fi；登录后才能拉升级脚本 / 烧录包（目前只有 Windows 版做了登录，见第 5 节） |

现网（机主私有信息，具体地址见本机 `vps/config.local.jsonc`，不在仓库里）：主控 us1（美国，2026-12-07 迁到新机，域名 user.simvoice.top）、us3（美国节点，域名改成 usbakup.simvoice.top）、hk（香港节点）、阿里云北京 Windows 中转。线路名 us1/us3 不变，只是域名换了；us1/us2/us3.simvoice.top 的 DNS 已删。给线路换域名用 `vps/opt-simvoice/node_rename.py <线路> <新域名> [--yes]`（主控上 root 运行）。

## 3. 目录

```text
air/8000-china/      Air8000W 脚本（唯一在维护的板型）；config.lua 生成、不进仓库
air/780-*/           Air780 最后稳定版（2.4.18），冻结：不改、不发升级包；现有 780 板子继续用
air/*.soc            底层固件和两个出厂包（本机，gitignore）：Air8000W-出厂烧录.soc（通用，无 Wi‑Fi）、Air8000W-出厂烧录-<家里 Wi‑Fi 名>.soc（机主家里，预置 Wi‑Fi；make_generic_flash.py --wifi-ssid）
app/ios/             iOS App
tools/bridge/        辅助工具（Python 核心 + Windows C# / macOS Swift / 群晖 / 飞牛打包）
tools/relay/         中转程序（Go，目前只出 Windows 版）
vps/opt-simvoice/    服务端 Python；vps/h5 网页版；vps/etc-asterisk、nginx、systemd 模板
vps/scripts/         所有脚本：安装（controller_install / node_install / enroll_node）、自动更新（quick_update）、
                     发布升级包（release_fota.py）、出厂包（make_generic_flash.py）、配置渲染（configure.py）、
                     下载区（downloads.sh）、体检（check_all.sh）、板子脚本的电脑端测试（lua_tests/）
vps/config.example.jsonc  统一配置模板；真实配置 vps/config.local.jsonc（gitignore）
doc/                 产品文档.md、HANDOFF.md、私密.md（本机）
```

**不能改的路径**：`vps/` 和 `tools/*.sh`。主控和所有节点的自动更新（`vps/scripts/quick_update.sh`，每 10 分钟 `git pull` 后按这些路径安装）直接用它们，改名会让全部服务器更新失败。也**不能重写 git 历史**（节点用 `git pull`）。

## 4. 开发 / 发布流程

1. 改代码 → `bash vps/scripts/check_all.sh --fast`（Lua 检查、服务端 500+ 单测、桥接单测）。
2. `git push origin main`。主控和节点会在 10 分钟内自动更新；要立刻生效：`ssh <主控> systemctl start simvoice-update.service`。**先推送再部署**，手工拷到服务器的文件会被自动更新冲掉。
3. 板子脚本：改 `air/8000-china` → 改 `main.lua` 的 `VERSION` → `python3 vps/scripts/release_fota.py air8000 --publish`（所有 Air8000W 共用的升级包）。机主家里那块（预置 Wi‑Fi 的出厂包）要用 `--local-config --imei <IMEI>` 单独发，否则 Wi‑Fi 配置会被冲掉。
4. 机主不在家，**不要提任何需要现场操作的方案**。

## 5. 路线图（机主 2026-12-07 的需求，按顺序做）

- [x] 阶段 1：目录整理（tools 只留 bridge、relay；其余脚本进 vps/scripts；配置进 vps/；文档合并成 4 份），删本地编译产物和旧备份；写本文档。
- [x] 语音自动兜底：国内板子直连节点 3 分钟连不上 → 自动经中转连同一个节点；一小时后再试直连（`server.py` 的 `check_relay_fallback`，真板演练通过）。家用烧录包默认香港直连。
- [x] Air8000W 2.4.20：Wi‑Fi 主机名改成 `SimVoice` + MAC 后 4 位（路由器里显示）。已发布（家里板子先升，再发通用包）；读回值是 nil，是否生效看路由器设备列表。
- [x] 阶段 2：一键删除节点（删除时把选了它的卡迁回 us1；`retired_voice_hosts` + `nodes.json`）。
- [x] 阶段 3：iOS App 修复：登出按钮无效；打开 App 先闪"不在线"（握手完成前不要显示离线）；拨号时（未接通）就能开外放，接通后不能自动关掉。「精简」= 删多余注释、美化界面、修 bug，**不删功能**（机主 2026-12-07 明确）。App 显示 `relay_fallback`（"已自动经中转"）。
- [x] 阶段 4：网页版补全，做到和 App 一样能配全部内容：线路 / 中转选择、Wi‑Fi、定时关机、升级、重启、诊断日志、设备改名 / 转让 / 移除、测速。现在网页版只有短信、通话、联系人、通知、账号。
- [x] 阶段 5：辅助工具统一登录规则（macOS / 群晖 / 飞牛 / Linux 版补上）：不登录只能桥接、看日志、配 Wi‑Fi；登录后才能下载升级脚本和烧录包。
- [ ] 中转程序 Linux 版：机主说先不做（2026-12-07 做过一版又撤回，见 git 历史 eacbcfc）。
- [ ] 以后：控制通道也走香港（板子 `api_route.lua` 从「直连 / 阿里云」两条改成「香港 → 阿里云 → 直连」列表，需要发升级包）。

## 6. 当前待办 / 已知问题

- Air8000W 2.4.20 已发布。`wlan.hostname` 设置后读回是 nil（三种写法都一样），是否生效要机主看路由器设备列表（应显示 `SimVoiceE610`）。不生效就是固件不支持，删掉这段即可。
- 出厂烧录包里是 2.4.19 的脚本，新板子上线后会自动升到 2.4.20，暂不重打。
- 7766 的 App 注册香港一直「密码错误」：香港新机的 Asterisk 默认加载了 chan_sip，抢走 /ws。已在 `node_asterisk_setup.sh` 加 `noload => chan_sip.so` 并在香港执行；**还没用真 App 验证**，App 打开后看香港 `/var/log/asterisk/messages.log`。
- us2（66.63.166.248）已用 `node_remove.py` 删除（主控 nginx 的 /ws-us2 也删了），机器本身由机主在云厂商退掉。**us3 保留**（域名改成 usbakup.simvoice.top；本机 SSH 登不上，公钥不对，它自己的 site_config 没核对过）。
- `configure.py render` 现在会报 `ports.us2_ws_tunnel` 不存在：删 us2 时没删 `vps/etc-asterisk/simvoice-web-us2.conf.tmpl` 和 `vps/nginx/site.conf.tmpl` 里的 /ws-us2 段。要用 render 前先清掉。
- 出厂包含共享设备密钥：只用 `vps/scripts/downloads.sh push ... --user <机主邮箱>` 放到机主自己的下载区，**不要放 all/**，也不要进仓库。
- us3 从本机 SSH 登不上（公钥不对）；如果它是 git 形态，目录调整后它的自动更新会停（运行副本被删）。计划删除 us3，删前问机主。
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
| 板子配网页（默认英文，手机中文时显示中文） | `air/8000-china/wifi_setup.lua` 的 `PAGE` |
| 下载区 / 临时分享链接 | `server.py` 的 downloads、`download_share.py`、`vps/scripts/downloads.sh` |

## 8. 开发进度（按时间往下追加，每条写日期、版本、做了什么、没验证的）

- 2026-12-07　服务端：国内板子直连失败 3 分钟自动经中转、一小时后再试直连（真板演练通过）。
- 2026-12-07　Air8000W 2.4.19：Wi‑Fi 主机名 `SimVoice` + MAC 后 4 位；配网页默认英文。**未发升级包、未真机验证**；两个出厂包已用 2.4.19 重打并放进机主下载区。
- 2026-12-07　目录：tools 只留 bridge、relay；脚本进 vps/scripts（服务器运行副本路径不变）；配置进 vps/；文档合并成 README / 产品文档 / 本文件 / 私密文档；删 CONTRIBUTING、NOTICE、SECURITY（要点并入 README）、一次性测试脚本、旧手工部署脚本。
- 2026-12-07　一键删节点 `vps/opt-simvoice/node_remove.py <名> [--yes]`（选它的卡迁回 us1、拆隧道 / nginx 入口 / 公钥）。
- 2026-12-07　iOS 1.1.2 (12)（已传 TestFlight）：修退出登录、打开先闪不在线、拨号时开外放接通后被关；显示「已自动经中转」。
- 2026-12-07　网页版：经中转开关、线路测速、上网方式、诊断日志（开关 / 立即上传 / 查看）、转让和移除设备。**登录后的界面没实测**（需要机主密码）。
- 2026-12-07　节点安装禁用 chan_sip（香港新机上它抢 /ws，App 注册密码错误）。
- 2026-12-07　辅助工具：命令行 `simvoice_bridge.py login/sync/logout`，macOS 菜单「登录 / 同步」；不登录只桥接、看日志、配 Wi‑Fi。Windows 版原来就有。
- 2026-12-07　Air8000W 2.4.20 发布：家里板子 2.4.18 → 2.4.19 → 2.4.20，Wi‑Fi 在线、语音已注册；再发通用包。
- 2026-12-07　自动更新只留最近 5 份 `/root/simvoice-before-auto-*`；主控旧备份已清理。
- 2026-12-07　删除节点 us2；运维巡检改成按站点配置逐个探测节点隧道。CI 路径跟上新目录。中转 Linux 版撤回（机主说先不做）。
- 2026-12-07　服务器清理：主控删旧备份 / 旧库 / 迁移前文件，日志上限 300M（/etc/systemd/journald.conf.d/size.conf），16G → 13G；保留迁移整包、最新库备份、最新 env / relay 配置备份。香港只删了 SimVoice 安装脚本。
- 2026-12-07　iOS 1.1.3 (13)：删历史性注释、修 `// /` 注释；短信 / 通话 / 联系人 / 语音空列表统一样式；清掉编译警告（Sendable、allowBluetooth 改名）；模拟器离线演示不再被假 token 踢出登录。截图脚本思路：`SIMCTL_CHILD_SIMVOICE_DEMO_TOKEN=demo …_DEVICES=1 …_OFFLINE=1 …_TAB=n xcrun simctl launch`。
- 2026-12-07　iOS 1.1.3 (14)（已传 TestFlight）：模拟器逐页检查后修：没有 Wi‑Fi 的设备不再显示「WiFi 名称：这台设备没有 WiFi。」；「接听设置」改成小标题样式；添加设备向导的型号说明不再整行变蓝；定时静音、诊断日志页去掉和大标题重复的小标题；回收站「已选 N」移到标题（iOS 26 底栏会把它挤成小圆）。
- 2026-12-07　iOS 1.1.3 (15)（已传 TestFlight，按机主要求整理设置页）：第一块 = 账户（邮箱、服务器 · 分机号，绿 = 通话已连上、红 = 没连上，点分机号重连；下面紧跟修改密码 / 退出登录）；删「本机与服务器」整块、SIM 绑定行、经中转 / 测速 / 重启 / SIM 区 / 4G 用量 / 注销的说明文字、出口网络行；更新脚本和一键重启一行；接听设置的「保存」放标题行右边；重命名 / 转让 / 移除一行；第三方通知收进二级页；管理挪到关于前面。模拟器编译要用 `CODE_SIGN_IDENTITY=-`（不签名存不进钥匙串，会掉登录、显示「密钥保存失败」）。
- 2026-12-07　iOS 1.1.3 (16)（已传 TestFlight）：设置页去空白：第三方通知、管理并进「App 设置」块，注销并进「关于」块，块间距收紧（iOS 17+）；「保存偏好」挪到「App 设置」标题右边。
- 2026-12-07　iOS 1.1.3 (17)（已传 TestFlight）：其他页面逐页检查。会话页隐藏底部标签栏、打开即在最新一条；短信空列表连上时只写「还没有短信」；通话详情号码不重复、按钮叫「回拨」；语音列表时间格式和短信统一；留言详情去掉 Whisper 提示，中文转写不显示翻译按钮；联系人号码按 prettyPhone 显示。定时静音：去掉长说明（只留一句），时间和时区合一块，跨天写「结束（次日）」，保存挪到右上角；设置里这一行不再写「设置」，关机中才显示橙色。诊断日志去掉长说明。上网方式：去掉「当前线路」（在用的那条绿色），没连上时直接写原因（没检测到桥接 / 这张卡禁止 4G 上网），主用线路并进第一块，删掉三段说明，连着 Wi‑Fi 时不显示扫描按钮。Telegram / 各通知渠道：保存挪到右上角，去掉说明（渠道的填写指引保留）。管理 → 设备详情：状态绿色、网络显示成 Wi‑Fi / 4G、收回按钮挪到最下、说明挪进确认弹窗。
- 2026-12-07　主控迁到新机后的收尾：中转 3.1.0（`build/relay/SimVoiceRelay.exe`，双击覆盖安装）把板子控制通道 13801 → 主控 18443 做进程序（每条连接重新解析主控域名，自动删旧 portproxy、放行防火墙 TCP）；拿对照表不复用连接（旧版长连接粘在 Cloudflare 104.22.49.42 上，主控把中转机记成了它），服务器地址是橙云时自动改走直连域名；主控 `/v1/relay/map` 拒绝 Cloudflare 来访 IP。新增 `node_rename.py`（线路换域名：site_config、nodes.json、通话账号文件、nginx server_name、证书重签）。出厂配置的 `SIP_SERVER` 默认值从旧主控 IP 改成 user.simvoice.top（统一配置 boards.china/canada），Air8000W 通用出厂包用 2.4.20 重打（`air/Air8000W-出厂烧录.soc`，副本在 `build/flash/`，旧包留在 `build/flash/旧版-20261207/`）；**家用包（带 Wi-Fi）没重打**（要 `XD_WIFI_PASSWORD`）。已发出的板子不用重烧：主控每次心跳都会下发 SIP 地址，`APP_API_URL`、`APP_RELAY_URL` 没变。
