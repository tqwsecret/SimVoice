package main

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestFetchMap(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/relay/map" {
			w.WriteHeader(404)
			return
		}
		w.Write([]byte(`{"endpoints":{"1101":{"node":"hk1.example","route":"hk","name":"SIM1"}},"nodes":{"us1":"m.example","hk":"hk1.example"},"master":"m.example","interval":20}`))
	}))
	defer srv.Close()
	m, err := fetchLegacyMap(srv.Client(), config{Master: srv.URL})
	if err != nil || m.Endpoints["1101"].Node != "hk1.example" || m.Master != "m.example" || m.Interval != 20 {
		t.Fatalf("对照表解析不对：%+v %v", m, err)
	}
	_, err = fetchLegacyMap(srv.Client(), config{Master: srv.URL + "/x"})
	if err == nil || !strings.Contains(err.Error(), "不认") {
		t.Fatalf("404 应提示主控不认这台机器：%v", err)
	}
}

func TestMasterClientLoadsCA(t *testing.T) {
	if _, err := masterClient(defaults()); err != nil {
		t.Fatal(err)
	}
}

func TestFetchMapWithAccount(t *testing.T) {
	var gotAuth, gotQuery string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth, gotQuery = r.Header.Get("Authorization"), r.URL.RawQuery
		if gotAuth != "Bearer tok123" {
			w.WriteHeader(401)
			return
		}
		w.Write([]byte(`{"endpoints":{},"host":"1.2.3.4","name":"北京"}`))
	}))
	defer srv.Close()
	a := &account{Server: srv.URL, Name: "北京", PublicIP: "1.2.3.4", token: "tok123"}
	m, err := fetchMap(srv.Client(), a)
	if err != nil || m.Host != "1.2.3.4" || m.Name != "北京" {
		t.Fatalf("登录后拿对照表不对：%+v %v", m, err)
	}
	if !strings.Contains(gotQuery, "ip=1.2.3.4") || !strings.Contains(gotQuery, "version=") {
		t.Fatalf("没带上参数：%s", gotQuery)
	}
	a.token = "bad"
	if _, err := fetchMap(srv.Client(), a); err == nil || !strings.Contains(err.Error(), "重新登录") {
		t.Fatalf("401 应提示重新登录：%v", err)
	}
}

func TestAccountSaveLoad(t *testing.T) {
	dir := t.TempDir()
	a := &account{Server: "https://x.example", Email: "a@b.c", Name: "n", token: "secret-token"}
	if err := saveAccount(dir, a); err != nil {
		t.Fatal(err)
	}
	b, err := loadAccount(dir)
	if err != nil || b.token != "secret-token" || b.Email != "a@b.c" {
		t.Fatalf("存取登录信息不对：%+v %v", b, err)
	}
	if err := logout(dir); err != nil {
		t.Fatal(err)
	}
	if _, err := loadAccount(dir); err == nil {
		t.Fatal("退出后应删掉登录信息")
	}
}

func TestNormalizeServer(t *testing.T) {
	for in, want := range map[string]string{"": defaultServer, "user.simvoice.top/": "https://user.simvoice.top", "https://a.b:8443": "https://a.b:8443"} {
		if got, err := normalizeServer(in); err != nil || got != want {
			t.Fatalf("%q → %q %v", in, got, err)
		}
	}
	if _, err := normalizeServer("http://a.b"); err == nil {
		t.Fatal("http 应拒绝")
	}
}

// 每次拿表都重新解析、重新连：长连接会粘在旧 IP 上（2026-12-07 粘在 Cloudflare 的 104.22.49.42）。
func TestClientsDoNotKeepAlive(t *testing.T) {
	if !apiClient().Transport.(*http.Transport).DisableKeepAlives {
		t.Fatal("apiClient 不能复用连接")
	}
	c, err := masterClient(defaults())
	if err != nil || !c.Transport.(*http.Transport).DisableKeepAlives {
		t.Fatal("masterClient 不能复用连接")
	}
}
