//go:build windows

package main

import (
	"fmt"
	"os/exec"
	"strconv"
	"strings"
	"syscall"
)

const tcpFirewallName = "SimVoice 阿里云中转（板子控制通道 TCP）"

// 跑 netsh，不弹黑框。
func netsh(args ...string) (string, error) {
	cmd := exec.Command("netsh", args...)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
	out, err := cmd.CombinedOutput()
	return string(out), err
}

// 控制通道端口：删掉以前手工配的 netsh portproxy（它占着同一个端口，且目标 IP 写死），放行防火墙 TCP。
// 后台任务以 SYSTEM 运行，安装时窗口以管理员运行，两处都会调用；重复调用没有副作用。
func prepareTCPPort(port int) []string {
	var notes []string
	p := strconv.Itoa(port)
	for _, kind := range []string{"v4tov4", "v4tov6"} {
		out, _ := netsh("interface", "portproxy", "show", kind)
		for _, addr := range portproxyListenAddrs(out, port) {
			if _, err := netsh("interface", "portproxy", "delete", kind, "listenport="+p, "listenaddress="+addr); err == nil {
				notes = append(notes, fmt.Sprintf("已删除旧的端口转发规则（portproxy %s %s:%d），改由本程序转发", kind, addr, port))
			} else {
				notes = append(notes, fmt.Sprintf("旧的端口转发规则（portproxy %s %s:%d）删不掉：%v", kind, addr, port, err))
			}
		}
	}
	_, _ = netsh("advfirewall", "firewall", "delete", "rule", "name="+tcpFirewallName)
	if out, err := netsh("advfirewall", "firewall", "add", "rule", "name="+tcpFirewallName,
		"dir=in", "action=allow", "protocol=TCP", "localport="+p); err != nil {
		notes = append(notes, fmt.Sprintf("放行 Windows 防火墙 TCP %d 失败：%v %s", port, err, strings.TrimSpace(out)))
	}
	return notes
}
