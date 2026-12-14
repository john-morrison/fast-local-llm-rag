#!/usr/bin/env bash
# Proxy credentials must not appear in shell traces.
set +x
set -Eeuo pipefail

app=/opt/local-rag
state=/var/lib/local-rag
update_state=/var/lib/local-rag-updates
unit=/etc/systemd/system/local-rag.service
config=/etc/local-rag-install.env
proxy_env=/etc/local-rag-proxy.env
systemd_units=/etc/systemd/system
proxy_mode=auto
proxy_input=0
proxy_changed=0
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
  bash install.sh --configure-proxy  Prompt for new proxy settings
  bash install.sh --no-proxy         Use a direct connection and clear the managed proxy
EOF
}

fail() { printf 'Installation stopped. %s\n' "$*" >&2; exit 1; }
step() { printf '\n%s\n' "$*"; }

detect_proxy() {
    proxy_http=${http_proxy:-${HTTP_PROXY:-}}
    proxy_https=${https_proxy:-${HTTPS_PROXY:-}}
    if [[ -z "$proxy_http" && -z "$proxy_https" ]]; then
        proxy_https=${all_proxy:-${ALL_PROXY:-}}
    fi
    proxy_bypass=${no_proxy:-${NO_PROXY:-}}
}

read_saved_proxy() {
    local key value
    proxy_http="" proxy_https="" proxy_bypass=""
    while IFS='=' read -r key value; do
        case "$key" in
            http_proxy) proxy_http=$value ;;
            https_proxy) proxy_https=$value ;;
            no_proxy) proxy_bypass=$value ;;
        esac
    done < "$proxy_env"
}

