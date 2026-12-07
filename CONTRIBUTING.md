# 参与贡献

感谢你愿意改进 SimVoice。提交代码前请先确认以下事项。

## 开发约定

- 代码注释和提交说明优先使用中文；变量名、协议字段保持英文。
- 板子脚本 `air/` 下四个文件夹除 `config.lua` 外应保持一致；改一处后同步另外三处。
- 服务端尽量只使用 Python 标准库，避免引入不必要的依赖。
- iOS 工程改动前先退出 Xcode，避免 `project.pbxproj` 冲突。
- 不要提交真实域名、IP、设备凭据、Wi‑Fi 密码、手机号、IMEI 或个人信息。

## 提交前检查

```bash
# 服务端
cd vps/opt-simvoice && python3 -m unittest discover -p 'test_*.py'

# 桥接程序
cd tools/bridge/src && python3 -m unittest test_bridge

# 板子脚本（需要 lua5.3）
for f in tools/tests/test_*.lua; do lua5.3 "$f"; done
```

同时确认：

- `git status` 里没有 `config/config.local.jsonc`、`air/*/config.lua`、`build/`、`Backups/`、`doc/private/`。
- 新增文件里没有密钥、token、私钥或真实基础设施地址。
- 改动涉及协议时，同步更新板子、服务端和客户端。

## 提交 Pull Request

1. 从默认分支开一个功能分支。
2. 一个 PR 只做一件事，说明背景、改动和验证方式。
3. 如果改动会影响已有部署，请在描述里写清升级步骤和兼容性。

## 许可证

提交代码即表示你同意以 AGPL-3.0 许可证发布你的贡献。
