package main

import (
	"bufio"
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}

type serveConfig struct {
	binPath            string
	provider           string
	cid                string
	shortKey           string
	title              string
	workspace          string
	initialPrompt      string
	cols               int
	rows               int
	forkSession        bool
	autoApprove        bool
	autoSlash          string
	parentCID          string
	respawnParentCID   string
	respawnParentTitle string
	extraDirs          []string
}

type rawClient struct {
	id      int
	conn    net.Conn
	ttyPath string
	tx      chan []byte
	closed  chan struct{}
	once    sync.Once
}

func (rc *rawClient) close() {
	rc.once.Do(func() {
		close(rc.closed)
		_ = rc.conn.Close()
	})
}

func isRealExternalTTY(ttyVal string) bool {
	t := strings.TrimSpace(ttyVal)
	if t == "" || t == "/dev/tty" || t == "/dev/null" {
		return false
	}
	if strings.HasPrefix(t, "win-console:") {
		pidStr := strings.TrimSpace(strings.TrimPrefix(t, "win-console:"))
		if pid, err := strconv.Atoi(pidStr); err == nil && pid > 1 {
			return isProcessAlive(pid)
		}
		return runtime.GOOS == "windows"
	}
	if !strings.HasPrefix(t, "/dev/tty") && !strings.HasPrefix(t, "/dev/pts/") {
		return false
	}
	_, err := os.Stat(t)
	return err == nil
}

type daemonServer struct {
	cfg      serveConfig
	tabsDir  string
	sockPath string
	tcpAddr  string
	metaPath string

	pty *ptyHandle

	mu                sync.Mutex
	vt                *VTScreen
	rawClients        map[int]*rawClient
	nextClientID      int
	aliasSockPath     string
	aliasMetaPath     string
	startedAt         float64
	firstOutTs        float64
	lastOutTs         float64
	lastInTs          float64
	lastTypeEchoTs    float64
	lastSubmitTs      float64
	lastResizeTs      float64
	recentOutBytes    int
	lastResizeMono    time.Time
	pendingResize     *[2]int
	pendingResizeFrom time.Time

	resolvedCID         string
	parentExclude       string
	effParentCID        string
	autoSlashStage      int
	postSlashPromptSent bool
	autoSlashSentTs     float64
	resolvedAtTs        float64
	parentRespawned     bool
	autoApproveEnabled  bool
	waitingDecision     bool
	decisionText        string
	lastAutoApproveTs   float64

	doneCh   chan struct{}
	doneOnce sync.Once
}

func nowSec() float64 {
	return float64(time.Now().UnixNano()) / 1e9
}

func (d *daemonServer) signalStop() {
	d.doneOnce.Do(func() {
		close(d.doneCh)
	})
}

func (d *daemonServer) externalRawClientsLocked() []*rawClient {
	var out []*rawClient
	for _, rc := range d.rawClients {
		if isRealExternalTTY(rc.ttyPath) {
			out = append(out, rc)
		}
	}
	return out
}

func (d *daemonServer) isGenuinelyBusyLocked(nowW float64) bool {
	if (nowW-d.lastTypeEchoTs) < 0.55 && d.lastSubmitTs < d.lastTypeEchoTs && d.recentOutBytes < 1800 {
		return false
	}
	if (nowW-d.lastResizeTs) < 1.8 && d.lastSubmitTs < d.lastResizeTs {
		return false
	}
	return (nowW-d.lastOutTs) < 1.25 && d.recentOutBytes > 420
}

func (d *daemonServer) reportedCIDLocked() string {
	if d.cfg.forkSession || d.cfg.autoSlash != "" {
		return d.resolvedCID
	}
	if d.resolvedCID != "" {
		return d.resolvedCID
	}
	return d.cfg.cid
}

func (d *daemonServer) writeMetaLocked() {
	ext := d.externalRawClientsLocked()
	detTTY := ""
	if len(ext) > 0 {
		detTTY = ext[len(ext)-1].ttyPath
	}
	nowW := nowSec()
	meta := map[string]any{
		"pid":         os.Getpid(),
		"child_pid":   d.pty.PID(),
		"key":         d.cfg.shortKey,
		"cid":         d.reportedCIDLocked(),
		"parent_cid":  d.effParentCID,
		"title":       d.cfg.title,
		"workspace":   d.cfg.workspace,
		"provider":    d.cfg.provider,
		"tty":         detTTY,
		"detached":    len(ext) > 0,
		"sock":        d.sockPath,
		"tcp_addr":    d.tcpAddr,
		"started_at":  d.startedAt,
		"last_out_ts":      d.lastOutTs,
		"last_in_ts":       d.lastInTs,
		"busy":             d.isGenuinelyBusyLocked(nowW),
		"waiting_decision": d.waitingDecision,
		"decision_text":    d.decisionText,
		"auto_approve":     d.autoApproveEnabled,
		"daemon":           true,
		"engine":           "go",
	}
	payload, err := json.Marshal(meta)
	if err != nil {
		return
	}
	targets := []string{d.metaPath}
	if d.aliasMetaPath != "" {
		targets = append(targets, d.aliasMetaPath)
	}
	for _, mp := range targets {
		tmp := fmt.Sprintf("%s.%d.tmp", mp, os.Getpid())
		if os.WriteFile(tmp, payload, 0o600) == nil {
			_ = os.Rename(tmp, mp)
		}
	}
}

func (d *daemonServer) resizePTYLocked(newC, newR int) {
	newC = maxInt(16, minInt(400, newC))
	newR = maxInt(5, minInt(200, newR))
	if newC == d.vt.Cols && newR == d.vt.Rows {
		return
	}
	d.lastResizeMono = time.Now()
	d.lastResizeTs = nowSec()
	d.vt.Resize(newC, newR)
	_ = d.pty.Resize(newC, newR)
}

