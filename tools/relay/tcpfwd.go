package main

// 板子控制通道（TCP）：板子 ──TLS──▶ 北京 13801 ──原样──▶ 主控 18443。
//
// 只做 TCP 透传：TLS 是板子和主控端到端的（板子按 IP 连、不带 SNI，主控 18443 用私有 CA 证书，见
// vps/nginx 的 simvoice-relay.conf），北京看不到也不改内容。以前靠 Windows 上手工配的 netsh portproxy，
// 主控换 IP 就得有人登上去改；现在做进本程序：每来一条新连接都重新解析主控域名，主控换 IP 不用改任何东西。
// 启动时会删掉旧的 portproxy 同端口规则（它会占着端口），并放行防火墙（见 platform_windows.go）。

import (
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type tcpForward struct {
	port    int
	target  func() string // 每条新连接调用一次：「域名:端口」
	resolve func(string) (net.IP, error)
	active  atomic.Int64
	total   atomic.Int64
	mu      sync.Mutex
	lastErr string
	lastIP  string
	ready   bool
}

// 主控控制通道的目标：relay.json 的 tcp_target，没填就是 master 的域名 + 端口（默认 user.simvoice.top:18443）。
func tcpTarget(cfg config) string {
	if cfg.TCPTarget != "" {
		return cfg.TCPTarget
	}
	u, err := url.Parse(cfg.Master)
	if err != nil || u.Hostname() == "" {
		return ""
	}
	port := u.Port()
	if port == "" {
		port = "443"
	}
	return net.JoinHostPort(u.Hostname(), port)
}

func (f *tcpForward) state() (ready bool, active, total int64, target, ip, lastErr string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.ready, f.active.Load(), f.total.Load(), f.target(), f.lastIP, f.lastErr
}

func (f *tcpForward) fail(format string, args ...any) {
	msg := fmt.Sprintf(format, args...)
	f.mu.Lock()
	changed := f.lastErr != msg
	f.lastErr = msg
	f.mu.Unlock()
	if changed {
		log.Print(msg)
	}
}

// 解析目标并连上；每次都重新解析（系统 DNS 不通时问公共 DNS，见 lookupIPv4）。
func (f *tcpForward) dial() (net.Conn, error) {
	target := f.target()
	host, port, err := net.SplitHostPort(target)
	if err != nil {
		return nil, fmt.Errorf("主控控制通道地址不对：%q", target)
	}
	ip, err := f.resolve(host)
	if err != nil {
		return nil, fmt.Errorf("解析不了主控 %s：%v", host, err)
	}
	if cloudflareIP(ip) {
		return nil, fmt.Errorf("主控 %s 解析到 Cloudflare（%s，橙云）：控制通道要直连，请把这个域名改成灰云", host, ip)
	}
	f.mu.Lock()
	if f.lastIP != ip.String() {
		if f.lastIP != "" {
			log.Printf("主控 %s 的 IP 变了：%s → %s（新连接自动走新 IP）", host, f.lastIP, ip)
		}
		f.lastIP = ip.String()
	}
	f.mu.Unlock()
	conn, err := net.DialTimeout("tcp4", net.JoinHostPort(ip.String(), port), 10*time.Second)
	if err != nil {
		return nil, fmt.Errorf("连不上主控 %s（%s:%s）：%v", host, ip, port, err)
	}
	return conn, nil
}

// 两个方向各拷一份；一边读完就半关另一边的写，两边都结束才算这条连接结束。
func pipe(a, b net.Conn) {
	var wg sync.WaitGroup
	copyHalf := func(dst, src net.Conn) {
		defer wg.Done()
		_, _ = io.Copy(dst, src)
		if c, ok := dst.(*net.TCPConn); ok {
			_ = c.CloseWrite()
		} else {
			_ = dst.Close()
		}
	}
	wg.Add(2)
	go copyHalf(a, b)
	go copyHalf(b, a)
	wg.Wait()
	a.Close()
	b.Close()
}

func (f *tcpForward) handle(client net.Conn) {
	f.active.Add(1)
	f.total.Add(1)
	defer f.active.Add(-1)
	setKeepAlive(client)
	upstream, err := f.dial()
	if err != nil {
		f.fail("板子控制通道：%v", err)
		client.Close()
		return
	}
	f.mu.Lock()
	recovered := f.lastErr != ""
	f.lastErr = ""
	f.mu.Unlock()
	if recovered {
		log.Printf("板子控制通道：已恢复，转给 %s（%s）", f.target(), upstream.RemoteAddr())
	}
	setKeepAlive(upstream)
	pipe(client, upstream)
}

func setKeepAlive(c net.Conn) {
	if t, ok := c.(*net.TCPConn); ok {
		_ = t.SetKeepAlive(true)
		_ = t.SetKeepAlivePeriod(30 * time.Second)
	}
}

// 一直监听；端口被占（旧的 portproxy 刚删、还没放开）就每 5 秒重试。
func (f *tcpForward) serve(listen func() (net.Listener, error)) {
	for {
		ln, err := listen()
		if err != nil {
			f.fail("板子控制通道：TCP %d 打不开（%v），5 秒后重试", f.port, err)
			time.Sleep(5 * time.Second)
			continue
		}
		f.mu.Lock()
		f.ready, f.lastErr = true, ""
		f.mu.Unlock()
		log.Printf("板子控制通道：TCP %d → %s（每条新连接重新解析主控域名）", f.port, f.target())
		for {
			conn, err := ln.Accept()
			if err != nil {
				if errors.Is(err, net.ErrClosed) {
					return
				}
				time.Sleep(100 * time.Millisecond)
				continue
			}
			go f.handle(conn)
		}
	}
}

// 打开控制通道转发；cfg.TCPPort = 0 表示不转。
func startTCPForward(cfg config) *tcpForward {
	f := &tcpForward{port: cfg.TCPPort, resolve: lookupIPv4}
	target := tcpTarget(cfg)
	f.target = func() string { return target }
	if cfg.TCPPort <= 0 || target == "" {
		return f
	}
	for _, note := range prepareTCPPort(cfg.TCPPort) {
		log.Print(note)
	}
	go f.serve(func() (net.Listener, error) {
		return net.Listen("tcp4", ":"+strconv.Itoa(cfg.TCPPort))
	})
	return f
}

// netsh interface portproxy show 的输出里，监听这个端口的规则的监听地址。表头随系统语言变，只认数据行：
// 「监听地址 监听端口 连接地址 连接端口」四列。
func portproxyListenAddrs(output string, port int) []string {
	var addrs []string
	want := strconv.Itoa(port)
	for _, line := range strings.Split(output, "\n") {
		f := strings.Fields(line)
		if len(f) == 4 && f[1] == want {
			addrs = append(addrs, f[0])
		}
	}
	return addrs
}

// ---------------------------------------------------------------- Cloudflare（橙云）地址

// https://www.cloudflare.com/ips-v4 ：解析到这些说明域名开了 Cloudflare 代理。经它访问主控时，主控看到的
// 来访 IP 是 Cloudflare 的（2026-12-07 主控把中转机记成了 104.22.49.42，节点让板子把声音发给了 Cloudflare）。
var cloudflareNets = func() []*net.IPNet {
	var out []*net.IPNet
	for _, s := range []string{"173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
		"141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22",
		"198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22"} {
		_, n, _ := net.ParseCIDR(s)
		out = append(out, n)
	}
	return out
}()

func cloudflareIP(ip net.IP) bool {
	for _, n := range cloudflareNets {
		if n.Contains(ip) {
			return true
		}
	}
	return false
}
