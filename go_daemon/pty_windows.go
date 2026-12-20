//go:build windows

package main

import (
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"unicode/utf16"
	"unsafe"
)

var (
	kernel32                          = syscall.NewLazyDLL("kernel32.dll")
	procCreatePseudoConsole           = kernel32.NewProc("CreatePseudoConsole")
	procResizePseudoConsole           = kernel32.NewProc("ResizePseudoConsole")
	procClosePseudoConsole            = kernel32.NewProc("ClosePseudoConsole")
	procInitializeProcThreadAttrList  = kernel32.NewProc("InitializeProcThreadAttributeList")
	procUpdateProcThreadAttribute     = kernel32.NewProc("UpdateProcThreadAttribute")
	procDeleteProcThreadAttributeList = kernel32.NewProc("DeleteProcThreadAttributeList")
	procCreateProcessW                = kernel32.NewProc("CreateProcessW")
)

const (
	extendedStartupInfoPresent         = 0x00080000
	createUnicodeEnvironment           = 0x00000400
	detachedProcessFlag                = 0x00000008
	createNewProcessGroupFlag          = 0x00000200
	procThreadAttributePseudoConsole   = 0x00020016
	processQueryLimitedInformationFlag = 0x00001000
	stillActiveExitCode                = 259
)

type startupInfoExW struct {
	StartupInfo   syscall.StartupInfo
	AttributeList *byte
}

type ptyHandle struct {
	hPC       syscall.Handle
	inWrite   *os.File
	outRead   *os.File
	procH     syscall.Handle
	threadH   syscall.Handle
	pid       int
	attrBuf   []byte
	closeOnce sync.Once
}

func packCoord(cols, rows int) uintptr {
	c := uint16(maxInt(10, minInt(500, cols)))
	r := uint16(maxInt(4, minInt(500, rows)))
	return uintptr(uint32(c) | (uint32(r) << 16))
}

func buildUTF16EnvBlock(env []string) (*uint16, error) {
	if len(env) == 0 {
		return nil, nil
	}
	var u16 []uint16
	for _, kv := range env {
		if strings.IndexByte(kv, 0) >= 0 || kv == "" {
			continue
		}
		u16 = append(u16, utf16.Encode([]rune(kv))...)
		u16 = append(u16, 0)
	}
	u16 = append(u16, 0)
	return &u16[0], nil
}

func buildWindowsCommandLine(argv []string) string {
	if len(argv) == 0 {
		return "cmd.exe"
	}
	exe := argv[0]
	if resolved, err := exec.LookPath(exe); err == nil && resolved != "" {
		exe = resolved
	}
	lower := strings.ToLower(exe)
	var parts []string
	if strings.HasSuffix(lower, ".cmd") || strings.HasSuffix(lower, ".bat") {
		comspec := os.Getenv("COMSPEC")
		if comspec == "" {
			comspec = "cmd.exe"
		}
		parts = append(parts, syscall.EscapeArg(comspec), "/d", "/c", syscall.EscapeArg(exe))
		for _, a := range argv[1:] {
			parts = append(parts, syscall.EscapeArg(a))
		}
		return strings.Join(parts, " ")
	}
	parts = append(parts, syscall.EscapeArg(exe))
	for _, a := range argv[1:] {
		parts = append(parts, syscall.EscapeArg(a))
	}
	return strings.Join(parts, " ")
}

