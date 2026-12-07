package main

// 命令行登录（Linux 用；Windows 在状态窗口里登录）：
//
//	sudo SimVoiceRelay --login --server https://主控域名 --email 邮箱 [--name 名字] [--ip 公网IP]
//
// 密码从环境变量 SIMVOICE_PASSWORD 读，没有就从标准输入读一行（不会写进命令历史）。
// 和窗口登录一样：密码只用一次换 token，存在数据目录的 account.json（Linux 上权限 600）。

import (
	"bufio"
	"flag"
	"fmt"
	"os"
	"strings"
)

func cliLogin(args []string) int {
	fs := flag.NewFlagSet("--login", flag.ContinueOnError)
	server := fs.String("server", "", "主控地址")
	email := fs.String("email", "", "邮箱")
	name := fs.String("name", "", "这台中转的名字（可不填）")
	ip := fs.String("ip", "", "公网 IPv4（可不填，自动识别）")
	if err := fs.Parse(args); err != nil || *server == "" || *email == "" {
		fmt.Fprintln(os.Stderr, "用法：SimVoiceRelay --login --server https://主控域名 --email 邮箱 [--name 名字] [--ip 公网IP]")
		return 2
	}
	password := os.Getenv("SIMVOICE_PASSWORD")
	if password == "" {
		fmt.Fprint(os.Stderr, "密码：")
		line, _ := bufio.NewReader(os.Stdin).ReadString('\n')
		password = strings.TrimRight(line, "\r\n")
	}
	a, _, err := login(*server, *email, password, *name, *ip)
	if err == nil {
		dir := dataDir()
		_ = os.MkdirAll(dir, 0o755)
		err = saveAccount(dir, a)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "登录失败：", err)
		return 1
	}
	fmt.Println("已登录：", a.Email, "，数据目录", dataDir())
	return 0
}
