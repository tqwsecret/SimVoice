//go:build windows

package main

// 状态窗口：第一次打开自动安装（复制到 ProgramData、放行防火墙、建开机计划任务并启动、清掉旧版国内节点），
// 之后看状态（主控连接、每块板子的路径）、开关「开机自动启动」、启动 / 停止后台转发。关掉窗口不影响转发。
// 账号：和手机 App 一样填服务器地址、邮箱、密码登录（密码不保存）；登录后后台转发自动改用这个账号连主控。

import (
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unicode/utf16"

	"github.com/lxn/walk"
	. "github.com/lxn/walk/declarative"
)

const (
	appTitle     = "SimVoice 阿里云中转（北京）"
	taskName     = "SimVoice阿里云中转"
	firewallName = "SimVoice 阿里云中转"
	// 旧版（1.x「SimVoice 国内节点」，只会转给香港）：安装新版时停掉并清理
	oldTaskName     = "SimVoice国内节点"
	oldFirewallName = "SimVoice 国内节点"
)

func installedExe() string     { return filepath.Join(dataDir(), "SimVoiceRelay.exe") }
func autostartOffFlag() string { return filepath.Join(dataDir(), "autostart.off") }

// 跑系统命令，不弹黑框。
func runHidden(name string, args ...string) error {
	cmd := exec.Command(name, args...)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
	out, err := cmd.CombinedOutput()
	if err != nil {
		return fmt.Errorf("%s 失败（%v）%s", name, err, strings.TrimSpace(string(out)))
	}
	return nil
}

func fileHash(path string) string {
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()
	h := sha256.New()
	_, _ = io.Copy(h, f)
	return fmt.Sprintf("%x", h.Sum(nil))
}

func readStatus() (status, bool) {
	var st status
	data, err := os.ReadFile(filepath.Join(dataDir(), "status.json"))
	if err != nil || json.Unmarshal(data, &st) != nil {
		return st, false
	}
	return st, time.Now().Unix()-st.Updated < 15
}

func autostartOn() bool {
	_, err := os.Stat(autostartOffFlag())
	return err != nil
}

// 计划任务：SYSTEM 身份、开机触发（可关）、不限运行时长、挂了 1 分钟后自动重启。
func taskXML(autostart bool) []byte {
	trigger := ""
	if autostart {
		trigger = "<Triggers><BootTrigger><Enabled>true</Enabled></BootTrigger></Triggers>"
	}
	text := `<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
<RegistrationInfo><Description>SimVoice 阿里云中转（北京）：把勾了中转的板子的通话转给它选的节点（后台运行）</Description></RegistrationInfo>
` + trigger + `
<Principals><Principal id="Author"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
<Settings>
<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
<AllowHardTerminate>true</AllowHardTerminate>
<StartWhenAvailable>true</StartWhenAvailable>
<RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
<IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
<AllowStartOnDemand>true</AllowStartOnDemand>
<Enabled>true</Enabled>
<Hidden>false</Hidden>
<RunOnlyIfIdle>false</RunOnlyIfIdle>
<WakeToRun>false</WakeToRun>
<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
<Priority>4</Priority>
<RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>
</Settings>
<Actions Context="Author"><Exec><Command>` + installedExe() + `</Command><Arguments>--background</Arguments></Exec></Actions>
</Task>`
	// schtasks /xml 要 UTF-16LE（带 BOM）。
	units := utf16.Encode([]rune(text))
	var buf bytes.Buffer
	buf.Write([]byte{0xFF, 0xFE})
	for _, u := range units {
		_ = binary.Write(&buf, binary.LittleEndian, u)
	}
	return buf.Bytes()
}

func writeTask(autostart bool) error {
	path := filepath.Join(dataDir(), "task.xml")
	if err := os.WriteFile(path, taskXML(autostart), 0o644); err != nil {
		return err
	}
	return runHidden("schtasks", "/create", "/f", "/tn", taskName, "/xml", path)
}

func startTask() error { return runHidden("schtasks", "/run", "/tn", taskName) }

func stopTask() error {
	err := runHidden("schtasks", "/end", "/tn", taskName)
	time.Sleep(time.Second) // 等进程真的退出、端口释放
	// 后台停了就不会再写 status.json；删掉旧的，免得窗口和安装把刚停的当成「还在运行」。
	_ = os.Remove(filepath.Join(dataDir(), "status.json"))
	return err
}

