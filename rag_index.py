"""Extract documents and maintain a local full-text and vector index."""

import fcntl
import http.client
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from array import array
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from itertools import islice
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from zipfile import ZipFile
from xml.etree import ElementTree

SUPPORTED = {".pdf", ".doc", ".docx", ".xlsx", ".txt"}
CHUNK_SIZE = 1200
OVERLAP = 160
EMBED_BATCH = 32
EXTRACTOR_VERSION = 1
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    size INTEGER NOT NULL,
    mtime INTEGER NOT NULL,
    extractor INTEGER NOT NULL,
    embedding_model TEXT,
    ocr_language TEXT
);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY,
    doc_id INTEGER NOT NULL REFERENCES documents(id),
    locator TEXT NOT NULL,
    text TEXT NOT NULL,
    vector BLOB
);
CREATE INDEX IF NOT EXISTS chunks_document ON chunks(doc_id);
CREATE VIRTUAL TABLE IF NOT EXISTS keywords USING fts5(
    title, text, tokenize='unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS meta (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL);
INSERT OR IGNORE INTO meta VALUES (1, 0);
"""


class ModelError(RuntimeError):
    pass


class Ollama:
    def __init__(self, url, embedding_model=None, chat_model="qwen3:4b"):
        address = urlsplit(url)
        if (address.scheme != "http" or address.hostname not in {"127.0.0.1", "::1", "localhost"}
                or address.username or address.path not in {"", "/"} or address.query or address.fragment):
            raise ValueError("Ollama must be a loopback HTTP service.")
        self.url = url.rstrip("/")
        self.embedding_model = embedding_model
        self.chat_model = chat_model
        self.opener = build_opener(ProxyHandler({}))

    def request(self, route, body, timeout=180):
        request = Request(self.url + route, data=json.dumps(body).encode(),
                          headers={"Content-Type": "application/json"})
        try:
            return self.opener.open(request, timeout=timeout)
        except HTTPError as error:
            with error:
                detail = error.read(4096).decode(errors="replace")
            raise ModelError(f"Ollama returned HTTP {error.code}: {detail}") from error
        except (URLError, OSError) as error:
            raise ModelError(f"Cannot reach Ollama: {error}") from error

    def embed(self, texts, timeout=180):
        with self.request("/api/embed", {
            "model": self.embedding_model, "input": texts, "keep_alive": "30m",
        }, timeout) as response:
            try:
                vectors = json.load(response)["embeddings"]
                if len(vectors) != len(texts):
                    raise ValueError("unexpected embedding count")
                result = []
                for vector in vectors:
                    norm = math.sqrt(sum(item * item for item in vector))
                    if not math.isfinite(norm) or norm == 0:
                        raise ValueError("invalid embedding norm")
                    result.append(array("f", (item / norm for item in vector)).tobytes())
                return result
            except (KeyError, TypeError, ValueError, OSError, http.client.HTTPException) as error:
                raise ModelError(f"Invalid Ollama embedding response: {error}") from error

    def chat(self, messages, model=None, context=4096, max_tokens=512):
        with self.request("/api/chat", {
            "model": model or self.chat_model, "messages": messages, "stream": True,
            "think": False, "keep_alive": "30m",
            "options": {"temperature": 0, "num_ctx": context, "num_predict": max_tokens},
        }) as response:
            for line in response:
                event = json.loads(line)
                if event.get("error"):
                    raise ModelError(event["error"])
                yield event
                if event.get("done"):
                    return
        raise ModelError("Ollama ended the response before generation completed.")

    def document_prompt(self, path, text):
        if self.embedding_model.split(":")[0] == "embeddinggemma":
            return f"title: {path.name} | text: {text}"
        return f"{path.name}\n{text}"

    def query_prompt(self, text):
        if self.embedding_model.split(":")[0] == "embeddinggemma":
            return f"task: search result | query: {text}"
        return text


def run_tool(args):
    try:
        result = subprocess.run(args, check=True, capture_output=True, timeout=180)
    except FileNotFoundError as error:
        raise ValueError(f"Required executable is missing: {args[0]}") from error
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode(errors="replace").strip()[-500:]
        raise ValueError(f"{args[0]} exited with status {error.returncode}: {detail}") from error
    return result.stdout.decode("utf-8", errors="replace")


def read_pdf(path, ocr_language):
    pages = run_tool(["pdftotext", "-layout", "-enc", "UTF-8", str(path), "-"]).split("\f")
    if pages[-1] == "":
        pages.pop()
    for number, text in enumerate(pages, 1):
        if ocr_language and not text.strip():
            with tempfile.TemporaryDirectory() as workspace:
                image = str(Path(workspace) / "page")
                run_tool(["pdftoppm", "-f", str(number), "-l", str(number), "-r", "200",
                          "-singlefile", "-png", str(path), image])
                text = run_tool(["tesseract", image + ".png", "stdout", "-l", ocr_language])
        yield f"page {number}", text


def read_doc(path):
    if shutil.which("antiword"):
        return run_tool(["antiword", "-m", "UTF-8.txt", str(path)])
    if shutil.which("libreoffice"):
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            profile = (directory / "profile").as_uri()
            run_tool(["libreoffice", f"-env:UserInstallation={profile}", "--headless",
                      "--convert-to", "txt:Text (encoded):UTF8", "--outdir", workspace, str(path)])
            output = directory / (path.stem + ".txt")
            if not output.exists():
                raise ValueError("LibreOffice did not extract text from the Word document.")
            return output.read_text(encoding="utf-8-sig")
    if shutil.which("textutil"):
        return run_tool(["textutil", "-convert", "txt", "-stdout", str(path)])
    raise ValueError("Install LibreOffice Writer or antiword to index legacy .doc files.")


def read_xlsx(path):
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in workbook.worksheets:
            # Some XLSX producers emit an incorrect used range.
            sheet.reset_dimensions()
            headers = []
            for number, row in enumerate(sheet.values, 1):
                cells = [(index, str(value).strip()) for index, value in enumerate(row)
                         if value is not None and str(value).strip()]
                if not cells:
                    continue
                if not headers:
                    headers = dict(cells)
                    text = " | ".join(value for _, value in cells)
                else:
                    text = " | ".join(f"{headers[index]}: {value}" if index in headers else value
                                      for index, value in cells)
                yield sheet.title, number, text
    finally:
        workbook.close()


def read_sections(path, ocr_language):
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        yield from read_pdf(path, ocr_language)
    elif suffix == ".doc":
        yield "document", read_doc(path)
    elif suffix == ".docx":
        with ZipFile(path) as archive, archive.open("word/document.xml") as content:
            root = ElementTree.parse(content)
            paragraphs = ("".join(node.text or "" for node in paragraph.iter(WORD_NS + "t"))
                          for paragraph in root.iter(WORD_NS + "p"))
            yield "document", "\n".join(paragraphs)
    else:
        data = path.read_bytes()
        encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
        yield "document", text


def split_text(text):
    text = re.sub(r"\s+", " ", text).strip()
    start = 0
    while start < len(text):
        end = min(start + CHUNK_SIZE, len(text))
        if end < len(text):
            boundary = text.rfind(" ", start + CHUNK_SIZE // 2, end)
            if boundary != -1:
                end = boundary
        yield text[start:end].strip()
        if end == len(text):
            break
        start = end - OVERLAP
        boundary = text.find(" ", start, end)
        if boundary != -1:
            start = boundary + 1


def spreadsheet_chunks(path):
    lines = []
    current_sheet = None
    first = last = total = 0
    for sheet, number, text in read_xlsx(path):
        if lines and (sheet != current_sheet or total + len(text) + 1 > CHUNK_SIZE):
            yield f"{current_sheet}, rows {first}–{last}", "\n".join(lines)
            lines, total = [], 0
        if len(text) > CHUNK_SIZE:
            for part in split_text(text):
                yield f"{sheet}, row {number}", part
            continue
        if not lines:
            current_sheet, first = sheet, number
        lines.append(f"{number}: {text}")
        last, total = number, total + len(lines[-1]) + 1
    if lines:
        yield f"{current_sheet}, rows {first}–{last}", "\n".join(lines)


def extract(path, ocr_language):
    if path.suffix.lower() == ".xlsx":
        chunks = list(spreadsheet_chunks(path))
    else:
        chunks = [(locator, part) for locator, text in read_sections(path, ocr_language)
                  for part in split_text(text.replace("\x00", " "))]
    if not chunks:
        raise ValueError("No text extracted. For scanned PDFs, retry with --ocr-language eng.")
    return chunks


class Index:
    def __init__(self, path, ollama):
        self.path = path.resolve()
        self.ollama = ollama
        self.vector_lock = Lock()
        self.snapshot = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    def connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def writer(self):
        with self.path.with_suffix(self.path.suffix + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with closing(self.connect()) as conn:
                yield conn

    def backup(self, destination):
        destination = destination.absolute()
        with tempfile.TemporaryDirectory(dir=destination.parent) as workspace:
            staged = Path(workspace) / "backup.sqlite"
            with closing(self.connect()) as source, closing(sqlite3.connect(staged)) as target:
                source.backup(target, pages=256)
                if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("Backup failed SQLite integrity validation.")
                target.execute("PRAGMA journal_mode=DELETE")
            staged.chmod(0o600)
            # Publish the completed backup atomically without overwriting an existing file.
            os.link(staged, destination)

    def store(self, conn, path, fingerprint, language, chunks, vectors):
        conn.execute("""
            INSERT INTO documents(path, size, mtime, extractor, embedding_model, ocr_language)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime,
                extractor=excluded.extractor, embedding_model=excluded.embedding_model,
                ocr_language=excluded.ocr_language
        """, (str(path), *fingerprint, EXTRACTOR_VERSION, self.ollama.embedding_model, language))
        doc_id = conn.execute("SELECT id FROM documents WHERE path=?", (str(path),)).fetchone()[0]
        self.clear_chunks(conn, doc_id)
        for (locator, text), vector in zip(chunks, vectors, strict=True):
            chunk_id = conn.execute(
                "INSERT INTO chunks(doc_id, locator, text, vector) VALUES (?, ?, ?, ?)",
                (doc_id, locator, text, vector),
            ).lastrowid
            conn.execute("INSERT INTO keywords(rowid, title, text) VALUES (?, ?, ?)",
                         (chunk_id, path.name, text))
        conn.execute("UPDATE meta SET revision=revision+1 WHERE id=1")

    def clear_chunks(self, conn, doc_id):
        conn.execute("DELETE FROM keywords WHERE rowid IN (SELECT id FROM chunks WHERE doc_id=?)",
                     (doc_id,))
        conn.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))

    def remove(self, conn, path):
        row = conn.execute("SELECT id FROM documents WHERE path=?", (str(path),)).fetchone()
        if row:
            self.clear_chunks(conn, row["id"])
            conn.execute("DELETE FROM documents WHERE id=?", (row["id"],))
            conn.execute("UPDATE meta SET revision=revision+1 WHERE id=1")

    def ingest(self, root, workers, ocr_language, force=False, progress=None):
        root = root.resolve(strict=True)
        if root.is_file() and root.suffix.lower() not in SUPPORTED:
            raise ValueError(f"Unsupported input suffix: {root.suffix}")
        files = [root] if root.is_file() else sorted(
            path for path in root.rglob("*")
            if path.suffix.lower() in SUPPORTED and not path.is_symlink() and path.is_file()
        )
        report = {"discovered": len(files), "indexed": 0, "skipped": 0, "errors": []}
        with self.writer() as conn:
            pending = []
            for path in files:
                try:
                    before = file_fingerprint(path)
                except OSError as error:
                    report["errors"].append({"path": str(path), "error": str(error)})
                    continue
                language = ocr_language if path.suffix.lower() == ".pdf" else None
                saved = conn.execute("""
                    SELECT size, mtime, extractor, embedding_model, ocr_language
                    FROM documents WHERE path=?
                """, (str(path),)).fetchone()
                # Keyword-only refreshes preserve vectors for unchanged files.
                if (not force and saved and (saved["size"], saved["mtime"]) == before
                        and saved["extractor"] == EXTRACTOR_VERSION and saved["ocr_language"] == language
                        and (not self.ollama.embedding_model
                             or saved["embedding_model"] == self.ollama.embedding_model)):
                    report["skipped"] += 1
                    continue
                pending.append((path, before, language))

            with ThreadPoolExecutor(max_workers=workers) as pool:
                iterator = iter(pending)
                while batch := list(islice(iterator, workers * 2)):
                    jobs = [pool.submit(extract, path, language) for path, _, language in batch]
                    for (path, before, language), job in zip(batch, jobs):
                        try:
                            chunks = job.result()
                            vectors = self.encode_document(path, chunks)
                            if file_fingerprint(path) != before:
                                raise ValueError("File changed during indexing. Retry ingestion.")
                            with conn:
                                self.store(conn, path, before, language, chunks, vectors)
                            report["indexed"] += 1
                            if progress:
                                progress(path, len(chunks))
                        except ModelError:
                            raise
                        except Exception as error:
                            report["errors"].append({"path": str(path), "error": str(error)})
        return report

    def encode_document(self, path, chunks):
        if not self.ollama.embedding_model:
            return [None] * len(chunks)
        vectors = []
        for start in range(0, len(chunks), EMBED_BATCH):
            texts = [self.ollama.document_prompt(path, text)
                     for _, text in chunks[start:start + EMBED_BATCH]]
            vectors.extend(self.ollama.embed(texts))
        if len({len(vector) for vector in vectors}) != 1:
            raise ModelError("Ollama returned inconsistent embedding dimensions.")
        return vectors

    def vector_snapshot(self, conn):
        import numpy as np

        revision = conn.execute("SELECT revision FROM meta WHERE id=1").fetchone()[0]
        with self.vector_lock:
            if self.snapshot is not None and self.snapshot[0] == revision:
                return self.snapshot[1:]
            rows = conn.execute("""
                SELECT c.id, c.vector FROM chunks c JOIN documents d ON c.doc_id=d.id
                WHERE c.vector IS NOT NULL AND d.embedding_model=?
            """, (self.ollama.embedding_model,)).fetchall()
            if rows:
                byte_size = len(rows[0]["vector"])
                if any(len(row["vector"]) != byte_size for row in rows):
                    raise ModelError("Stored embeddings have inconsistent dimensions. Reindex with --force.")
                ids = np.fromiter((row["id"] for row in rows), dtype=np.int64, count=len(rows))
                vectors = np.frombuffer(b"".join(row["vector"] for row in rows), dtype=np.float32)
                vectors = vectors.reshape(len(rows), -1)
            else:
                ids, vectors = None, None
            if self.snapshot is None or self.snapshot[0] <= revision:
                self.snapshot = revision, ids, vectors
            return ids, vectors

    def search(self, query, limit, mode):
        pool = max(32, limit * 4)
        terms = list(dict.fromkeys(re.findall(r"[^\W_]+", query.casefold())))[:30]
        keyword_ids, vector_ids = [], []
        query_vector = None
        if mode == "hybrid":
            if not self.ollama.embedding_model:
                raise ValueError("Hybrid search requires --embed-model and a hybrid ingest.")
            # Call Ollama outside the database snapshot so ingestion can checkpoint.
            query_vector = self.ollama.embed([self.ollama.query_prompt(query)], timeout=15)[0]

        with closing(self.connect()) as conn:
            conn.execute("BEGIN")
            if terms:
                match = " OR ".join(f'"{term}"' for term in terms)
                keyword_ids = [row[0] for row in conn.execute("""
                    SELECT rowid FROM keywords WHERE keywords MATCH ?
                    AND rank MATCH 'bm25(2.0, 1.0)' ORDER BY rank LIMIT ?
                """, (match, pool))]
            if query_vector is not None:
                vector_ids = self.semantic_ids(conn, query_vector, pool)
            scores = defaultdict(float)
            for ranking in (keyword_ids, vector_ids):
                for rank, chunk_id in enumerate(ranking, 1):
                    scores[chunk_id] += 1 / (60 + rank)
            if not scores:
                return []
            top = sorted(scores, key=lambda chunk_id: (-scores[chunk_id], chunk_id))[:limit]
            placeholders = ",".join("?" for _ in top)
            rows = conn.execute(f"""
                SELECT c.id, d.path, c.locator, c.text
                FROM chunks c JOIN documents d ON c.doc_id=d.id WHERE c.id IN ({placeholders})
            """, top)
            results = {row["id"]: dict(row) for row in rows}
            return [{**results[chunk_id], "score": round(scores[chunk_id], 6)} for chunk_id in top]

    def semantic_ids(self, conn, query_vector, pool):
        import numpy as np

        ids, vectors = self.vector_snapshot(conn)
        if ids is None:
            raise ModelError("No vectors for this model. Run ingest with the same --embed-model.")
        query = np.frombuffer(query_vector, dtype=np.float32)
        if query.size != vectors.shape[1]:
            raise ModelError("Embedding dimensions changed. Reindex with --force.")
        scores = vectors @ query
        count = min(pool, len(ids))
        candidates = np.argpartition(scores, -count)[-count:]
        order = np.lexsort((ids[candidates], -scores[candidates]))
        return ids[candidates[order]].tolist()

    def stats(self):
        with closing(self.connect()) as conn:
            return dict(conn.execute("""
                SELECT (SELECT count(*) FROM documents) AS documents,
                       count(*) AS chunks, count(vector) AS embedded_chunks FROM chunks
            """).fetchone())


def file_fingerprint(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns
