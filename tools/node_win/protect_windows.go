//go:build windows

package main

import (
	"unsafe"

	"golang.org/x/sys/windows"
)

// 本机加密（DPAPI，LOCAL_MACHINE 范围）：这台电脑上的程序能解开（后台 SYSTEM 任务、管理员窗口都行），拷到别的电脑解不开。
const cryptprotectLocalMachine = 0x4

func blob(data []byte) *windows.DataBlob {
	if len(data) == 0 {
		return &windows.DataBlob{}
	}
	return &windows.DataBlob{Size: uint32(len(data)), Data: &data[0]}
}

func fromBlob(b *windows.DataBlob) []byte {
	out := make([]byte, b.Size)
	copy(out, unsafe.Slice(b.Data, b.Size))
	windows.LocalFree(windows.Handle(unsafe.Pointer(b.Data)))
	return out
}

func protect(data []byte) ([]byte, error) {
	var out windows.DataBlob
	if err := windows.CryptProtectData(blob(data), nil, nil, 0, nil, cryptprotectLocalMachine, &out); err != nil {
		return nil, err
	}
	return fromBlob(&out), nil
}

func unprotect(data []byte) ([]byte, error) {
	var out windows.DataBlob
	if err := windows.CryptUnprotectData(blob(data), nil, nil, 0, nil, cryptprotectLocalMachine, &out); err != nil {
		return nil, err
	}
	return fromBlob(&out), nil
}