valid_proxy_url() {
    local pattern='^https?://([A-Za-z0-9._~%+!$&()*+,;=:-]+@)?([A-Za-z0-9._-]+|\[[A-Fa-f0-9:.]+\])(:([0-9]{1,5}))?/?$'
    [[ -z "$1" ]] && return 0
    [[ "$1" =~ $pattern ]] || return 1
    local number=${BASH_REMATCH[4]}
    [[ -z "$number" ]] || ((10#$number >= 1 && 10#$number <= 65535))
}

encode_proxy_credential() {
    local LC_ALL=C value=$1 index char
    for ((index=0; index<${#value}; index++)); do
        char=${value:index:1}
        case "$char" in
            [a-zA-Z0-9._~-]) printf '%s' "$char" ;;
            *) printf '%%%02X' "'$char" ;;
        esac
    done
}

export_proxy() {
    if [[ -n "$proxy_http" && "$proxy_http" != *://* ]]; then proxy_http="http://$proxy_http"; fi
    if [[ -n "$proxy_https" && "$proxy_https" != *://* ]]; then proxy_https="http://$proxy_https"; fi
    valid_proxy_url "$proxy_http" && valid_proxy_url "$proxy_https" || return 1
    proxy_http=${proxy_http:-$proxy_https}
    proxy_https=${proxy_https:-$proxy_http}
    proxy_bypass=${proxy_bypass//[[:blank:]]/}
    local bypass_pattern='^[][a-zA-Z0-9_.,:*/-]*$'
    [[ "$proxy_bypass" =~ $bypass_pattern ]] || return 1
    local host
    for host in localhost 127.0.0.1 ::1 '[::1]'; do
        if [[ ",$proxy_bypass," != *",$host,"* ]]; then
            proxy_bypass="${proxy_bypass:+$proxy_bypass,}$host"
        fi
    done
    export http_proxy=$proxy_http HTTP_PROXY=$proxy_http
    export https_proxy=$proxy_https HTTPS_PROXY=$proxy_https
    export no_proxy=$proxy_bypass NO_PROXY=$proxy_bypass
    unset all_proxy ALL_PROXY
}

enter_proxy() {
    local address answer user password
    while true; do
        printf 'Proxy address (example http://proxy.example.com:8080, input hidden, blank to cancel): ' >&2
        IFS= read -r -s -u 8 address || return 1
        printf '\n' >&2
        [[ -n "$address" ]] || return 1
        if [[ "$address" != *://* ]]; then address="http://$address"; fi
        if valid_proxy_url "$address" && [[ "$address" != *@* ]]; then break; fi
        printf 'Enter an HTTP or HTTPS proxy address without credentials.\n' >&2
    done
    printf 'Does the proxy require a username and password? [y/N] ' >&2
    IFS= read -r -u 8 answer || return 1
    if [[ "$answer" == [yY]* ]]; then
        printf 'Proxy username: ' >&2
        IFS= read -r -u 8 user || return 1
        [[ -n "$user" ]] || return 1
        printf 'Proxy password: ' >&2
        IFS= read -r -s -u 8 password || return 1
        printf '\n' >&2
        address="${address%%://*}://$(encode_proxy_credential "$user"):$(encode_proxy_credential "$password")@${address#*://}"
    fi
    proxy_http=$address proxy_https=$address
}

proxy_probe() {
    local url="https://raw.githubusercontent.com/$repo/main/install.sh" response
    if ((local_source)); then url="https://ollama.com/install.sh"; fi
    if command -v curl >/dev/null; then
        response=$(curl -q --fail --silent --show-error --location --connect-timeout 5 --max-time 12 "$url") ||
            return $?
    elif command -v wget >/dev/null; then
        response=$(wget -q --timeout=6 --tries=1 -O - "$url") || return $?
    elif command -v python3 >/dev/null; then
        response=$(python3 -c 'import sys, urllib.request; print(urllib.request.urlopen(sys.argv[1], timeout=8).read(128).decode())' "$url") ||
            return $?
    else
        return 125
    fi
    [[ "$response" == '#!'* ]] || return 1
}

configure_network() {
    local interactive=0 from_environment=0 answer errors code
    if [[ "$proxy_mode" == direct ]]; then
        proxy_http="" proxy_https="" proxy_bypass=""
        export_proxy
        return
    fi
    if { exec 8</dev/tty; } 2>/dev/null; then interactive=1; fi
    if [[ -n "$proxy_http$proxy_https" ]]; then
        from_environment=1
    elif [[ -f "$proxy_env" ]]; then
        read_saved_proxy
    fi
    if [[ "$proxy_mode" == prompt ]]; then
        ((interactive)) || fail "--configure-proxy needs a terminal. For unattended setup, set https_proxy."
        enter_proxy || fail "Proxy setup was canceled."
    elif ((from_environment && interactive && !update)); then
        printf 'Proxy settings were detected. Use them? [Y/n] ' >&2
        IFS= read -r -u 8 answer || fail "Proxy setup was canceled."
        if [[ "$answer" == [nN]* ]]; then enter_proxy || fail "Proxy setup was canceled."; fi
    fi
    while true; do
        if export_proxy; then
            if errors=$(proxy_probe 2>&1); then break; else code=$?; fi
            if ((code == 125)); then
                if [[ -z "$proxy_http$proxy_https" ]] && ((interactive)); then
                    printf 'No network test client is available yet. Does this VM require a proxy? [y/N] ' >&2
                    IFS= read -r -u 8 answer || fail "Proxy setup was canceled."
                    if [[ "$answer" == [yY]* ]]; then
                        enter_proxy || fail "Proxy setup was canceled."
                        export_proxy || fail "The proxy settings are invalid."
                    fi
                fi
                break
            fi
            case "$errors" in
                *407*) printf 'The proxy requires authentication or rejected the credentials.\n' >&2 ;;
                *certificate*|*CERTIFICATE*) printf 'TLS verification failed. If your proxy inspects HTTPS, have IT install its CA into the Linux system trust store.\n' >&2 ;;
                *) printf 'Could not reach the download server. A corporate proxy or firewall may be required.\n' >&2 ;;
            esac
        else
            printf 'Proxy settings are invalid. Use an HTTP or HTTPS proxy URL and a comma-separated NO_PROXY list.\n' >&2
        fi
        ((interactive)) || fail "Check network access and set https_proxy, or run with --configure-proxy in a terminal."
        enter_proxy || fail "Proxy setup was canceled."
    done
    if ((interactive)); then exec 8<&-; fi
    if [[ -n "$proxy_https" ]]; then step "Using a proxy for external downloads"; fi
}

write_proxy_file() {
    local destination=$1 temporary
    temporary=$(mktemp "${destination}.XXXXXXXX")
    cat > "$temporary"
    if [[ -f "$destination" ]] && cmp -s "$temporary" "$destination" && [[ ! -L "$destination" ]]; then
        chmod 0600 "$destination"
        rm -f -- "$temporary"
    else
        chmod 0600 "$temporary"
        mv -f -- "$temporary" "$destination"
        proxy_changed=1
    fi
}

save_proxy() {
    if [[ -z "$proxy_http$proxy_https" && ! -e "$proxy_env" && "$proxy_mode" != direct ]]; then return; fi
    local variable
    local contents=""
    for variable in http_proxy https_proxy no_proxy HTTP_PROXY HTTPS_PROXY NO_PROXY; do
        printf -v contents '%s%s=%s\n' "$contents" "$variable" "${!variable}"
    done
    write_proxy_file "$proxy_env" <<EOF
${contents}all_proxy=
ALL_PROXY=
EOF
    install -d -m 0755 "$systemd_units/ollama.service.d" "$systemd_units/local-rag-update.service.d"
    write_proxy_file "$systemd_units/ollama.service.d/90-local-rag-proxy.conf" <<EOF
[Service]
EnvironmentFile=$proxy_env
UnsetEnvironment=HTTP_PROXY http_proxy ALL_PROXY all_proxy
EOF
    write_proxy_file "$systemd_units/local-rag-update.service.d/90-local-rag-proxy.conf" <<EOF
[Service]
EnvironmentFile=$proxy_env
EOF
    if ((proxy_changed)); then systemctl daemon-reload; fi
}

[[ "${BASH_SOURCE[0]}" == "$0" ]] || return 0

while (($#)); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --check) check=1 ;;
        --check-updates) check_updates=1 ;;
        --configure-proxy) proxy_mode=prompt ;;
        --no-proxy) proxy_mode=direct ;;
        --proxy-stdin) proxy_input=1 ;;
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
    detect_proxy
    sudo -v
    printf '%s\0' "$proxy_http" "$proxy_https" "$proxy_bypass" |
        sudo /bin/bash "${BASH_SOURCE[0]}" "${arguments[@]}" --proxy-stdin
    if ((!check_updates)) && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]] && command -v xdg-open >/dev/null; then
        xdg-open "http://127.0.0.1:$port" >/dev/null 2>&1 || true
    fi
    exit 0
fi

if ((proxy_input)) && [[ -z "$revision" ]]; then
    IFS= read -r -d '' proxy_http && IFS= read -r -d '' proxy_https && IFS= read -r -d '' proxy_bypass ||
        fail "Could not transfer proxy settings through sudo."
else
    detect_proxy
fi
if [[ -z "$revision" ]]; then
    configure_network
else
    export_proxy || fail "Invalid proxy settings in the installation bundle."
fi

if ((check_updates)); then
    [[ -x "$app/current/.venv/bin/python" ]] || fail "Install Library Chat before checking for updates."
    if systemctl is-active --quiet local-rag-update.service; then
        fail "Maintenance is already running. Open Updates to see its status."
    fi
    save_proxy
    if ((proxy_changed)) && systemctl is-active --quiet ollama.service; then
        systemctl restart ollama.service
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
    curl -q -fsSL --retry 2 "https://api.github.com/repos/$repo/commits/main" -o "$bundle/commit.json"
    revision=$(awk -F '"' '/^[[:space:]]*"sha":/ {print $4; exit}' "$bundle/commit.json")
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || fail "The application revision could not be verified."
    curl -q -fsSL --retry 2 "https://codeload.github.com/$repo/tar.gz/$revision" -o "$bundle/source.tar.gz"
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
save_proxy
if ! command -v ollama >/dev/null || ! systemctl cat ollama.service >/dev/null 2>&1; then
    install_engine=latest
else
    systemctl start ollama.service
    install_engine=$("$python" "$source_dir/maintenance.py" ollama-version upgrade)
fi
if [[ -n "$install_engine" ]]; then
    engine_script=$(mktemp)
    curl -q -fsSL --retry 2 https://ollama.com/install.sh -o "$engine_script"
    if [[ "$install_engine" == latest ]]; then
        /bin/sh "$engine_script"
    else
        OLLAMA_VERSION="${install_engine#v}" /bin/sh "$engine_script"
    fi
    rm -f -- "$engine_script"
fi
systemctl enable --now ollama.service
if [[ -n "$install_engine" ]] || ((proxy_changed)); then
    systemctl restart ollama.service
fi
for _ in {1..30}; do
    if curl -fsS --noproxy '*' --max-time 2 http://127.0.0.1:11434/api/version >/dev/null 2>&1; then break; fi
    sleep 1
done
curl -fsS --noproxy '*' --max-time 3 http://127.0.0.1:11434/api/version >/dev/null ||
    fail "Ollama did not start. Review systemctl status ollama."
step "Downloading and verifying the $profile text and vision model ($chat) and retrieval model ($embed)"
env -u HTTP_PROXY -u http_proxy OLLAMA_HOST=127.0.0.1:11434 ollama pull "$chat"
env -u HTTP_PROXY -u http_proxy OLLAMA_HOST=127.0.0.1:11434 ollama pull "$embed"
mapfile -t digests < <("$python" "$source_dir/maintenance.py" verify "$chat" "$embed")
((${#digests[@]} == 2)) || fail "The selected models did not verify. Check that Ollama is current."
embed_alias="${embed%%:*}:rag-${digests[1]:0:16}"
chat_alias="${chat%%:*}:rag-${digests[0]:0:16}"
env -u HTTP_PROXY -u http_proxy OLLAMA_HOST=127.0.0.1:11434 ollama cp "$embed" "$embed_alias"
env -u HTTP_PROXY -u http_proxy OLLAMA_HOST=127.0.0.1:11434 ollama cp "$chat" "$chat_alias"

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
trust_bundle=/etc/ssl/certs/ca-certificates.crt
if [[ "$manager" == dnf ]]; then trust_bundle=/etc/pki/tls/certs/ca-bundle.crt; fi
PIP_CERT="${PIP_CERT:-$trust_bundle}" "$release/.venv/bin/python" -m pip install \
    --disable-pip-version-check -r "$release/requirements.txt"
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
