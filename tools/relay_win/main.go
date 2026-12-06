// SimVoice 国内中转（Windows）：在阿里云 Windows 上双击运行、一直开着。
//
// 板子选「国内（阿里云中转）」线路后，SIP 和通话语音都先发到这台机器，由它原样转给香港节点：
//
//	板子 ──UDP──▶ 本机 5080 ─────────▶ 节点 5080（SIP）
//	板子 ──UDP──▶ 本机 10000-10039 ──▶ 节点同一端口（语音 RTP）
//
// 家用宽带到境外晚上丢包很重，到阿里云（国内）很稳，阿里云到香港也很稳，所以绕一下反而清楚。
// 节点那边给这条线路的网关端点设了 media_address=本机 IP，板子才会把语音发到这里。
//
// 每个来访地址（板子的 IP:端口）在本机开一个独立的出站端口连节点，节点回的包按这个端口送回原来访地址；
// 出站端口只收节点的包（connected UDP），别人发来的直接丢。闲置超时后自动回收。
//
// 不需要任何账号、密钥：本机看不到也不改包内容。配置可选：同目录放 relay.json 覆盖默认值。
//
// 编译：GOOS=windows GOARCH=amd64 go build -o SimVoiceRelay.exe ./tools/relay_win
package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sync"
	"sync/atomic"
	"time"
)

const version = "1.0.0"

type config struct {
	Target      string `json:"target"`       // 背后的节点（域名或 IP），定时重新解析
	SIPPort     int    `json:"sip_port"`     // 本机和节点的 SIP 端口（相同）
	RTPStart    int    `json:"rtp_start"`    // 语音端口段（本机和节点相同，和节点 rtp.conf 一致）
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
	ips, err := net.LookupIP(host)
	if err != nil {
		return err
	}
	for _, ip := range ips {
		if v4 := ip.To4(); v4 != nil {
			t.mu.Lock()
			changed := !v4.Equal(t.ip)
			t.ip = v4
			t.mu.Unlock()
			if changed {
				log.Printf("节点 %s → %s", host, v4)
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

type stats struct {
	in, out, sessions, dropped atomic.Int64
}

type relay struct {
	cfg    config
	target *targetIP
	st     *stats
	mu     sync.Mutex
	count  int
}

// 一个监听端口：收来访包 → 按来访地址找（或新建）出站端口 → 发往节点同一端口。
func (r *relay) serve(port int, idle time.Duration) error {
	listener, err := net.ListenUDP("udp4", &net.UDPAddr{Port: port})
	if err != nil {
		return err
	}
	sessions := map[string]*session{}
	var mu sync.Mutex
	// 回收闲置的出站端口。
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
				r.st.dropped.Add(1)
				continue
			}
			up, err := net.DialUDP("udp4", nil, &net.UDPAddr{IP: dst, Port: port})
			if err != nil {
				mu.Unlock()
				r.release()
				log.Printf("连不上节点 %s:%d：%v", dst, port, err)
				continue
			}
			s = &session{up: up}
			sessions[key] = s
			go r.back(listener, s, client, port)
		}
		s.lastSeen.Store(time.Now().UnixNano())
		mu.Unlock()
		if _, err := s.up.Write(buf[:n]); err == nil {
			r.st.in.Add(1)
		}
	}
}

// 节点回的包：从对应的出站端口收，经监听端口送回来访地址（板子看到的回包来源和它发往的地址一致）。
func (r *relay) back(listener *net.UDPConn, s *session, client *net.UDPAddr, port int) {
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
			r.st.out.Add(1)
		}
	}
}

func (r *relay) acquire() bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.count >= r.cfg.MaxSessions {
		return false
	}
	r.count++
	r.st.sessions.Store(int64(r.count))
	return true
}

func (r *relay) release() {
	r.mu.Lock()
	r.count--
	r.st.sessions.Store(int64(r.count))
	r.mu.Unlock()
}

func loadConfig() config {
	cfg := defaults()
	exe, err := os.Executable()
	if err != nil {
		return cfg
	}
	path := filepath.Join(filepath.Dir(exe), "relay.json")
	data, err := os.ReadFile(path)
	if err != nil {
		return cfg
	}
	if err := json.Unmarshal(data, &cfg); err != nil {
		log.Printf("relay.json 格式不对，用默认配置：%v", err)
		return defaults()
	}
	log.Printf("已读取 %s", path)
	return cfg
}

// 放行 Windows 防火墙（要管理员身份；不是管理员就提示，不影响运行——系统也可能自己弹窗问）。
func openFirewall(cfg config) {
	if runtime.GOOS != "windows" {
		return
	}
	ports := fmt.Sprintf("%d,%d-%d", cfg.SIPPort, cfg.RTPStart, cfg.RTPEnd)
	_ = exec.Command("netsh", "advfirewall", "firewall", "delete", "rule", "name=SimVoice Relay").Run()
	out, err := exec.Command("netsh", "advfirewall", "firewall", "add", "rule", "name=SimVoice Relay",
		"dir=in", "action=allow", "protocol=UDP", "localport="+ports).CombinedOutput()
	if err != nil {
		log.Printf("没能自动放行 Windows 防火墙（右键「以管理员身份运行」可自动放行）：%s", string(out))
		return
	}
	log.Printf("Windows 防火墙已放行 UDP %s", ports)
}

func main() {
	log.SetFlags(log.Ldate | log.Ltime)
	cfg := loadConfig()
	log.Printf("SimVoice 国内中转 %s：UDP %d、%d-%d → %s（同端口）", version, cfg.SIPPort, cfg.RTPStart, cfg.RTPEnd, cfg.Target)
	log.Printf("阿里云安全组也要放行入方向 UDP %d 和 %d-%d。这个窗口一直开着，关掉就停止转发。",
		cfg.SIPPort, cfg.RTPStart, cfg.RTPEnd)
	openFirewall(cfg)

	target := &targetIP{}
	for target.resolve(cfg.Target) != nil {
		log.Printf("解析不了节点 %s，10 秒后重试", cfg.Target)
		time.Sleep(10 * time.Second)
	}
	go func() {
		for range time.Tick(5 * time.Minute) {
			if err := target.resolve(cfg.Target); err != nil {
				log.Printf("重新解析节点失败，沿用 %s：%v", target.get(), err)
			}
		}
	}()

	r := &relay{cfg: cfg, target: target, st: &stats{}}
	listen := func(port int, idle time.Duration) {
		go func() {
			if err := r.serve(port, idle); err != nil {
				log.Printf("端口 %d 打不开（被别的程序占用？）：%v", port, err)
			}
		}()
	}
	listen(cfg.SIPPort, time.Duration(cfg.SIPIdleSec)*time.Second)
	for port := cfg.RTPStart; port <= cfg.RTPEnd; port++ {
		listen(port, time.Duration(cfg.RTPIdleSec)*time.Second)
	}

	// 每分钟一行状态：转发的包数、当前来访地址数。
	var lastIn, lastOut int64
	for range time.Tick(time.Minute) {
		in, out := r.st.in.Load(), r.st.out.Load()
		log.Printf("运行中：最近 1 分钟 板子→节点 %d 包，节点→板子 %d 包；当前 %d 个来访地址；丢弃 %d",
			in-lastIn, out-lastOut, r.st.sessions.Load(), r.st.dropped.Load())
		lastIn, lastOut = in, out
	}
}
