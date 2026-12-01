# 第三方组件与许可说明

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

如果你重新分发本项目或修改版本，请保留本文件以及各第三方组件自带的版权和许可声明。
