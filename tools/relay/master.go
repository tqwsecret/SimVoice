package main

// 连主控：定时拿对照表（哪块板子勾了中转、各选的哪个节点）。
//
// 两种方式：
//   - 已登录（窗口里填服务器地址、邮箱、密码）：带登录 token 访问 {服务器}/v1/relay/map。主控把这台中转机记在
//     这个账号名下（按来访 IP，或手动填的公网 IP），只把这个账号勾了「经中转」的板子交给它。任何人装自己的主控都能用。
//   - 没登录（老版本升级上来）：走 relay.json 里的 master（18443，私有 CA），主控只认已登记的本机 IP。
// 这台机器每来拿一次，主控就知道它还活着；超过 3 分钟没来，主控自动让板子改回直连节点，恢复后再自动切回来。
// 主控暂时连不上时沿用上次的对照表（存在 map.json），转发不受影响。

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"
)

//go:embed relay_ca.pem
var relayCA []byte

type masterMap struct {
	Endpoints map[string]mapEntry `json:"endpoints"`
	Nodes     map[string]string   `json:"nodes"` // 线路名 → 节点域名
	Master    string              `json:"master"`
	Interval  int                 `json:"interval"`
	Host      string              `json:"host"` // 主控认定的本机公网 IP
	Name      string              `json:"name"` // 主控记下的中转机名字
}

type masterLink struct {
	mu      sync.Mutex
	ok      bool
	at      int64 // 最近一次拿到对照表（Unix 秒）
	err     string
	current masterMap
	account string // 已登录的「邮箱 @ 服务器」，空 = 没登录
}

func (m *masterLink) state() (bool, int64, string, masterMap, string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.ok, m.at, m.err, m.current, m.account
}

func masterClient(cfg config) (*http.Client, error) {
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(relayCA) {
		return nil, fmt.Errorf("内置证书读不了")
	}
	host := ""
	if u, err := url.Parse(cfg.Master); err == nil {
		host = u.Hostname()
	}
	dialer := &net.Dialer{Timeout: 10 * time.Second}
	transport := &http.Transport{
		// 18443 用私有 CA（只签了这一张证书，证书写的是北京这台的 IP，不是主控域名），
		// 所以只校验「证书链由内置的私有 CA 签发」，不比对名字。
		TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12, InsecureSkipVerify: true,
			VerifyConnection: func(cs tls.ConnectionState) error {
				if len(cs.PeerCertificates) == 0 {
					return fmt.Errorf("主控没给证书")
				}
				inter := x509.NewCertPool()
				for _, c := range cs.PeerCertificates[1:] {
					inter.AddCert(c)
				}
				_, err := cs.PeerCertificates[0].Verify(x509.VerifyOptions{Roots: pool, Intermediates: inter,
					KeyUsages: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}})
				if err != nil {
					return fmt.Errorf("主控证书不对：%v", err)
				}
				return nil
			}},
		TLSHandshakeTimeout: 10 * time.Second,
		DisableKeepAlives:   true, // 每次重新解析、重新连（见 apiClient 的说明）
		// 系统 DNS 偶尔不通：自己解析（带公共 DNS 兜底）。
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			h, port, err := net.SplitHostPort(addr)
			if err != nil {
				return nil, err
			}
			if h == host {
				ip, err := lookupIPv4(h)
				if err != nil {
					return nil, err
				}
				addr = net.JoinHostPort(ip.String(), port)
			}
			return dialer.DialContext(ctx, "tcp4", addr)
		},
		Proxy: nil,
	}
	return &http.Client{Transport: transport, Timeout: 20 * time.Second}, nil
}

