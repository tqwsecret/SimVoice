# SimVoice

把一张 4G 手机卡变成自己的私有短信 / 通话网关：板子放在家里通电联网，人在国外用 iPhone 或浏览器收发短信、接打电话。

> SimVoice 是自建方案，不提供托管服务，也不能替代运营商、紧急呼叫或报警电话。使用前请确认当地电信监管和号码使用规则。

## 文档

- 本文：功能、架构、部署（新手版和手动版）、增加语音节点、安全须知。
- [产品文档](doc/产品文档.md)：项目是什么、怎么组成、开发过程。
- [接续文档](doc/HANDOFF.md)：给接手开发的人或 AI：现状、路线图、开发进度、关键代码位置。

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
- **语音节点**：任意 Linux，`vps/scripts/node_install.sh --enroll` 一键加入；可随时增删（主控除外）。
- **中转（可选）**：`tools/relay`，Windows 程序（双击安装，窗口里登录）或 Linux 程序（`sudo bash tools/relay/install_linux.sh 程序`，再 `simvoice-relay --login --server … --email …`），登录账号后按账号转发「板子 → 中转 → 板子选的节点」。国内板子直连节点不通时，主控会自动让它经中转（一小时后再试直连）。
- **板子**：只维护合宙 **Air8000W**（4G + Wi‑Fi）。Air780EHV / Air780EHN 已停止开发，保留最后稳定版脚本（`air/780-*`），不再发升级包。
- **客户端**：iOS（SwiftUI + 自写 SIP over WebSocket + WebRTC）；网页版；安卓尚未实现。
- **辅助工具**：`tools/bridge`，板子插 USB 借电脑上网、看日志、配 Wi‑Fi；支持 Windows、macOS、群晖、飞牛和普通 Linux。

## 目录

```text
air/8000-china/   Air8000W 板子脚本（唯一在维护的板型）
air/780-*/        Air780 最后稳定版脚本（冻结，不再更新）
app/ios/          iOS App（Xcode 工程）
tools/bridge/     辅助工具：板子插 USB 借电脑上网、看日志、配 Wi‑Fi（Windows / macOS / 群晖 / 飞牛 / Linux）
tools/relay/      中转程序（Windows + Linux）
vps/              服务端：Python API、Asterisk、nginx、systemd、网页版；vps/scripts 是安装、升级、发布、体检脚本
doc/              产品文档、接续文档
```

## 部署（新手版：让 AI 带你部署）

> 这份文档写给“不太懂 Linux，但想让 AI 带着部署”的人。
> 目标：用尽量少的钱，把 SimVoice 跑起来，先能收短信、接电话。

### 一、先准备这些东西

| 需要 | 是否必须 | 说明 |
|---|---|---|
| 域名 | 必须 | 普通后缀即可，能改 DNS 记录。推荐用 Cloudflare 免费 DNS。 |
| Linux 服务器 | 必须 | 一台低配 VPS。**国内服务器访问快，但域名通常要 ICP 备案**；不想备案就选香港、新加坡或美国节点。 |
| 4G 模块板 | 必须 | 合宙 Air8000W（带 Wi‑Fi）。 |
| SIM 卡 | 必须 | 低月租保号卡即可。 |
| 使用端 | 必须 | 网页浏览器，或 iPhone。 |
| Mac + Apple 开发者账号 | 可选 | 只有自己编译 iPhone App 才需要。先用网页版可以完全跳过。 |

#### 服务器怎么选（省钱版）

- 1 核 1G 或 2G 内存、普通带宽就够先跑起来。
- 要能开放 UDP 端口（SIP / RTP），有些商家会限制，买之前问清楚。
- 不需要高配，也不需要额外买“云通信”“云短信”服务。
- 国内服务器记得先办 ICP 备案；没有备案就选香港或海外节点。
- TLS 证书用 Let's Encrypt，免费。

### 二、注册 TRAE，让 AI 带你部署

不介意的话，可以用我的邀请链接注册 TRAE：

