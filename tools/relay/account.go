package main

// 账号：中转程序和手机 App 一样，用「服务器地址 + 邮箱 + 密码」登录。
//
// 登录只用一次密码，换来一个登录 token；密码不保存。token 加密后存在 account.json
// （Windows 上用系统 DPAPI 本机加密：只有这台电脑能解开，后台的 SYSTEM 任务和管理员窗口都能用）。
// 主控把这台中转机算在这个账号名下，只把这个账号勾了「经中转」的板子交给它转发。

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const defaultServer = "https://user.simvoice.top"

type account struct {
	Server   string `json:"server"`              // 主控地址，例如 https://user.simvoice.top
	Email    string `json:"email"`               // 登录邮箱
	Name     string `json:"name"`                // 中转机名字（App 里显示「经中转（名字）」）
	PublicIP string `json:"public_ip,omitempty"` // 手动填的公网 IPv4；空 = 主控按来访 IP 认
	Sealed   string `json:"token"`               // 加密后的登录 token（base64）
	token    string
}

func accountPath(dir string) string { return filepath.Join(dir, "account.json") }

func loadAccount(dir string) (*account, error) {
	data, err := os.ReadFile(accountPath(dir))
	if err != nil {
		return nil, err
	}
	var a account
	if err := json.Unmarshal(data, &a); err != nil {
		return nil, err
	}
	raw, err := base64.StdEncoding.DecodeString(a.Sealed)
	if err != nil {
		return nil, err
	}
	plain, err := unprotect(raw)
	if err != nil {
		return nil, fmt.Errorf("登录信息解不开（换过电脑？）：请重新登录")
	}
	a.token = string(plain)
	return &a, nil
}

func saveAccount(dir string, a *account) error {
	sealed, err := protect([]byte(a.token))
	if err != nil {
		return err
	}
	a.Sealed = base64.StdEncoding.EncodeToString(sealed)
	data, _ := json.MarshalIndent(a, "", "  ")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	tmp := accountPath(dir) + ".tmp"
	if err := os.WriteFile(tmp, data, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, accountPath(dir))
}

// 规范服务器地址：补 https://，去掉结尾的 /；只收 https（登录 token 不能明文传）。
func normalizeServer(text string) (string, error) {
	text = strings.TrimSpace(text)
	if text == "" {
		text = defaultServer
	}
	if !strings.Contains(text, "://") {
		text = "https://" + text
	}
	u, err := url.Parse(text)
	if err != nil || u.Host == "" {
		return "", fmt.Errorf("服务器地址不对")
	}
	if u.Scheme != "https" {
		return "", fmt.Errorf("服务器地址要用 https://")
	}
	return "https://" + u.Host + strings.TrimRight(u.Path, "/"), nil
}

// 访问主控用的 HTTP 客户端：系统证书（主站是正规证书）；系统 DNS 不通时用公共 DNS。
//
// 不复用连接：每 20 秒拿一次对照表都重新解析、重新连。以前长连接会一直粘在第一次连上的 IP 上——主控域名
// 改了解析（换机器、从橙云改灰云）以后，1 小时后还在经 Cloudflare 的 104.22.49.42 拿表，主控就把中转机记成了
// 这个 IP。每 20 秒多一次 TLS 握手，开销可以忽略。
func apiClient() *http.Client {
	dialer := &net.Dialer{Timeout: 15 * time.Second}
	transport := &http.Transport{
		Proxy:               nil,
		DisableKeepAlives:   true,
		TLSHandshakeTimeout: 20 * time.Second,
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			host, port, err := net.SplitHostPort(addr)
			if err != nil {
				return nil, err
			}
			ip, err := lookupIPv4(host)
			if err != nil {
				return nil, err
			}
			return dialer.DialContext(ctx, "tcp4", net.JoinHostPort(ip.String(), port))
		},
	}
	return &http.Client{Transport: transport, Timeout: 30 * time.Second}
}

type apiError struct {
	Status  int
	Message string
}

func (e *apiError) Error() string { return e.Message }

// 发请求；非 2xx 时把主控返回的 error 字段当提示。
func callAPI(client *http.Client, method, server, path, token string, body any) ([]byte, error) {
	var reader io.Reader
	if body != nil {
		data, _ := json.Marshal(body)
		reader = bytes.NewReader(data)
	}
	req, err := http.NewRequest(method, server+path, reader)
	if err != nil {
		return nil, err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	req.Header.Set("User-Agent", "SimVoiceRelay/"+version)
	resp, err := client.Do(req)
	if err != nil {
		var dnsErr *net.DNSError
		if errors.As(err, &dnsErr) {
			return nil, fmt.Errorf("解析不了服务器地址")
		}
		return nil, fmt.Errorf("连不上服务器：%v", err)
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode/100 != 2 {
		var reply struct {
			Error string `json:"error"`
		}
		_ = json.Unmarshal(data, &reply)
		message := reply.Error
		switch {
		case message != "":
		case resp.StatusCode == 401:
			message = "登录已失效，请重新登录"
		case resp.StatusCode == 404:
			message = "这个服务器不支持中转（主控版本太旧？）"
		default:
			message = fmt.Sprintf("服务器返回 HTTP %d", resp.StatusCode)
		}
		return nil, &apiError{resp.StatusCode, message}
	}
	return data, nil
}

// 登录：邮箱 + 密码换 token，再拿一次对照表确认这台能当中转机（顺便登记）。
func login(server, email, password, name, publicIP string) (*account, masterMap, error) {
	var m masterMap
	server, err := normalizeServer(server)
	if err != nil {
		return nil, m, err
	}
	email = strings.TrimSpace(email)
	if email == "" || password == "" {
		return nil, m, fmt.Errorf("请填写邮箱和密码")
	}
	if publicIP = strings.TrimSpace(publicIP); publicIP != "" {
		if ip := net.ParseIP(publicIP); ip == nil || ip.To4() == nil {
			return nil, m, fmt.Errorf("公网 IP 要填 IPv4，例如 1.2.3.4；不知道就留空")
		}
	}
	client := apiClient()
	data, err := callAPI(client, "POST", server, "/v1/auth/login", "", map[string]string{"email": email, "password": password})
	if err != nil {
		return nil, m, err
	}
	var reply struct {
		Token string `json:"token"`
		Email string `json:"email"`
	}
	if json.Unmarshal(data, &reply) != nil || reply.Token == "" {
		return nil, m, fmt.Errorf("服务器回复看不懂")
	}
	a := &account{Server: server, Email: reply.Email, Name: strings.TrimSpace(name), PublicIP: publicIP, token: reply.Token}
	if a.Email == "" {
		a.Email = email
	}
	probe := *a
	probe.Server = directServer(server, loadConfig(dataDir()), "", lookupIPv4)
	m, err = fetchMap(client, &probe)
	if err != nil {
		_, _ = callAPI(client, "POST", server, "/v1/auth/logout", a.token, map[string]string{})
		return nil, m, err
	}
	return a, m, nil
}

// 退出登录：告诉主控删掉这台中转机（板子改回直连），再作废 token。网络不通也照样删本地登录信息。
func logout(dir string) error {
	a, err := loadAccount(dir)
	if err == nil {
		client := apiClient()
		_, _ = callAPI(client, "POST", a.Server, "/v1/auth/relay-logout", a.token, map[string]string{})
		_, _ = callAPI(client, "POST", a.Server, "/v1/auth/logout", a.token, map[string]string{})
	}
	if err := os.Remove(accountPath(dir)); err != nil && !os.IsNotExist(err) {
		return err
	}
	return nil
}
