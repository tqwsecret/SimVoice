"""板子连主控用的出口 IP 属于哪家运营商（离线查，不把 IP 发给任何第三方）。

数据来自 iptoasn.com 的 ip2asn-v4（公开数据，每月更新），转成本机 SQLite 表按区间查：
    python3 ip_isp.py update        # 下载并重建 /var/lib/simvoice/ip2asn.sqlite3（每月 cron 跑一次）
    python3 ip_isp.py lookup 1.2.3.4

只查 IPv4；查不到（库还没建、IPv6、保留地址）就返回 None，不影响其它功能。
"""
import gzip
import ipaddress
import os
import sqlite3
import sys
import tempfile
import urllib.request

DB_PATH = os.environ.get("SIMVOICE_IP2ASN_DB", "/var/lib/simvoice/ip2asn.sqlite3")
SOURCE = "https://iptoasn.com/data/ip2asn-v4.tsv.gz"

# 常见运营商：先按 ASN，认不出再按名字里的关键词。
ASN_NAMES = {
    4809: ("中国电信 CN2", "China Telecom CN2"),
    58453: ("中国移动国际 CMI", "China Mobile International"),
    9231: ("中国移动香港", "China Mobile Hong Kong"),
    9929: ("中国联通 A 网", "China Unicom (CUII)"),
    10099: ("中国联通国际", "China Unicom Global"),
    812: ("Rogers", "Rogers"), 577: ("Bell", "Bell"), 852: ("Telus", "Telus"),
    6327: ("Shaw", "Shaw"), 5769: ("Videotron", "Videotron"),
}
KEYWORDS = (
    (("CHINAMOBILE", "CMNET", "CHINA MOBILE", "CMCC"), ("中国移动", "China Mobile")),
    (("CHINA169", "UNICOM", "CNCGROUP"), ("中国联通", "China Unicom")),
    (("CHINANET", "CHINATELECOM", "CHINA TELECOM"), ("中国电信", "China Telecom")),
    (("CHINA BROADNET", "CBNET", "CNBN"), ("中国广电", "China Broadnet")),
    (("CERNET",), ("教育网", "CERNET")),
)


def friendly(asn, name):
    """(中文名, 英文名)。认不出的就用数据库里的原名。"""
    if asn in ASN_NAMES:
        return ASN_NAMES[asn]
    upper = (name or "").upper()
    for words, names in KEYWORDS:
        if any(word in upper for word in words):
            return names
    raw = (name or "").strip() or ("AS%d" % asn if asn else "")
    return raw, raw


def lookup(ip, db_path=None):
    """返回 dict(asn, cc, name, isp_zh, isp_en)；查不到返回 None。"""
    try:
        address = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return None
    if address.version != 4 or not address.is_global:
        return None
    path = db_path or DB_PATH
    if not os.path.exists(path):
        return None
    value = int(address)
    try:
        db = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=2)
        try:
            row = db.execute("SELECT start, stop, asn, cc, name FROM r WHERE start<=? ORDER BY start DESC LIMIT 1",
                             (value,)).fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return None
    if not row or value > row[1] or not row[2]:
        return None
    zh, en = friendly(row[2], row[4])
    return dict(asn=row[2], cc=row[3] or None, name=row[4] or "", isp_zh=zh, isp_en=en)


def build(tsv_gz, db_path, min_rows=100000):
    """把 ip2asn-v4.tsv.gz 转成 SQLite（先写临时文件，成功后原子替换）。返回行数。"""
    folder = os.path.dirname(db_path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".ip2asn-", suffix=".sqlite3", dir=folder)
    os.close(fd)
    count = 0
    try:
        db = sqlite3.connect(tmp)
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("CREATE TABLE r (start INTEGER PRIMARY KEY, stop INTEGER NOT NULL, asn INTEGER NOT NULL,"
                   " cc TEXT, name TEXT) WITHOUT ROWID")
        rows = []
        with gzip.open(tsv_gz, "rt", encoding="utf-8", errors="replace") as source:
            for line in source:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 5:
                    continue
                try:
                    start, stop, asn = int(ipaddress.IPv4Address(parts[0])), int(ipaddress.IPv4Address(parts[1])), int(parts[2])
                except ValueError:
                    continue
                if asn == 0:
                    continue
                rows.append((start, stop, asn, parts[3][:2], parts[4][:120]))
                if len(rows) >= 20000:
                    db.executemany("INSERT OR REPLACE INTO r VALUES (?,?,?,?,?)", rows)
                    count += len(rows)
                    rows = []
        if rows:
            db.executemany("INSERT OR REPLACE INTO r VALUES (?,?,?,?,?)", rows)
            count += len(rows)
        db.commit()
        db.close()
        if count < min_rows:
            raise RuntimeError("数据太少（%d 行），不替换旧库" % count)
        os.chmod(tmp, 0o644)
        os.replace(tmp, db_path)
        return count
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def update(db_path=None):
    path = db_path or DB_PATH
    with tempfile.TemporaryDirectory() as folder:
        target = os.path.join(folder, "ip2asn-v4.tsv.gz")
        request = urllib.request.Request(SOURCE, headers={"User-Agent": "ip2asn-updater"})
        with urllib.request.urlopen(request, timeout=120) as response, open(target, "wb") as output:
            while True:
                chunk = response.read(1 << 16)
                if not chunk:
                    break
                output.write(chunk)
        return build(target, path)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "update":
        print("ip2asn rows", update())
    elif len(sys.argv) == 3 and sys.argv[1] == "lookup":
        print(lookup(sys.argv[2]))
    else:
        raise SystemExit(__doc__)