func (d *daemonServer) requestResizePTYLocked(newC, newR int, immediate bool) {
	newC = maxInt(16, minInt(400, newC))
	newR = maxInt(5, minInt(200, newR))
	if newC == d.vt.Cols && newR == d.vt.Rows {
		d.pendingResize = nil
		d.pendingResizeFrom = time.Time{}
		return
	}
	tooSoon := !d.lastResizeMono.IsZero() && time.Since(d.lastResizeMono) < 120*time.Millisecond
	if !immediate && tooSoon {
		if d.pendingResize == nil {
			d.pendingResizeFrom = time.Now()
		}
		d.pendingResize = &[2]int{newC, newR}
		return
	}
	d.pendingResize = nil
	d.pendingResizeFrom = time.Time{}
	d.resizePTYLocked(newC, newR)
}

func (d *daemonServer) writeMaster(data []byte) {
	if len(data) == 0 || d.pty == nil {
		return
	}
	_, _ = d.pty.Write(data)
}

func (d *daemonServer) spawnParentIfNeeded() {
	d.mu.Lock()
	if d.cfg.respawnParentCID == "" || d.parentRespawned {
		d.mu.Unlock()
		return
	}
	d.parentRespawned = true
	pCID := d.cfg.respawnParentCID
	pTitle := d.cfg.respawnParentTitle
	if pTitle == "" {
		pTitle = shortSessionKey(pCID)
	}
	cols, rows := d.vt.Cols, d.vt.Rows
	d.mu.Unlock()

	exe, err := os.Executable()
	if err != nil {
		return
	}
	pKey := shortSessionKey(pCID)
	c := exec.Command(
		exe,
		"serve",
		"--bin", d.cfg.binPath,
		"--provider", d.cfg.provider,
		"--cid", pCID,
		"--key", pKey,
		"--title", pTitle,
		"--workspace", d.cfg.workspace,
		"--cols", strconv.Itoa(cols),
		"--rows", strconv.Itoa(rows),
	)
	c.Dir = d.cfg.workspace
	c.SysProcAttr = detachSysProcAttr()
	_ = c.Start()
}

func (d *daemonServer) ptyReadLoop() {
	defer d.signalStop()
	readBuf := make([]byte, 65536)
	for {
		n, err := d.pty.Read(readBuf)
		if n > 0 {
			chunk := make([]byte, n)
			copy(chunk, readBuf[:n])

			d.mu.Lock()
			nowW := nowSec()
			if d.firstOutTs <= 0 {
				d.firstOutTs = nowW
			}
			d.lastOutTs = nowW
			if (nowW-d.lastTypeEchoTs) > 0.45 || len(chunk) > 1200 || d.lastSubmitTs >= d.lastTypeEchoTs {
				d.recentOutBytes += len(chunk)
			}
			d.vt.Feed(chunk)
			replies := d.vt.PopReplies()
			hasExt := len(d.externalRawClientsLocked()) > 0
			var targets []*rawClient
			for _, rc := range d.rawClients {
				targets = append(targets, rc)
			}
			d.mu.Unlock()

			if len(replies) > 0 && !hasExt {
				d.writeMaster(replies)
			}
			for _, rc := range targets {
				select {
				case rc.tx <- chunk:
				case <-rc.closed:
				default:
					// Client stalled behind 256 queued chunks (~8MB+): drop stale client safely
					rc.close()
				}
			}
		}
		if err != nil {
			return
		}
	}
}

