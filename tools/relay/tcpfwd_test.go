package main

import (
	"bufio"
	"fmt"
	"net"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// 假主控：回一行「我是谁 + 收到什么」。
func fakeMaster(t *testing.T, name string) (int, func()) {
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func(c net.Conn) {
				defer c.Close()
				line, _ := bufio.NewReader(c).ReadString('\n')
				fmt.Fprintf(c, "%s:%s", name, line)
			}(c)
		}
	}()
	return ln.Addr().(*net.TCPAddr).Port, func() { ln.Close() }
}

func roundTrip(t *testing.T, port int, msg string) string {
	c, err := net.DialTimeout("tcp4", fmt.Sprintf("127.0.0.1:%d", port), 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	c.SetDeadline(time.Now().Add(3 * time.Second))
	fmt.Fprintf(c, "%s\n", msg)
	reply, _ := bufio.NewReader(c).ReadString('\n')
	return reply
}

func TestTCPForwardResolvesEveryConnection(t *testing.T) {
	portA, stopA := fakeMaster(t, "A")
	defer stopA()
	portB, stopB := fakeMaster(t, "B")
	defer stopB()
	// 两台「主控」都在 127.0.0.1，用端口区分：解析结果换了，目标也跟着换。
	var target atomic.Value
	target.Store(fmt.Sprintf("master.example:%d", portA))
	resolved := atomic.Int64{}
	f := &tcpForward{port: 0, resolve: func(host string) (net.IP, error) {
		resolved.Add(1)
		if host != "master.example" {
			return nil, fmt.Errorf("不认识 %s", host)
		}
		return net.IPv4(127, 0, 0, 1), nil
	}}
	f.target = func() string { return target.Load().(string) }
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	go f.serve(func() (net.Listener, error) { return ln, nil })
	port := ln.Addr().(*net.TCPAddr).Port

	if got := roundTrip(t, port, "hello"); got != "A:hello\n" {
		t.Fatalf("第一条连接应到 A：%q", got)
	}
	target.Store(fmt.Sprintf("master.example:%d", portB)) // 主控换了地址
	if got := roundTrip(t, port, "again"); got != "B:again\n" {
		t.Fatalf("新连接应到 B：%q", got)
	}
	if resolved.Load() != 2 {
		t.Fatalf("每条新连接都要重新解析，实际解析 %d 次", resolved.Load())
	}
	ready, _, total, _, ip, lastErr := f.state()
	if !ready || total != 2 || ip != "127.0.0.1" || lastErr != "" {
		t.Fatalf("状态不对：ready=%v total=%d ip=%s err=%q", ready, total, ip, lastErr)
	}
}

func TestTCPForwardRefusesCloudflare(t *testing.T) {
	f := &tcpForward{resolve: func(string) (net.IP, error) { return net.ParseIP("104.22.49.42"), nil }}
	f.target = func() string { return "user.example:18443" }
	if _, err := f.dial(); err == nil || !strings.Contains(err.Error(), "Cloudflare") {
		t.Fatalf("解析到 Cloudflare 应拒绝：%v", err)
	}
}

func TestTCPTargetFromMaster(t *testing.T) {
	if got := tcpTarget(defaults()); got != "user.simvoice.top:18443" {
		t.Fatalf("默认目标不对：%s", got)
	}
	if got := tcpTarget(config{Master: "https://m.example", TCPTarget: ""}); got != "m.example:443" {
		t.Fatalf("没写端口应为 443：%s", got)
	}
	if got := tcpTarget(config{Master: "https://m.example:18443", TCPTarget: "x.example:1"}); got != "x.example:1" {
		t.Fatalf("tcp_target 优先：%s", got)
	}
	if defaults().TCPPort != 13801 {
		t.Fatal("默认控制通道端口应为 13801")
	}
}

func TestPortproxyParse(t *testing.T) {
	out := "\r\n侦听 ipv4:                 连接到 ipv4:\r\n\r\n地址            端口        地址            端口\r\n" +
		"--------------- ----------  --------------- ----------\r\n" +
		"0.0.0.0         13801       107.174.139.235 18443\r\n" +
		"123.57.95.219   13801       172.245.61.203  18443\r\n" +
		"0.0.0.0         3389        10.0.0.2        3389\r\n"
	got := portproxyListenAddrs(out, 13801)
	if strings.Join(got, ",") != "0.0.0.0,123.57.95.219" {
		t.Fatalf("解析 portproxy 不对：%v", got)
	}
	if len(portproxyListenAddrs("", 13801)) != 0 {
		t.Fatal("空输出不该有规则")
	}
}

func TestDirectServerAvoidsCloudflare(t *testing.T) {
	ips := map[string]string{"simvoice.top": "104.22.49.42", "user.simvoice.top": "107.174.139.235",
		"cf.example": "172.69.22.20", "own.example": "203.0.113.9"}
	resolve := func(h string) (net.IP, error) {
		if ip, ok := ips[h]; ok {
			return net.ParseIP(ip), nil
		}
		return nil, fmt.Errorf("no such host")
	}
	cfg := defaults()
	if got := directServer("https://simvoice.top", cfg, "", resolve); got != "https://user.simvoice.top" {
		t.Fatalf("橙云应改走直连地址：%s", got)
	}
	if got := directServer("https://user.simvoice.top", cfg, "", resolve); got != "https://user.simvoice.top" {
		t.Fatalf("灰云不动：%s", got)
	}
	if got := directServer("https://own.example", cfg, "", resolve); got != "https://own.example" {
		t.Fatalf("自己的直连服务器不动：%s", got)
	}
	cfg.Master = "https://cf.example:18443"
	if got := directServer("https://cf.example", cfg, "user.simvoice.top", resolve); got != "https://user.simvoice.top" {
		t.Fatalf("relay.json 的 master 也是橙云时，用主控给的 master：%s", got)
	}
	if got := directServer("https://cf.example", cfg, "", resolve); got != "https://cf.example" {
		t.Fatalf("找不到直连地址就照旧：%s", got)
	}
}