func openFirewall(cfg config) error {
	ports := fmt.Sprintf("%d,%d-%d", cfg.SIPPort, cfg.RTPStart, cfg.RTPEnd)
	_ = runHidden("netsh", "advfirewall", "firewall", "delete", "rule", "name="+firewallName)
	return runHidden("netsh", "advfirewall", "firewall", "add", "rule", "name="+firewallName,
		"dir=in", "action=allow", "protocol=UDP", "localport="+ports)
}

// 旧版「SimVoice 国内节点」：停掉（它占着同样的端口）、删开机任务、防火墙规则和目录。没装过就什么都不做。
func removeOldVersion() []string {
	if runHidden("schtasks", "/query", "/tn", oldTaskName) != nil {
		return nil
	}
	_ = runHidden("schtasks", "/end", "/tn", oldTaskName)
	_ = runHidden("taskkill", "/f", "/im", "SimVoiceNode.exe")
	notes := []string{"已停用旧版「SimVoice 国内节点」"}
	if err := runHidden("schtasks", "/delete", "/f", "/tn", oldTaskName); err != nil {
		notes = append(notes, "删旧版开机任务失败："+err.Error())
	}
	_ = runHidden("netsh", "advfirewall", "firewall", "delete", "rule", "name="+oldFirewallName)
	if base := os.Getenv("ProgramData"); base != "" {
		old := filepath.Join(base, "SimVoiceNode")
		for i := 0; i < 10 && os.RemoveAll(old) != nil; i++ { // 进程刚退出时文件可能还占着
			time.Sleep(500 * time.Millisecond)
		}
	}
	return notes
}

// 安装 / 升级：exe 复制到 ProgramData（下载目录里的文件可以删），建计划任务、放行防火墙，没在运行就启动。
func install() []string {
	var notes []string
	dir := dataDir()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return []string{"建目录失败：" + err.Error()}
	}
	notes = append(notes, removeOldVersion()...)
	self, _ := os.Executable()
	target := installedExe()
	upgraded := false
	if !strings.EqualFold(filepath.Clean(self), filepath.Clean(target)) && fileHash(self) != fileHash(target) {
		upgraded = true
		_ = stopTask() // 旧版在跑时文件被占用，先停
		data, err := os.ReadFile(self)
		if err == nil {
			err = os.WriteFile(target, data, 0o755)
		}
		if err != nil {
			return []string{"安装失败：" + err.Error()}
		}
		notes = append(notes, "已安装到 "+target)
	}
	if err := writeTask(autostartOn()); err != nil {
		notes = append(notes, "建开机任务失败："+err.Error())
	}
	cfg := loadConfig(dir)
	if err := openFirewall(cfg); err != nil {
		notes = append(notes, "放行 Windows 防火墙失败："+err.Error())
	}
	// 板子控制通道：删掉以前手工配的 portproxy、放行 TCP（后台启动时也会再做一次）
	if cfg.TCPPort > 0 {
		notes = append(notes, prepareTCPPort(cfg.TCPPort)...)
	}
	// 刚升级时 status.json 还是旧进程几秒前写的，看着像「在运行」：升级后一律重新启动。
	if _, running := readStatus(); upgraded || !running {
		if err := startTask(); err != nil {
			notes = append(notes, "启动失败："+err.Error())
		}
	}
	return notes
}

func tailLog(max int) string {
	data, err := os.ReadFile(filepath.Join(dataDir(), "relay.log"))
	if err != nil {
		return ""
	}
	if len(data) > max {
		data = data[len(data)-max:]
		if i := bytes.IndexByte(data, '\n'); i >= 0 {
			data = data[i+1:]
		}
	}
	return strings.ReplaceAll(string(data), "\n", "\r\n")
}

func ago(sec int64) string {
	d := time.Duration(sec) * time.Second
	switch {
	case d < time.Minute:
		return fmt.Sprintf("%d 秒", sec)
	case d < time.Hour:
		return fmt.Sprintf("%d 分钟", int(d.Minutes()))
	case d < 48*time.Hour:
		return fmt.Sprintf("%d 小时", int(d.Hours()))
	}
	return fmt.Sprintf("%d 天", int(d.Hours()/24))
}

// 节点显示名：线路名大写；US1 同时是主控。
func nodeLabel(route string) string {
	name := strings.ToUpper(route)
	if name == "" {
		name = "?"
	}
	if route == "us1" {
		return name + "（主控本机）"
	}
	return name + " 节点"
}

