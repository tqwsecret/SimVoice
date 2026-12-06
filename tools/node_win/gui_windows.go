//go:build windows

package main

// 状态窗口：第一次打开自动安装（复制到 ProgramData、放行防火墙、建开机计划任务并启动），
// 之后只是看状态、开关「开机自动启动」、启动 / 停止后台转发。关掉窗口不影响转发。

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

const taskName = "SimVoice国内节点"

func installedExe() string { return filepath.Join(dataDir(), "SimVoiceNode.exe") }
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
<RegistrationInfo><Description>SimVoice 国内节点：通话转发（后台运行）</Description></RegistrationInfo>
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
	for i := 0; i < 20; i++ { // 等进程真的退出、端口释放
		if _, running := readStatus(); !running {
			break
		}
		time.Sleep(250 * time.Millisecond)
	}
	return err
}

func openFirewall(cfg config) error {
	ports := fmt.Sprintf("%d,%d-%d", cfg.SIPPort, cfg.RTPStart, cfg.RTPEnd)
	_ = runHidden("netsh", "advfirewall", "firewall", "delete", "rule", "name=SimVoice 国内节点")
	return runHidden("netsh", "advfirewall", "firewall", "add", "rule", "name=SimVoice 国内节点",
		"dir=in", "action=allow", "protocol=UDP", "localport="+ports)
}

// 安装 / 升级：exe 复制到 ProgramData（下载目录里的文件可以删），建计划任务、放行防火墙，没在运行就启动。
func install() []string {
	var notes []string
	dir := dataDir()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return []string{"建目录失败：" + err.Error()}
	}
	self, _ := os.Executable()
	target := installedExe()
	if !strings.EqualFold(filepath.Clean(self), filepath.Clean(target)) && fileHash(self) != fileHash(target) {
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
	if err := openFirewall(loadConfig(dir)); err != nil {
		notes = append(notes, "放行 Windows 防火墙失败："+err.Error())
	}
	if _, running := readStatus(); !running {
		if err := startTask(); err != nil {
			notes = append(notes, "启动失败："+err.Error())
		}
	}
	return notes
}

func tailLog(max int) string {
	data, err := os.ReadFile(filepath.Join(dataDir(), "node.log"))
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

func runGUI() {
	var mw *walk.MainWindow
	var stateLabel, targetLabel, connLabel, trafficLabel, noteLabel *walk.Label
	var autoBox *walk.CheckBox
	var startBtn, stopBtn *walk.PushButton
	var logView *walk.TextEdit
	lastLog := ""
	note := "正在检查安装…"

	refresh := func() {
		st, running := readStatus()
		if running {
			stateLabel.SetText(fmt.Sprintf("● 运行中（已运行 %s，版本 %s）", ago(time.Now().Unix()-st.Since), st.Version))
			stateLabel.SetTextColor(walk.RGB(0, 140, 60))
			targetLabel.SetText(fmt.Sprintf("%s（%s）", st.Target, st.TargetIP))
			connLabel.SetText(fmt.Sprintf("%d 个", st.Sessions))
			trafficLabel.SetText(fmt.Sprintf("板子→节点 %d 包，节点→板子 %d 包", st.In1m, st.Out1m))
			if len(st.FailPorts) > 0 {
				note = fmt.Sprintf("有 %d 个端口打不开（被别的程序占用）：%v", len(st.FailPorts), st.FailPorts)
			}
		} else {
			stateLabel.SetText("○ 已停止")
			stateLabel.SetTextColor(walk.RGB(200, 40, 40))
			connLabel.SetText("-")
			trafficLabel.SetText("-")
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

	cfg := defaults()
	err := MainWindow{
		AssignTo: &mw,
		Title:    "SimVoice 国内节点",
		Size:     Size{Width: 640, Height: 520},
		MinSize:  Size{Width: 480, Height: 400},
		Font:     Font{Family: "Microsoft YaHei UI", PointSize: 10},
		Layout:   VBox{},
		Children: []Widget{
			GroupBox{
				Title:  "状态",
				Layout: Grid{Columns: 2},
				Children: []Widget{
					Label{Text: "运行状态："}, Label{AssignTo: &stateLabel, Text: "…"},
					Label{Text: "通话交给："}, Label{AssignTo: &targetLabel, Text: cfg.Target},
					Label{Text: "当前连接："}, Label{AssignTo: &connLabel, Text: "-"},
					Label{Text: "最近 1 分钟："}, Label{AssignTo: &trafficLabel, Text: "-"},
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
						if walk.MsgBox(mw, "停止转发", "停止后，选了国内节点的板子会打不了电话。确定停止？",
							walk.MsgBoxYesNo|walk.MsgBoxIconWarning) == walk.DlgCmdYes {
							busy(stopTask, "已停止")
						}
					}},
				},
			},
			Label{AssignTo: &noteLabel, Text: note},
			Label{Text: "关掉这个窗口不影响转发。阿里云安全组要放行入方向 UDP 5080 和 10000-10039。"},
			Label{Text: "日志："},
			TextEdit{AssignTo: &logView, ReadOnly: true, VScroll: true},
		},
	}.Create()
	if err != nil {
		walk.MsgBox(nil, "SimVoice 国内节点", "窗口打不开："+err.Error(), walk.MsgBoxIconError)
		return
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
