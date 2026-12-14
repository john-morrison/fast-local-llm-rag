"""Detect hardware, compare update sources, and publish managed installation status."""

import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

REPOSITORY = "john-morrison/fast-local-llm-rag"
HERE = Path(__file__).resolve().parent
POLICY = HERE / "model-policy.json"
STATUS = Path("/var/lib/local-rag-updates/status.json")
INSTALLED = Path("/opt/local-rag/current")
OLLAMA = "http://127.0.0.1:11434"
REGISTRY = "https://registry.ollama.ai/v2/library/"
DIGEST = re.compile(r"(?:sha256:)?([0-9a-f]{64})")
MODEL = re.compile(r"[a-z0-9][a-z0-9._-]*(?::[a-z0-9][a-z0-9._-]*)?")
VERSIONS = {"numpy": (2, 1), "openpyxl": (3, 1, 5), "Pillow": (12, 2)}
LOCAL = build_opener(ProxyHandler({}))
PACKAGES = {
    "ubuntu": ("curl", "ca-certificates", "python3-venv", "poppler-utils", "antiword",
               "tesseract-ocr", "tesseract-ocr-eng", "zstd"),
    "ol": ("curl", "ca-certificates", "python3.12", "python3.12-pip", "poppler-utils",
           "libreoffice-writer", "tesseract", "tesseract-langpack-eng", "zstd"),
}


def os_id():
    for line in Path("/etc/os-release").read_text().splitlines():
        key, _, value = line.partition("=")
        if key == "ID":
            return value.strip('"')
    raise ValueError("Could not identify this Linux distribution.")


def external_request(url, accept="application/json", header_path=None):
    command = [
        "curl", "-q", "--fail", "--silent", "--show-error", "--location",
        "--connect-timeout", "6", "--max-time", "20", "--max-filesize", "2097152",
        "--user-agent", "Local-RAG-Updater", "--header", f"Accept: {accept}",
    ]
    if header_path is not None:
        command.extend(["--dump-header", str(header_path)])
    result = subprocess.run([*command, url], capture_output=True, check=False, timeout=24)
    if result.returncode:
        # Curl diagnostics may contain proxy details. Keep them out of the update log and UI.
        if b"407" in result.stderr:
            raise ValueError("The proxy rejected the update request. Check its credentials.")
        if result.returncode in {51, 60, 77}:
            raise ValueError("TLS verification failed. Check the Linux system trust store.")
        raise ValueError(f"External request failed (curl exit {result.returncode}).")
    if len(result.stdout) > 2097152:
        raise ValueError("The update request returned too much data.")
    return result.stdout


def json_request(url, body=None):
    if not url.startswith(OLLAMA + "/"):
        return json.loads(external_request(url))
    headers = {"User-Agent": "Local-RAG-Updater", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, None if body is None else json.dumps(body).encode(), headers)
    with LOCAL.open(request, timeout=12) as response:
        return json.load(response)


def version(value):
    match = re.fullmatch(r"v?(\d+(?:\.\d+){1,3})", value or "")
    return tuple(map(int, match[1].split("."))) if match else ()


def file_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def policy(path):
    data = json.loads(path.read_text())
    profiles = data.get("profiles", [])
    if (data.get("schema") != 1 or not profiles or not any(item["minimum_vram_mib"] == item.get("minimum_ram_mib", 0) == 0 for item in profiles)
            or any(type(item["minimum_vram_mib"]) is not int or item["minimum_vram_mib"] < 0
                   or type(item.get("minimum_ram_mib", 0)) is not int or item.get("minimum_ram_mib", 0) < 0
                   or not MODEL.fullmatch(item["chat"]) or "cloud" in item["chat"].split(":")[-1]
                   for item in profiles)
            or not MODEL.fullmatch(data["embedding"])):
        raise ValueError("The model policy is invalid.")
    return data


def vram_mib():
    try:
        output = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            text=True, timeout=6, stderr=subprocess.DEVNULL)
        return max(int(line) for line in output.splitlines())
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def ram_mib():
    try:
        with Path("/proc/meminfo").open() as memory:
            for line in memory:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return 0


def selected(data):
    vram, ram = vram_mib(), ram_mib()
    compatible = (item for item in data["profiles"]
                  if item["minimum_vram_mib"] <= vram and item.get("minimum_ram_mib", 0) <= ram)
    return max(compatible, key=lambda item: (item["minimum_vram_mib"], item.get("minimum_ram_mib", 0)))


