#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 (Python 3.11+) is required." >&2
  exit 1
fi

PY_OK="$(python3 -c 'import sys; print(int(sys.version_info >= (3, 11)))')"
if [[ "${PY_OK}" != "1" ]]; then
  echo "Error: Python 3.11+ is required (found $(python3 --version))." >&2
  exit 1
fi

mkdir -p "${BIN_DIR}"
chmod +x "${REPO_DIR}/ags"
ln -sfn "${REPO_DIR}/ags" "${BIN_DIR}/ags"

# If OpenAI Codex CLI was installed under NVM (`~/.nvm/versions/node/*/bin/codex`) and isn't in BIN_DIR, expose it cleanly
if ! command -v codex >/dev/null 2>&1 && [[ ! -e "${BIN_DIR}/codex" ]]; then
  NVM_CODEX="$(ls -1 "${HOME}"/.nvm/versions/node/*/bin/codex 2>/dev/null | tail -n 1 || true)"
  if [[ -n "${NVM_CODEX}" && -x "${NVM_CODEX}" ]]; then
    ln -sfn "${NVM_CODEX}" "${BIN_DIR}/codex"
  fi
fi

echo "✓ Installed ags -> ${BIN_DIR}/ags"

DETECTED=()
for cli_name in agy claude codex; do
  if command -v "${cli_name}" >/dev/null 2>&1 || [[ -x "${BIN_DIR}/${cli_name}" ]]; then
    DETECTED+=("${cli_name}")
  fi
done
if [[ "${#DETECTED[@]}" -gt 0 ]]; then
  echo "✓ Detected agent harnesses: ${DETECTED[*]}"
else
  echo "Note: Install at least one supported CLI harness (agy, claude, or codex) to launch sessions."
fi

if [[ ":${PATH}:" != *":${BIN_DIR}:"* ]]; then
  SHELL_RC="~/.zshrc"
  if [[ "${SHELL:-}" == *"bash"* ]]; then
    SHELL_RC="~/.bashrc"
  fi
  echo ""
  echo "Note: ${BIN_DIR} is not in your PATH yet. Add this to ${SHELL_RC}:"
  echo '  export PATH="$HOME/.local/bin:$PATH"'
else
  echo "✓ Ready! Type 'ags' in any terminal to launch Mission Control."
fi