// 每块板子一行：SIM1（1101）：板子 → 北京 → HK 节点（hk1.…）→ 主控 US1　● 12 秒前来过
func boardLines(st status) string {
	if len(st.Boards) == 0 {
		return "（还没有板子勾「经中转」。在 App 里打开设备 → 语音线路 → 勾上即可。）"
	}
	var lines []string
	now := time.Now().Unix()
	for _, b := range st.Boards {
		path := "板子 → 中转 → " + nodeLabel(b.Route) + "（" + b.Node + "）"
		if b.Route != "us1" {
			path += " → 主控 US1"
		}
		seen := "○ 还没收到它的信令"
		if b.Seen > 0 {
			if now-b.Seen < 120 {
				seen = "● 在线（" + ago(now-b.Seen) + "前来过）"
			} else {
				seen = "○ " + ago(now-b.Seen) + "前来过"
			}
		}
		lines = append(lines, fmt.Sprintf("%s（%s）：%s    %s", b.Name, b.Endpoint, path, seen))
	}
	return strings.Join(lines, "\r\n")
}

func runGUI() {
	var mw *walk.MainWindow
	var stateLabel, masterLabel, tcpLabel, connLabel, trafficLabel, noteLabel *walk.Label
	var autoBox *walk.CheckBox
	var startBtn, stopBtn *walk.PushButton
	var boardView, logView *walk.TextEdit
	var serverEdit, emailEdit, passEdit, nameEdit, ipEdit *walk.LineEdit
	var accountLabel *walk.Label
	var loginBtn, logoutBtn *walk.PushButton
	lastLog, lastBoards := "", ""
	note := "正在检查安装…"
	loggingIn := false

	// 账号区：已登录就显示账号、锁住输入框；没登录就可以填。
	showAccount := func() {
		a, err := loadAccount(dataDir())
		logged := err == nil
		if logged {
			accountLabel.SetText(fmt.Sprintf("● 已登录：%s（%s）  中转机名字：%s", a.Email, a.Server, a.Name))
			accountLabel.SetTextColor(walk.RGB(0, 140, 60))
		} else if os.IsNotExist(err) {
			accountLabel.SetText("○ 还没登录：填上和手机 App 一样的服务器地址、邮箱和密码，点「登录」")
			accountLabel.SetTextColor(walk.RGB(200, 120, 0))
		} else {
			accountLabel.SetText("○ " + err.Error())
			accountLabel.SetTextColor(walk.RGB(200, 40, 40))
		}
		for _, e := range []*walk.LineEdit{serverEdit, emailEdit, passEdit, nameEdit, ipEdit} {
			e.SetEnabled(!logged && !loggingIn)
		}
		loginBtn.SetEnabled(!logged && !loggingIn)
		logoutBtn.SetEnabled(logged && !loggingIn)
	}

	refresh := func() {
		st, running := readStatus()
		boards := ""
		if running {
			stateLabel.SetText(fmt.Sprintf("● 运行中（已运行 %s，版本 %s）", ago(time.Now().Unix()-st.Since), st.Version))
			stateLabel.SetTextColor(walk.RGB(0, 140, 60))
			switch {
			case st.MasterOK:
				masterLabel.SetText(fmt.Sprintf("● 已连接主控（%s）· 已收到配置：%d 块板子经这台中转", st.Master, len(st.Boards)))
				masterLabel.SetTextColor(walk.RGB(0, 140, 60))
			case st.MasterAt > 0:
				masterLabel.SetText(fmt.Sprintf("○ 连不上主控（%s），沿用 %s前收到的配置继续转发", st.MasterErr, ago(time.Now().Unix()-st.MasterAt)))
				masterLabel.SetTextColor(walk.RGB(200, 120, 0))
			default:
				masterLabel.SetText("○ 正在连接主控… " + st.MasterErr)
				masterLabel.SetTextColor(walk.RGB(200, 40, 40))
			}
			switch {
			case st.TCPPort <= 0:
				tcpLabel.SetText("没开（relay.json 的 tcp_port 是 0）")
				tcpLabel.SetTextColor(walk.RGB(0, 0, 0))
			case st.TCPErr != "":
				tcpLabel.SetText("○ " + st.TCPErr)
				tcpLabel.SetTextColor(walk.RGB(200, 40, 40))
			case !st.TCPReady:
				tcpLabel.SetText(fmt.Sprintf("○ 正在打开 TCP %d…", st.TCPPort))
				tcpLabel.SetTextColor(walk.RGB(200, 120, 0))
			default:
				ip := st.TCPIP
				if ip == "" {
					ip = "还没有板子连过"
				}
				tcpLabel.SetText(fmt.Sprintf("● TCP %d → %s（%s）· 当前 %d 条，累计 %d 条", st.TCPPort, st.TCPTarget, ip, st.TCPActive, st.TCPTotal))
				tcpLabel.SetTextColor(walk.RGB(0, 140, 60))
			}
			connLabel.SetText(fmt.Sprintf("%d 个", st.Sessions))
			trafficLabel.SetText(fmt.Sprintf("板子→节点 %d 包，节点→板子 %d 包", st.In1m, st.Out1m))
			if len(st.FailPorts) > 0 {
				note = fmt.Sprintf("有 %d 个端口打不开（被别的程序占用）：%v", len(st.FailPorts), st.FailPorts)
			}
			boards = boardLines(st)
		} else {
			stateLabel.SetText("○ 已停止")
			stateLabel.SetTextColor(walk.RGB(200, 40, 40))
			masterLabel.SetText("-")
			masterLabel.SetTextColor(walk.RGB(0, 0, 0))
			tcpLabel.SetText("-")
			tcpLabel.SetTextColor(walk.RGB(0, 0, 0))
			connLabel.SetText("-")
			trafficLabel.SetText("-")
			boards = "（转发已停止。主控 3 分钟内会让这些板子自动改回直连所选节点。）"
		}
		if boards != lastBoards {
			lastBoards = boards
			boardView.SetText(boards)
		}
		if running && st.Account != "" && st.Host != "" && st.MasterOK {
			masterLabel.SetText(fmt.Sprintf("● 已连接主控（%s）· 本机公网 IP %s · %d 块板子经这台中转", st.Master, st.Host, len(st.Boards)))
		}
		if !loggingIn {
			showAccount()
		}
		startBtn.SetEnabled(!running)
		stopBtn.SetEnabled(running)
		autoBox.SetChecked(autostartOn())
		noteLabel.SetText(note)
		if text := tailLog(16 * 1024); text != lastLog {
			lastLog = text
			logView.SetText(text)
			logView.SetTextSelection(len(text), len(text))
			logView.ScrollToCaret()
		}
	}

	busy := func(action func() error, done string) {
		go func() {
			err := action()
			mw.Synchronize(func() {
				if err != nil {
					note = err.Error()
				} else {
					note = done
				}
				refresh()
			})
		}()
	}

	err := MainWindow{
		AssignTo: &mw,
		Title:    appTitle,
		Size:     Size{Width: 780, Height: 760},
		MinSize:  Size{Width: 560, Height: 480},
		Font:     Font{Family: "Microsoft YaHei UI", PointSize: 10},
		Layout:   VBox{},
		Children: []Widget{
			Label{Text: "这台只负责把通话转给各板子选的节点。选哪个节点、勾不勾「经中转」，都在手机 App 里设置。"},
			GroupBox{
				Title:  "账号（和手机 App 一样）",
				Layout: Grid{Columns: 4},
				Children: []Widget{
					Label{Text: "服务器地址："}, LineEdit{AssignTo: &serverEdit, Text: defaultServer, ColumnSpan: 3},
					Label{Text: "邮箱："}, LineEdit{AssignTo: &emailEdit},
					Label{Text: "密码："}, LineEdit{AssignTo: &passEdit, PasswordMode: true},
					Label{Text: "中转机名字："}, LineEdit{AssignTo: &nameEdit, Text: "阿里云北京", ToolTipText: "App 里显示为「经中转（名字）」"},
					Label{Text: "公网 IP："}, LineEdit{AssignTo: &ipEdit, CueBanner: "一般留空（自动识别）", ToolTipText: "云服务器的公网 IPv4；留空时主控按这台机器连过来的 IP 认"},
					Label{AssignTo: &accountLabel, Text: "…", ColumnSpan: 4},
					HSpacer{ColumnSpan: 2},
					PushButton{AssignTo: &loginBtn, Text: "登录", OnClicked: func() {
						server, email, password := serverEdit.Text(), emailEdit.Text(), passEdit.Text()
						name, ip := nameEdit.Text(), ipEdit.Text()
						loggingIn = true
						accountLabel.SetText("正在登录…")
						showAccount()
						go func() {
							a, m, err := login(server, email, password, name, ip)
							if err == nil {
								err = saveAccount(dataDir(), a)
							}
							mw.Synchronize(func() {
								loggingIn = false
								passEdit.SetText("")
								if err != nil {
									note = "登录失败：" + err.Error()
								} else {
									note = fmt.Sprintf("登录成功：主控认定本机公网 IP %s，现有 %d 块板子勾了经中转", m.Host, len(m.Endpoints))
								}
								refresh()
							})
						}()
					}},
					PushButton{AssignTo: &logoutBtn, Text: "退出登录", OnClicked: func() {
						if walk.MsgBox(mw, "退出登录", "退出后主控会删掉这台中转机，这个账号勾了「经中转」的板子改回直连所选节点。确定退出？",
							walk.MsgBoxYesNo|walk.MsgBoxIconWarning) == walk.DlgCmdYes {
							busy(func() error { return logout(dataDir()) }, "已退出登录")
						}
					}},
				},
			},
			GroupBox{
				Title:  "状态",
				Layout: Grid{Columns: 2},
				Children: []Widget{
					Label{Text: "运行状态："}, Label{AssignTo: &stateLabel, Text: "…"},
					Label{Text: "主控："}, Label{AssignTo: &masterLabel, Text: "-"},
					Label{Text: "板子控制通道："}, Label{AssignTo: &tcpLabel, Text: "-"},
					Label{Text: "当前连接："}, Label{AssignTo: &connLabel, Text: "-"},
					Label{Text: "最近 1 分钟："}, Label{AssignTo: &trafficLabel, Text: "-"},
				},
			},
			GroupBox{
				Title:  "经这台中转的板子（板子 → 中转 → 节点 → 主控）",
				Layout: VBox{},
				Children: []Widget{
					TextEdit{AssignTo: &boardView, ReadOnly: true, VScroll: true, MinSize: Size{Height: 90}, MaxSize: Size{Height: 140}},
				},
			},
			Composite{
				Layout: HBox{MarginsZero: true},
				Children: []Widget{
					CheckBox{
						AssignTo: &autoBox,
						Text:     "开机自动启动（不用登录也会运行）",
						OnClicked: func() {
							on := autoBox.Checked()
							busy(func() error {
								if on {
									_ = os.Remove(autostartOffFlag())
								} else if err := os.WriteFile(autostartOffFlag(), []byte("1"), 0o644); err != nil {
									return err
								}
								return writeTask(on)
							}, map[bool]string{true: "已打开开机自动启动", false: "已关闭开机自动启动（现在这次还在运行）"}[on])
						},
					},
					HSpacer{},
					PushButton{AssignTo: &startBtn, Text: "启动", OnClicked: func() {
						busy(startTask, "已启动")
					}},
					PushButton{AssignTo: &stopBtn, Text: "停止", OnClicked: func() {
						if walk.MsgBox(mw, "停止转发", "停止后，勾了中转的板子会断一下，主控 3 分钟内让它们改回直连所选节点。确定停止？",
							walk.MsgBoxYesNo|walk.MsgBoxIconWarning) == walk.DlgCmdYes {
							busy(stopTask, "已停止")
						}
					}},
				},
			},
			Label{AssignTo: &noteLabel, Text: note},
			Label{Text: "关掉这个窗口不影响转发。阿里云安全组要放行入方向 UDP 5080、10000-10039 和 TCP 13801。"},
			Label{Text: "日志："},
			TextEdit{AssignTo: &logView, ReadOnly: true, VScroll: true},
		},
	}.Create()
	if err != nil {
		walk.MsgBox(nil, appTitle, "窗口打不开："+err.Error(), walk.MsgBoxIconError)
		return
	}
	if a, err := loadAccount(dataDir()); err == nil {
		serverEdit.SetText(a.Server)
		emailEdit.SetText(a.Email)
		nameEdit.SetText(a.Name)
		ipEdit.SetText(a.PublicIP)
	}
	refresh()
	go func() {
		notes := install()
		mw.Synchronize(func() {
			if len(notes) == 0 {
				note = "已安装，开机任务和防火墙都已就绪"
			} else {
				note = strings.Join(notes, "；")
			}
			refresh()
		})
		for range time.Tick(2 * time.Second) {
			mw.Synchronize(refresh)
		}
	}()
	mw.Run()
}
