//go:build !windows

package main

// 非 Windows（只用于在 Mac/Linux 上跑测试）：不加密，文件权限 600。
func protect(data []byte) ([]byte, error)   { return append([]byte(nil), data...), nil }
func unprotect(data []byte) ([]byte, error) { return append([]byte(nil), data...), nil }
