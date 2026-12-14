# Library Chat

Index a directory of PDF, DOC, DOCX, XLSX and TXT files and retrieve passages from a local SQLite database. Keyword search uses FTS5 and BM25. Hybrid search combines BM25 with cosine similarity via reciprocal rank fusion. Ollama handles embedding and streamed, source-cited answers.

See [Architecture](ARCHITECTURE.md) for the design, reliability model, and criteria for scaling beyond one VM.

## Install and open Library Chat

Run this on the Linux VM as an administrator with sudo access.

```sh
curl -fL https://raw.githubusercontent.com/john-morrison/fast-local-llm-rag/main/install.sh -o install-library-chat.sh
bash install-library-chat.sh
```

The installer checks Oracle Linux 9 or Ubuntu 24.04 LTS, systemd, memory, disk
space, and the application port. It installs Python, file readers, OCR, Ollama,
and the selected models. It starts both services and verifies that the browser
workspace opens. The first install needs internet access and downloads several
gigabytes. Run `bash install-library-chat.sh --check` for a local preflight or
use `--port 8766` if the default port is in use.

Open **http://127.0.0.1:8765/** on the VM. For a cloud or headless VM, run the SSH
forwarding command printed by the installer from your own computer, substituting
your VM login and reachable hostname or IP if necessary. Keep the tunnel open
and use the same browser address.

### Install behind a corporate proxy

The installer detects the standard `http_proxy`, `https_proxy`, and
`no_proxy` variables, including uppercase variants. If the settings are
missing or fail the connectivity check, an interactive installer asks for
the proxy address and optional username and password. It hides the
password and stores the settings in a root-only file so Ollama downloads and
browser-triggered updates can use the same route. Connections to the local
app and Ollama bypass the proxy.

If the first download is blocked, download `install.sh` on an approved
connection and copy it onto the VM. Then run:

```sh
bash install.sh --configure-proxy
```

For unattended installation, set the proxy variables before running the
script. Use the correct scheme for the proxy itself. An HTTP proxy often
handles HTTPS downloads through CONNECT, so `https_proxy=http://...` is
valid. Use percent-encoded credentials when supplying an authenticated
URL through environment variables.

```sh
export https_proxy=http://proxy.example.com:8080
export no_proxy=.internal.example.com
bash install.sh
```

