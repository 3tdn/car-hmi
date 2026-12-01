#!/usr/bin/env bash
# Shared setup for Linux launchers. Relative paths always refer to the repo.
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"
# Parse the complete file before applying any values. Do not source operator
# text as shell code, or let a malformed file leave partially applied overrides.
HMI_ENV_SYSTEMD_CONTENT=""
if [[ ! -f .env ]]; then
    echo '[env] ERROR: .env is missing; continuing with defaults.' >&2
else
    env_python="${PROJECT_DIR}/.venv/bin/python"
    if [[ ! -x "$env_python" ]]; then
        env_python="$(command -v python3 || true)"
    fi
    if [[ -z "$env_python" ]]; then
        echo '[env] ERROR: Cannot validate .env without Python; continuing with defaults.' >&2
    elif env_exports="$("$env_python" "$PROJECT_DIR/scripts/linux_env.py" "$PROJECT_DIR/.env")"; then
        # linux_env.py emits only validated identifiers and shlex-quoted literals.
        eval "$env_exports"
    fi
    unset env_exports env_python
fi
export CAR_HMI_PROJECT_DIR="$PROJECT_DIR"
export CAR_HMI_FRONTEND_PATH="${CAR_HMI_FRONTEND_PATH:-}"
if [[ -z "$CAR_HMI_FRONTEND_PATH" ]]; then
    FRONTEND_DIR=""
elif [[ "$CAR_HMI_FRONTEND_PATH" = /* ]]; then
    FRONTEND_DIR="$CAR_HMI_FRONTEND_PATH"
else
    FRONTEND_DIR="$PROJECT_DIR/$CAR_HMI_FRONTEND_PATH"
fi

use_frontend_runtime() {
    local node_dir="$PROJECT_DIR/.venv/node-26/bin"
    local version_check='process.exit(Number(process.versions.node.split(".")[0]) >= 26 ? 0 : 1)'
    if node -e "$version_check" 2>/dev/null && npm --version >/dev/null 2>&1; then
        return 0
    fi
    if [[ -x "$node_dir/npm" ]] && "$node_dir/node" -e "$version_check" 2>/dev/null &&
        "$node_dir/node" "$node_dir/npm" --version >/dev/null 2>&1; then
        export PATH="$node_dir:$PATH"
        return 0
    fi
    return 1
}

require_frontend_runtime() {
    if [[ -z "$FRONTEND_DIR" ]]; then
        echo 'Set CAR_HMI_FRONTEND_PATH in the backend .env before starting the frontend.' >&2
        return 1
    fi
    if ! use_frontend_runtime; then
        echo 'Node.js >= 26 and npm are required. Run scripts/setup_linux.sh to install Node.js 26.' >&2
        return 1
    fi
    if [[ ! -f "$FRONTEND_DIR/package.json" || ! -f "$FRONTEND_DIR/package-lock.json" ]]; then
        echo "Frontend project not found: $FRONTEND_DIR" >&2
        return 1
    fi
}

prepare_frontend() {
    npm --prefix "$FRONTEND_DIR" ci --include=dev || return $?
    npm --prefix "$FRONTEND_DIR" run build || return $?
    [[ -f "$FRONTEND_DIR/dist/index.html" ]] || {
        echo "Frontend build did not produce dist/index.html: $FRONTEND_DIR" >&2
        return 1
    }
}
