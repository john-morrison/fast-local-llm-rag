import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from rag_index import Index, Ollama
from rag_server import Server


class ModelHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/embed":
            if self.server.fail_embeddings.is_set():
                self.send_error(503)
                return
            vectors = [[1, 0] if "backup" in text.lower() or "how long" in text.lower()
                       else [0, 1] for text in data["input"]]
            body = json.dumps({"embeddings": vectors}).encode()
        else:
            body = (b'{"message":{"content":"Thirty days [1]."},"done":false}\n'
                    b'{"done":true,"eval_count":4,"eval_duration":1000000000}\n')
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def running(server):
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


class RagTests(unittest.TestCase):
    def test_failed_refresh_preserves_index_and_backup_is_restorable(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            document = workspace / "policy.txt"
            document.write_text("Thirty days. Originalidentifier.")
            index = Index(workspace / "index.sqlite", Ollama("http://127.0.0.1:11434"))
            self.assertEqual(index.ingest(document, 1, None)["indexed"], 1)
            self.assertEqual(index.ingest(document, 1, None)["skipped"], 1)
            document.write_text("")
            self.assertEqual(len(index.ingest(document, 1, None)["errors"]), 1)
            self.assertEqual(len(index.search("originalidentifier", 1, "keyword")), 1)

            backup = workspace / "backup.sqlite"
            index.backup(backup)
            with self.assertRaises(FileExistsError):
                index.backup(backup)
            document.write_text("Newidentifier replaces the prior passage.")
            self.assertEqual(index.ingest(document, 1, None)["indexed"], 1)
            self.assertFalse(index.search("originalidentifier", 1, "keyword"))
            self.assertTrue(index.search("newidentifier", 1, "keyword"))
            restored = Index(backup, index.ollama)
            self.assertTrue(restored.search("originalidentifier", 1, "keyword"))

    def test_http_hybrid_refresh_stream_and_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            policy = workspace / "policy.txt"
            policy.write_text("Backup archives remain available for thirty days.")
            (workspace / "inventory.txt").write_text("Inventory contains gold fittings.")
            upstream = ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler)
            upstream.fail_embeddings = threading.Event()
            with running(upstream) as model_url:
                ollama = Ollama(model_url, "embeddinggemma")
                db = workspace / "index.sqlite"
                index = Index(db, ollama)
                self.assertEqual(index.ingest(workspace, 2, None)["indexed"], 2)
                client = build_opener(ProxyHandler({}))
                with running(Server(("127.0.0.1", 0), index)) as base:
                    def fetch(route, payload=None):
                        body = None if payload is None else json.dumps(payload).encode()
                        request = Request(base + route, data=body, headers={"Content-Type": "application/json"})
                        with client.open(request, timeout=5) as response:
                            return response.read()

                    self.assertEqual(json.loads(fetch("/health"))["documents"], 2)
                    payload = {"query": "How long?"}
                    hits = json.loads(fetch("/search", payload))
                    self.assertEqual(hits["mode"], "hybrid")
                    self.assertTrue(hits["results"][0]["path"].endswith("policy.txt"))
                    events = [json.loads(line) for line in fetch("/ask", payload).splitlines()]
                    self.assertEqual([event["type"] for event in events], ["sources", "token", "done"])
                    self.assertEqual(events[-1]["tokens_per_second"], 4.0)

                    policy.write_text("Backup archives now remain available for twenty days.")
                    self.assertEqual(Index(db, ollama).ingest(policy, 1, None)["indexed"], 1)
                    updated = json.loads(fetch("/search", payload))["results"]
                    self.assertIn("twenty days", updated[0]["text"])

                    upstream.fail_embeddings.set()
                    fallback = json.loads(fetch("/search", {"query": "backup"}))
                    self.assertEqual(fallback["mode"], "keyword")
                    self.assertTrue(fallback["warning"])
                    self.assertTrue(fallback["results"])
                    with self.assertRaises(HTTPError) as error:
                        fetch("/search", {"query": "backup", "mode": "hybrid"})
                    self.assertEqual(error.exception.code, 502)
                    error.exception.close()
