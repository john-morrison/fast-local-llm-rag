#!/usr/bin/env bash
set -Eeuo pipefail

app=/opt/local-rag
state=/var/lib/local-rag
update_state=/var/lib/local-rag-updates
unit=/etc/systemd/system/local-rag.service
config=/etc/local-rag-install.env
repo=john-morrison/fast-local-llm-rag
source_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
port=""
check=0
check_updates=0
update=0
local_source=0
revision=""
arguments=("$@")

usage() {
    cat <<'EOF'
Library Chat installer for Oracle Linux 9 and Ubuntu 24.04 LTS (x86-64).

  bash install.sh                Install the latest published build and models
  bash install.sh --check        Check VM prerequisites without making changes
  bash install.sh --check-updates Compare Ollama, models, application, and prerequisites
  bash install.sh --update       Apply updates from the published repository
  bash install.sh --port 8766    Install on an alternate loopback port
  bash install.sh --local-source Install the current source checkout
EOF
}

fail() { printf 'Installation stopped. %s\n' "$*" >&2; exit 1; }
step() { printf '\n%s\n' "$*"; }

while (($#)); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --check) check=1 ;;
        --check-updates) check_updates=1 ;;
        --update) update=1 ;;
        --local-source) local_source=1 ;;
        --port) (($# > 1)) || fail "Enter a port number."; port="$2"; shift ;;
        --bundle-revision) (($# > 1)) || fail "Missing bundle revision."; revision="$2"; shift ;;
        *) fail "Unknown option $1. Run bash install.sh --help." ;;
    esac
    shift
done

[[ "$(uname -s)" == Linux && "$(uname -m)" == x86_64 ]] || fail "Use an x86-64 Linux VM."
[[ -r /etc/os-release ]] || fail "Could not identify your Linux distribution."
# The distribution owns this configuration file.
. /etc/os-release
case "${ID:-}:${VERSION_ID:-}" in
    ol:9|ol:9.*) python=python3.12; manager=dnf ;;
    ubuntu:24.04) python=python3; manager=apt ;;
    *) fail "Use Oracle Linux 9 or Ubuntu 24.04 LTS." ;;
esac
[[ -d /run/systemd/system ]] || fail "Boot the VM with systemd before running the installer."
[[ "$(awk '/MemTotal/ {print $2}' /proc/meminfo)" -ge 7000000 ]] ||
    fail "Allocate at least 8 GiB of RAM. For concurrent CPU use, 32 GiB is recommended."
disk_path=/opt
[[ -d "$disk_path" ]] || disk_path=/
free_kib=$(df -Pk "$disk_path" | awk 'END {print $4}')
minimum_kib=$((16 * 1024 * 1024))
if ((update)); then minimum_kib=$((8 * 1024 * 1024)); fi
((check_updates || free_kib >= minimum_kib)) ||
    fail "Free $((minimum_kib / 1024 / 1024)) GiB on the filesystem containing /opt."
