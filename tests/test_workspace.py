import base64
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from PIL import Image
from rag_index import Index, Ollama
from rag_server import Server
from test_rag import ModelHandler, running


class SpyModel(ModelHandler):
    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.prompts.append(data)
        body = b'{"message":{"content":"This is a test reply [1]."},"done":false}\n{"done":true}\n'
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)


class WorkspaceTests(unittest.TestCase):
    def test_library_persists_and_followups_send_history_and_images(self):
        from http.server import ThreadingHTTPServer

        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "local.sqlite"
            model = ThreadingHTTPServer(("127.0.0.1", 0), SpyModel)
            model.prompts = []
            with running(model) as ollama_url:
                index = Index(db, Ollama(ollama_url))
                with running(Server(("127.0.0.1", 0), index)) as url:
                    def api(path, method="GET", data=None, raw=None, stream=False):
                        headers = {"X-Local-Rag": "workspace"}
                        if data is not None:
                            headers["Content-Type"] = "application/json"
                            raw = json.dumps(data).encode()
                        request = Request(url + path, raw, headers, method=method)
                        with build_opener(ProxyHandler({})).open(request, timeout=5) as result:
                            body = result.read()
                        return [json.loads(line) for line in body.splitlines()] if stream else json.loads(body)

                    file = api("/api/files?" + urlencode({"name": "policy.txt"}), "POST",
                               raw=b"Disaster recovery retention is thirty days.")
                    deadline = monotonic() + 5
                    while monotonic() < deadline:
                        if api("/api/files")["files"][0]["status"] == "ready":
                            break
                        sleep(0.05)
                    self.assertEqual(api("/api/files")["files"][0]["status"], "ready")
                    image = io.BytesIO()
                    Image.new("RGB", (40, 40), "orange").save(image, "PNG")
                    attachment = api("/api/files?" + urlencode({"name": "diagram.png", "purpose": "chat"}),
                                     "POST", raw=image.getvalue())
                    chat = api("/api/chats", "POST")
                    route = "/api/chats/" + chat["id"]
                    events = api(route + "/turn", "POST", {"text": "Explain retention"}, stream=True)
                    self.assertEqual(events[1]["sources"][0]["file_id"], file["id"])
                    sequel = api(route + "/turn", "POST", {"text": "What about this diagram?",
                                      "files": [attachment["id"]]}, stream=True)
                    self.assertEqual(sequel[-1]["type"], "done")
                    messages = model.prompts[-1]["messages"]
                    self.assertIn("Explain retention", [entry["content"] for entry in messages])
                    self.assertTrue(base64.b64decode(messages[-1]["images"][0]).startswith(b"\xff\xd8"))
                    self.assertEqual(model.prompts[-1]["model"], "qwen3.5:4b")
                    api(route, "PATCH", {"title": "Recovery plan"})
                    self.assertEqual(api("/api/chats?q=diagram")["chats"][0]["title"], "Recovery plan")
                    api("/api/files/" + file["id"], "DELETE")
                    self.assertFalse(index.search("retention", 3, "keyword"))
                    self.assertEqual(api(route)["messages"][1]["sources"][0]["name"], "policy.txt")
                    self.assertEqual(len(api(route)["messages"]), 4)

                with running(Server(("127.0.0.1", 0), Index(db, Ollama(ollama_url)))) as url:
                    self.assertEqual(api(route)["title"], "Recovery plan")
                    api(route, "DELETE")
                    with self.assertRaises(HTTPError) as error:
                        api("/api/files/" + attachment["id"])
                    self.assertEqual(error.exception.code, 404)
                    error.exception.close()

    def test_update_request_requires_browser_header_and_checked_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            status = root / "status.json"
            index = Index(root / "local.sqlite", Ollama("http://127.0.0.1:11434"))
            env = {"RAG_UPDATE_STATE": str(status), "RAG_UPDATE_REQUEST_DIR": str(root)}
            with patch.dict(os.environ, env), running(Server(("127.0.0.1", 0), index)) as url:
                open_url = build_opener(ProxyHandler({})).open
                with self.assertRaises(HTTPError) as error:
                    open_url(Request(url + "/api/updates/check", method="POST"))
                self.assertEqual(error.exception.code, 403)
                error.exception.close()
                trusted = {"X-Local-Rag": "workspace"}
                with self.assertRaises(HTTPError) as error:
                    open_url(Request(url + "/api/updates/apply", headers=trusted, method="POST"))
                self.assertEqual(error.exception.code, 409)
                error.exception.close()
                with open_url(Request(url + "/api/updates/check", headers=trusted, method="POST")) as response:
                    self.assertEqual(response.status, 202)
                (root / "update-check.request").unlink()
                status.write_text(json.dumps({"state": "checked", "available": True}))
                with open_url(Request(url + "/api/updates/apply", headers=trusted, method="POST")) as response:
                    self.assertEqual(response.status, 202)
                self.assertTrue((root / "update-apply.request").is_file())


if __name__ == "__main__":
    unittest.main()
