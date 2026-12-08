//go:build !windows

package main

// 非 Windows（只用于在 Mac/Linux 上跑测试）：没有 portproxy 和 Windows 防火墙要处理。
func prepareTCPPort(port int) []string { return nil }
