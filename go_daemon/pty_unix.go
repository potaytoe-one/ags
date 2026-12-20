//go:build darwin || linux

package main

import (
	"os"
	"os/exec"
	"os/signal"
	"syscall"
	"unsafe"
)

type winsize struct {
	Row    uint16
	Col    uint16
	Xpixel uint16
	Ypixel uint16
}

type ptyHandle struct {
	master *os.File
	cmd    *exec.Cmd
}

func setWinsize(f *os.File, cols, rows int) error {
	if f == nil {
		return nil
	}
	ws := winsize{
		Row: uint16(maxInt(4, minInt(500, rows))),
		Col: uint16(maxInt(10, minInt(500, cols))),
	}
	_, _, errno := syscall.Syscall(
		syscall.SYS_IOCTL,
		f.Fd(),
		syscall.TIOCSWINSZ,
		uintptr(unsafe.Pointer(&ws)),
	)
	if errno != 0 {
		return errno
	}
	return nil
}

func startChildSession(argv []string, dir string, env []string, cols, rows int) (*ptyHandle, error) {
	master, slave, err := openPTY()
	if err != nil {
		return nil, err
	}
	_ = setWinsize(slave, cols, rows)
	_ = setWinsize(master, cols, rows)

	cmd := exec.Command(argv[0], argv[1:]...)
	if dir != "" {
		if st, err := os.Stat(dir); err == nil && st.IsDir() {
			cmd.Dir = dir
		}
	}
	cmd.Env = env
	cmd.Stdin = slave
	cmd.Stdout = slave
	cmd.Stderr = slave
	cmd.SysProcAttr = &syscall.SysProcAttr{
		Setsid:  true,
		Setctty: true,
		Ctty:    0,
	}
	if err := cmd.Start(); err != nil {
		_ = slave.Close()
		_ = master.Close()
		return nil, err
	}
	_ = slave.Close()
	return &ptyHandle{master: master, cmd: cmd}, nil
}

func (h *ptyHandle) Read(p []byte) (int, error) {
	return h.master.Read(p)
}

func (h *ptyHandle) Write(p []byte) (int, error) {
	return h.master.Write(p)
}

func (h *ptyHandle) Resize(cols, rows int) error {
	err := setWinsize(h.master, cols, rows)
	if h.cmd != nil && h.cmd.Process != nil {
		pid := h.cmd.Process.Pid
		if syscall.Kill(-pid, syscall.SIGWINCH) != nil {
			_ = syscall.Kill(pid, syscall.SIGWINCH)
		}
	}
	return err
}

func (h *ptyHandle) PID() int {
	if h.cmd != nil && h.cmd.Process != nil {
		return h.cmd.Process.Pid
	}
	return 0
}

func (h *ptyHandle) Wait() error {
	if h.cmd != nil {
		return h.cmd.Wait()
	}
	return nil
}

func (h *ptyHandle) Terminate() {
	if h.cmd != nil && h.cmd.Process != nil {
		pid := h.cmd.Process.Pid
		if syscall.Kill(-pid, syscall.SIGTERM) != nil {
			_ = syscall.Kill(pid, syscall.SIGTERM)
		}
	}
}

func (h *ptyHandle) Close() {
	if h.master != nil {
		_ = h.master.Close()
	}
}

func isProcessAlive(pid int) bool {
	if pid <= 1 {
		return false
	}
	return syscall.Kill(pid, 0) == nil
}

func detachSysProcAttr() *syscall.SysProcAttr {
	return &syscall.SysProcAttr{Setsid: true}
}

func setupDaemonSignals() {
	signal.Ignore(syscall.SIGHUP, syscall.SIGPIPE)
}
