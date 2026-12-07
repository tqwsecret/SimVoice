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
	m, err := fetchMap(srv.Client(), config{Master: srv.URL})
	if err != nil || m.Endpoints["1101"].Node != "hk1.example" || m.Master != "m.example" || m.Interval != 20 {
		t.Fatalf("对照表解析不对：%+v %v", m, err)
	}
	_, err = fetchMap(srv.Client(), config{Master: srv.URL + "/x"})
	if err == nil || !strings.Contains(err.Error(), "不认") {
		t.Fatalf("404 应提示主控不认这台机器：%v", err)
	}
}

func TestMasterClientLoadsCA(t *testing.T) {
	if _, err := masterClient(defaults()); err != nil {
		t.Fatal(err)
	}
}
