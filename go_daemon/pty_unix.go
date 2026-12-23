//go:build darwin || linux

package main

import (
	"os"
	"os/exec"
	"os/signal"
	"sync"
	"syscall"
	"time"
	"unsafe"
)

type winsize struct {
	Row    uint16
	Col    uint16
	Xpixel uint16
	Ypixel uint16
}

type ptyHandle struct {
	master    *os.File
	cmd       *exec.Cmd
	doneCh    chan struct{}
	doneOnce  sync.Once
	closeOnce sync.Once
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
	return &ptyHandle{master: master, cmd: cmd, doneCh: make(chan struct{})}, nil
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
	var err error
	if h.cmd != nil {
		err = h.cmd.Wait()
	}
	if h.doneCh != nil {
		h.doneOnce.Do(func() {
			close(h.doneCh)
		})
	}
	return err
}

func (h *ptyHandle) Terminate() {
	if h.cmd != nil && h.cmd.Process != nil {
		pid := h.cmd.Process.Pid
		if syscall.Kill(-pid, syscall.SIGHUP) != nil {
			_ = syscall.Kill(pid, syscall.SIGHUP)
		}
		if syscall.Kill(-pid, syscall.SIGTERM) != nil {
			_ = syscall.Kill(pid, syscall.SIGTERM)
		}
	}
}

func (h *ptyHandle) Close() {
	h.closeOnce.Do(func() {
		h.Terminate()
		if h.master != nil {
			_ = h.master.Close()
		}
		if h.doneCh != nil && h.cmd != nil && h.cmd.Process != nil {
			select {
			case <-h.doneCh:
				return
			case <-time.After(340 * time.Millisecond):
				pid := h.cmd.Process.Pid
				if syscall.Kill(-pid, syscall.SIGKILL) != nil {
					_ = syscall.Kill(pid, syscall.SIGKILL)
				}
				select {
				case <-h.doneCh:
				case <-time.After(160 * time.Millisecond):
				}
			}
		}
	})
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