if [[ -z "$port" && -r "$config" ]]; then port=$(sed -n 's/^RAG_PORT=//p' "$config"); fi
port=${port:-8765}
[[ "$port" =~ ^[0-9]{1,5}$ ]] && ((10#$port >= 1024 && 10#$port <= 65535)) ||
    fail "Choose a port between 1024 and 65535."
port=$((10#$port))

if ((check)); then
    printf 'Preflight passed on %s. The application will use loopback port %s.\n' "$PRETTY_NAME" "$port"
    if command -v nvidia-smi >/dev/null && nvidia-smi -L >/dev/null 2>&1; then
        nvidia-smi --query-gpu=name,memory.total --format=csv,noheader
    else
        printf 'No working NVIDIA GPU detected. The installer will use the CPU model.\n'
    fi
    exit 0
fi

if ((EUID != 0)); then
    command -v sudo >/dev/null || fail "Run the installer using an administrator account with sudo."
    sudo /bin/bash "${BASH_SOURCE[0]}" "${arguments[@]}"
    if ((!check_updates)) && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]] && command -v xdg-open >/dev/null; then
        xdg-open "http://127.0.0.1:$port" >/dev/null 2>&1 || true
    fi
    exit 0
fi

if ((check_updates)); then
    [[ -x "$app/current/.venv/bin/python" ]] || fail "Install Library Chat before checking for updates."
    if systemctl is-active --quiet local-rag-update.service; then
        fail "Maintenance is already running. Open Updates to see its status."
    fi
    runuser -u local-rag -- touch "$state/update-check.request"
    systemctl start local-rag-update.service
    "$app/current/.venv/bin/python" -B "$app/current/maintenance.py" status
    exit 0
fi

if [[ -z "$revision" && "$local_source" == 0 ]]; then
    step "Downloading the latest application and model selection policy"
    if ! command -v curl >/dev/null; then
        if [[ "$manager" == apt ]]; then
            apt-get update -qq
            DEBIAN_FRONTEND=noninteractive apt-get install -y curl ca-certificates
        else
            dnf install -y curl ca-certificates
        fi
    fi
    bundle=$(mktemp -d)
    trap 'rm -rf -- "$bundle"' EXIT
    curl -fsSL --retry 2 "https://api.github.com/repos/$repo/commits/main" -o "$bundle/commit.json"
    revision=$(awk -F '"' '/^[[:space:]]*"sha":/ {print $4; exit}' "$bundle/commit.json")
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || fail "The application revision could not be verified."
    curl -fsSL --retry 2 "https://codeload.github.com/$repo/tar.gz/$revision" -o "$bundle/source.tar.gz"
    tar -xzf "$bundle/source.tar.gz" -C "$bundle" --strip-components=1 --no-same-owner --no-same-permissions
    /bin/bash "$bundle/install.sh" "${arguments[@]}" --bundle-revision "$revision"
    exit 0
fi

exec 9>/run/lock/local-rag-install.lock
flock -n 9 || fail "Another Library Chat installation is in progress."

[[ -f "$source_dir/maintenance.py" && -f "$source_dir/web/index.html" ]] ||
    fail "Use a complete checkout with --local-source."
if [[ -n "$revision" ]]; then
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || fail "Invalid application revision."
elif command -v git >/dev/null; then
    revision=$(git -C "$source_dir" rev-parse HEAD 2>/dev/null || true)
fi
revision=${revision:-local}
if command -v ss >/dev/null &&
    [[ -n "$(ss -H -ltn "sport = :$port")" ]] &&
    ! { systemctl is-active --quiet local-rag.service &&
        curl -fsS --noproxy '*' --max-time 3 "http://127.0.0.1:$port/health" | grep -q '"default_mode"'; }; then
    fail "Port $port is already in use. Use --port to select a different port."
fi

step "Installing document tools and Python prerequisites"
if [[ "$manager" == apt ]]; then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y         curl ca-certificates python3-venv poppler-utils antiword tesseract-ocr tesseract-ocr-eng zstd
else
    dnf install -y curl ca-certificates python3.12 python3.12-pip         poppler-utils libreoffice-writer tesseract tesseract-langpack-eng zstd
    if ((update)); then
        dnf upgrade -y curl ca-certificates python3.12 python3.12-pip             poppler-utils libreoffice-writer tesseract tesseract-langpack-eng zstd
    fi
fi
"$python" -c 'import sqlite3; sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE probe USING fts5(value)")'
read -r chat embed profile < <("$python" "$source_dir/maintenance.py" select)
[[ -n "$chat" && -n "$embed" ]] || fail "The model policy did not return a compatible model."

step "Preparing Ollama"
if ! command -v ollama >/dev/null || ! systemctl cat ollama.service >/dev/null 2>&1; then
    install_engine=latest
else
    systemctl start ollama.service
    install_engine=$("$python" "$source_dir/maintenance.py" ollama-version upgrade)
fi
if [[ -n "$install_engine" ]]; then
    engine_script=$(mktemp)
    curl -fsSL --retry 2 https://ollama.com/install.sh -o "$engine_script"
    if [[ "$install_engine" == latest ]]; then
        /bin/sh "$engine_script"
    else
        OLLAMA_VERSION="${install_engine#v}" /bin/sh "$engine_script"
    fi
    rm -f -- "$engine_script"
fi
systemctl enable --now ollama.service
if [[ -n "$install_engine" ]]; then
    systemctl restart ollama.service
fi
for _ in {1..30}; do
    if curl -fsS --noproxy '*' --max-time 2 http://127.0.0.1:11434/api/version >/dev/null 2>&1; then break; fi
    sleep 1
done
curl -fsS --noproxy '*' --max-time 3 http://127.0.0.1:11434/api/version >/dev/null ||
    fail "Ollama did not start. Review systemctl status ollama."
step "Downloading and verifying the $profile text and vision model ($chat) and retrieval model ($embed)"
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost OLLAMA_HOST=127.0.0.1:11434 ollama pull "$chat"
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost OLLAMA_HOST=127.0.0.1:11434 ollama pull "$embed"
mapfile -t digests < <("$python" "$source_dir/maintenance.py" verify "$chat" "$embed")
((${#digests[@]} == 2)) || fail "The selected models did not verify. Check that Ollama is current."
embed_alias="${embed%%:*}:rag-${digests[1]:0:16}"
chat_alias="${chat%%:*}:rag-${digests[0]:0:16}"
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost OLLAMA_HOST=127.0.0.1:11434 ollama cp "$embed" "$embed_alias"
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost OLLAMA_HOST=127.0.0.1:11434 ollama cp "$chat" "$chat_alias"

step "Installing Library Chat"
getent passwd local-rag >/dev/null || useradd --system --user-group --home-dir "$state" --shell /sbin/nologin local-rag
install -d -m 0755 "$app/releases" "$update_state"
install -d -m 0700 -o local-rag -g local-rag "$state"
release=$(mktemp -d "$app/releases/build.XXXXXXXX")
chmod 0755 "$release"
install -m 0644 "$source_dir/"{rag_index.py,rag_server.py,workspace.py,web_api.py,maintenance.py,requirements.txt,model-policy.json,install.sh} "$release"
install -d "$release/web"
install -m 0644 "$source_dir/web/"{index.html,style.css,app.js} "$release/web"
"$python" -m venv "$release/.venv"
"$release/.venv/bin/python" -m pip install --disable-pip-version-check -r "$release/requirements.txt"
"$release/.venv/bin/python" "$release/maintenance.py" record "$release/deployment.json" \
    "$revision" "$chat" "${digests[0]}" "$embed" "${digests[1]}"
"$release/.venv/bin/python" -B "$release/rag_server.py" --help >/dev/null

if ((update)) && [[ -f "$state/rag.sqlite" ]]; then
    step "Saving a recovery snapshot of chats and documents"
    backup="$state/pre-update-$(date -u +%Y%m%dT%H%M%SZ).sqlite"
    runuser -u local-rag -- "$release/.venv/bin/python" -B "$release/rag_server.py" \
        --db "$state/rag.sqlite" backup "$backup"
fi

old_release=$(readlink "$app/current" || true)
[[ ! -f "$unit" ]] || cp -p -- "$unit" "$release/previous.service"
[[ ! -f "$config" ]] || cp -p -- "$config" "$release/previous.env"
rollback() {
    code=$?
    if ((code != 0)); then
        if [[ -f "$release/previous.service" ]]; then
            cp -p -- "$release/previous.service" "$unit"
        else
            systemctl disable --now local-rag.service >/dev/null 2>&1 || true
            rm -f -- "$unit"
        fi
        if [[ -f "$release/previous.env" ]]; then
            cp -p -- "$release/previous.env" "$config"
        else
            rm -f -- "$config"
        fi
        if [[ -n "$old_release" ]]; then
            ln -sfnT "$old_release" "$app/current"
        else
            rm -f -- "$app/current"
        fi
        systemctl daemon-reload || true
        [[ ! -f "$unit" ]] || systemctl restart local-rag.service || true
        printf 'The application switch failed. The prior service configuration was restored if present.\n' >&2
    fi
}
trap rollback EXIT

cat > "$config" <<EOF
RAG_PORT=$port
RAG_CHAT_MODEL=$chat_alias
RAG_VISION_MODEL=$chat_alias
RAG_EMBED_MODEL=$embed_alias
EOF
chmod 0644 "$config"

cat > "$unit" <<'EOF'
[Unit]
Description=Library Chat
After=ollama.service network-online.target
Wants=ollama.service

[Service]
User=local-rag
Group=local-rag
WorkingDirectory=/opt/local-rag/current
StateDirectory=local-rag
Environment=HOME=/var/lib/local-rag
Environment=RAG_DB=/var/lib/local-rag/rag.sqlite
Environment=RAG_UPDATE_STATE=/var/lib/local-rag-updates/status.json
Environment=RAG_UPDATE_REQUEST_DIR=/var/lib/local-rag
EnvironmentFile=-/etc/local-rag.env
EnvironmentFile=/etc/local-rag-install.env
ExecStart=/opt/local-rag/current/.venv/bin/python -B /opt/local-rag/current/rag_server.py serve --port ${RAG_PORT} --answers 1
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
UMask=0077

[Install]
WantedBy=multi-user.target
EOF
cat > /etc/systemd/system/local-rag-update.path <<'EOF'
[Unit]
Description=Watch for Library Chat maintenance requests

[Path]
PathExists=/var/lib/local-rag/update-check.request
PathExists=/var/lib/local-rag/update-apply.request
Unit=local-rag-update.service

[Install]
WantedBy=multi-user.target
EOF
cat > /etc/systemd/system/local-rag-update.service <<'EOF'
[Unit]
Description=Check or apply Library Chat maintenance
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/opt/local-rag/current/.venv/bin/python -B /opt/local-rag/current/maintenance.py daemon
TimeoutStartSec=7200
EOF
ln -sfnT "$release" "$app/current"
systemctl daemon-reload
systemctl enable local-rag.service
systemctl restart local-rag.service
for _ in {1..30}; do
    if curl -fsS --noproxy '*' --max-time 2 "http://127.0.0.1:$port/health" >/dev/null 2>&1; then break; fi
    sleep 1
done
curl -fsS --noproxy '*' --max-time 3 "http://127.0.0.1:$port/" >/dev/null ||
    fail "The browser workspace did not start. Review journalctl -u local-rag."
systemctl enable --now local-rag-update.path
trap - EXIT
step "Library Chat is ready at http://127.0.0.1:$port/"
printf 'From another computer, keep this SSH tunnel open and use the same browser URL:\n'
printf '  ssh -N -L %s:127.0.0.1:%s %s@%s\n' "$port" "$port" "${SUDO_USER:-YOUR_VM_USER}" "$(hostname -f 2>/dev/null || hostname)"
printf 'For future changes, open Updates from the browser sidebar.\n'
