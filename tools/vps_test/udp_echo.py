#!/usr/bin/env python3
# UDP 回声：候选 VPS 上临时跑，收到什么原样发回去，用来测大陆到这台机器的 UDP 丢包和延迟。
# 只用标准库。用法：python3 udp_echo.py [端口...]   默认 5090（避开 Asterisk 的 5080 和 RTP 10000-10039）
# 只回应以 XVT1 开头的包（测试程序发的），别的包一律不理，免得被当成反射放大。
# 跑 2 小时自动退出，不会忘了关。
import select, socket, sys, time

ports = [int(p) for p in sys.argv[1:]] or [5090]
socks = []
for port in ports:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", port))
    socks.append(s)
    print("UDP 回声在监听 %d" % port, flush=True)

deadline = time.time() + 2 * 3600
count = 0
while time.time() < deadline:
    ready, _, _ = select.select(socks, [], [], 5)
    for s in ready:
        data, addr = s.recvfrom(2048)
        if data.startswith(b"XVT1") and len(data) <= 400:
            s.sendto(data, addr)
            count += 1
            if count % 1000 == 0:
                print("已回 %d 个包，最近来自 %s" % (count, addr[0]), flush=True)
print("到时间退出，共回 %d 个包" % count, flush=True)