func startChildSession(argv []string, dir string, env []string, cols, rows int) (*ptyHandle, error) {
	if err := procCreatePseudoConsole.Find(); err != nil {
		return nil, fmt.Errorf("Windows ConPTY requires Windows 10 1809+ / Windows 11: %w", err)
	}

	var ptyInRead, ptyInWrite syscall.Handle
	if err := syscall.CreatePipe(&ptyInRead, &ptyInWrite, nil, 0); err != nil {
		return nil, fmt.Errorf("CreatePipe stdin: %w", err)
	}
	var ptyOutRead, ptyOutWrite syscall.Handle
	if err := syscall.CreatePipe(&ptyOutRead, &ptyOutWrite, nil, 0); err != nil {
		_ = syscall.CloseHandle(ptyInRead)
		_ = syscall.CloseHandle(ptyInWrite)
		return nil, fmt.Errorf("CreatePipe stdout: %w", err)
	}

	var hPC syscall.Handle
	hr, _, _ := procCreatePseudoConsole.Call(
		packCoord(cols, rows),
		uintptr(ptyInRead),
		uintptr(ptyOutWrite),
		0,
		uintptr(unsafe.Pointer(&hPC)),
	)
	_ = syscall.CloseHandle(ptyInRead)
	_ = syscall.CloseHandle(ptyOutWrite)
	if hr != 0 {
		_ = syscall.CloseHandle(ptyInWrite)
		_ = syscall.CloseHandle(ptyOutRead)
		return nil, fmt.Errorf("CreatePseudoConsole HRESULT 0x%x", hr)
	}

	var attrSize uintptr
	_, _, _ = procInitializeProcThreadAttrList.Call(0, 1, 0, uintptr(unsafe.Pointer(&attrSize)))
	if attrSize == 0 {
		attrSize = 128
	}
	attrBuf := make([]byte, attrSize)
	r1, _, e1 := procInitializeProcThreadAttrList.Call(
		uintptr(unsafe.Pointer(&attrBuf[0])),
		1,
		0,
		uintptr(unsafe.Pointer(&attrSize)),
	)
	if r1 == 0 {
		_, _, _ = procClosePseudoConsole.Call(uintptr(hPC))
		_ = syscall.CloseHandle(ptyInWrite)
		_ = syscall.CloseHandle(ptyOutRead)
		return nil, fmt.Errorf("InitializeProcThreadAttributeList: %v", e1)
	}

	r2, _, e2 := procUpdateProcThreadAttribute.Call(
		uintptr(unsafe.Pointer(&attrBuf[0])),
		0,
		procThreadAttributePseudoConsole,
		uintptr(hPC),
		unsafe.Sizeof(hPC),
		0,
		0,
	)
	if r2 == 0 {
		_, _, _ = procDeleteProcThreadAttributeList.Call(uintptr(unsafe.Pointer(&attrBuf[0])))
		_, _, _ = procClosePseudoConsole.Call(uintptr(hPC))
		_ = syscall.CloseHandle(ptyInWrite)
		_ = syscall.CloseHandle(ptyOutRead)
		return nil, fmt.Errorf("UpdateProcThreadAttribute(PSEUDOCONSOLE): %v", e2)
	}

	var siEx startupInfoExW
	siEx.StartupInfo.Cb = uint32(unsafe.Sizeof(siEx))
	siEx.AttributeList = &attrBuf[0]

	cmdLineStr := buildWindowsCommandLine(argv)
	cmdLineU16, err := syscall.UTF16PtrFromString(cmdLineStr)
	if err != nil {
		_, _, _ = procDeleteProcThreadAttributeList.Call(uintptr(unsafe.Pointer(&attrBuf[0])))
		_, _, _ = procClosePseudoConsole.Call(uintptr(hPC))
		_ = syscall.CloseHandle(ptyInWrite)
		_ = syscall.CloseHandle(ptyOutRead)
		return nil, err
	}

	var cwdPtr *uint16
	if dir != "" {
		if st, err := os.Stat(dir); err == nil && st.IsDir() {
			cwdPtr, _ = syscall.UTF16PtrFromString(dir)
		}
	}
	envPtr, _ := buildUTF16EnvBlock(env)

	var pi syscall.ProcessInformation
	r3, _, e3 := procCreateProcessW.Call(
		0,
		uintptr(unsafe.Pointer(cmdLineU16)),
		0,
		0,
		0,
		extendedStartupInfoPresent|createUnicodeEnvironment,
		uintptr(unsafe.Pointer(envPtr)),
		uintptr(unsafe.Pointer(cwdPtr)),
		uintptr(unsafe.Pointer(&siEx.StartupInfo)),
		uintptr(unsafe.Pointer(&pi)),
	)
	if r3 == 0 {
		_, _, _ = procDeleteProcThreadAttributeList.Call(uintptr(unsafe.Pointer(&attrBuf[0])))
		_, _, _ = procClosePseudoConsole.Call(uintptr(hPC))
		_ = syscall.CloseHandle(ptyInWrite)
		_ = syscall.CloseHandle(ptyOutRead)
		return nil, fmt.Errorf("CreateProcessW(%s): %v", cmdLineStr, e3)
	}

	return &ptyHandle{
		hPC:     hPC,
		inWrite: os.NewFile(uintptr(ptyInWrite), "conpty-in"),
		outRead: os.NewFile(uintptr(ptyOutRead), "conpty-out"),
		procH:   pi.Process,
		threadH: pi.Thread,
		pid:     int(pi.ProcessId),
		attrBuf: attrBuf,
	}, nil
}

