package main

import (
	"net"
	"testing"
	"time"
)

// 假节点：收到什么回什么，并在回包前面加上它看到的来源地址。
func fakeNode(t *testing.T) *net.UDPConn {
	node, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		buf := make([]byte, 2048)
		for {
			n, from, err := node.ReadFromUDP(buf)
			if err != nil {
				return
			}
			node.WriteToUDP(append([]byte(from.String()+"|"), buf[:n]...), from)
		}
	}()
	return node
}

func TestRelayRoundTripAndSessions(t *testing.T) {
	node := fakeNode(t)
	defer node.Close()
	r := &relay{cfg: defaults(), target: &targetIP{}}
	r.target.resolve("127.0.0.1")
	listener, _ := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	defer listener.Close()
	go r.serve(listener, node.LocalAddr().(*net.UDPAddr).Port, time.Minute)

	ask := func(c *net.UDPConn, msg string) string {
		c.Write([]byte(msg))
		c.SetReadDeadline(time.Now().Add(2 * time.Second))
		buf := make([]byte, 2048)
		n, from, err := c.ReadFromUDP(buf)
		if err != nil {
			t.Fatalf("没收到回包：%v", err)
		}
		if from.String() != listener.LocalAddr().String() {
			t.Fatalf("回包来源应是中转监听端口，实际 %s", from)
		}
		return string(buf[:n])
	}
	a, _ := net.DialUDP("udp4", nil, listener.LocalAddr().(*net.UDPAddr))
	b, _ := net.DialUDP("udp4", nil, listener.LocalAddr().(*net.UDPAddr))
	ra1, ra2, rb := ask(a, "hello"), ask(a, "again"), ask(b, "other")
	srcA, srcB := ra1[:len(ra1)-len("|hello")], rb[:len(rb)-len("|other")]
	if ra2 != srcA+"|again" {
		t.Fatalf("同一来访地址应复用同一出站端口：%q %q", ra1, ra2)
	}
	if srcA == srcB {
		t.Fatalf("不同来访地址应各用各的出站端口：%s", srcA)
	}
	if r.sessions.Load() != 2 || r.in.Load() != 3 || r.out.Load() != 3 {
		t.Fatalf("计数不对：sessions=%d in=%d out=%d", r.sessions.Load(), r.in.Load(), r.out.Load())
	}
}

func TestStrangerCannotInjectIntoSession(t *testing.T) {
	node := fakeNode(t)
	defer node.Close()
	r := &relay{cfg: defaults(), target: &targetIP{}}
	r.target.resolve("127.0.0.1")
	listener, _ := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	defer listener.Close()
	go r.serve(listener, node.LocalAddr().(*net.UDPAddr).Port, time.Minute)
	client, _ := net.DialUDP("udp4", nil, listener.LocalAddr().(*net.UDPAddr))
	client.Write([]byte("hi"))
	client.SetReadDeadline(time.Now().Add(2 * time.Second))
	buf := make([]byte, 2048)
	n, _ := client.Read(buf)
	upstream := string(buf[:n])[:len(string(buf[:n]))-len("|hi")]
	// 陌生人往出站端口发包：connected UDP 应该直接丢掉，客户端收不到。
	stranger, _ := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	addr, _ := net.ResolveUDPAddr("udp4", upstream)
	stranger.WriteToUDP([]byte("evil"), addr)
	client.SetReadDeadline(time.Now().Add(500 * time.Millisecond))
	if n, err := client.Read(buf); err == nil {
		t.Fatalf("陌生人的包被转给了板子：%q", buf[:n])
	}
}

func TestSessionLimit(t *testing.T) {
	r := &relay{cfg: config{MaxSessions: 1}}
	if !r.acquire() || r.acquire() {
		t.Fatal("上限 1 时第二个来访地址应被拒")
	}
	r.release()
	if !r.acquire() {
		t.Fatal("释放后应能再接")
	}
}