func (d *daemonServer) housekeepingLoop() {
	ticker := time.NewTicker(90 * time.Millisecond)
	defer ticker.Stop()

	lastDecay := time.Now()
	lastProbe := time.Time{}
	lastDecisionCheck := time.Time{}

	for {
		select {
		case <-d.doneCh:
			return
		case <-ticker.C:
			nowT := time.Now()
			nowW := nowSec()

			d.mu.Lock()
			if nowT.Sub(lastDecay) >= 800*time.Millisecond {
				d.recentOutBytes = int(float64(d.recentOutBytes) * 0.35)
				lastDecay = nowT
				if d.lastOutTs > 0 && (nowW-d.lastOutTs) < 4.0 {
					d.writeMetaLocked()
				}
			}

			// Detect paused tool-approval / decision prompts & apply safeguarded Auto-Approve when armed
			var autoApproveBytes []byte
			if d.firstOutTs > 0 && (lastDecisionCheck.IsZero() || nowT.Sub(lastDecisionCheck) >= 220*time.Millisecond) {
				lastDecisionCheck = nowT
				recentlyAnswered := d.lastSubmitTs > 0 && (nowW-d.lastSubmitTs) < 1.25 && d.lastOutTs <= d.lastSubmitTs+0.05
				if !recentlyAnswered && !d.isGenuinelyBusyLocked(nowW) && (nowW-d.lastOutTs) >= 0.45 {
					var nonBlank []string
					for r := 0; r < d.vt.Rows; r++ {
						ln := strings.TrimSpace(rowPlainText(d.vt.Grid[r]))
						if ln != "" {
							nonBlank = append(nonBlank, ln)
						}
					}
					tailRows := nonBlank
					if len(tailRows) > 16 {
						tailRows = tailRows[len(tailRows)-16:]
					}
					isWait, dTxt, appKeys := detectVTDecisionPrompt(tailRows, d.cfg.provider)
					if isWait && d.autoApproveEnabled && appKeys != "" {
						danger := checkDangerousApproval(tailRows)
						if danger != "" {
							dTxt = "SAFEGUARD PAUSED (" + danger + "): " + dTxt
						} else if (nowW - d.lastAutoApproveTs) >= 1.4 {
							autoApproveBytes = []byte(appKeys)
							d.lastAutoApproveTs = nowW
							d.lastInTs = nowW
							d.lastSubmitTs = nowW
							isWait = false
							dTxt = ""
						}
					}
					if isWait != d.waitingDecision || dTxt != d.decisionText {
						d.waitingDecision = isWait
						d.decisionText = dTxt
						d.writeMetaLocked()
					}
				} else if d.waitingDecision {
					d.waitingDecision = false
					d.decisionText = ""
					d.writeMetaLocked()
				}
			}

			if d.pendingResize != nil {
				if nowT.Sub(d.lastResizeMono) >= 120*time.Millisecond ||
					(!d.pendingResizeFrom.IsZero() && nowT.Sub(d.pendingResizeFrom) >= 250*time.Millisecond) {
					pc, pr := d.pendingResize[0], d.pendingResize[1]
					d.pendingResize = nil
					d.pendingResizeFrom = time.Time{}
					d.resizePTYLocked(pc, pr)
				}
			}

			// Two-stage non-blocking `/fork` injection once `agy` prompt renders
			var toWrite []byte
			var sleepWrite []byte
			if d.autoSlashStage == 0 && d.firstOutTs > 0 {
				quietFor := nowW - d.lastOutTs
				sinceFirst := nowW - d.firstOutTs
				promptReady := d.vt.HasPrompt(d.cfg.provider)
				onTrust := d.vt.IsTrustPrompt()
				if !onTrust && ((promptReady && quietFor >= 0.28) || sinceFirst >= 25.0) {
					toWrite = []byte(strings.TrimSpace(d.cfg.autoSlash))
					d.autoSlashStage = 1
					d.autoSlashSentTs = nowW
					d.lastInTs = nowW
				}
			} else if d.autoSlashStage == 1 && (nowW-d.autoSlashSentTs) >= 0.22 {
				toWrite = []byte("\r")
				d.autoSlashStage = 2
				d.autoSlashSentTs = nowW
				d.lastInTs = nowW
			} else if d.autoSlashStage == 2 && d.resolvedCID == "" && d.autoSlashSentTs > 0 && (nowW-d.autoSlashSentTs) >= 2.8 {
				var tailSB strings.Builder
				for r := maxInt(0, d.vt.Rows-8); r < d.vt.Rows; r++ {
					tailSB.WriteString(strings.TrimSpace(rowPlainText(d.vt.Grid[r])))
					tailSB.WriteByte('\n')
				}
				if strings.Contains(tailSB.String(), strings.TrimSpace(d.cfg.autoSlash)) {
					toWrite = []byte("\r")
					d.autoSlashStage = 3
					d.lastInTs = nowW
				} else if d.vt.HasPrompt(d.cfg.provider) && (nowW-d.lastOutTs) >= 0.30 {
					toWrite = []byte(strings.TrimSpace(d.cfg.autoSlash))
					sleepWrite = []byte("\r")
					d.autoSlashStage = 3
					d.lastInTs = nowW
				}
			}

			// Post-slash initial prompt once resolvedCID switches off parent
			if len(toWrite) == 0 &&
				d.autoSlashStage >= 2 &&
				!d.postSlashPromptSent &&
				d.resolvedCID != "" &&
				d.resolvedAtTs > 0 &&
				(nowW-d.resolvedAtTs) >= 0.28 {
				p := strings.TrimSpace(d.cfg.initialPrompt)
				if p != "" {
					toWrite = []byte(p)
					sleepWrite = []byte("\r")
				}
				d.postSlashPromptSent = true
				d.lastInTs = nowW
			}

			needProbe := false
			probeIV := 999999 * time.Second
			if d.resolvedCID == "" {
				probeIV = 350 * time.Millisecond
			} else if d.cfg.provider == "agy" || d.cfg.provider == "codex" || d.cfg.provider == "pi" {
				probeIV = 2500 * time.Millisecond
			}
			if lastProbe.IsZero() || nowT.Sub(lastProbe) >= probeIV {
				needProbe = probeIV < 100*time.Second
				if needProbe {
					lastProbe = nowT
				}
			}
			childPID := d.pty.PID()
			curResolved := d.resolvedCID
			d.mu.Unlock()

			if len(autoApproveBytes) > 0 {
				d.writeMaster(autoApproveBytes)
			}
			if len(toWrite) > 0 {
				d.writeMaster(toWrite)
				if len(sleepWrite) > 0 {
					time.Sleep(80 * time.Millisecond)
					d.writeMaster(sleepWrite)
				}
			}

			if needProbe {
				foundID := discoverChildConversationID(childPID, d.cfg.provider, d.parentExclude, d.startedAt, d.cfg.workspace)
				if foundID != "" && foundID != curResolved {
					d.onResolvedCID(foundID)
				}
			}
		}
	}
}

func (d *daemonServer) onResolvedCID(foundID string) {
	d.mu.Lock()
	if foundID == "" || foundID == d.resolvedCID {
		d.mu.Unlock()
		return
	}
	wasFirst := d.resolvedCID == ""
	d.resolvedCID = foundID
	if wasFirst {
		d.resolvedAtTs = nowSec()
	}

	newShort := shortSessionKey(foundID)
	if newShort != "" && newShort != d.cfg.shortKey {
		candSock := filepath.Join(d.tabsDir, newShort+".sock")
		candMeta := filepath.Join(d.tabsDir, newShort+".json")
		ownedByOther := false
		if rawMD, err := os.ReadFile(candMeta); err == nil {
			var ex struct {
				PID int `json:"pid"`
			}
			if json.Unmarshal(rawMD, &ex) == nil && ex.PID > 1 && ex.PID != os.Getpid() {
				if isProcessAlive(ex.PID) {
					ownedByOther = true
				}
			}
		} else if fi, err := os.Lstat(candSock); err == nil && (fi.Mode()&os.ModeSymlink) == 0 && d.tcpAddr == "" {
			ownedByOther = true
		}
		if !ownedByOther {
			_ = os.Remove(candSock)
			if os.Symlink(filepath.Base(d.sockPath), candSock) == nil {
				d.aliasSockPath = candSock
				d.aliasMetaPath = candMeta
			} else if d.tcpAddr != "" {
				// On Windows without Developer Mode symlink privilege, write TCP marker file + alias JSON
				if os.WriteFile(candSock, []byte("tcp://"+d.tcpAddr+"\n"), 0o600) == nil {
					d.aliasSockPath = candSock
					d.aliasMetaPath = candMeta
				}
			}
		}
	}
	d.writeMetaLocked()
	d.mu.Unlock()

	if wasFirst && d.cfg.title != "" {
		recordCustomTitleInState(foundID, d.cfg.title, d.cfg.workspace, d.cfg.shortKey)
	}
	if wasFirst && d.cfg.respawnParentCID != "" {
		go d.spawnParentIfNeeded()
	}
}

