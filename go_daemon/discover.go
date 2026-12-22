package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"time"
)

var codexRolloutRe = regexp.MustCompile(`rollout-.*?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jsonl$`)

func expandHome(p string) string {
	if strings.HasPrefix(p, "~/") || p == "~" {
		home, err := os.UserHomeDir()
		if err == nil && home != "" {
			if p == "~" {
				return home
			}
			return filepath.Join(home, p[2:])
		}
	}
	return p
}

func agyDataDir() string {
	v := strings.TrimSpace(os.Getenv("AGY_DATA_DIR"))
	if v == "" {
		v = "~/.gemini/antigravity-cli"
	}
	return expandHome(v)
}

func claudeDataDir() string {
	v := strings.TrimSpace(os.Getenv("CLAUDE_CONFIG_DIR"))
	if v == "" {
		v = "~/.claude"
	}
	return expandHome(v)
}

func codexDataDir() string {
	v := strings.TrimSpace(os.Getenv("CODEX_HOME"))
	if v == "" {
		v = "~/.codex"
	}
	return expandHome(v)
}

func piSessionsDir() string {
	if s := strings.TrimSpace(os.Getenv("PI_CODING_AGENT_SESSION_DIR")); s != "" {
		return expandHome(s)
	}
	base := strings.TrimSpace(os.Getenv("PI_CODING_AGENT_DIR"))
	if base == "" {
		base = "~/.pi/agent"
	}
	return filepath.Join(expandHome(base), "sessions")
}

func parsePiSessionHeader(path string) (string, string) {
	f, err := os.Open(path)
	if err != nil {
		return "", ""
	}
	defer f.Close()
	buf := make([]byte, 2048)
	n, _ := f.Read(buf)
	if n > 0 {
		line := string(buf[:n])
		if nl := strings.IndexByte(line, '\n'); nl >= 0 {
			line = line[:nl]
		}
		var hdr struct {
			Type string `json:"type"`
			ID   string `json:"id"`
			Cwd  string `json:"cwd"`
		}
		if json.Unmarshal([]byte(strings.TrimSpace(line)), &hdr) == nil && hdr.Type == "session" && len(hdr.ID) >= 8 {
			return strings.TrimSpace(hdr.ID), strings.TrimSpace(hdr.Cwd)
		}
	}
	base := strings.TrimSuffix(filepath.Base(path), ".jsonl")
	if idx := strings.IndexByte(base, '_'); idx > 0 && idx+1 < len(base) {
		cand := strings.TrimSpace(base[idx+1:])
		if len(cand) >= 8 {
			return cand, ""
		}
	}
	return "", ""
}

func listOpenFilesForPID(pid int, includePgrp bool) []string {
	if pid <= 1 {
		return nil
	}
	var paths []string
	if runtime.GOOS == "linux" {
		if st, err := os.Stat("/proc"); err == nil && st.IsDir() {
			pids := []int{pid}
			if includePgrp {
				entries, _ := os.ReadDir("/proc")
				for _, ent := range entries {
					ep, err := strconv.Atoi(ent.Name())
					if err != nil || ep <= 1 || ep == pid {
						continue
					}
					raw, err := os.ReadFile(fmt.Sprintf("/proc/%d/stat", ep))
					if err != nil {
						continue
					}
					s := string(raw)
					rp := strings.LastIndexByte(s, ')')
					if rp > 0 && rp+2 < len(s) {
						fields := strings.Fields(s[rp+2:])
						if len(fields) >= 3 {
							ppid, _ := strconv.Atoi(fields[1])
							pgrp, _ := strconv.Atoi(fields[2])
							if ppid == pid || pgrp == pid {
								pids = append(pids, ep)
							}
						}
					}
				}
			}
			for _, tp := range pids {
				fdDir := fmt.Sprintf("/proc/%d/fd", tp)
				fds, err := os.ReadDir(fdDir)
				if err != nil {
					continue
				}
				for _, fde := range fds {
					dest, err := os.Readlink(filepath.Join(fdDir, fde.Name()))
					if err != nil {
						continue
					}
					dest = strings.TrimSuffix(dest, " (deleted)")
					if strings.HasPrefix(dest, "/") {
						paths = append(paths, dest)
					}
				}
			}
			return paths
		}
	}

	lsofBin := "/usr/sbin/lsof"
	if _, err := os.Stat(lsofBin); err != nil {
		found, err2 := exec.LookPath("lsof")
		if err2 != nil {
			return nil
		}
		lsofBin = found
	}
	flag := "-p"
	if includePgrp {
		flag = "-g"
	}
	ctx, cancel := context.WithTimeout(context.Background(), 850*time.Millisecond)
	defer cancel()
	out, _ := exec.CommandContext(ctx, lsofBin, "-n", "-P", "-F", "n", flag, strconv.Itoa(pid)).Output()
	for _, ln := range strings.Split(string(out), "\n") {
		if strings.HasPrefix(ln, "n") {
			p := strings.TrimSpace(ln[1:])
			if p != "" {
				paths = append(paths, p)
			}
		}
	}
	return paths
}

