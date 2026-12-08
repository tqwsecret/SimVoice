package main

// 转发核心（和界面无关，Mac 上也能编译测试）。
//
// 板子（勾了「经阿里云中转」）──UDP──▶ 北京 5080 / 10000-10039 ──▶ 板子自己选的节点（同端口）──▶ 主控 US1
//
// 往哪个节点转，按主控给的对照表（SIP 用户名 → 节点）决定，北京自己不做选择：
//   - 信令（5080）：按包里的 SIP 用户名（Authorization/From/To/Contact）查对照表；同一来访地址复用同一条通道，
//     板子换了节点就换通道。
//   - 声音（10000-10039）：节点经北京发给板子的 SIP 里带着 SDP（m=audio 端口），记下「端口 + 板子 IP → 节点」；
//     板子发来的声音按它转。查不到时按「板子 IP → 最近注册的节点」兜底。
// 每个来访地址各开一个出站端口（connected UDP），只收对应节点的包；闲置超时回收。北京不改包内容。

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"regexp"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
)

type config struct {
	Master      string `json:"master"`    // 主控中转入口（拿对照表）：https://域名:18443（私有 CA 证书）
	SIPPort     int    `json:"sip_port"`  // 北京和节点的 SIP 端口（相同）
	RTPStart    int    `json:"rtp_start"` // 声音端口段（北京和节点相同，和节点 rtp.conf 一致）
	RTPEnd      int    `json:"rtp_end"`
	SIPIdleSec  int    `json:"sip_idle_sec"` // 板子每 25 秒发一次保活，闲置超过这么久才回收
	RTPIdleSec  int    `json:"rtp_idle_sec"`
	MaxSessions int    `json:"max_sessions"` // 防滥用：同时转发的来访地址上限
	TCPPort     int    `json:"tcp_port"`     // 板子控制通道（TCP 透传到主控 18443，见 tcpfwd.go）；0 = 不转
	TCPTarget   string `json:"tcp_target"`   // 控制通道目标「域名:端口」；空 = master 的域名和端口
}

func defaults() config {
	return config{Master: "https://user.simvoice.top:18443",
		SIPPort: 5080, RTPStart: 10000, RTPEnd: 10039, SIPIdleSec: 600, RTPIdleSec: 120, MaxSessions: 2000, TCPPort: 13801}
}

// ---------------------------------------------------------------- 域名解析（系统 DNS 不通时问公共 DNS）

func lookupIPv4(host string) (net.IP, error) {
	if ip := net.ParseIP(host); ip != nil && ip.To4() != nil {
		return ip.To4(), nil
	}
	ips, err := net.LookupIP(host)
	if err != nil || len(ips) == 0 {
		for _, server := range []string{"223.5.5.5:53", "119.29.29.29:53", "8.8.8.8:53"} {
			resolver := &net.Resolver{PreferGo: true, Dial: func(ctx context.Context, network, _ string) (net.Conn, error) {
				return (&net.Dialer{Timeout: 3 * time.Second}).DialContext(ctx, "udp", server)
			}}
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			addrs, lookupErr := resolver.LookupIPAddr(ctx, host)
			cancel()
			if lookupErr == nil {
				ips, err = nil, nil
				for _, a := range addrs {
					ips = append(ips, a.IP)
				}
				break
			}
		}
		if err != nil {
			return nil, err
		}
	}
	for _, ip := range ips {
		if v4 := ip.To4(); v4 != nil {
			return v4, nil
		}
	}
	return nil, fmt.Errorf("%s 没有 IPv4 地址", host)
}

// ---------------------------------------------------------------- 路由：对照表 + 学到的映射

type board struct {
	Endpoint string `json:"endpoint"`
	Name     string `json:"name"`
	Route    string `json:"route"`
	Node     string `json:"node"`
	NodeIP   string `json:"node_ip"`
	Seen     int64  `json:"seen"` // 最近一次收到它的 SIP（Unix 秒），0 = 还没来
	Addr     string `json:"addr"` // 它的来访地址
}

type learned struct {
	node net.IP
	at   time.Time
}

type router struct {
	mu       sync.Mutex
	boards   map[string]*board // SIP 用户名 → 板子
	nodeIPs  map[string]net.IP // 节点域名 → IP
	byIP     map[string]learned
	byRTP    map[string]learned // "端口|板子IP" → 节点
	refresh  chan struct{}
	resolver func(string) (net.IP, error)
}

func newRouter() *router {
	return &router{boards: map[string]*board{}, nodeIPs: map[string]net.IP{}, byIP: map[string]learned{},
		byRTP: map[string]learned{}, refresh: make(chan struct{}, 1), resolver: lookupIPv4}
}

type mapEntry struct {
	Node  string `json:"node"`
	Route string `json:"route"`
	Name  string `json:"name"`
}

