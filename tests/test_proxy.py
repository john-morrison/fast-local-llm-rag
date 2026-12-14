import os
import pty
import select
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic
from unittest.mock import patch

from maintenance import external_request, json_request, manifest_digest

PROXY_KEYS = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
ROOT = Path(__file__).resolve().parents[1]


def clean_environment():
    return {k: v for k, v in os.environ.items() if k.lower() not in PROXY_KEYS}


def shell(script, extra_env=None):
    return subprocess.run(
        ["bash", "-c", 'source "./install.sh"\n' + script],
        cwd=ROOT, env={**clean_environment(), **(extra_env or {})}, capture_output=True, text=True, start_new_session=True,
    )


class InstallerProxyTests(unittest.TestCase):
    def test_detects_proxy_and_extends_loopback_bypass(self):
        result = shell("""
            detect_proxy
            export_proxy
            [[ "$https_proxy" == "http://gateway.example.test:8080" ]]
            [[ "$HTTP_PROXY" == "$https_proxy" ]]
            [[ "$NO_PROXY" == ".internal.test,localhost,127.0.0.1,::1,[::1]" ]]
        """, {"HTTPS_PROXY": "http://gateway.example.test:8080", "NO_PROXY": ".internal.test"})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_proxy_prompt_encodes_credentials_without_printing_them(self):
        result = shell(r"""
            exec 8< <(printf '%s\n' 'http://gateway.example.test:8080' 'y' 'team\user' 'a@b:# c')
            enter_proxy
            [[ "$proxy_https" == "http://team%5Cuser:a%40b%3A%23%20c@gateway.example.test:8080" ]]
        """)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("a@b:# c", result.stderr)
        self.assertNotIn("a%40b", result.stderr)

    def test_failed_direct_connection_prompts_for_proxy_on_terminal(self):
        script = """
            source ./install.sh
            detect_proxy
            proxy_env=/nonexistent-library-chat-test.conf
            proxy_probe() { [[ "$https_proxy" == "http://gateway.example.test:8080" ]]; }
            configure_network
            echo configured
        """
        pid, terminal = pty.fork()
        if not pid:
            os.chdir(ROOT)
            os.execvpe("bash", ["bash", "-c", script], clean_environment())
        transcript = b""
        sent_address = sent_answer = False
        deadline = monotonic() + 7
        status = None
        try:
            while monotonic() < deadline:
                ready, _, _ = select.select([terminal], [], [], 0.1)
                if ready:
                    try:
                        chunk = os.read(terminal, 1024)
                    except OSError:
                        break
                    if not chunk:
                        break
                    transcript += chunk
                if b"Proxy address" in transcript and not sent_address:
                    os.write(terminal, b"gateway.example.test:8080\n")
                    sent_address = True
                if b"username and password?" in transcript and not sent_answer:
                    os.write(terminal, b"n\n")
                    sent_answer = True
            waited, status = os.waitpid(pid, os.WNOHANG)
            if not waited and b"configured" in transcript:
                _, status = os.waitpid(pid, 0)
            elif not waited:
                os.kill(pid, 9)
                os.waitpid(pid, 0)
                self.fail(transcript.decode(errors="replace"))
        finally:
            os.close(terminal)
        self.assertEqual(status, 0, transcript)
        self.assertIn(b"Could not reach the download server", transcript)
        self.assertIn(b"Using a proxy for external downloads", transcript)

    def test_saved_proxy_used_without_prompting_and_permissions_are_private(self):
        with tempfile.TemporaryDirectory() as directory:
            proxy_env = Path(directory) / "proxy.env"
            result = shell("""
                proxy_env="$PROXY_PATH"
                systemd_units="$UNIT_PATH"
                proxy_probe() { [[ "$https_proxy" == http://gateway.example.test:8080 ]]; }
                systemctl() { :; }
                detect_proxy
                export_proxy
                save_proxy
                [[ "$proxy_changed" == 1 ]]
                proxy_changed=0
                save_proxy
                [[ "$proxy_changed" == 0 ]]
                unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
                detect_proxy
                configure_network
                [[ "$https_proxy" == http://gateway.example.test:8080 ]]
                proxy_mode=direct
                configure_network
                save_proxy
                [[ -z "$http_proxy$https_proxy" ]]
                [[ "$NO_PROXY" == "localhost,127.0.0.1,::1,[::1]" ]]
            """, {"HTTPS_PROXY": "http://gateway.example.test:8080",
                  "PROXY_PATH": str(proxy_env), "UNIT_PATH": str(Path(directory) / "units")})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(proxy_env.stat().st_mode & 0o777, 0o600)
            self.assertIn("https_proxy=\n", proxy_env.read_text())
            ollama = (Path(directory) / "units/ollama.service.d/90-local-rag-proxy.conf").read_text()
            self.assertIn("UnsetEnvironment=HTTP_PROXY http_proxy", ollama)

    def test_rejects_invalid_settings_instead_of_writing_them(self):
        result = shell("""
            detect_proxy
            configure_network
        """, {"HTTPS_PROXY": "http://proxy.example.test:70000"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Proxy settings are invalid", result.stderr)
        self.assertNotIn("proxy.example.test", result.stderr)


class ProxyHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.paths.append(self.path)
        if self.path == "/api/version":
            payload = b'{"version":"loopback"}'
        else:
            payload = b'{"version":"proxy"}'
        self.send_response(200)
        self.send_header("Ollama-Content-Digest", "a" * 64)
        self.end_headers()
        self.wfile.write(payload)

    def do_CONNECT(self):
        self.server.paths.append(self.path)
        self.send_error(407, "Proxy Authentication Required")


@unittest.skipUnless(shutil.which("curl"), "curl is required")
class UpdateProxyTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
        self.server.paths = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.address = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def test_external_checks_route_through_proxy_and_local_checks_stay_local(self):
        with patch.dict(os.environ, {**clean_environment(), "http_proxy": self.address}, clear=True):
            with patch("maintenance.REGISTRY", "http://origin.test/library/"):
                self.assertEqual(manifest_digest("test:4b"), "a" * 64)
            with patch("maintenance.OLLAMA", self.address):
                self.assertEqual(json_request(self.address + "/api/version"), {"version": "loopback"})
        self.assertEqual(self.server.paths, ["http://origin.test/library/test/manifests/4b", "/api/version"])

    def test_external_https_reports_proxy_auth_failure_without_endpoint(self):
        with patch.dict(os.environ, {**clean_environment(), "https_proxy": self.address}, clear=True):
            with self.assertRaisesRegex(ValueError, "^The proxy rejected"):
                external_request("https://origin.test/models")
        self.assertEqual(self.server.paths, ["origin.test:443"])