func discoverChildConversationID(childPID int, provider, excludeCID string, startedAt float64, workspace string) string {
	if childPID <= 1 {
		return ""
	}
	if provider == "claude" {
		cfile := filepath.Join(claudeDataDir(), "sessions", fmt.Sprintf("%d.json", childPID))
		raw, err := os.ReadFile(cfile)
		if err != nil {
			return ""
		}
		var meta struct {
			SessionID string `json:"sessionId"`
		}
		if json.Unmarshal(raw, &meta) == nil {
			sid := strings.TrimSpace(meta.SessionID)
			if len(sid) >= 8 && sid != excludeCID {
				return sid
			}
		}
		return ""
	}

	if provider == "codex" {
		cDir := codexDataDir()
		for _, pStr := range listOpenFilesForPID(childPID, true) {
			if !strings.Contains(pStr, ".jsonl") {
				continue
			}
			if m := codexRolloutRe.FindStringSubmatch(pStr); len(m) == 2 {
				if m[1] != excludeCID {
					return m[1]
				}
			}
		}

		if startedAt > 0 {
			if st, err := os.Stat(cDir); err == nil && st.IsDir() {
				claimed := map[string]bool{}
				tabsDir := filepath.Join(agyDataDir(), "ags_tabs")
				myPID := os.Getpid()
				if entries, err := os.ReadDir(tabsDir); err == nil {
					for _, ent := range entries {
						if !strings.HasSuffix(ent.Name(), ".json") {
							continue
						}
						raw, err := os.ReadFile(filepath.Join(tabsDir, ent.Name()))
						if err != nil {
							continue
						}
						var md struct {
							PID      int    `json:"pid"`
							ChildPID int    `json:"child_pid"`
							CID      string `json:"cid"`
						}
						if json.Unmarshal(raw, &md) == nil && md.PID != myPID && md.ChildPID != childPID {
							oc := strings.TrimSpace(md.CID)
							if len(oc) >= 16 {
								claimed[oc] = true
							}
						}
					}
				}

				// Check recent rollout-*.jsonl files under CODEX_HOME/sessions
				sessRoot := filepath.Join(cDir, "sessions")
				if stS, err := os.Stat(sessRoot); err == nil && stS.IsDir() {
					type candRollout struct {
						mt  float64
						uid string
					}
					var cands []candRollout
					_ = filepath.WalkDir(sessRoot, func(path string, d fs.DirEntry, err error) error {
						if err != nil || d.IsDir() {
							return nil
						}
						if !strings.HasPrefix(d.Name(), "rollout-") || !strings.HasSuffix(d.Name(), ".jsonl") {
							return nil
						}
						info, err := d.Info()
						if err != nil {
							return nil
						}
						mt := float64(info.ModTime().UnixNano()) / 1e9
						if mt < startedAt-1.5 {
							return nil
						}
						if m := codexRolloutRe.FindStringSubmatch(d.Name()); len(m) == 2 {
							u := m[1]
							if u != excludeCID && !claimed[u] {
								cands = append(cands, candRollout{mt: mt, uid: u})
							}
						}
						return nil
					})
					if len(cands) > 0 {
						sort.Slice(cands, func(i, j int) bool { return cands[i].mt > cands[j].mt })
						return cands[0].uid
					}
				}

				// Fallback: query state_*.sqlite via system sqlite3 CLI if present
				dbs, _ := filepath.Glob(filepath.Join(cDir, "state_*.sqlite"))
				if len(dbs) > 0 {
					sort.Strings(dbs)
					if sqBin, err := exec.LookPath("sqlite3"); err == nil {
						ctx, cancel := context.WithTimeout(context.Background(), 400*time.Millisecond)
						defer cancel()
						q := fmt.Sprintf("SELECT id, cwd FROM threads WHERE created_at >= %d ORDER BY created_at DESC LIMIT 8;", int64(startedAt)-3)
						out, err := exec.CommandContext(ctx, sqBin, "-readonly", "-separator", "\t", dbs[len(dbs)-1], q).Output()
						if err == nil {
							wsNorm, _ := filepath.EvalSymlinks(workspace)
							fallbackCID := ""
							for _, ln := range strings.Split(strings.TrimSpace(string(out)), "\n") {
								if ln == "" {
									continue
								}
								parts := strings.SplitN(ln, "\t", 2)
								cidC := strings.TrimSpace(parts[0])
								cwdC := ""
								if len(parts) == 2 {
									cwdC = strings.TrimSpace(parts[1])
								}
								if len(cidC) < 16 || cidC == excludeCID || claimed[cidC] {
									continue
								}
								if wsNorm != "" && cwdC != "" {
									cwdNorm, err := filepath.EvalSymlinks(cwdC)
									if err == nil && cwdNorm != wsNorm {
										if excludeCID != "" && fallbackCID == "" {
											fallbackCID = cidC
										}
										continue
									}
								}
								return cidC
							}
							if fallbackCID != "" {
								return fallbackCID
							}
						}
					}
				}
			}
		}
		return ""
	}

	if provider == "pi" {
		sRoot := piSessionsDir()
		for _, pStr := range listOpenFilesForPID(childPID, true) {
			if !strings.HasSuffix(pStr, ".jsonl") || !strings.Contains(pStr, "sessions") {
				continue
			}
			sid, _ := parsePiSessionHeader(pStr)
			if len(sid) >= 8 && sid != excludeCID {
				return sid
			}
		}
		if startedAt > 0 {
			if st, err := os.Stat(sRoot); err == nil && st.IsDir() {
				claimed := map[string]bool{}
				tabsDir := filepath.Join(agyDataDir(), "ags_tabs")
				myPID := os.Getpid()
				if entries, err := os.ReadDir(tabsDir); err == nil {
					for _, ent := range entries {
						if !strings.HasSuffix(ent.Name(), ".json") {
							continue
						}
						raw, err := os.ReadFile(filepath.Join(tabsDir, ent.Name()))
						if err != nil {
							continue
						}
						var md struct {
							PID      int    `json:"pid"`
							ChildPID int    `json:"child_pid"`
							CID      string `json:"cid"`
						}
						if json.Unmarshal(raw, &md) == nil && md.PID != myPID && md.ChildPID != childPID {
							oc := strings.TrimSpace(md.CID)
							if len(oc) >= 8 {
								claimed[oc] = true
							}
						}
					}
				}
				wsNorm, _ := filepath.EvalSymlinks(workspace)
				type candPi struct {
					mt      float64
					uid     string
					sameCwd bool
				}
				var cands []candPi
				_ = filepath.WalkDir(sRoot, func(path string, d fs.DirEntry, err error) error {
					if err != nil || d.IsDir() || !strings.HasSuffix(d.Name(), ".jsonl") {
						return nil
					}
					info, err := d.Info()
					if err != nil {
						return nil
					}
					mt := float64(info.ModTime().UnixNano()) / 1e9
					if mt < startedAt-2.0 {
						return nil
					}
					sid, cwd := parsePiSessionHeader(path)
					if len(sid) < 8 || sid == excludeCID || claimed[sid] {
						return nil
					}
					sameCwd := true
					if wsNorm != "" && cwd != "" {
						if cwdNorm, err := filepath.EvalSymlinks(cwd); err == nil {
							sameCwd = (cwdNorm == wsNorm)
						}
					}
					cands = append(cands, candPi{mt: mt, uid: sid, sameCwd: sameCwd})
					return nil
				})
				if len(cands) > 0 {
					sort.Slice(cands, func(i, j int) bool {
						if cands[i].sameCwd != cands[j].sameCwd {
							return cands[i].sameCwd
						}
						return cands[i].mt > cands[j].mt
					})
					return cands[0].uid
				}
			}
		}
		return ""
	}

	// agy: inspect exclusive `/presence/<uuid>.lock` held by child PID
	agyDir := agyDataDir()
	presDir := filepath.Join(agyDir, "presence")
	if st, err := os.Stat(presDir); err == nil && st.IsDir() {
		var cands []string
		seen := map[string]bool{}
		for _, pStr := range listOpenFilesForPID(childPID, false) {
			if strings.Contains(pStr, "/presence/") && strings.HasSuffix(pStr, ".lock") {
				base := strings.TrimSuffix(filepath.Base(pStr), ".lock")
				if len(base) >= 32 && base != excludeCID && !seen[base] {
					seen[base] = true
					cands = append(cands, base)
				}
			}
		}
		// Windows fallback (no lsof): scan `presence/*.lock` created/touched since `startedAt` and unclaimed by other daemons
		if len(cands) == 0 && runtime.GOOS == "windows" && startedAt > 0 {
			claimed := map[string]bool{}
			tabsDir := filepath.Join(agyDir, "ags_tabs")
			myPID := os.Getpid()
			if entries, err := os.ReadDir(tabsDir); err == nil {
				for _, ent := range entries {
					if !strings.HasSuffix(ent.Name(), ".json") {
						continue
					}
					raw, err := os.ReadFile(filepath.Join(tabsDir, ent.Name()))
					if err != nil {
						continue
					}
					var md struct {
						PID      int    `json:"pid"`
						ChildPID int    `json:"child_pid"`
						CID      string `json:"cid"`
					}
					if json.Unmarshal(raw, &md) == nil && md.PID != myPID && md.ChildPID != childPID {
						oc := strings.TrimSpace(md.CID)
						if len(oc) >= 16 {
							claimed[oc] = true
						}
					}
				}
			}
			if lockEntries, err := os.ReadDir(presDir); err == nil {
				for _, le := range lockEntries {
					if le.IsDir() || !strings.HasSuffix(le.Name(), ".lock") {
						continue
					}
					base := strings.TrimSuffix(le.Name(), ".lock")
					if len(base) < 32 || base == excludeCID || claimed[base] {
						continue
					}
					if info, err := le.Info(); err == nil {
						mt := float64(info.ModTime().UnixNano()) / 1e9
						if mt >= startedAt-2.0 {
							cands = append(cands, base)
						}
					}
				}
			}
		}
		if len(cands) == 1 {
			return cands[0]
		}
		if len(cands) > 1 {
			bestCID := cands[len(cands)-1]
			bestMT := int64(-1)
			for _, cID := range cands {
				tf := filepath.Join(agyDir, "brain", cID, ".system_generated", "logs", "transcript_full.jsonl")
				mt := int64(0)
				if info, err := os.Stat(tf); err == nil {
					mt = info.ModTime().UnixNano()
				}
				if mt >= bestMT {
					bestMT = mt
					bestCID = cID
				}
			}
			return bestCID
		}
	}
	return ""
}