// 换上主控给的新对照表；解析节点域名（失败沿用上次的 IP）。
func (r *router) apply(entries map[string]mapEntry) {
	ips := map[string]net.IP{}
	for _, e := range entries {
		if _, ok := ips[e.Node]; ok {
			continue
		}
		ip, err := r.resolver(e.Node)
		if err != nil {
			r.mu.Lock()
			ip = r.nodeIPs[e.Node]
			r.mu.Unlock()
			if ip == nil {
				log.Printf("解析不了节点 %s：%v", e.Node, err)
				continue
			}
		}
		ips[e.Node] = ip
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	next := map[string]*board{}
	for user, e := range entries {
		ip := ips[e.Node]
		if ip == nil {
			continue
		}
		b := &board{Endpoint: user, Name: e.Name, Route: e.Route, Node: e.Node, NodeIP: ip.String()}
		if old := r.boards[user]; old != nil {
			b.Seen, b.Addr = old.Seen, old.Addr
			if old.Node != e.Node {
				log.Printf("%s（%s）改走节点 %s", e.Name, user, e.Node)
			}
		} else {
			log.Printf("%s（%s）经北京中转 → 节点 %s", e.Name, user, e.Node)
		}
		next[user] = b
	}
	for user, old := range r.boards {
		if next[user] == nil {
			log.Printf("%s（%s）不再经北京中转", old.Name, user)
		}
	}
	r.boards, r.nodeIPs = next, ips
}

func (r *router) wantRefresh() {
	select {
	case r.refresh <- struct{}{}:
	default:
	}
}

var (
	reSIPUser  = regexp.MustCompile(`(?i)sips?:([0-9A-Za-z_.\-+]{1,32})@`)
	reAuthUser = regexp.MustCompile(`(?i)username="([^"]{1,32})"`)
	reAudio    = regexp.MustCompile(`(?m)^m=audio ([0-9]{1,5}) `)
)

// SIP 包里出现的用户名（按出现顺序），查对照表命中第一个。
func (r *router) sipNode(packet []byte, client *net.UDPAddr) (net.IP, *board) {
	var users []string
	for _, m := range reAuthUser.FindAllSubmatch(packet, -1) {
		users = append(users, string(m[1]))
	}
	for _, m := range reSIPUser.FindAllSubmatch(packet, -1) {
		users = append(users, string(m[1]))
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	for _, u := range users {
		if b := r.boards[u]; b != nil {
			ip := net.ParseIP(b.NodeIP).To4()
			b.Seen, b.Addr = time.Now().Unix(), client.String()
			r.byIP[client.IP.String()] = learned{ip, time.Now()}
			return ip, b
		}
	}
	return nil, nil
}

// 节点发给板子的 SIP：带 SDP 时记下声音端口归哪个节点。
func (r *router) learnSDP(packet []byte, node net.IP, client *net.UDPAddr) {
	if !bytes.Contains(packet, []byte("m=audio ")) {
		return
	}
	for _, m := range reAudio.FindAllSubmatch(packet, -1) {
		port, _ := strconv.Atoi(string(m[1]))
		r.mu.Lock()
		r.byRTP[fmt.Sprintf("%d|%s", port, client.IP)] = learned{node, time.Now()}
		r.mu.Unlock()
	}
}

func (r *router) rtpNode(port int, client *net.UDPAddr) net.IP {
	r.mu.Lock()
	defer r.mu.Unlock()
	if l, ok := r.byRTP[fmt.Sprintf("%d|%s", port, client.IP)]; ok {
		return l.node
	}
	if l, ok := r.byIP[client.IP.String()]; ok {
		return l.node
	}
	return nil
}

// 清掉 2 小时没更新的学习记录。
func (r *router) prune() {
	r.mu.Lock()
	defer r.mu.Unlock()
	for k, l := range r.byRTP {
		if time.Since(l.at) > 2*time.Hour {
			delete(r.byRTP, k)
		}
	}
	for k, l := range r.byIP {
		if time.Since(l.at) > 2*time.Hour {
			delete(r.byIP, k)
		}
	}
}

func (r *router) snapshot() []board {
	r.mu.Lock()
	defer r.mu.Unlock()
	out := make([]board, 0, len(r.boards))
	for _, b := range r.boards {
		out = append(out, *b)
	}
	return out
}

// ---------------------------------------------------------------- 转发

type session struct {
	up       *net.UDPConn
	node     string
	lastSeen atomic.Int64
}

type relay struct {
	cfg      config
	router   *router
	in, out  atomic.Int64 // 累计包数：板子→节点、节点→板子
	dropped  atomic.Int64 // 查不到节点（没勾中转、对照表还没到）丢掉的包
	sessions atomic.Int64
	failed   []int // 打不开的端口
	mu       sync.Mutex
}

func (r *relay) acquire() bool {
	if r.sessions.Add(1) > int64(r.cfg.MaxSessions) {
		r.sessions.Add(-1)
		return false
	}
	return true
}

func (r *relay) release() { r.sessions.Add(-1) }

// 一个监听端口：收来访包 → 定节点 → 按来访地址找（或新建）出站端口 → 发往节点同一端口。
// targetPort 一般等于监听端口；测试时可以不同。
func (r *relay) serve(listener *net.UDPConn, targetPort int, idle time.Duration, sip bool) error {
	port := listener.LocalAddr().(*net.UDPAddr).Port
	sessions := map[string]*session{}
	var mu sync.Mutex
	drop := func(key string) {
		if s := sessions[key]; s != nil {
			s.up.Close()
			delete(sessions, key)
			r.release()
		}
	}
	go func() {
		for range time.Tick(15 * time.Second) {
			now := time.Now().UnixNano()
			mu.Lock()
			for key, s := range sessions {
				if time.Duration(now-s.lastSeen.Load()) > idle {
					drop(key)
				}
			}
			mu.Unlock()
		}
	}()
	buf := make([]byte, 65535)
	for {
		n, client, err := listener.ReadFromUDP(buf)
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return err
			}
			// Windows 上之前发出的包被对方 ICMP 拒收时，下一次读会报 WSAECONNRESET：忽略，接着收。
			continue
		}
		packet := buf[:n]
		key := client.String()
		var dst net.IP
		if sip {
			dst, _ = r.router.sipNode(packet, client)
		} else {
			dst = r.router.rtpNode(port, client)
		}
		mu.Lock()
		s := sessions[key]
		if dst == nil && s != nil {
			dst = net.ParseIP(s.node).To4() // SIP 保活 / 无用户名的回应：沿用这条通道
		}
		if dst == nil {
			mu.Unlock()
			r.dropped.Add(1)
			if sip {
				r.router.wantRefresh() // 可能刚勾上中转，对照表还没到
			}
			continue
		}
		if s != nil && s.node != dst.String() {
			drop(key) // 板子换了节点
			s = nil
		}
		if s == nil {
			if !r.acquire() {
				mu.Unlock()
				r.dropped.Add(1)
				continue
			}
			up, err := net.DialUDP("udp4", nil, &net.UDPAddr{IP: dst, Port: targetPort})
			if err != nil {
				mu.Unlock()
				r.release()
				log.Printf("连不上节点 %s:%d：%v", dst, targetPort, err)
				continue
			}
			s = &session{up: up, node: dst.String()}
			sessions[key] = s
			go r.back(listener, s, client, dst, sip)
		}
		s.lastSeen.Store(time.Now().UnixNano())
		mu.Unlock()
		if _, err := s.up.Write(packet); err == nil {
			r.in.Add(1)
		}
	}
}

