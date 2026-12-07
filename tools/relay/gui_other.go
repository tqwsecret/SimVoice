//go:build !windows

package main

// 非 Windows（Mac 上调试转发）：没有窗口，直接前台运行、日志打到终端。
func runGUI() { runBackground(true) }