func (h *ptyHandle) Read(p []byte) (int, error) {
	return h.outRead.Read(p)
}

func (h *ptyHandle) Write(p []byte) (int, error) {
	return h.inWrite.Write(p)
}

func (h *ptyHandle) Resize(cols, rows int) error {
	if h.hPC == 0 {
		return nil
	}
	hr, _, _ := procResizePseudoConsole.Call(uintptr(h.hPC), packCoord(cols, rows))
	if hr != 0 {
		return fmt.Errorf("ResizePseudoConsole HRESULT 0x%x", hr)
	}
	return nil
}

func (h *ptyHandle) PID() int {
	return h.pid
}

func (h *ptyHandle) Wait() error {
	if h.procH != 0 {
		_, err := syscall.WaitForSingleObject(h.procH, syscall.INFINITE)
		return err
	}
	return nil
}

func (h *ptyHandle) Terminate() {
	if h.pid > 1 {
		_ = exec.Command("taskkill", "/F", "/T", "/PID", strconv.Itoa(h.pid)).Run()
	}
	if h.procH != 0 {
		_ = syscall.TerminateProcess(h.procH, 1)
	}
}

func (h *ptyHandle) Close() {
	h.closeOnce.Do(func() {
		if h.hPC != 0 {
			_, _, _ = procClosePseudoConsole.Call(uintptr(h.hPC))
			h.hPC = 0
		}
		if len(h.attrBuf) > 0 {
			_, _, _ = procDeleteProcThreadAttributeList.Call(uintptr(unsafe.Pointer(&h.attrBuf[0])))
			h.attrBuf = nil
		}
		if h.inWrite != nil {
			_ = h.inWrite.Close()
		}
		if h.outRead != nil {
			_ = h.outRead.Close()
		}
		if h.threadH != 0 {
			_ = syscall.CloseHandle(h.threadH)
			h.threadH = 0
		}
		if h.procH != 0 {
			_ = syscall.CloseHandle(h.procH)
			h.procH = 0
		}
	})
}

func isProcessAlive(pid int) bool {
	if pid <= 1 {
		return false
	}
	h, err := syscall.OpenProcess(processQueryLimitedInformationFlag, false, uint32(pid))
	if err != nil {
		return false
	}
	defer syscall.CloseHandle(h)
	var code uint32
	if err := syscall.GetExitCodeProcess(h, &code); err != nil {
		return false
	}
	return code == stillActiveExitCode
}

func detachSysProcAttr() *syscall.SysProcAttr {
	return &syscall.SysProcAttr{
		CreationFlags: detachedProcessFlag | createNewProcessGroupFlag,
	}
}

func setupDaemonSignals() {
	signal.Ignore(syscall.SIGHUP)
}
