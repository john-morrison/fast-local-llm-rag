# Local LLM and RAG server

Index a directory of PDF, DOC, DOCX, XLSX and TXT files and retrieve passages from a local SQLite database. Keyword search uses FTS5 and BM25. Hybrid search combines BM25 with cosine similarity via reciprocal rank fusion. Ollama handles embedding and streamed, source-cited answers.

See [Architecture](ARCHITECTURE.md) for the design, reliability model, and criteria for scaling beyond one VM.

## Linux VM

| Workload | Suggested starting configuration | OCI example |
|---|---|---|
| Fast keyword search and CPU ingestion, occasional answers | Oracle Linux 9 x86-64, 8 vCPU, 32 GiB RAM, 150 GB SSD-backed storage | `VM.Standard.E5.Flex` with 4 OCPUs and 32 GB RAM |
| Interactive Q&A and faster embedding | Oracle Linux 9 x86-64, 8–16 vCPU, 32–64 GiB RAM, one NVIDIA GPU with 24 GB VRAM, 150 GB SSD-backed storage | `VM.GPU.A10.1` with one 24 GB GPU, where available |

Use the current Oracle Linux 9 image if Oracle Linux is your operating standard. Ubuntu 24.04 LTS is an alternative when your GPU image or team already uses it. On OCI, check shape and image availability in your region. OCI’s A10 shape includes 15 OCPUs and 240 GB of system RAM in addition to the GPU. These are starting configurations. Run the retrieval and generation checks below on your representative corpus before sizing for concurrent users. [OCI compute shapes](https://docs.oracle.com/en-us/iaas/Content/Compute/References/computeshapes.htm) · [Ollama hardware support](https://docs.ollama.com/gpu)

Use a supported, patched Linux image. Keep SQLite and its WAL on the VM’s local filesystem, backed by SSD or an attached SSD-backed block volume. Store source files on a persistent volume. For remote access, keep the API on loopback and use SSH forwarding or an authenticated reverse proxy. Run the server and ingestion under the same unprivileged account.

## Set up Oracle Linux 9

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
ollama pull qwen3:4b
export RAG_EMBED_MODEL=embeddinggemma
export RAG_CHAT_MODEL=qwen3:4b
export RAG_DB="$PWD/data/rag.sqlite"
```

For keyword-only operation, leave `RAG_EMBED_MODEL` unset. In this mode ingestion and search work without Ollama. You can still use `/ask` with a running chat model. Start with Qwen3 4B on the CPU VM. On the GPU VM, compare it with Qwen3 8B when answer quality warrants a larger model.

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

## Keep the API running

For a persistent VM deployment, place the project and its virtual environment at
`/opt/local-rag`. Create a dedicated unprivileged `local-rag` account with read
access to the project and documents. Store the following unit at
`/etc/systemd/system/local-rag.service`.

```ini
[Unit]
Description=Local RAG API
After=ollama.service

[Service]
User=local-rag
Group=local-rag
WorkingDirectory=/opt/local-rag
StateDirectory=local-rag
Environment=RAG_DB=/var/lib/local-rag/rag.sqlite
EnvironmentFile=-/etc/local-rag.env
ExecStart=/opt/local-rag/.venv/bin/python /opt/local-rag/rag_server.py serve
Restart=on-failure
RestartSec=3
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
```

Set `RAG_EMBED_MODEL` and `RAG_CHAT_MODEL` in `/etc/local-rag.env` if needed.
Start the service with `sudo systemctl enable --now local-rag` so systemd creates
the state directory. Run ingestion as `local-rag` with the same database and models.
Schedule large OCR and
embedding jobs outside peak query hours. The default API capacity is 16 active
requests and two concurrent answer streams. Set `serve --answers 1` on the CPU
VM if concurrent generations increase latency.

To reach a private VM through SSH:

```sh
ssh -N -L 8765:127.0.0.1:8765 user@vm
```

Take an online snapshot while the API runs. The command checks the copied
database and refuses to overwrite an existing backup. Restore into a fresh
database path, verify a search against it, and then repoint the service.
Back up the original corpus and keep an index snapshot off the VM.

```sh
python rag_server.py --db /var/lib/local-rag/rag.sqlite backup /srv/backups/rag-2026-12-14.sqlite
```

Run the local regression tests with `python -m unittest discover -s tests`. The tests use a simulated Ollama endpoint.