func recordCustomTitleInState(cid, title, workspace, replaceTempKey string) {
	if cid == "" || title == "" {
		return
	}
	statePath := filepath.Join(agyDataDir(), "ags_state.json")
	rawMap := map[string]any{}
	if data, err := os.ReadFile(statePath); err == nil {
		_ = json.Unmarshal(data, &rawMap)
	}

	cnames, _ := rawMap["custom_names"].(map[string]any)
	if cnames == nil {
		cnames = map[string]any{}
	}
	isTemp := strings.HasPrefix(replaceTempKey, "frk") || strings.HasPrefix(replaceTempKey, "new")
	if replaceTempKey != "" && replaceTempKey != cid && isTemp {
		delete(cnames, replaceTempKey)
	}
	cnames[cid] = title
	rawMap["custom_names"] = cnames

	wmap, _ := rawMap["workspaces"].(map[string]any)
	if wmap == nil {
		wmap = map[string]any{}
	}
	if replaceTempKey != "" && replaceTempKey != cid && isTemp {
		delete(wmap, replaceTempKey)
	}
	if workspace != "" {
		wmap[cid] = workspace
	}
	rawMap["workspaces"] = wmap

	eng, _ := rawMap["engaged_ts"].(map[string]any)
	if eng == nil {
		eng = map[string]any{}
	}
	eng[cid] = float64(time.Now().UnixNano()) / 1e9
	rawMap["engaged_ts"] = eng

	encoded, err := json.MarshalIndent(rawMap, "", "  ")
	if err != nil {
		return
	}
	tmpPath := fmt.Sprintf("%s.%d.tmp", statePath, os.Getpid())
	if os.WriteFile(tmpPath, encoded, 0o600) == nil {
		_ = os.Rename(tmpPath, statePath)
	}
}
