"""站点配置：域名、节点、邮箱等都从 site_config.json 读取。

文件由 tools/configure.py render 生成，部署到本模块同一目录。
没有文件时用 example.test 默认值，只供测试；服务启动会调用 require_configured 拦下。
"""
import json
import os
from pathlib import Path

DEFAULTS = dict(
    api_host="voip.example.test",
    voice_routes={"us1": "voip.example.test", "us2": "node2.example.test"},
    web_servers=[dict(host="voip.example.test", ws_path="/ws"),
                 dict(host="node2.example.test", ws_path="/ws-us2")],
    retired_voice_hosts=["retired.example.test", "198.51.100.30"],
    privacy_email="privacy@example.test",
    apns_topic="org.example.simvoice",
    node_sync_ssh="xdnode@voip.example.test",
    nginx_extension_conf="www/server/panel/vhost/nginx/extension/example.test/simvoice-api.conf",
    sip_port=5080,
    stun_port=3478,
)
PATH = Path(os.environ.get("SIMVOICE_SITE_CONFIG") or Path(__file__).with_name("site_config.json"))
CONFIGURED = PATH.is_file()
SITE = dict(DEFAULTS)
if CONFIGURED:
    _loaded = json.loads(PATH.read_text(encoding="utf-8"))
    SITE.update(_loaded)
    # 旧版 site_config.json 没有 api_host，主控域名就是第一个网页节点
    if "api_host" not in _loaded:
        SITE["api_host"] = SITE["web_servers"][0]["host"]


def require_configured():
    if not CONFIGURED:
        raise SystemExit("缺少站点配置 %s，请先运行 tools/configure.py render 并部署" % PATH)