> [点击这里注册 TRAE](https://www.trae.cn/events/code-fission/RMD7VL7VARYG?utm_source=copy_link&utm_medium=code_fission)
>
> 通过分享链接注册并登录桌面端，新用户一次性获得 **2,500 积分**。

注册后下载并安装 TRAE 桌面端。

### 三、下载 SimVoice

两种方式任选：

1. 在 GitHub 仓库页面点 **Code → Download ZIP**，解压到本地。
2. 或者用 Git：

```bash
git clone <你的仓库地址> SimVoice
```

记住解压后的文件夹位置，下一步要在 TRAE 里打开它。

### 四、把项目和这份文档交给 TRAE

1. 打开 TRAE，选择「打开文件夹」，选中 SimVoice 项目目录。TRAE 会自己读取文件夹里的文件，不需要逐个上传。
2. 新建对话，把下面这段提示词整段复制进去：

```text
你是我的部署助手。我要自建 SimVoice，一个把 4G 模块板变成私有短信/通话网关的开源项目。

项目已经下载到本地，当前文件夹就是项目根目录。请先阅读：
- README.md
- doc/产品文档.md
- vps/config.example.jsonc

我的情况：
- 域名：____
- 服务器：____（地区、系统、配置、是否有 root/SSH）
- 域名是否已备案：____
- 板子型号：____（Air8000W）
- 我主要用：网页版 / iPhone App
- 我的 Linux 水平：几乎不懂

请按“一次只做一步”的方式带我部署：每一步告诉我做什么、给出现成命令、说明预期结果和常见错误。不要一次给我一大堆步骤。遇到需要我提供信息的地方先问我。
```

3. 把上面的空填上，发给 TRAE。
4. TRAE 会按顺序带你做：配置域名和 DNS、登录服务器、部署服务端、配置 Asterisk 和 nginx、烧录板子、部署网页版，最后测试短信和通话。

### 五、部署前先准备好这些信息

把这些写在记事本里，TRAE 问的时候直接给：

- 域名是什么，DNS 托管在哪里。
- 服务器 IP、系统版本、SSH 端口、登录方式。
- 域名是否已经 ICP 备案。
- 板子型号和数量。
- 手机卡是哪个运营商，主要用来收短信还是也要接电话。
- 你主要用网页版还是 iPhone App。

**不要把密码直接发到公开群或截图里。** 在 TRAE 里按它提示的方式登录服务器即可。

### 六、最省事的顺序

1. **先跑网页版**：不需要 Mac，不需要 Apple 开发者账号，能最快验证服务器、板子和短信是否正常。
2. **再决定要不要 iPhone App**：要自己编译再准备 Mac 和 Apple 开发者账号。
3. **先只用一台服务器**：主控和语音节点可以先放一起，以后再拆。
4. **板子优先走家里的 Wi‑Fi 或电脑桥接**：少用 4G 流量，也更稳定。
5. **证书用 Let's Encrypt**：免费，自动续期。

### 七、安全提醒

- 部署后尽快修改 Air8000W 配网热点的默认密码（默认是 `12345678`）。
- 给 SIP 分机、设备 token 和服务器登录使用不同的强密码。
- 不要提交 `vps/config.local.jsonc`、`air/*/config.lua` 和服务器环境变量文件。
- 不要把主控、数据库、Asterisk 管理接口直接暴露在公网。
- 不要用于骚扰电话、诈骗、垃圾短信或任何违法用途。
- SimVoice 不处理紧急呼叫，不能替代手机和报警电话。
- 使用前确认当地电信监管和号码使用规则。

### 八、部署完成后

1. 浏览器打开 `https://你的域名/`，用管理员账号登录。
2. 按页面提示添加板子，插上 SIM 卡并通电。
3. 先测短信收发，再测来电和去电。
4. 需要 iPhone App 时，再按下面「部署（手动版）」里的 iOS 步骤编译安装。

遇到问题，把错误信息、你执行的命令和预期结果一起发给 TRAE，让它继续带你排查。

## 部署（手动版）

### 0. 准备

- 一块受支持的板子，以及一张能收发短信 / 通话的 SIM 卡。
- 一台 Linux VPS（Asterisk + nginx），一个可解析的域名和 TLS 证书。
- 编译 iOS App 需要 macOS、Xcode 和 Apple 开发者账号。
- 烧录板子使用合宙官方 Luatools（本项目不分发该工具和底层固件）。

### 1. 生成本地配置

```bash
cp vps/config.example.jsonc vps/config.local.jsonc
# 编辑 config.local.jsonc：域名、节点、邮箱、板子身份等
python3 vps/scripts/configure.py render
```

`config.local.jsonc` 已被 `.gitignore` 排除，不会进入版本库。所有真实密钥只放在这里或服务器的环境变量文件中。

### 2. 部署服务端

把 `vps/opt-simvoice/` 部署到服务器的 `/opt/simvoice/`，按需安装 Asterisk、nginx 和 systemd 单元，并配置环境变量（APNs、TURN、Telegram 等）。

全新服务器用一键脚本：`sudo bash vps/scripts/controller_install.sh`（装好后自带每 10 分钟自动更新）。模板在：

- `vps/etc-asterisk/`：Asterisk 配置模板
- `vps/nginx/`：nginx 站点模板
- `vps/systemd/`：systemd 单元

### 3. 烧录板子

1. 用 Luatools 安装底层固件 `LuatOS-SoC_V2056_Air8000_13.soc`（合宙官网下载）。
2. 选择 `air/<板型>/` 下的全部脚本；只改脚本时点「仅下载脚本」。
3. 新板子第一次烧录可勾「清除 KV」；之后不要勾，否则会清掉身份和 Wi‑Fi 配置。
4. 板子配置由统一配置生成：

```bash
python3 vps/scripts/make_generic_flash.py air8000w --write-config   # 写 air/8000-china/config.lua
python3 vps/scripts/make_generic_flash.py air8000w                  # 或者打一个「底层固件 + 脚本」的一体烧录包
```

### 4. 编译 iOS App

用 Xcode 打开 `app/ios/SimVoice.xcodeproj`，设置自己的 Team、Bundle Identifier 和签名，然后编译安装。App 需要的服务器地址、线路后缀等由 `vps/scripts/configure.py render` 生成到 `app/ios/Config.generated.xcconfig`。

### 5. 部署网页版

```bash
bash vps/scripts/deploy_h5.sh
```

网页版与 App 共用账号和 SIP 线路。

## 增加语音节点

语音节点只管通话，账号和数据都在主控上；节点可以随时加、随时删。先在主控上生成一条带一次性 token 的安装命令：

```bash
sudo bash /opt/simvoice/vps/scripts/enroll_node.sh <节点名>   # 例如 sg1，打印出下面那条命令
```

把命令发给装节点的人（或自己登录新机器），装节点的一方**不需要任何账号、密码或密钥**。

---

### 一、前提

| 项 | 要求 |
|---|---|
| 系统 | Ubuntu 22.04 / 24.04 或 Debian 12（干净系统最佳） |
| 权限 | 有 root（或能 `sudo -i`） |
| 网络 | 能访问 GitHub 和 `<主控域名>` |
| 域名 | 已经解析到你这台机器（例如 `<节点名>.<你的域名>` → 你的公网 IP） |

另外请在云厂商控制台的安全组里放行：

- `TCP 80`、`TCP 443`
- `UDP 5080`（SIP）
- `UDP 10000-10039`

> 本机防火墙脚本会自动配置，但云控制台的安全组需要你自己开。

---

### 二、安装（一条命令）

登录服务器后整段粘贴：

```bash
curl -fsSL https://<主控域名>/n/node_install.sh \
  | sudo bash -s -- --enroll https://<主控域名>/v1/node/enroll \
      --token <token> --name <节点名>
```

> token 一次性有效，有效期 1 小时。如果提示 token 无效或过期，在主控上重新生成一个。

---

### 三、它会自动做什么

1. 安装 Asterisk、Python 运行环境
2. 配置防火墙（80 / 443 / 5080 / RTP 端口段）
3. 生成这台机器自己的 SSH 密钥
4. **自动把公钥注册到主控**（你不用复制粘贴任何东西）
5. 生成配置、注册后台服务并启动
6. 装好来电 / 去电流程（拨号计划、来电脚本、提示音）和给主控用的 WSS 转发账号
7. 主控那边**自动**接好这台节点：建 WSS 隧道、配好 App / 网页的连接入口，并把节点加进可选线路
8. 安装「开机自动更新 + 每 10 分钟自动同步」的定时任务（以后拨号计划有更新，也会自动同步）

> 第 7 步要求节点域名（默认是「节点名.主控的上级域名」，例如 `<节点名>.<你的域名>`）**已经解析到这台机器的公网 IP**。
> 安装结尾会提示「主控已自动配好 WSS 通道」；如果提示没配好，按那行原因处理后重跑安装命令。

---

### 四、装完是什么样

最后会看到类似输出：

```
======================================================================
  SimVoice 节点部署完成，已自动注册到主控
======================================================================

节点名     : us3
公网 IP    : x.x.x.x

系统状态
  Asterisk        : active
  node_sync       : active
  自动更新 timer  : active
  开机自动更新    : enabled

不需要做任何事：主控已经把公钥加好，15 秒内节点自动连上，
端点 / 凭据 / 策略全部由主控下发；以后主控改代码，这台机器会自动更新并重启。
======================================================================
```

看到 `已自动注册到主控` 就成功了。

---

### 五、以后

- 你不需要登录服务器，也不用维护
- 主控更新后，这台机器会在 10 分钟内自动同步并重启
- 机器重启后会自动开机启动、并先同步一次最新代码
- 有正在通话时会跳过重启，等通话结束再更新

---

### 六、常见问题

**1. 提示 `token 无效、过期或已使用`**
token 是一次性的。在主控上重新生成一个，然后重跑同一条命令即可（脚本可以重复执行，不会装坏）。

**2. 提示 `需要 Ubuntu 22.04+ 或 Debian 12+`**
系统版本过旧（Ubuntu 低于 22.04 或 Debian 低于 12）。换一台系统新一点的机器。

**3. 下载脚本失败 / 连不上 `<主控域名>`**
检查服务器能不能访问外网：`curl -I https://<主控域名>/`。

**4. 装完 `node_sync` 不是 active**
看 `sudo journalctl -u simvoice-node-sync -n 30 --no-pager` 的输出排查。

**5. 想彻底卸载**
```bash
sudo systemctl disable --now simvoice-node-sync simvoice-update.timer simvoice-boot-update
sudo rm -rf /opt/simvoice /opt/simvoice-src /var/lib/simvoice-voice /etc/simvoice-node
```
然后在主控上把这个节点下线。

---

### 七、请注意

- 这是测试/自用节点，不要放任何敏感数据
- 不要把 `journalctl` 或 `state` 之类命令的完整输出发到公开群里（里面有内部分机信息）
- 全程不需要把服务器 root 密码交给任何人

## 配置说明

`vps/config.example.jsonc` 是唯一配置模板，包含：

- `site`：站点名称、隐私邮箱、线路域名后缀
- `api`：主控域名、SSH、网页根目录、数据库和固件目录
- `nodes`：主控和语音节点
- `boards`：板型与脚本目录的对应关系
- `server_env`：服务器环境变量模板

改完统一运行：

```bash
python3 vps/scripts/configure.py render
python3 vps/scripts/configure.py get api.host   # 读取单个值
```

## 安全须知

- **不要提交** `vps/config.local.jsonc`、`air/*/config.lua`、服务器环境变量文件和 APNs 私钥。
- 给每台设备、每个 SIP 分机使用独立强密码；不要复用示例值。
- Air8000W 的配网热点默认密码是 `12345678`，部署后请尽快修改或只在可信环境使用。
- 对外只暴露必要的 443 / SIP 端口；Asterisk、数据库和管理接口不要直接暴露公网。
- 建议开启 fail2ban、防火墙和自动安全更新；定期轮换设备 token 和 SIP 密码。
- 本项目不处理紧急呼叫。请勿把它当作唯一通信手段。

发现安全问题请用 GitHub 的 **Private vulnerability reporting** 私下报告，不要在公开 issue 里写漏洞细节。只维护默认分支上的最新代码。

## 测试

```bash
# 服务端
cd vps/opt-simvoice && python3 -m unittest discover -p 'test_*.py'

# 桥接程序
cd tools/bridge/src && python3 -m unittest test_bridge

# 板子脚本的电脑端模拟测试（需要 lua5.3）
for f in vps/scripts/lua_tests/test_*.lua; do lua5.3 "$f"; done
```

`vps/scripts/check_all.sh` 是作者本机的全面体检脚本，依赖 SSH 和真实部署；普通开发者可以只跑上面的单元测试。

## 参与贡献

- 代码注释和提交说明用中文；变量名、协议字段用英文。服务端尽量只用 Python 标准库。
- 只改 `air/8000-china`；`air/780-*` 已冻结。
- 不要提交真实域名、IP、设备凭据、Wi‑Fi 密码、手机号、IMEI 或任何密钥。提交前跑一遍上面的测试。
- 一个 Pull Request 只做一件事，写清背景、改动和验证方式。提交即表示同意以 AGPL-3.0 发布。

## 第三方组件

SimVoice 自身代码以 AGPL-3.0 发布。下列组件由第三方提供，遵循各自的许可证。本仓库不包含商业固件和闭源工具。

| 组件 | 位置 | 许可证 / 说明 |
|---|---|---|
| LuatOS | 板子运行环境（不随仓库分发） | MIT。板子脚本依赖其 Lua API 和驱动。 |
| 合宙驱动示例（es8311 / exaudio / exsip 等） | `air/*/` | 基于 LuatOS 官方示例和公开驱动整理，遵循其原始许可证。 |
| JsSIP | `vps/h5/vendor/JsSIP.bundle.js` | MIT。网页版 SIP over WebSocket 客户端。 |
| Google WebRTC | iOS App 通过 Swift Package `stasel/WebRTC` 引入 | BSD-3-Clause。 |
| Asterisk | 服务端单独安装（不随仓库分发） | GPL-2.0。本仓库只提供配置模板。 |
| nginx | 服务端单独安装 | BSD-2-Clause。 |
| ISRG Root X1 证书 | `air/*/server_ca.lua` | ISRG / Let's Encrypt 公开根证书，用于校验主控 HTTPS。 |
| Luatools / luatos-cli | 不随仓库分发 | 合宙官方工具，请从官方渠道获取并遵守其许可。 |

## 许可证

本项目使用 [GNU Affero General Public License v3.0](LICENSE)（AGPL-3.0）。

如果你修改后把它作为网络服务提供给他人使用，AGPL 要求你向使用者提供对应的完整源码。商业使用、二次开发都允许，但必须遵守许可证条款。

