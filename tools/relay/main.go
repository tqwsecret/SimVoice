// SimVoice 阿里云中转（北京，Windows）：装在阿里云 Windows 上，开机自动在后台运行，带一个查看状态的窗口。
//
// 主控只有一个（US1），其余都是节点（US1/US2/US3/HK）。每块板子在 App 里选好节点后，还可以勾「经阿里云中转」：
// 勾了的板子，通话信令和声音先到北京（国内，家宽到这里很稳），北京再原样交给这块板子选的节点。
//
//	板子 ──▶ 北京（本程序）──▶ 板子选的节点 ──▶ 主控 US1
//
// 哪块板子走哪个节点由主控决定：本程序用账号登录（和手机 App 一样填服务器地址、邮箱、密码），每 20 秒向主控拿一次对照表，
// 同时也是心跳——本程序停了超过 3 分钟，主控会让这些板子自动改回直连节点，恢复后再自动切回来。
// 节点给勾了中转的板子设 media_address=本机 IP，板子才会把声音发到这里。
//
// 一个 exe 两种身份：
//   - 双击打开：状态窗口（要管理员）。第一次打开自动安装到 C:\ProgramData\SimVoiceRelay、放行防火墙、
//     建一个开机启动的计划任务（SYSTEM 身份，不用登录也运行）并启动它；顺带清掉旧版「SimVoice 国内节点」。
//   - --background：计划任务启动的后台转发，没有窗口；状态写 status.json，日志写 relay.log，窗口读它们显示。
//
// 同目录放 relay.json 可覆盖默认配置。
//
// 编译：bash tools/relay/build.sh
package main

import (
	"encoding/json"
	"io"
	"log"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"time"
)

const version = "3.0.0"

// 运行状态：后台进程每 5 秒写一次，窗口读它显示。
type status struct {
	Version   string            `json:"version"`
	Since     int64             `json:"since"`
	Updated   int64             `json:"updated"`
	MasterOK  bool              `json:"master_ok"`
	MasterAt  int64             `json:"master_at"`
	MasterErr string            `json:"master_err,omitempty"`
	Master    string            `json:"master"`            // 主控域名
	Account   string            `json:"account,omitempty"` // 已登录的「邮箱 @ 服务器」
	Name      string            `json:"name,omitempty"`    // 主控记下的中转机名字
	Host      string            `json:"host,omitempty"`    // 主控认定的本机公网 IP
	Nodes     map[string]string `json:"nodes"`             // 线路名 → 节点域名
	Boards    []board           `json:"boards"`
	Sessions  int64             `json:"sessions"`
	In1m      int64             `json:"in_1m"`
	Out1m     int64             `json:"out_1m"`
	InTotal   int64             `json:"in_total"`
	OutTotal  int64             `json:"out_total"`
	Dropped   int64             `json:"dropped"`
	FailPorts []int             `json:"fail_ports,omitempty"`
}

func dataDir() string {
	if base := os.Getenv("ProgramData"); base != "" {
		return filepath.Join(base, "SimVoiceRelay")
	}
	if dir := os.Getenv("SIMVOICE_RELAY_DIR"); dir != "" {
		return dir
	}
	if runtime.GOOS == "linux" && os.Geteuid() == 0 {
		return "/var/lib/simvoice-relay"
	}
	return filepath.Join(os.TempDir(), "SimVoiceRelay")
}

func loadConfig(dir string) config {
	cfg := defaults()
	data, err := os.ReadFile(filepath.Join(dir, "relay.json"))
	if err != nil {
		return cfg
	}
	if err := json.Unmarshal(data, &cfg); err != nil {
		log.Printf("relay.json 格式不对，用默认配置：%v", err)
		return defaults()
	}
	log.Printf("已读取 relay.json")
	return cfg
}

// 日志文件超过 1 MB 就只留后一半，免得一直长。
type capped struct {
	path string
	f    *os.File
}

func (c *capped) Write(p []byte) (int, error) {
	if info, err := c.f.Stat(); err == nil && info.Size() > 1<<20 {
		c.f.Close()
		if data, err := os.ReadFile(c.path); err == nil {
			_ = os.WriteFile(c.path, data[len(data)/2:], 0o644)
		}
		c.f, _ = os.OpenFile(c.path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	}
	return c.f.Write(p)
}

func writeJSON(path string, value any) {
	data, _ := json.Marshal(value)
	tmp := path + ".tmp"
	if os.WriteFile(tmp, data, 0o644) == nil {
		_ = os.Rename(tmp, path)
	}
}

// 后台转发：一直运行，定时写状态。
func runBackground(console bool) {
	dir := dataDir()
	_ = os.MkdirAll(dir, 0o755)
	logPath := filepath.Join(dir, "relay.log")
	f, err := os.OpenFile(logPath, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err == nil {
		var w io.Writer = &capped{path: logPath, f: f}
		if console {
			w = io.MultiWriter(w, os.Stderr)
		}
		log.SetOutput(w)
	}
	log.SetFlags(log.Ldate | log.Ltime)
	log.Printf("SimVoice 阿里云中转 %s 启动", version)
	cfg := loadConfig(dir)
	rt := newRouter()
	link := runMaster(cfg, rt, dir)
	r := startRelay(cfg, rt)
	st := status{Version: version, Since: time.Now().Unix()}
	statusPath := filepath.Join(dir, "status.json")
	type sample struct {
		at      time.Time
		in, out int64
	}
	var history []sample
	for {
		now := time.Now()
		in, out := r.in.Load(), r.out.Load()
		history = append(history, sample{now, in, out})
		for len(history) > 1 && now.Sub(history[0].at) > time.Minute {
			history = history[1:]
		}
		st.Updated = now.Unix()
		var m masterMap
		st.MasterOK, st.MasterAt, st.MasterErr, m, st.Account = link.state()
		st.Master, st.Nodes, st.Name, st.Host = m.Master, m.Nodes, m.Name, m.Host
		st.Boards = rt.snapshot()
		sort.Slice(st.Boards, func(i, j int) bool { return st.Boards[i].Name < st.Boards[j].Name })
		st.Sessions = r.sessions.Load()
		st.In1m, st.Out1m = in-history[0].in, out-history[0].out
		st.InTotal, st.OutTotal = in, out
		st.Dropped = r.dropped.Load()
		r.mu.Lock()
		st.FailPorts = append([]int(nil), r.failed...)
		r.mu.Unlock()
		writeJSON(statusPath, st)
		if now.Second() < 5 && now.Minute()%10 == 0 {
			log.Printf("运行中：最近 1 分钟 板子→节点 %d 包，节点→板子 %d 包，当前 %d 个来访地址", st.In1m, st.Out1m, st.Sessions)
		}
		time.Sleep(5 * time.Second)
	}
}

func main() {
	for _, arg := range os.Args[1:] {
		if arg == "--background" {
			runBackground(false)
			return
		}
		if arg == "--login" {
			os.Exit(cliLogin(os.Args[2:]))
		}
		if arg == "--console" {
			runBackground(true)
			return
		}
	}
	runGUI()
}
