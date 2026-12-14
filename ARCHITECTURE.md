# Architecture

The same application runs on an on-premises hypervisor or a cloud VM. It needs a Linux filesystem, document extraction tools, and a local Ollama instance for model features. For an isolated deployment, stage the OS packages, Python wheels, Ollama binary, and approved model artifacts in advance.

```mermaid
flowchart LR
    F[Document directory] --> I[Ingest CLI]
    I --> X[Parallel document extraction]
    X --> E[Chunking and batched embeddings]
    E --> D[(SQLite WAL index)]
    C[HTTP client] --> A[Search and Q&A API]
    A --> K[BM25 and optional cosine scoring]
    D --> K
    K --> S[Ranked source passages]
    S --> C
    S --> G[Ollama chat]
    G --> C
```

## Retrieval and generation

- **BM25 is the shortest request path.** Use it for filenames, product identifiers, and queries with distinctive terms. It skips model execution and remains available when Ollama is offline. [SQLite FTS5](https://www.sqlite.org/fts5.html)
- **Hybrid retrieval handles paraphrases.** Normalize and persist document vectors, embed each query, and score with a contiguous in-memory matrix. Combine vector and keyword rankings with reciprocal rank fusion, which avoids calibrating two unrelated score scales. Evaluate retrieval quality separately for exact terms and paraphrases. [RRF](https://www.elastic.co/docs/reference/elasticsearch/rest-apis/reciprocal-rank-fusion) · [Ollama embeddings](https://docs.ollama.com/api/embed)
- **Stream generation only for Q&A.** Return numbered passages first, then stream the answer. Keep a small prompt and output budget and hold the models warm. Avoid competing with large ingestion runs for the same inference device. Set answer concurrency from measured first-token latency and throughput. [Ollama chat](https://docs.ollama.com/api/chat) · [Ollama concurrency](https://docs.ollama.com/faq)

## Consistency and recovery

Extraction can run in parallel. A filesystem lock serializes ingestion processes and each completed document replaces its existing index entries in a single database transaction. Readers get a consistent snapshot while ingestion continues. Failed file refreshes leave the previous committed version available. On retry, ingestion skips unchanged files, so an interrupted run resumes at document granularity. The fingerprint uses path, size, and modification time. Use a forced refresh for source workflows that preserve those values. [SQLite WAL](https://sqlite.org/wal.html)

The same revision covers passages, keyword entries, and the vector snapshot. Rebuild into a fresh database when changing embedding models across the corpus or deleting multiple sources. Repoint the service after validating representative queries. Maintain source files and off-host backups so the VM and index can be replaced. The online backup command produces a consistent snapshot while the API is running. [SQLite backup](https://sqlite.org/backup.html)

The API binds to loopback, bounds active requests and generation streams, and returns a 503 when it reaches capacity. Configure a proxy with authentication, TLS, timeouts, and per-client limits when serving a shared network. This design is a single-VM service. A VM outage requires a restart or restore, and the API serves a shared corpus to all clients with access.

## Scale from measurements

| What misses its target | What to change |
|---|---|
| Slow ingest, fast queries | Profile extraction, OCR, and embeddings separately. Tune worker count and run large updates during quieter periods. |
| Fast retrieval, slow CPU answers | Reduce prompt size or use the 4B model. Move to a GPU when generation still misses the first-token or throughput target. |
| Hybrid p95 grows with passage count | Measure embedding latency separately from matrix scoring. If scoring dominates, evaluate an HNSW index against the exact baseline for latency and recall. [ANN recall evaluation](https://qdrant.tech/documentation/tutorials-search-engineering/ann-recall/) |
| Concurrent GPU generations queue | Measure accepted concurrency and GPU utilization. For sustained batches, compare with a GPU-focused inference server such as vLLM. |
| Availability must survive VM loss | Replicate a validated index snapshot to independent read replicas with local disks, or adopt a replicated search backend if updates must be visible across replicas immediately. |

Benchmark with real PDFs and spreadsheets, short exact queries, natural-language paraphrases, and questions the corpus cannot answer. Record ingest time, Recall@k against labeled passages, warm and cold retrieval p50/p95, generation time to first token, and tokens per second under normal and peak concurrency. Check citation correctness alongside model throughput. [vLLM online serving](https://docs.vllm.ai/en/latest/serving/online_serving/)

## Browser and installation

The browser app and CLI share the document index. Browser uploads, saved
messages, attachment relationships, source excerpts, and document indexing
jobs live in the same SQLite database, so a snapshot captures the whole
workspace. A single background worker claims uploaded files and commits the
document status and passages together. On restart it requeues interrupted
indexing jobs and marks unfinished replies. Images use OCR for retrieval and
are encoded separately for vision requests. Only a bounded window of recent
turns, with the latest image turn in that window, is sent for inference.

The installer reads a versioned model policy and selects the best compatible
profile for detected RAM and NVIDIA VRAM. It verifies model capabilities
against the local engine. It pins installed models to digest-derived aliases
so pulling a mutable registry tag cannot silently change the running model
or mix vectors of different revisions. A successful application update
switches the systemd service to a new staged build.

The browser runs unprivileged. The Updates page can request only two fixed
maintenance operations. A systemd path unit watches for those requests and a
root-owned service performs the check or installation. Code is fetched from a
specific commit of the configured project repository, and the updater
compares model digests and the stable Ollama release before applying changes.
Controlled prerequisites are updated only during a requested installation.
The application can switch back on a failed startup. Package and Ollama
changes use their own installers and may already have taken effect if a later
application step fails. Review the update service journal after a failure.

Network proxy settings are carried into the installer across sudo without
putting credentials in command-line arguments. A root-only environment file
supplies package downloads, the maintenance service, and Ollama's HTTPS model
pulls. Loopback requests stay local. Outbound update requests use curl and
the system trust store so HTTP CONNECT proxies and TLS-enabled proxies use
the same route as the installer.