// 节点回的包：从对应的出站端口收，经监听端口送回来访地址（板子看到的回包来源和它发往的地址一致）。
func (r *relay) back(listener *net.UDPConn, s *session, client *net.UDPAddr, node net.IP, sip bool) {
	buf := make([]byte, 65535)
	for {
		n, err := s.up.Read(buf)
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return // 闲置回收或换节点时关闭
			}
			// 节点暂时不可达（Windows 把 ICMP 拒收报成 WSAECONNRESET）：稍等再收，会话保留。
			time.Sleep(50 * time.Millisecond)
			continue
		}
		s.lastSeen.Store(time.Now().UnixNano())
		if sip {
			r.router.learnSDP(buf[:n], node, client)
		}
		if _, err := listener.WriteToUDP(buf[:n], client); err == nil {
			r.out.Add(1)
		}
	}
}

// 打开全部端口开始转发；返回后在后台一直运行。
func startRelay(cfg config, rt *router) *relay {
	r := &relay{cfg: cfg, router: rt}
	go func() {
		for range time.Tick(10 * time.Minute) {
			rt.prune()
		}
	}()
	open := func(port int, idle time.Duration, sip bool) {
		listener, err := net.ListenUDP("udp4", &net.UDPAddr{Port: port})
		if err != nil {
			log.Printf("端口 %d 打不开（被别的程序占用？）：%v", port, err)
			r.mu.Lock()
			r.failed = append(r.failed, port)
			r.mu.Unlock()
			return
		}
		go r.serve(listener, port, idle, sip)
	}
	open(cfg.SIPPort, time.Duration(cfg.SIPIdleSec)*time.Second, true)
	for port := cfg.RTPStart; port <= cfg.RTPEnd; port++ {
		open(port, time.Duration(cfg.RTPIdleSec)*time.Second, false)
	}
	log.Printf("开始转发：UDP %d、%d-%d", cfg.SIPPort, cfg.RTPStart, cfg.RTPEnd)
	return r
}
