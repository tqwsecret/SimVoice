package main

// 转发核心（和界面无关，Mac 上也能编译测试）。
//
// 板子 ──UDP──▶ 本机 5080 ─────────▶ 背后节点 5080（SIP）
// 板子 ──UDP──▶ 本机 10000-10039 ──▶ 背后节点同一端口（通话声音 RTP）
//
// 每个来访地址（板子的 IP:端口）在本机开一个独立的出站端口连节点，节点回的包按这个端口送回原来访地址；
// 出站端口是 connected UDP，只收节点的包，别人发来的直接丢。闲置超时后自动回收。本机不看也不改包内容。

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"sync"
	"sync/atomic"
	"time"
)

type config struct {
	Target      string `json:"target"`       // 背后的节点（域名或 IP），定时重新解析
	SIPPort     int    `json:"sip_port"`     // 本机和节点的 SIP 端口（相同）
	RTPStart    int    `json:"rtp_start"`    // 声音端口段（本机和节点相同，和节点 rtp.conf 一致）
	RTPEnd      int    `json:"rtp_end"`
	SIPIdleSec  int    `json:"sip_idle_sec"` // 板子每 25 秒发一次保活，闲置超过这么久才回收
	RTPIdleSec  int    `json:"rtp_idle_sec"`
	MaxSessions int    `json:"max_sessions"` // 防滥用：同时转发的来访地址上限
}

func defaults() config {
	return config{Target: "hk1.simvoice.top", SIPPort: 5080, RTPStart: 10000, RTPEnd: 10039,
		SIPIdleSec: 600, RTPIdleSec: 120, MaxSessions: 2000}
}

// 当前节点地址：每 5 分钟重新解析一次域名，解析失败沿用上次的。
type targetIP struct {
	mu sync.RWMutex
	ip net.IP
}

func (t *targetIP) get() net.IP { t.mu.RLock(); defer t.mu.RUnlock(); return t.ip }

func (t *targetIP) resolve(host string) error {
	if ip := net.ParseIP(host); ip != nil && ip.To4() != nil {
		t.mu.Lock()
		t.ip = ip.To4()
		t.mu.Unlock()
		return nil
	}
	ips, err := net.LookupIP(host)
	if err != nil || len(ips) == 0 {
		// 系统解析不通（有的 Windows 上 SYSTEM 身份或代理软件会让它返回「找不到主机」）：直接问公共 DNS。
		for _, server := range []string{"223.5.5.5:53", "119.29.29.29:53", "8.8.8.8:53"} {
			resolver := &net.Resolver{PreferGo: true, Dial: func(ctx context.Context, network, _ string) (net.Conn, error) {
				return (&net.Dialer{Timeout: 3 * time.Second}).DialContext(ctx, "udp", server)
			}}
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			addrs, lookupErr := resolver.LookupIPAddr(ctx, host)
			cancel()
			if lookupErr == nil && len(addrs) > 0 {
				ips, err = nil, nil
				for _, a := range addrs {
					ips = append(ips, a.IP)
				}
				break
			}
		}
		if err != nil {
			return err
		}
	}
	for _, ip := range ips {
		if v4 := ip.To4(); v4 != nil {
			t.mu.Lock()
			changed := !v4.Equal(t.ip)
			t.ip = v4
			t.mu.Unlock()
			if changed {
				log.Printf("背后节点 %s → %s", host, v4)
			}
			return nil
		}
	}
	return fmt.Errorf("%s 没有 IPv4 地址", host)
}

type session struct {
	up       *net.UDPConn
	lastSeen atomic.Int64
}

type relay struct {
	cfg      config
	target   *targetIP
	in, out  atomic.Int64 // 累计包数：板子→节点、节点→板子
	dropped  atomic.Int64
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

// 一个监听端口：收来访包 → 按来访地址找（或新建）出站端口 → 发往节点同一端口。
// targetPort 一般等于 port；测试时可以不同。
func (r *relay) serve(listener *net.UDPConn, targetPort int, idle time.Duration) error {
	sessions := map[string]*session{}
	var mu sync.Mutex
	go func() {
		for range time.Tick(15 * time.Second) {
			now := time.Now().UnixNano()
			mu.Lock()
			for key, s := range sessions {
				if time.Duration(now-s.lastSeen.Load()) > idle {
					s.up.Close()
					delete(sessions, key)
					r.release()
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
		dst := r.target.get()
		if dst == nil {
			continue
		}
		key := client.String()
		mu.Lock()
		s := sessions[key]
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
				log.Printf("连不上背后节点 %s:%d：%v", dst, targetPort, err)
				continue
			}
			s = &session{up: up}
			sessions[key] = s
			go r.back(listener, s, client)
		}
		s.lastSeen.Store(time.Now().UnixNano())
		mu.Unlock()
		if _, err := s.up.Write(buf[:n]); err == nil {
			r.in.Add(1)
		}
	}
}

// 节点回的包：从对应的出站端口收，经监听端口送回来访地址（板子看到的回包来源和它发往的地址一致）。
func (r *relay) back(listener *net.UDPConn, s *session, client *net.UDPAddr) {
	buf := make([]byte, 65535)
	for {
		n, err := s.up.Read(buf)
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return // 闲置回收时关闭
			}
			// 节点暂时不可达（Windows 把 ICMP 拒收报成 WSAECONNRESET）：稍等再收，会话保留。
			time.Sleep(50 * time.Millisecond)
			continue
		}
		s.lastSeen.Store(time.Now().UnixNano())
		if _, err := listener.WriteToUDP(buf[:n], client); err == nil {
			r.out.Add(1)
		}
	}
}

// 解析节点、打开全部端口开始转发；返回后在后台一直运行。
func startRelay(cfg config) *relay {
	r := &relay{cfg: cfg, target: &targetIP{}}
	// 解析放后台：解析成功前收到的包直接丢（serve 里 dst == nil），状态照常写，窗口不会误显示「已停止」。
	go func() {
		for {
			err := r.target.resolve(cfg.Target)
			if err == nil {
				break
			}
			log.Printf("解析不了背后节点 %s（%v），10 秒后重试", cfg.Target, err)
			time.Sleep(10 * time.Second)
		}
		log.Printf("背后节点 %s（%s）", cfg.Target, r.target.get())
		for range time.Tick(5 * time.Minute) {
			if err := r.target.resolve(cfg.Target); err != nil {
				log.Printf("重新解析背后节点失败，沿用 %s：%v", r.target.get(), err)
			}
		}
	}()
	open := func(port int, idle time.Duration) {
		listener, err := net.ListenUDP("udp4", &net.UDPAddr{Port: port})
		if err != nil {
			log.Printf("端口 %d 打不开（被别的程序占用？）：%v", port, err)
			r.mu.Lock()
			r.failed = append(r.failed, port)
			r.mu.Unlock()
			return
		}
		go r.serve(listener, port, idle)
	}
	open(cfg.SIPPort, time.Duration(cfg.SIPIdleSec)*time.Second)
	for port := cfg.RTPStart; port <= cfg.RTPEnd; port++ {
		open(port, time.Duration(cfg.RTPIdleSec)*time.Second)
	}
	log.Printf("开始转发：UDP %d、%d-%d", cfg.SIPPort, cfg.RTPStart, cfg.RTPEnd)
	return r
}
