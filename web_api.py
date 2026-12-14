"""Serve the private browser workspace and its JSON/streaming endpoints."""

import http.client
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
from zipfile import BadZipFile

from maintenance import file_json
from rag_index import ModelError
from workspace import Conflict, FILE_LIMIT, Missing

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


class WebAPI:
    def protected_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' blob:; object-src 'none'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")

    def browser_host(self):
        try:
            hostname = urlsplit("//" + self.headers.get("Host", "")).hostname
            public_host = urlsplit(os.environ.get("RAG_WEB_ORIGIN", "")).hostname
            if hostname in {"127.0.0.1", "localhost", "::1"} or (public_host and hostname == public_host):
                return True
        except ValueError:
            pass
        self.send_json(403, {"error": "Use the workspace's configured hostname."})
        return False

    def browser_mutation(self):
        origin = self.headers.get("Origin")
        local = "http://" + self.headers.get("Host", "")
        public = os.environ.get("RAG_WEB_ORIGIN", "").rstrip("/")
        if self.headers.get("X-Local-Rag") != "workspace" or (origin and origin not in {local, public}):
            self.send_json(403, {"error": "Open the workspace in the browser to perform this action."})
            return False
        return True

    def bytes_response(self, content, mime, disposition=None):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.protected_headers()
        self.end_headers()
        self.wfile.write(content)

    def web_body(self, maximum):
        size = int(self.headers.get("Content-Length", 0))
        if not 1 <= size <= maximum:
            raise ValueError(f"Upload or request must contain between 1 and {maximum:,} bytes.")
        data = self.rfile.read(size)
        if len(data) != size:
            raise ValueError("The upload ended early. Upload the file again.")
        return data

    def web_json(self):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Send application/json.")
        data = json.loads(self.web_body(32768))
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        return data

    def web(self, method, target):
        if not self.browser_host():
            return
        if method != "GET" and not self.browser_mutation():
            return
        path = target.path
        if method == "GET" and path in STATIC:
            file, mime = STATIC[path]
            self.bytes_response((Path(__file__).parent / "web" / file).read_bytes(), mime)
            return

        workspace = self.server.workspace
        try:
            params = parse_qs(target.query, max_num_fields=12)
            parts = path.strip("/").split("/")
            if parts[:2] == ["api", "updates"]:
                if len(parts) == 2 and method == "GET":
                    self.send_json(200, self.update_status())
                    return
                if len(parts) == 3 and method == "POST" and parts[2] in {"check", "apply"}:
                    self.request_update(parts[2])
                    return
            if parts[:2] == ["api", "files"]:
                if len(parts) == 2 and method == "GET":
                    self.send_json(200, {"files": workspace.files()})
                    return
                if len(parts) == 2 and method == "POST":
                    name = params.get("name", [""])[0]
                    purpose = params.get("purpose", ["library"])[0]
                    if purpose not in {"library", "chat"}:
                        raise ValueError("Upload to the library or attach to a chat.")
                    self.send_json(202, workspace.add_file(name, purpose, self.web_body(FILE_LIMIT)))
                    return
                if len(parts) == 3 and method == "GET":
                    row = workspace.get_file(parts[2])
                    preview = params.get("preview") == ["1"] and row["mime"].startswith("image/")
                    disposition = None if preview else "attachment; filename*=UTF-8''" + quote(row["name"], safe="")
                    self.bytes_response(row["content"], row["mime"], disposition)
                    return
                if len(parts) == 3 and method == "DELETE":
                    workspace.remove_file(parts[2])
                    self.send_json(200, {"ok": True})
                    return
                if len(parts) == 4 and parts[3] == "retry" and method == "POST":
                    workspace.retry_file(parts[2])
                    self.send_json(202, {"ok": True})
                    return
            if parts[:2] == ["api", "chats"]:
                if len(parts) == 2 and method == "GET":
                    self.send_json(200, {"chats": workspace.list_chats(params.get("q", [""])[0])})
                    return
                if len(parts) == 2 and method == "POST":
                    self.send_json(201, workspace.create_chat())
                    return
                if len(parts) == 3 and method == "GET":
                    self.send_json(200, workspace.get_chat(parts[2]))
                    return
                if len(parts) == 3 and method == "PATCH":
                    workspace.rename_chat(parts[2], self.web_json().get("title"))
                    self.send_json(200, {"ok": True})
                    return
                if len(parts) == 3 and method == "DELETE":
                    workspace.delete_chat(parts[2])
                    self.send_json(200, {"ok": True})
                    return
                if len(parts) == 4 and parts[3] == "turn" and method == "POST":
                    self.web_reply(parts[2])
                    return
            self.send_json(404, {"error": "Page or action not found."})
        except Missing as error:
            self.send_json(404, {"error": str(error)})
        except Conflict as error:
            self.send_json(409, {"error": str(error)})
        except (ValueError, BadZipFile) as error:
            self.send_json(400, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except (OSError, sqlite3.Error) as error:
            self.log_error("Workspace request failed: %s", error)
            self.send_json(503, {"error": "The workspace is temporarily unavailable."})

    def update_status(self):
        status = os.environ.get("RAG_UPDATE_STATE")
        directory = os.environ.get("RAG_UPDATE_REQUEST_DIR")
        if not status or not directory:
            return {"managed": False, "message": "Install with install.sh to enable browser updates."}
        record = file_json(Path(status), {})
        queued = any((Path(directory) / f"update-{action}.request").exists() for action in ("check", "apply"))
        running = record.get("state") == "running" and time.time() - record.get("timestamp", 0) < 7200
        return {**record, "managed": True, "busy": running or queued,
                "message": ("Maintenance request queued." if queued and not running else
                            record.get("message", "Check for updates to this installation."))}

    def request_update(self, action):
        status = self.update_status()
        if not status["managed"]:
            raise Conflict("This installation does not support browser updates.")
        if status["busy"]:
            raise Conflict("Maintenance is already running.")
        if action == "apply" and (status.get("state") != "checked" or not status.get("available")):
            raise Conflict("Check for available updates first.")
        request = Path(os.environ["RAG_UPDATE_REQUEST_DIR"]) / f"update-{action}.request"
        try:
            descriptor = os.open(request, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError as error:
            raise Conflict("Maintenance is already queued.") from error
        os.close(descriptor)
        self.send_json(202, {"queued": True})

    def web_reply(self, identifier):
        body = self.web_json()
        use_library = body.get("use_library", True)
        if type(use_library) is not bool:
            raise ValueError("The library option must be true or false.")
        if not self.server.answers.acquire(blocking=False):
            self.send_json(503, {"error": "The assistant is busy. Try again shortly."})
            return
        try:
            workspace = self.server.workspace
            turn = workspace.start_turn(identifier, body.get("text", ""), body.get("files", []))
            self.generate_reply(workspace, identifier, turn, use_library)
        finally:
            self.server.answers.release()

    def generate_reply(self, workspace, identifier, turn, use_library):
        text = []
        sources = []
        status = "interrupted"
        error = None

        def send(event):
            self.wfile.write((json.dumps(event, ensure_ascii=False) + "\n").encode())
            self.wfile.flush()

        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.protected_headers()
            self.end_headers()
            send({"type": "turn", **turn})
            messages, sources, warning, model = workspace.prepare_reply(identifier, use_library)
            send({"type": "sources", "sources": sources, "warning": warning})
            with closing(workspace.index.ollama.chat(messages, model=model, context=8192, max_tokens=1200)) as stream:
                for event in stream:
                    if token := event.get("message", {}).get("content"):
                        text.append(token)
                        send({"type": "token", "text": token})
            status = "done"
        except (BrokenPipeError, ConnectionResetError):
            error = "Reply stopped."
        except (ModelError, ValueError, OSError, http.client.HTTPException, sqlite3.Error) as failure:
            status = "error"
            error = str(failure)[:500]
        try:
            workspace.finish_turn(turn["assistant_id"], "".join(text), sources, status, error)
        except sqlite3.Error as failure:
            self.log_error("Could not save reply: %s", failure)
            status = "error"
            error = "The reply could not be saved."
        try:
            if status == "done":
                send({"type": "done"})
            elif status == "error":
                send({"type": "error", "error": error})
        except OSError:
            return
