//go:build darwin

package main

import (
	"bytes"
	"fmt"
	"os"
	"syscall"
	"unsafe"
)

const (
	tiocptygrant = 0x20007454 // _IO('t', 84)
	tiocptygname = 0x40807453 // _IOC(IOC_OUT, 't', 83, 128)
	tiocptyunlk  = 0x20007452 // _IO('t', 82)
)

func openPTY() (*os.File, *os.File, error) {
	ptmx, err := os.OpenFile("/dev/ptmx", os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		return nil, nil, fmt.Errorf("open /dev/ptmx: %w", err)
	}
	fd := ptmx.Fd()

	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, fd, tiocptygrant, 0); errno != 0 {
		ptmx.Close()
		return nil, nil, fmt.Errorf("TIOCPTYGRANT: %w", errno)
	}
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, fd, tiocptyunlk, 0); errno != 0 {
		ptmx.Close()
		return nil, nil, fmt.Errorf("TIOCPTYUNLK: %w", errno)
	}

	var sname [128]byte
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, fd, tiocptygname, uintptr(unsafe.Pointer(&sname[0]))); errno != 0 {
		ptmx.Close()
		return nil, nil, fmt.Errorf("TIOCPTYGNAME: %w", errno)
	}
	nul := bytes.IndexByte(sname[:], 0)
	if nul < 0 {
		nul = len(sname)
	}
	ttyPath := string(sname[:nul])

	tty, err := os.OpenFile(ttyPath, os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		ptmx.Close()
		return nil, nil, fmt.Errorf("open slave %s: %w", ttyPath, err)
	}
	return ptmx, tty, nil
}