def remote_commit():
    result = json_request(f"https://api.github.com/repos/{REPOSITORY}/commits/main")["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", result):
        raise ValueError("Could not verify the application revision.")
    return result


def remote_policy(commit):
    remote = json_request(f"https://raw.githubusercontent.com/{REPOSITORY}/{commit}/model-policy.json")
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "policy.json"
        path.write_text(json.dumps(remote))
        return policy(path)


def manifest_digest(tag):
    if not MODEL.fullmatch(tag):
        raise ValueError("Invalid registry model tag.")
    name, _, label = tag.partition(":")
    url = REGISTRY + name + "/manifests/" + (label or "latest")
    with tempfile.TemporaryDirectory() as workspace:
        header_file = Path(workspace) / "headers"
        body = external_request(url, "application/vnd.docker.distribution.manifest.v2+json", header_file)
        headers = {}
        for line in header_file.read_text(errors="replace").splitlines():
            if line.startswith("HTTP/"):
                headers.clear()
            key, delimiter, value = line.partition(":")
            if delimiter:
                headers[key.lower()] = value.strip()
        value = (headers.get("ollama-content-digest") or headers.get("docker-content-digest")
                 or hashlib.sha256(body).hexdigest())
    match = DIGEST.fullmatch(value)
    if not match:
        raise ValueError("The registry returned an invalid model digest.")
    return match[1]


def package_updates():
    distro = os_id()
    packages = PACKAGES[distro]
    if distro == "ol":
        result = subprocess.run(["dnf", "-q", "check-update", *packages],
                                text=True, capture_output=True, timeout=240)
        if result.returncode not in {0, 100}:
            raise ValueError("DNF could not check prerequisites.")
        return [line.split()[0] for line in result.stdout.splitlines()
                if line.split() and line.split()[0].rsplit(".", 1)[0] in packages]

    subprocess.run(["apt-get", "update", "-qq"], check=True, timeout=240)
    pending = []
    output = subprocess.check_output(["apt-cache", "policy", *packages], text=True, timeout=30)
    for block in re.split(r"(?m)^(?=\S+?:$)", output):
        match = re.search(r"(?m)^(.+?):\s*\n\s+Installed: (\S+)\s*\n\s+Candidate: (\S+)", block)
        if match and match[2] != match[3] and match[3] != "(none)":
            pending.append(match[1])
    return pending


def saved_status(state, message, items=None, available=False):
    record = {"state": state, "message": message, "items": items or [],
              "available": available, "timestamp": int(time.time())}
    STATUS.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=STATUS.parent, delete=False) as handle:
        handle.write(json.dumps(record))
        temporary = Path(handle.name)
    temporary.chmod(0o644)
    temporary.replace(STATUS)
    return record


def installed_record():
    return file_json(INSTALLED / "deployment.json", {})


def inspect_updates():
    installed = installed_record()
    items = []
    pending = False
    failures = []

    def compare(label, current, lookup, stale, detail=""):
        nonlocal pending
        try:
            latest = lookup()
            changed = stale(latest)
            pending |= changed
            items.append({"label": label, "current": current, "latest": latest,
                          "detail": (("Update available. " if changed else "") + detail).strip()})
        except Exception as error:
            failures.append(label)
            print(f"{label} check failed: {error}", file=sys.stderr)
            items.append({"label": label, "current": current, "latest": "Check unavailable",
                          "detail": "The update source could not be checked."})

    desired = policy(POLICY)
    try:
        commit = remote_commit()
        compare("Application revision", installed.get("revision", "Local checkout"), lambda: commit,
                lambda item: item != installed.get("revision"))
        desired = remote_policy(commit)
    except Exception as error:
        failures.append("Application policy")
        print(f"Could not check application policy: {error}", file=sys.stderr)
    profile = selected(desired)
    try:
        engine = json_request(OLLAMA + "/api/version")["version"]
    except Exception:
        engine = "Unavailable"
    compare("Ollama", engine, lambda: json_request("https://api.github.com/repos/ollama/ollama/releases/latest")["tag_name"],
            lambda item: version(item) > version(engine))
    for key, label, tag in (("chat", "Text and vision model", profile["chat"]),
                            ("embedding", "Retrieval model", desired["embedding"])):
        try:
            digest = manifest_digest(tag)
            current = installed.get(key, {})
            current_digest = current.get("digest", "")
            changed = tag != current.get("tag") or digest != current_digest
            pending |= changed
            items.append({"label": label, "current": current.get("tag", "Unknown") + " " + current_digest[:10],
                          "latest": tag + " " + digest[:10],
                          "detail": "Update available." if changed else "Current"})
        except Exception as error:
            failures.append(label)
            print(f"{label} check failed: {error}", file=sys.stderr)
            items.append({"label": label, "current": installed.get(key, {}).get("tag", "Unknown"),
                          "latest": "Check unavailable"})
    compare("Linux prerequisites", "Installed", package_updates, bool)
    if isinstance(items[-1]["latest"], list):
        items[-1]["latest"] = ", ".join(items[-1]["latest"]) or "Current"
    for name, floor in VERSIONS.items():
        current = importlib.metadata.version(name)
        compare(name, current, lambda: json_request(f"https://pypi.org/pypi/{name}/json")["info"]["version"],
                lambda item: version(item)[:1] == floor[:1] and version(item) > version(current),
                "The installer uses versions within the application's supported range.")
    message = "Updates are available." if pending else "The deployment is up to date."
    if failures:
        message += " Some checks could not be completed."
    return saved_status("checked", message, items, pending)