func (d *daemonServer) handleConn(conn net.Conn) {
	if tc, ok := conn.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
		_ = tc.SetReadBuffer(1048576)
		_ = tc.SetWriteBuffer(1048576)
	} else if uc, ok := conn.(*net.UnixConn); ok {
		_ = uc.SetReadBuffer(1048576)
		_ = uc.SetWriteBuffer(1048576)
	}

	reader := bufio.NewReaderSize(conn, 262144)
	for {
		lineBytes, err := reader.ReadBytes('\n')
		if err != nil {
			_ = conn.Close()
			return
		}
		trimmed := bytes.TrimSpace(lineBytes)
		if len(trimmed) == 0 {
			continue
		}

		var req map[string]any
		if json.Unmarshal(trimmed, &req) != nil {
			_, _ = conn.Write([]byte("{\"ok\":false,\"error\":\"bad json\"}\n"))
			continue
		}

		act, _ := req["action"].(string)
		switch act {
		case "ping":
			d.mu.Lock()
			ext := d.externalRawClientsLocked()
			ttyStr := ""
			if len(ext) > 0 {
				ttyStr = ext[len(ext)-1].ttyPath
			}
			resp := map[string]any{
				"ok":       true,
				"cid":      d.reportedCIDLocked(),
				"detached": len(ext) > 0,
				"tty":      ttyStr,
				"engine":   "go",
			}
			d.mu.Unlock()
			out, _ := json.Marshal(resp)
			_, _ = conn.Write(append(out, '\n'))

		case "in":
			b64, _ := req["b64"].(string)
			if b64 != "" {
				if rawIn, err := base64.StdEncoding.DecodeString(b64); err == nil && len(rawIn) > 0 {
					d.writeMaster(rawIn)
					nowIn := nowSec()
					d.mu.Lock()
					d.lastInTs = nowIn
					if bytes.ContainsAny(rawIn, "\r\n") {
						d.lastSubmitTs = nowIn
					} else {
						d.lastTypeEchoTs = nowIn
					}
					if d.waitingDecision && bytes.ContainsAny(rawIn, "\r\n\x1b\x03yYnN") {
						d.waitingDecision = false
						d.decisionText = ""
						d.lastSubmitTs = nowIn
						d.writeMetaLocked()
					}
					d.mu.Unlock()
				}
			}
			if ack, _ := req["ack"].(bool); ack {
				_, _ = conn.Write([]byte("{\"ok\":true}\n"))
			}

		case "send_keys":
			keys, _ := req["keys"].(string)
			if keys != "" {
				d.writeMaster([]byte(keys))
				nowIn := nowSec()
				d.mu.Lock()
				d.lastInTs = nowIn
				if d.waitingDecision {
					d.waitingDecision = false
					d.decisionText = ""
					d.lastSubmitTs = nowIn
					d.writeMetaLocked()
				}
				d.mu.Unlock()
			}
			_, _ = conn.Write([]byte("{\"ok\":true}\n"))

		case "send_prompt":
			txt, _ := req["text"].(string)
			txt = strings.Trim(txt, "\r\n")
			if txt != "" {
				d.mu.Lock()
				bpaste := d.vt.BracketedPaste
				d.mu.Unlock()
				var pay []byte
				if strings.IndexByte(txt, '\n') >= 0 && bpaste {
					pay = []byte("\x1b[200~" + txt + "\x1b[201~")
				} else {
					pay = []byte(txt)
				}
				d.writeMaster(pay)
				time.Sleep(35 * time.Millisecond)
				d.writeMaster([]byte("\r"))
				nowIn := nowSec()
				d.mu.Lock()
				d.lastInTs = nowIn
				d.lastSubmitTs = nowIn
				d.mu.Unlock()
			}
			_, _ = conn.Write([]byte("{\"ok\":true}\n"))

		case "resize":
			reqC := jsonInt(req["cols"], 0)
			reqR := jsonInt(req["rows"], 0)
			imm, _ := req["immediate"].(bool)
			d.mu.Lock()
			if len(d.externalRawClientsLocked()) == 0 {
				if reqC <= 0 {
					reqC = d.vt.Cols
				}
				if reqR <= 0 {
					reqR = d.vt.Rows
				}
				d.requestResizePTYLocked(reqC, reqR, imm || (reqC != d.vt.Cols))
			}
			d.mu.Unlock()
			_, _ = conn.Write([]byte("{\"ok\":true}\n"))

		case "seed_sb":
			onlyLT := jsonInt(req["only_if_lt"], 60)
			replaceAll, _ := req["replace"].(bool)
			rawRLE, _ := req["rle"].([]any)
			var parsed [][][]any
			for _, rowAny := range rawRLE {
				runsAny, ok := rowAny.([]any)
				if !ok {
					continue
				}
				var rowRuns [][]any
				for _, runAny := range runsAny {
					if tupleAny, ok2 := runAny.([]any); ok2 {
						rowRuns = append(rowRuns, tupleAny)
					}
				}
				parsed = append(parsed, rowRuns)
			}
			d.mu.Lock()
			sbLen := d.vt.ScrollbackLen()
			seeded := false
			if (replaceAll || sbLen < onlyLT) && len(parsed) > 0 {
				sbLen = d.vt.PrependRLEHistoryRows(parsed, replaceAll)
				seeded = true
			}
			d.mu.Unlock()
			out, _ := json.Marshal(map[string]any{"ok": true, "seeded": seeded, "sb_len": sbLen})
			_, _ = conn.Write(append(out, '\n'))

		case "set_auto_approve":
			en, _ := req["enabled"].(bool)
			d.mu.Lock()
			d.autoApproveEnabled = en
			d.writeMetaLocked()
			d.mu.Unlock()
			out, _ := json.Marshal(map[string]any{"ok": true, "auto_approve": en})
			_, _ = conn.Write(append(out, '\n'))

		case "detach_kick":
			var kicked []string
			var toClose []*rawClient
			d.mu.Lock()
			for id, rc := range d.rawClients {
				if isRealExternalTTY(rc.ttyPath) {
					kicked = append(kicked, rc.ttyPath)
					toClose = append(toClose, rc)
					delete(d.rawClients, id)
				}
			}
			d.writeMetaLocked()
			d.mu.Unlock()
			for _, rc := range toClose {
				rc.close()
			}
			if kicked == nil {
				kicked = []string{}
			}
			out, _ := json.Marshal(map[string]any{"ok": true, "kicked_ttys": kicked})
			_, _ = conn.Write(append(out, '\n'))

		case "find_anchor":
			rawYs, _ := req["ys"].([]any)
			rawPhrases, _ := req["phrases"].([]any)
			n := minInt(len(rawYs), len(rawPhrases))
			ys := make([]int, 0, n)
			phrases := make([]string, 0, n)
			for i := 0; i < n; i++ {
				p, _ := rawPhrases[i].(string)
				if p != "" {
					ys = append(ys, jsonInt(rawYs[i], 4))
					phrases = append(phrases, p)
				}
			}
			d.mu.Lock()
			off, found := d.vt.FindScrollOffsetForAnchors(ys, phrases)
			sbLen := d.vt.ScrollbackLen()
			d.mu.Unlock()
			out, _ := json.Marshal(map[string]any{"ok": true, "found": found, "off": off, "sb_len": sbLen})
			_, _ = conn.Write(append(out, '\n'))

		case "snap":
			reqC := jsonInt(req["cols"], 0)
			reqR := jsonInt(req["rows"], 0)
			reqSeq := jsonInt(req["seq"], 0)
			reqOff := jsonInt(req["off"], 0)
			prevOff := jsonInt(req["prev_off"], -1)

			d.mu.Lock()
			// If a `?25l ... ?25h` frame or a `CSI 3 J` (`Ctrl+O` expand/collapse) full-history dump is
			// actively streaming right now, yield briefly (up to ~64ms for `CSI 3J` dumps, 1.5ms normal)
			// without holding `d.mu` so `ptyReadLoop` drains the burst cleanly before sampling!
			if !d.vt.CursorVisible {
				recentClear := !d.vt.LastClearAt.IsZero() && time.Since(d.vt.LastClearAt) < 900*time.Millisecond
				if recentClear && (nowSec()-d.lastOutTs) < 0.030 {
					for waitStep := 0; waitStep < 16; waitStep++ {
						if d.vt.CursorVisible || (nowSec()-d.lastOutTs) >= 0.030 {
							break
						}
						d.mu.Unlock()
						time.Sleep(4 * time.Millisecond)
						d.mu.Lock()
					}
				} else if (nowSec() - d.lastOutTs) < 0.004 {
					d.mu.Unlock()
					time.Sleep(1200 * time.Microsecond)
					d.mu.Lock()
				}
			}
			ext := d.externalRawClientsLocked()
			if len(ext) == 0 && reqC >= 16 && reqR >= 5 {
				if reqC != d.vt.Cols || reqR != d.vt.Rows {
					d.requestResizePTYLocked(reqC, reqR, reqC != d.vt.Cols)
				}
			}
			nowW := nowSec()
			isBusy := d.isGenuinelyBusyLocked(nowW)
			repCID := d.reportedCIDLocked()
			detTTY := ""
			if len(ext) > 0 {
				detTTY = ext[len(ext)-1].ttyPath
			}
			var resp map[string]any
			if reqSeq == d.vt.Seq && prevOff == reqOff && reqC == d.vt.Cols && reqR == d.vt.Rows {
				resp = map[string]any{
					"ok":           true,
					"unchanged":    true,
					"engine":       "go",
					"seq":          d.vt.Seq,
					"cid":          repCID,
					"detached":         len(ext) > 0,
					"detached_tty":     detTTY,
					"busy":             isBusy,
					"waiting_decision": d.waitingDecision,
					"decision_text":    d.decisionText,
					"auto_approve":     d.autoApproveEnabled,
					"last_out_ts":      d.lastOutTs,
					"last_in_ts":   d.lastInTs,
					"sb_len":       d.vt.ScrollbackLen(),
					"pushed_sb":    d.vt.TotalPushedScrollback,
					"native_sb":    d.vt.NativePushedSB,
					"sb_epoch":     d.vt.SBEpoch,
					"vt_cvis":      d.vt.CursorVisible,
				}
			} else {
				rleRows, actualOff := d.vt.ExportViewportRLE(reqOff)
				effCX, effCY, effCVis := d.vt.EffectiveCursor()
				resp = map[string]any{
					"ok":           true,
					"unchanged":    false,
					"engine":       "go",
					"seq":          d.vt.Seq,
					"cid":          repCID,
					"cols":         d.vt.Cols,
					"rows":         d.vt.Rows,
					"cx":           effCX,
					"cy":           effCY,
					"cvis":         effCVis && (actualOff == 0),
					"vt_cvis":      d.vt.CursorVisible,
					"app_cursor":   d.vt.AppCursorKeys,
					"bpaste":       d.vt.BracketedPaste,
					"alt":          d.vt.AltScreen,
					"sb_len":       d.vt.ScrollbackLen(),
					"pushed_sb":    d.vt.TotalPushedScrollback,
					"native_sb":    d.vt.NativePushedSB,
					"sb_epoch":     d.vt.SBEpoch,
					"off":          actualOff,
					"detached":         len(ext) > 0,
					"detached_tty":     detTTY,
					"busy":             isBusy,
					"waiting_decision": d.waitingDecision,
					"decision_text":    d.decisionText,
					"auto_approve":     d.autoApproveEnabled,
					"last_out_ts":      d.lastOutTs,
					"last_in_ts":   d.lastInTs,
					"rle":          rleRows,
				}
			}
			d.mu.Unlock()
			out, _ := json.Marshal(resp)
			_, _ = conn.Write(append(out, '\n'))

		case "attach_raw":
			ttyPath, _ := req["tty"].(string)
			d.mu.Lock()
			rcCols := jsonInt(req["cols"], d.vt.Cols)
			rcRows := jsonInt(req["rows"], d.vt.Rows)
			hasExtBefore := len(d.externalRawClientsLocked()) > 0
			d.nextClientID++
			cidNum := d.nextClientID
			rc := &rawClient{
				id:      cidNum,
				conn:    conn,
				ttyPath: ttyPath,
				tx:      make(chan []byte, 256),
				closed:  make(chan struct{}),
			}
			d.rawClients[cidNum] = rc
			if isRealExternalTTY(ttyPath) || !hasExtBefore {
				d.requestResizePTYLocked(rcCols, rcRows, true)
			}
			d.writeMetaLocked()
			initialANSI := d.vt.RenderFullANSI()
			d.mu.Unlock()

			if _, err := conn.Write(initialANSI); err != nil {
				d.removeRawClient(rc)
				return
			}
			d.serveRawClient(rc, reader)
			return

		case "quit", "shutdown":
			_, _ = conn.Write([]byte("{\"ok\":true}\n"))
			d.pty.Terminate()
			d.signalStop()
			_ = conn.Close()
			return

		default:
			_, _ = conn.Write([]byte("{\"ok\":false,\"error\":\"unknown action\"}\n"))
		}
	}
}