func getMap(client *http.Client, endpoint, token string) (masterMap, error) {
	var m masterMap
	req, err := http.NewRequest("GET", endpoint, nil)
	if err != nil {
		return m, err
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	req.Header.Set("User-Agent", "SimVoiceRelay/"+version)
	resp, err := client.Do(req)
	if err != nil {
		return m, err
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode != 200 {
		var reply struct {
			Error string `json:"error"`
		}
		_ = json.Unmarshal(body, &reply)
		switch {
		case resp.StatusCode == 401 && token != "":
			return m, &apiError{401, "登录已失效，请在窗口里重新登录"}
		case reply.Error != "":
			return m, &apiError{resp.StatusCode, reply.Error}
		case token == "" && (resp.StatusCode == 404 || resp.StatusCode == 403):
			return m, &apiError{resp.StatusCode, fmt.Sprintf("主控不认这台机器（HTTP %d）：请在窗口里用账号登录", resp.StatusCode)}
		case resp.StatusCode == 404:
			return m, &apiError{404, "这个服务器不支持中转（主控版本太旧？）"}
		}
		return m, &apiError{resp.StatusCode, fmt.Sprintf("主控返回 HTTP %d", resp.StatusCode)}
	}
	if err := json.Unmarshal(body, &m); err != nil {
		return m, fmt.Errorf("对照表格式不对：%v", err)
	}
	if m.Endpoints == nil {
		m.Endpoints = map[string]mapEntry{}
	}
	return m, nil
}

// 已登录：带 token 拿这个账号的对照表，顺带报上名字、版本、手动填的公网 IP（主控据此登记/更新这台中转机）。
func fetchMap(client *http.Client, a *account) (masterMap, error) {
	q := url.Values{}
	q.Set("version", version)
	if a.Name != "" {
		q.Set("name", a.Name)
	}
	if a.PublicIP != "" {
		q.Set("ip", a.PublicIP)
	}
	return getMap(client, a.Server+"/v1/relay/map?"+q.Encode(), a.token)
}

// 账号的服务器地址解析到 Cloudflare（橙云）时，主控只能看到 Cloudflare 的 IP，会把它当成本机公网 IP 下发给节点。
// 这时改走直连地址：relay.json 的 master 域名（默认 user.simvoice.top，灰云），其次是主控上次告诉我们的 master。
// 两个都不是直连就照旧（只要窗口里手动填了公网 IP，主控仍能记对）。返回要用的服务器地址。
func directServer(server string, cfg config, last string, resolve func(string) (net.IP, error)) string {
	u, err := url.Parse(server)
	if err != nil || u.Hostname() == "" {
		return server
	}
	if ip, err := resolve(u.Hostname()); err != nil || !cloudflareIP(ip) {
		return server
	}
	var candidates []string
	if m, err := url.Parse(cfg.Master); err == nil && m.Hostname() != "" {
		candidates = append(candidates, m.Hostname())
	}
	if last != "" {
		candidates = append(candidates, last)
	}
	for _, host := range candidates {
		if host == u.Hostname() {
			continue
		}
		if ip, err := resolve(host); err == nil && !cloudflareIP(ip) {
			return "https://" + host + strings.TrimRight(u.Path, "/")
		}
	}
	return server
}

// 没登录（老方式）：主控按本机 IP 认。
func fetchLegacyMap(client *http.Client, cfg config) (masterMap, error) {
	return getMap(client, cfg.Master+"/v1/relay/map", "")
}

func describe(err error) string {
	var dnsErr *net.DNSError
	switch {
	case err == nil:
		return ""
	case errors.As(err, &dnsErr):
		return "解析不了主控域名"
	}
	return err.Error()
}

// 后台一直跑：先用上次存下的对照表，然后每 interval 秒（主控给，默认 20）拿一次；
// 转发时遇到对照表里没有的板子会提前触发一次；窗口里登录 / 退出（account.json 变了）也会马上重拿。
func runMaster(cfg config, rt *router, dir string) *masterLink {
	link := &masterLink{}
	path := dir + string(os.PathSeparator) + "map.json"
	if data, err := os.ReadFile(path); err == nil {
		var m masterMap
		if json.Unmarshal(data, &m) == nil && m.Endpoints != nil {
			link.current = m
			rt.apply(m.Endpoints)
			log.Printf("先用上次保存的对照表（%d 块板子）", len(m.Endpoints))
		}
	}
	legacy, legacyErr := masterClient(cfg)
	api := apiClient()
	// account.json 的修改时间：变了就重新读
	stamp := func() int64 {
		if info, err := os.Stat(accountPath(dir)); err == nil {
			return info.ModTime().UnixNano()
		}
		return 0
	}
	go func() {
		wasOK := false
		lastSaved, lastDirect := "", ""
		var acct *account
		acctStamp := int64(-1)
		for {
			if s := stamp(); s != acctStamp {
				acctStamp = s
				acct = nil
				label := ""
				if s != 0 {
					a, err := loadAccount(dir)
					if err != nil {
						log.Printf("读不了登录信息：%v", err)
					} else {
						acct = a
						label = a.Email + " @ " + a.Server
						log.Printf("用账号 %s 连接主控（中转机名字：%s）", label, a.Name)
					}
				} else if acctStamp != -1 {
					log.Printf("没有登录账号，用老方式（按本机 IP）连接主控")
				}
				link.mu.Lock()
				link.account, link.ok, link.at, link.err = label, false, 0, ""
				link.mu.Unlock()
				wasOK = false
			}
			var m masterMap
			var err error
			switch {
			case acct != nil:
				use := *acct
				link.mu.Lock()
				last := link.current.Master
				link.mu.Unlock()
				use.Server = directServer(acct.Server, cfg, last, lookupIPv4)
				if use.Server != acct.Server && use.Server != lastDirect {
					log.Printf("服务器地址 %s 经过 Cloudflare 代理（橙云），主控看不到本机真实 IP：改走直连地址 %s", acct.Server, use.Server)
				}
				lastDirect = use.Server
				m, err = fetchMap(api, &use)
			case legacyErr != nil:
				err = legacyErr
			default:
				m, err = fetchLegacyMap(legacy, cfg)
			}
			now := time.Now().Unix()
			if err == nil {
				rt.apply(m.Endpoints)
				data, _ := json.Marshal(m)
				if string(data) != lastSaved {
					writeJSON(path, m)
					lastSaved = string(data)
				}
				link.mu.Lock()
				link.ok, link.at, link.err, link.current = true, now, "", m
				link.mu.Unlock()
				if !wasOK {
					log.Printf("已连接主控，收到配置：%d 块板子经这台中转", len(m.Endpoints))
				}
				wasOK = true
			} else {
				link.mu.Lock()
				// 偶尔一次失败不算断：超过 1 分钟拿不到才显示「连不上」。
				link.ok = link.at > 0 && now-link.at < 60
				link.err = describe(err)
				link.mu.Unlock()
				if wasOK && !link.ok {
					log.Printf("连不上主控（%s），沿用上次的对照表继续转发", describe(err))
					wasOK = false
				} else if !wasOK && link.at == 0 {
					log.Printf("连不上主控：%s", describe(err))
				}
			}
			interval := 20
			if m.Interval >= 5 && m.Interval <= 300 {
				interval = m.Interval
			}
			if err != nil {
				interval = 10
			}
			deadline := time.After(time.Duration(interval) * time.Second)
		wait:
			for {
				select {
				case <-deadline:
					break wait
				case <-rt.refresh:
					time.Sleep(5 * time.Second) // 最多 5 秒一次，合并一阵子里的多次触发
					break wait
				case <-time.After(2 * time.Second):
					if stamp() != acctStamp {
						break wait
					}
				}
			}
		}
	}()
	return link
}