def daemon():
    directory = Path("/var/lib/local-rag")
    requested = set()
    for action in ("check", "apply"):
        try:
            (directory / f"update-{action}.request").unlink()
            requested.add(action)
        except FileNotFoundError:
            continue
    if not requested:
        return
    old = file_json(STATUS, {})
    try:
        if "apply" in requested:
            if old.get("state") != "checked" or not old.get("available"):
                raise ValueError("Check for available updates first.")
            saved_status("running", "Installing updates. The workspace may restart shortly.", old.get("items"))
            subprocess.run(["/bin/bash", str(INSTALLED / "install.sh"), "--update"], check=True)
            saved_status("completed", "Updates installed and the workspace is running.")
        else:
            saved_status("running", "Checking the application, runtime, models, and prerequisites.")
            inspect_updates()
    except Exception as error:
        print(f"Maintenance failed: {error}", file=sys.stderr)
        saved_status("error", "Maintenance did not complete. Check again or ask the administrator "
                     "to review the local-rag-update service log.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["select", "packages", "daemon", "record", "verify", "revision", "ollama-version", "status"])
    parser.add_argument("args", nargs="*")
    args = parser.parse_args()
    if args.command == "select":
        data = policy(Path(args.args[0]) if args.args else POLICY)
        choice = selected(data)
        print(choice["chat"], data["embedding"], choice["name"])
    elif args.command == "packages":
        print(" ".join(PACKAGES[os_id()]))
    elif args.command == "daemon":
        daemon()
    elif args.command == "status":
        status = file_json(STATUS, {})
        print(status.get("message", "No maintenance result is available."))
        for item in status.get("items", []):
            print(f"{item['label']}: {item['current']} → {item['latest']}")
        if status.get("state") in {"error", "running", None}:
            sys.exit(1)
    elif args.command == "revision":
        print(remote_commit())
    elif args.command == "ollama-version":
        local = json_request(OLLAMA + "/api/version")["version"]
        if args.args and args.args[0] == "upgrade":
            latest = json_request("https://api.github.com/repos/ollama/ollama/releases/latest")["tag_name"]
            print(latest if version(latest) > version(local) else "")
        else:
            print(local)
    elif args.command == "verify":
        tags = json_request(OLLAMA + "/api/tags")["models"]
        for tag, capability in zip(args.args, ("vision", "embedding"), strict=True):
            caps = json_request(OLLAMA + "/api/show", {"model": tag}).get("capabilities", [])
            if capability not in caps:
                raise ValueError(f"{tag} needs Ollama support for {capability}.")
            name = tag if ":" in tag else tag + ":latest"
            model = next(item for item in tags if item["name"] == name)
            match = DIGEST.fullmatch(model["digest"])
            if not match:
                raise ValueError("Ollama returned an invalid installed model digest.")
            print(match[1])
    elif args.command == "record":
        path, revision, chat, chat_digest, embed, embed_digest = args.args
        Path(path).write_text(json.dumps({
            "revision": revision,
            "chat": {"tag": chat, "digest": chat_digest},
            "embedding": {"tag": embed, "digest": embed_digest},
        }))


if __name__ == "__main__":
    main()