func (d *daemonServer) removeRawClient(rc *rawClient) {
	rc.close()
	d.mu.Lock()
	if _, exists := d.rawClients[rc.id]; exists {
		delete(d.rawClients, rc.id)
		if isRealExternalTTY(rc.ttyPath) {
			d.writeMetaLocked()
		}
	}
	d.mu.Unlock()
}

var resizeMagicPrefix = []byte("\x00RESIZE:")

func (d *daemonServer) serveRawClient(rc *rawClient, reader *bufio.Reader) {
	defer d.removeRawClient(rc)

	// Writer goroutine pumping PTY stdout bytes to raw socket client
	go func() {
		for {
			select {
			case <-rc.closed:
				return
			case <-d.doneCh:
				rc.close()
				return
			case chunk := <-rc.tx:
				if _, err := rc.conn.Write(chunk); err != nil {
					rc.close()
					return
				}
			}
		}
	}()

	buf := make([]byte, 32768)
	var pending []byte
	for {
		n, err := reader.Read(buf)
		if n > 0 {
			pending = append(pending, buf[:n]...)
			for {
				idx := bytes.Index(pending, resizeMagicPrefix)
				if idx < 0 {
					break
				}
				endRel := bytes.IndexByte(pending[idx+len(resizeMagicPrefix):], 0)
				if endRel < 0 {
					break
				}
				endIdx := idx + len(resizeMagicPrefix) + endRel
				spec := string(pending[idx+len(resizeMagicPrefix) : endIdx])
				if comma := strings.IndexByte(spec, ','); comma > 0 {
					cs, err1 := strconv.Atoi(spec[:comma])
					rs, err2 := strconv.Atoi(spec[comma+1:])
					if err1 == nil && err2 == nil && cs > 0 && rs > 0 {
						d.mu.Lock()
						d.requestResizePTYLocked(cs, rs, false)
						d.mu.Unlock()
					}
				}
				pending = append(pending[:idx], pending[endIdx+1:]...)
			}
			// Hold back a trailing partial `\x00RESIZE:...` packet if buffer ends mid-tag
			flushLen := len(pending)
			if nulIdx := bytes.LastIndexByte(pending, 0); nulIdx >= 0 && (len(pending)-nulIdx) < 24 {
				tail := pending[nulIdx:]
				if bytes.HasPrefix(resizeMagicPrefix, tail) || bytes.HasPrefix(tail, resizeMagicPrefix) {
					flushLen = nulIdx
				}
			}
			if flushLen > 0 {
				toSend := pending[:flushLen]
				d.writeMaster(toSend)
				nowIn := nowSec()
				d.mu.Lock()
				d.lastInTs = nowIn
				if bytes.ContainsAny(toSend, "\r\n") {
					d.lastSubmitTs = nowIn
				} else {
					d.lastTypeEchoTs = nowIn
				}
				d.mu.Unlock()
				pending = append(pending[:0], pending[flushLen:]...)
			}
		}
		if err != nil {
			if errors.Is(err, io.EOF) {
				return
			}
			return
		}
	}
}