To replace saved settings on an existing installation, run
`bash install.sh --check-updates --configure-proxy`. Use
`bash install.sh --check-updates --no-proxy` when moving to a direct
connection. Package-manager settings maintained by your organization still
apply. If the proxy inspects HTTPS, have IT add its CA to the Linux system
trust store before setup. TLS certificate verification stays enabled.
[Ollama proxy configuration](https://docs.ollama.com/faq#how-do-i-use-ollama-behind-a-proxy)

## Use the browser workspace

- Open **Document library** to upload, download, delete, or retry files. Drag in
  PDF, DOC, DOCX, XLSX, TXT, JPEG, PNG, and WebP files. Documents can be up to
  32 MiB and images up to 12 MiB. The library shows each file's indexing status.
- Start a **New chat** and leave **Use library** selected for source-based
  answers. Open numbered citations to see the matching passage. Use
  **Attach image** to ask about a screenshot or photograph directly. The
  library indexes image text with OCR and uses vision descriptions for
  images with little readable text.
- Conversations save automatically. Search them by title or message text,
  reopen a conversation to continue it, or rename, export, and delete it.
  Each reply gets a bounded slice of recent conversation context. The entire
  saved transcript remains available to browse.
- Open **Updates**, choose **Check for updates**, then **Apply updates** if
  available. The app compares the published build and hardware policy, stable
  Ollama release, model digests, and supported Linux and Python prerequisites.
  Applying updates may briefly restart the workspace. The installer saves a
  recovery snapshot of the default database before switching builds, and resets
  the application service to the prior build if the new one fails startup.
  From a terminal, run `bash install-library-chat.sh --check-updates` or
  `bash install-library-chat.sh --update`.

### Model selection

Every standard install downloads the latest published compatibility policy with
the application. The current policy picks Qwen3.5 2B for lower-memory VMs, 4B for
larger CPU VMs, and 9B when a working NVIDIA device has at least 16 GiB VRAM and
the VM has sufficient RAM. The installer verifies vision support and installs
EmbeddingGemma for retrieval. On future checks it compares the live registry
digests and reevaluates the profile against the VM's hardware. New model
families are introduced through updates to the published policy so they can be
tested for compatibility. [Qwen3.5 model family](https://ollama.com/library/qwen3.5)
· [EmbeddingGemma](https://ollama.com/library/embeddinggemma)

## Linux VM

| Workload | Suggested starting configuration | OCI example |
|---|---|---|
| Fast keyword search and CPU ingestion, occasional answers | Oracle Linux 9 x86-64, 8 vCPU, 32 GiB RAM, 150 GB SSD-backed storage | `VM.Standard.E5.Flex` with 4 OCPUs and 32 GB RAM |
| Interactive Q&A and faster embedding | Oracle Linux 9 x86-64, 8–16 vCPU, 32–64 GiB RAM, one NVIDIA GPU with 24 GB VRAM, 150 GB SSD-backed storage | `VM.GPU.A10.1` with one 24 GB GPU, where available |

Use the current Oracle Linux 9 image if Oracle Linux is your operating standard. Ubuntu 24.04 LTS is an alternative when your GPU image or team already uses it. On OCI, check shape and image availability in your region. OCI’s A10 shape includes 15 OCPUs and 240 GB of system RAM in addition to the GPU. These are starting configurations. Run the retrieval and generation checks below on your representative corpus before sizing for concurrent users. [OCI compute shapes](https://docs.oracle.com/en-us/iaas/Content/Compute/References/computeshapes.htm) · [Ollama hardware support](https://docs.ollama.com/gpu)

Use a supported, patched Linux image. Keep SQLite and its WAL on the VM’s local filesystem, backed by SSD or an attached SSD-backed block volume. Store source files on a persistent volume. For remote access, keep the API on loopback and use SSH forwarding or an authenticated reverse proxy. Run the server and ingestion under the same unprivileged account.

## Manual setup for development

```sh
sudo dnf install -y python3.12 python3.12-pip poppler-utils libreoffice-writer
# Optional OCR for scanned PDF pages
sudo dnf install -y tesseract tesseract-langpack-eng

python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -c 'import sqlite3; sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE test USING fts5(value)")'
```

On Ubuntu 24.04, use `sudo apt install python3-venv poppler-utils antiword` and optionally `tesseract-ocr tesseract-ocr-eng`. Use `python3` to create the environment.

For hybrid search and answers, install and start [Ollama on Linux](https://docs.ollama.com/linux). If the VM has an NVIDIA GPU, check that `nvidia-smi` sees it before starting Ollama. While an answer is generating, check `ollama ps` to verify GPU placement.

```sh
ollama pull embeddinggemma
ollama pull qwen3.5:4b
export RAG_EMBED_MODEL=embeddinggemma
export RAG_CHAT_MODEL=qwen3.5:4b
export RAG_VISION_MODEL=qwen3.5:4b
export RAG_DB="$PWD/data/rag.sqlite"
```

For keyword-only operation, leave `RAG_EMBED_MODEL` unset. In this mode ingestion and search work without Ollama. You can still use `/ask` with a running chat model. Use the same text and vision model for a smaller working set. The managed installer selects this automatically.

## Ingest and search

```sh
python rag_server.py ingest /srv/documents --workers 4
python rag_server.py search "disaster recovery retention period"
python rag_server.py serve
```

Run ingestion again after adding or editing files. It skips files with the same path, size, modification time, and compatible indexing settings. Each successful file refresh replaces its previous passages in one transaction. Failed refreshes preserve the previous index entries. The summary includes per-file errors and the command exits nonzero if any file failed. Use `--force` after replacing an embedding model under the same tag. To remove or relocate indexed source files, rebuild from the desired directory into a fresh database, then point the server at that database.

Use `--ocr-language eng` to OCR PDF pages with no extractable text. Pages with mixed raster and extractable content use the extracted text. XLSX citations identify the sheet and row range. The first populated row supplies column labels, and formulas use their stored results. PDF citations identify the page. Word and text citations identify the document and return the passage itself.

## HTTP API

```sh
curl -sS http://127.0.0.1:8765/health

curl -sS http://127.0.0.1:8765/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"backup retention","mode":"keyword","limit":5}'

curl -NsS http://127.0.0.1:8765/ask \
  -H 'Content-Type: application/json' \
  -d '{"query":"How long do we keep backups?","limit":4}'
```

`POST /search` returns ranked passages with source paths, locations, and elapsed retrieval time. Set `mode` to `hybrid` to require vector search. With the default mode and an embedding model configured, the API falls back to keyword search if embedding fails and returns the selected mode and a warning. `POST /ask` streams newline-delimited JSON with numbered sources, answer tokens, and generation timings. Consumers should handle a terminal `error` event as well as `done`. `GET /health` reports index counts and default retrieval mode.

## Measure performance

```sh
python rag_server.py bench "backup retention" --mode keyword --runs 50
python rag_server.py bench "how long are backups kept" --mode hybrid --runs 30
```

The benchmark reports warm p50 and p95 retrieval latency and index size. Hybrid timings include query embedding. The streamed `/ask` response reports retrieval latency, generation time to first token, and generation tokens per second. Generate answers with both models warm before comparing configurations. Test under the query concurrency you expect to support.

Hybrid search uses an exact vector scan in an in-memory float32 matrix. With 768 dimensions, 50,000 chunks use about 147 MiB for that matrix. Consider approximate nearest-neighbor search once exact scans exceed the latency budget. Measure its recall against the exact results before switching.

## Operate the installed service

The installer creates the `local-rag` service account and systemd units. The
application and Ollama are local services. The browser workspace is designed
for a single trusted user and listens only on loopback. If a team deploys an
authenticated reverse proxy, set `RAG_WEB_ORIGIN` in `/etc/local-rag.env` to the
proxy's public origin. All authorized users of that proxy share the same chats
and library.

```sh
sudo systemctl status local-rag ollama
sudo journalctl -u local-rag-update --no-pager -n 80
```

The default SQLite database under `/var/lib/local-rag/` contains uploaded originals,
chat image attachments, conversations, passages, and vectors. An embedding
update pins the previous model identity and queues browser documents for
reindexing under the new identity. For documents originally indexed from the CLI,
run ingestion again against your source directory with the new installed
embedding model. Keyword search is available while the new vector index builds.

To reach a private VM through SSH:

```sh
ssh -N -L 8765:127.0.0.1:8765 user@vm
```

Take an online snapshot while the API runs. The command checks the copied
database and refuses to overwrite an existing backup. Restore into a fresh
database path, verify a search against it, and then repoint the service.
Back up the original corpus and keep an index snapshot off the VM.

```sh
python rag_server.py --db /var/lib/local-rag/rag.sqlite backup /srv/backups/library-chat.sqlite
```

Run the local regression tests with `python -m unittest discover -s tests`. The tests use a simulated Ollama endpoint.
