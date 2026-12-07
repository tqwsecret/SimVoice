package main

import (
	"net"
	"strings"
	"testing"
	"time"
)

// 假节点：收到什么回什么，并在回包前面加上它看到的来源地址；收到 REGISTER 时回一段带 SDP 的包（模拟来电 INVITE）。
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
			reply := from.String() + "|" + string(buf[:n])
			if strings.HasPrefix(string(buf[:n]), "INVITE-ME") {
				reply = "INVITE sip:1101@x SIP/2.0\r\n\r\nv=0\r\nm=audio 10007 RTP/AVP 0\r\n"
			}
			node.WriteToUDP([]byte(reply), from)
		}
	}()
	return node
}

func testRouter(entries map[string]mapEntry) *router {
	rt := newRouter()
	rt.resolver = func(host string) (net.IP, error) { return net.IPv4(127, 0, 0, 1).To4(), nil }
	rt.apply(entries)
	return rt
}

func listen(t *testing.T) *net.UDPConn {
	l, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	return l
}

func ask(t *testing.T, c *net.UDPConn, msg string) (string, bool) {
	c.Write([]byte(msg))
	c.SetReadDeadline(time.Now().Add(700 * time.Millisecond))
	buf := make([]byte, 2048)
	n, err := c.Read(buf)
	if err != nil {
		return "", false
	}
	return string(buf[:n]), true
}

func TestSIPRoutedByMapAndSessionsReused(t *testing.T) {
	node := fakeNode(t)
	defer node.Close()
	rt := testRouter(map[string]mapEntry{"1101": {Node: "hk1.example", Route: "hk", Name: "SIM1"}})
	r := &relay{cfg: defaults(), router: rt}
	listener := listen(t)
	defer listener.Close()
	go r.serve(listener, node.LocalAddr().(*net.UDPAddr).Port, time.Minute, true)

	a, _ := net.DialUDP("udp4", nil, listener.LocalAddr().(*net.UDPAddr))
	b, _ := net.DialUDP("udp4", nil, listener.LocalAddr().(*net.UDPAddr))
	stranger, _ := net.DialUDP("udp4", nil, listener.LocalAddr().(*net.UDPAddr))

	if _, ok := ask(t, stranger, "REGISTER sip:9999@x SIP/2.0\r\nFrom: <sip:9999@x>\r\n"); ok {
		t.Fatal("没勾中转（对照表里没有）的板子不该被转发")
	}
	select {
	case <-rt.refresh:
	default:
		t.Fatal("查不到的板子应触发重新拿对照表")
	}
	ra1, ok := ask(t, a, "REGISTER sip:x SIP/2.0\r\nFrom: <sip:1101@x>\r\n")
	if !ok {
		t.Fatal("对照表里的板子应该被转发")
	}
	srcA := strings.SplitN(ra1, "|", 2)[0]
	// 保活（只有 CRLF，没有用户名）沿用这条通道
	ra2, ok := ask(t, a, "\r\n\r\n")
	if !ok || strings.SplitN(ra2, "|", 2)[0] != srcA {
		t.Fatalf("保活应走同一出站端口：%q %q", ra1, ra2)
	}
	rb, ok := ask(t, b, `REGISTER sip:x SIP/2.0`+"\r\n"+`Authorization: Digest username="1101"`+"\r\n")
	if !ok || strings.SplitN(rb, "|", 2)[0] == srcA {
		t.Fatalf("不同来访地址应各用各的出站端口：%q", rb)
	}
	if r.sessions.Load() != 2 || r.dropped.Load() != 1 {
		t.Fatalf("计数不对：sessions=%d dropped=%d", r.sessions.Load(), r.dropped.Load())
	}
	boards := rt.snapshot()
	if len(boards) != 1 || boards[0].Seen == 0 || boards[0].Addr == "" {
		t.Fatalf("应记下板子最近来过：%+v", boards)
	}
}

func TestRTPFollowsSDPFromNode(t *testing.T) {
	node := fakeNode(t)
	defer node.Close()
	rt := testRouter(map[string]mapEntry{"1101": {Node: "hk1.example", Route: "hk", Name: "SIM1"}})
	r := &relay{cfg: defaults(), router: rt}
	sipL, rtpL := listen(t), listen(t)
	defer sipL.Close()
	defer rtpL.Close()
	nodePort := node.LocalAddr().(*net.UDPAddr).Port
	go r.serve(sipL, nodePort, time.Minute, true)
	go r.serve(rtpL, nodePort, time.Minute, false)

	// 新的板子 IP 段里另一个来源：先确认没学到时 RTP 被丢
	other, _ := net.DialUDP("udp4", nil, rtpL.LocalAddr().(*net.UDPAddr))
	rtt := newRouter()
	if rtt.rtpNode(10007, other.LocalAddr().(*net.UDPAddr)) != nil {
		t.Fatal("空路由不该有结果")
	}
	board, _ := net.DialUDP("udp4", nil, sipL.LocalAddr().(*net.UDPAddr))
	if reply, ok := ask(t, board, "INVITE-ME From: <sip:1101@x>\r\n"); !ok || !strings.Contains(reply, "m=audio 10007") {
		t.Fatalf("应收到节点发来的 SDP：%q", reply)
	}
	time.Sleep(50 * time.Millisecond)
	client := &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 1}
	if ip := rt.rtpNode(10007, client); ip == nil || !ip.Equal(net.IPv4(127, 0, 0, 1)) {
		t.Fatalf("应学到 10007 端口归这个节点：%v", ip)
	}
	// 声音端口：同一板子 IP 发来的声音能转出去
	if _, ok := ask(t, other, "rtp-bytes"); !ok {
		t.Fatal("学到的声音应被转发")
	}
}

func TestApplyKeepsSeenAndDropsRemoved(t *testing.T) {
	rt := testRouter(map[string]mapEntry{"1101": {Node: "hk1", Name: "A"}, "1102": {Node: "us2", Name: "B"}})
	rt.sipNode([]byte("REGISTER\r\nFrom: <sip:1101@x>"), &net.UDPAddr{IP: net.IPv4(1, 2, 3, 4), Port: 5})
	rt.apply(map[string]mapEntry{"1101": {Node: "us3", Name: "A"}})
	boards := rt.snapshot()
	if len(boards) != 1 || boards[0].Node != "us3" || boards[0].Seen == 0 {
		t.Fatalf("换节点应保留最近来访记录、去掉取消中转的：%+v", boards)
	}
}

func TestStrangerCannotInjectIntoSession(t *testing.T) {
	node := fakeNode(t)
	defer node.Close()
	rt := testRouter(map[string]mapEntry{"1101": {Node: "hk1", Name: "A"}})
	r := &relay{cfg: defaults(), router: rt}
	listener := listen(t)
	defer listener.Close()
	go r.serve(listener, node.LocalAddr().(*net.UDPAddr).Port, time.Minute, true)
	client, _ := net.DialUDP("udp4", nil, listener.LocalAddr().(*net.UDPAddr))
	reply, ok := ask(t, client, "From: <sip:1101@x>")
	if !ok {
		t.Fatal("没收到回包")
	}
	upstream := strings.SplitN(reply, "|", 2)[0]
	// 陌生人往出站端口发包：connected UDP 应该直接丢掉，客户端收不到。
	stranger := listen(t)
	addr, _ := net.ResolveUDPAddr("udp4", upstream)
	stranger.WriteToUDP([]byte("evil"), addr)
	client.SetReadDeadline(time.Now().Add(500 * time.Millisecond))
	buf := make([]byte, 2048)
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