func jsonInt(v any, def int) int {
	switch x := v.(type) {
	case float64:
		return int(x)
	case int:
		return x
	case string:
		if iv, err := strconv.Atoi(strings.TrimSpace(x)); err == nil {
			return iv
		}
	}
	return def
}

func buildChildCommand(cfg serveConfig) []string {
	cmd := []string{cfg.binPath}
	switch cfg.provider {
	case "claude":
		if cfg.autoApprove {
			cmd = append(cmd, "--dangerously-skip-permissions")
		}
		if cfg.cid != "" {
			cmd = append(cmd, "--resume", cfg.cid)
			if cfg.forkSession {
				cmd = append(cmd, "--fork-session")
			}
		}
		for _, d := range cfg.extraDirs {
			if st, err := os.Stat(d); err == nil && st.IsDir() {
				cmd = append(cmd, "--add-dir", d)
			}
		}
		if cfg.initialPrompt != "" {
			cmd = append(cmd, cfg.initialPrompt)
		}
	case "codex":
		cxFlags := []string{"--no-daemon", "--no-alt-screen"}
		if cfg.autoApprove {
			cxFlags = append(cxFlags, "--full-auto")
		}
		if cfg.cid != "" && cfg.forkSession {
			cmd = append(cmd, "fork")
			cmd = append(cmd, cxFlags...)
			for _, d := range cfg.extraDirs {
				if st, err := os.Stat(d); err == nil && st.IsDir() {
					cmd = append(cmd, "--add-dir", d)
				}
			}
			cmd = append(cmd, cfg.cid)
		} else if cfg.cid != "" {
			cmd = append(cmd, "resume")
			cmd = append(cmd, cxFlags...)
			for _, d := range cfg.extraDirs {
				if st, err := os.Stat(d); err == nil && st.IsDir() {
					cmd = append(cmd, "--add-dir", d)
				}
			}
			cmd = append(cmd, cfg.cid)
		} else {
			cmd = append(cmd, cxFlags...)
			for _, d := range cfg.extraDirs {
				if st, err := os.Stat(d); err == nil && st.IsDir() {
					cmd = append(cmd, "--add-dir", d)
				}
			}
		}
		if cfg.initialPrompt != "" {
			cmd = append(cmd, cfg.initialPrompt)
		}
	case "pi":
		if cfg.cid != "" && cfg.forkSession {
			cmd = append(cmd, "--fork", cfg.cid)
			if cfg.title != "" {
				cmd = append(cmd, "-n", cfg.title)
			}
		} else if cfg.cid != "" {
			cmd = append(cmd, "--session", cfg.cid)
		} else if cfg.title != "" && !strings.HasPrefix(strings.ToLower(cfg.title), "new ") {
			cmd = append(cmd, "-n", cfg.title)
		}
		if cfg.initialPrompt != "" {
			cmd = append(cmd, cfg.initialPrompt)
		}
	default:
		if cfg.autoApprove {
			cmd = append(cmd, "--dangerously-skip-permissions")
		}
		if cfg.cid != "" {
			cmd = append(cmd, "--conversation", cfg.cid)
		}
		for _, d := range cfg.extraDirs {
			if st, err := os.Stat(d); err == nil && st.IsDir() {
				cmd = append(cmd, "--add-dir", d)
			}
		}
		if cfg.initialPrompt != "" && cfg.autoSlash == "" {
			cmd = append(cmd, "-i", cfg.initialPrompt)
		}
	}
	return cmd
}

