package main

// 连主控：定时拿对照表（哪块板子勾了中转、各选的哪个节点）。
//
// 主控 /v1/relay/map 只认本机的公网 IP，走主控的中转入口（18443，私有 CA 证书，和板子走的 HTTPS 中转同一个），
// 不需要任何账号或密钥。这台机器每来拿一次，主控就知道它还活着；超过 3 分钟没来，主控自动让板子改回直连节点，
// 它恢复后再自动切回来。主控暂时连不上时沿用上次的对照表（存在 map.json），转发不受影响。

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
}

type masterLink struct {
	mu      sync.Mutex
	ok      bool
	at      int64 // 最近一次拿到对照表（Unix 秒）
	err     string
	current masterMap
}

func (m *masterLink) state() (bool, int64, string, masterMap) {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.ok, m.at, m.err, m.current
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

func fetchMap(client *http.Client, cfg config) (masterMap, error) {
	var m masterMap
	resp, err := client.Get(cfg.Master + "/v1/relay/map")
	if err != nil {
		return m, err
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode != 200 {
		if resp.StatusCode == 404 || resp.StatusCode == 403 {
			return m, fmt.Errorf("主控不认这台机器（HTTP %d）：主控还没配置北京中转或本机 IP 变了", resp.StatusCode)
		}
		return m, fmt.Errorf("主控返回 HTTP %d", resp.StatusCode)
	}
	if err := json.Unmarshal(body, &m); err != nil {
		return m, fmt.Errorf("对照表格式不对：%v", err)
	}
	if m.Endpoints == nil {
		m.Endpoints = map[string]mapEntry{}
	}
	return m, nil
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
// 转发时遇到对照表里没有的板子会提前触发一次。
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
	client, err := masterClient(cfg)
	if err != nil {
		link.err = err.Error()
		log.Printf("连不了主控：%v", err)
		return link
	}
	go func() {
		wasOK := false
		lastSaved := ""
		for {
			m, err := fetchMap(client, cfg)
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
					log.Printf("已连接主控，收到配置：%d 块板子经北京中转", len(m.Endpoints))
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
			select {
			case <-time.After(time.Duration(interval) * time.Second):
			case <-rt.refresh:
				time.Sleep(5 * time.Second) // 最多 5 秒一次，合并一阵子里的多次触发
			}
		}
	}()
	return link
}