func filterChildEnv(autoApprove bool) []string {
	raw := os.Environ()
	out := make([]string, 0, len(raw)+4)
	pathVal := ""
	for _, kv := range raw {
		if strings.HasPrefix(kv, "TERM=") || strings.HasPrefix(kv, "COLORTERM=") || strings.HasPrefix(kv, "NO_COLOR=") || strings.HasPrefix(kv, "AGS_AUTO_SAFE=") {
			continue
		}
		if strings.HasPrefix(kv, "PATH=") {
			pathVal = kv[5:]
			continue
		}
		out = append(out, kv)
	}
	if autoApprove {
		safebin := ensureAutoSafeShimDir()
		if safebin != "" {
			if pathVal != "" {
				pathVal = safebin + string(os.PathListSeparator) + pathVal
			} else {
				pathVal = safebin
			}
		}
		out = append(out, "AGS_AUTO_SAFE=1")
	}
	if pathVal != "" {
		out = append(out, "PATH="+pathVal)
	}
	out = append(out, "TERM=xterm-256color", "COLORTERM=truecolor")
	return out
}

func runServe(cfg serveConfig) int {
	if cfg.workspace != "" {
		if st, err := os.Stat(cfg.workspace); err == nil && st.IsDir() {
			_ = os.Chdir(cfg.workspace)
		}
	}

	tabsDir := filepath.Join(agyDataDir(), "ags_tabs")
	_ = os.MkdirAll(tabsDir, 0o700)
	_ = os.Chmod(tabsDir, 0o700)

	sockPath := filepath.Join(tabsDir, cfg.shortKey+".sock")
	metaPath := filepath.Join(tabsDir, cfg.shortKey+".json")
	_ = os.Remove(sockPath)

	var listener net.Listener
	var err error
	tcpAddr := ""
	if runtime.GOOS == "windows" || os.Getenv("AGS_FORCE_TCP") == "1" {
		listener, err = net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			fmt.Fprintf(os.Stderr, "ags-pty-daemon: bind loopback tcp: %v\n", err)
			return 1
		}
		tcpAddr = listener.Addr().String()
		_ = os.WriteFile(sockPath, []byte("tcp://"+tcpAddr+"\n"), 0o600)
	} else {
		listener, err = net.Listen("unix", sockPath)
		if err != nil {
			fmt.Fprintf(os.Stderr, "ags-pty-daemon: bind %s: %v\n", sockPath, err)
			return 1
		}
		_ = os.Chmod(sockPath, 0o600)
	}

	argv := buildChildCommand(cfg)
	ptySess, err := startChildSession(argv, cfg.workspace, filterChildEnv(cfg.autoApprove), cfg.cols, cfg.rows)
	if err != nil {
		_ = listener.Close()
		_ = os.Remove(sockPath)
		fmt.Fprintf(os.Stderr, "ags-pty-daemon: start child: %v\n", err)
		return 1
	}

	nowStart := nowSec()
	resolved := cfg.cid
	parentEx := ""
	if cfg.forkSession || cfg.autoSlash != "" {
		resolved = ""
		parentEx = cfg.cid
	}
	effParent := cfg.parentCID
	if effParent == "" && (cfg.forkSession || cfg.autoSlash != "") {
		effParent = cfg.cid
	}
	stage := 2
	if cfg.autoSlash != "" {
		stage = 0
	}

	srv := &daemonServer{
		cfg:                 cfg,
		tabsDir:             tabsDir,
		sockPath:            sockPath,
		tcpAddr:             tcpAddr,
		metaPath:            metaPath,
		pty:                 ptySess,
		vt:                  NewVTScreen(cfg.cols, cfg.rows, 12000),
		rawClients:          make(map[int]*rawClient),
		startedAt:           nowStart,
		lastInTs:            nowStart,
		resolvedCID:         resolved,
		parentExclude:       parentEx,
		effParentCID:        effParent,
		autoSlashStage:      stage,
		postSlashPromptSent: !(cfg.autoSlash != "" && cfg.initialPrompt != ""),
		parentRespawned:     cfg.respawnParentCID == "",
		autoApproveEnabled:  cfg.autoApprove,
		doneCh:              make(chan struct{}),
	}

	srv.mu.Lock()
	srv.writeMetaLocked()
	srv.mu.Unlock()

	setupDaemonSignals()
	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, syscall.SIGTERM, syscall.SIGINT)
	go func() {
		select {
		case <-sigCh:
			ptySess.Terminate()
			srv.signalStop()
		case <-srv.doneCh:
		}
	}()

	go func() {
		_ = ptySess.Wait()
		srv.signalStop()
	}()

	go srv.ptyReadLoop()
	go srv.housekeepingLoop()

	go func() {
		<-srv.doneCh
		_ = listener.Close()
	}()

	for {
		conn, err := listener.Accept()
		if err != nil {
			select {
			case <-srv.doneCh:
				goto cleanup
			default:
				continue
			}
		}
		go srv.handleConn(conn)
	}

cleanup:
	srv.mu.Lock()
	var clients []*rawClient
	for _, rc := range srv.rawClients {
		clients = append(clients, rc)
	}
	aliasSock := srv.aliasSockPath
	aliasMeta := srv.aliasMetaPath
	srv.mu.Unlock()

	for _, rc := range clients {
		rc.close()
	}
	_ = listener.Close()
	ptySess.Close()
	for _, p := range []string{sockPath, metaPath, aliasSock, aliasMeta} {
		if p != "" {
			_ = os.Remove(p)
		}
	}
	srv.spawnParentIfNeeded()
	return 0
}

func parseServeArgs(args []string) (serveConfig, error) {
	wd, _ := os.Getwd()
	cfg := serveConfig{
		provider:  "agy",
		workspace: wd,
		cols:      84,
		rows:      30,
	}
	for i := 0; i < len(args); i++ {
		a := args[i]
		nextVal := func() (string, error) {
			if i+1 >= len(args) {
				return "", fmt.Errorf("missing value for %s", a)
			}
			i++
			return args[i], nil
		}
		switch a {
		case "--bin":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			cfg.binPath = v
		case "--provider":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			cfg.provider = v
		case "--cid":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			cfg.cid = v
		case "--key":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			cfg.shortKey = v
		case "--title":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			cfg.title = v
		case "--workspace":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			cfg.workspace = v
		case "--prompt":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			cfg.initialPrompt = v
		case "--cols":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			if iv, err := strconv.Atoi(v); err == nil {
				cfg.cols = maxInt(20, iv)
			}
		case "--rows":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			if iv, err := strconv.Atoi(v); err == nil {
				cfg.rows = maxInt(6, iv)
			}
		case "--fork-session":
			cfg.forkSession = true
		case "--auto-approve":
			cfg.autoApprove = true
		case "--auto-slash":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			cfg.autoSlash = v
		case "--parent-cid":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			cfg.parentCID = v
		case "--respawn-parent-cid":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			cfg.respawnParentCID = v
		case "--respawn-parent-title":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			cfg.respawnParentTitle = v
		case "--add-dir":
			v, err := nextVal()
			if err != nil {
				return cfg, err
			}
			if v != "" {
				cfg.extraDirs = append(cfg.extraDirs, v)
			}
		}
	}
	if cfg.shortKey == "" {
		return cfg, errors.New("--key is required")
	}
	if cfg.binPath == "" {
		cfg.binPath = cfg.provider
	}
	return cfg, nil
}

func main() {
	if len(os.Args) >= 2 && os.Args[1] == "--version" {
		fmt.Println("ags-pty-daemon 1.4.2 (go native)")
		os.Exit(0)
	}
	if len(os.Args) < 2 || os.Args[1] != "serve" {
		fmt.Fprintln(os.Stderr, "usage: ags-pty-daemon serve --key <key> --bin <path> [--provider agy|claude|codex|pi] ...")
		os.Exit(2)
	}
	cfg, err := parseServeArgs(os.Args[2:])
	if err != nil {
		fmt.Fprintf(os.Stderr, "ags-pty-daemon: %v\n", err)
		os.Exit(2)
	}
	os.Exit(runServe(cfg))
}
