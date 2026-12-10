import atexit
import os
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import requests
from django.conf import settings

# Webex's chat backends (meeting-container and conversation) only send CORS headers to *.webex.com origins, so the
# browser blocks the SDK's chat requests from this page's 127.0.0.1 origin. The page reroutes those requests here
# (same origin, so no CORS), and this server forwards them to Webex. The target is passed in a header and must be
# https on a Webex domain, so this can't be used to reach anything else.
PROXY_PATH = "/webex-proxy"
PROXY_TARGET_HEADER = "X-Webex-Proxy-Target"
PROXY_ALLOWED_DOMAINS = ("webex.com", "wbx2.com", "ciscospark.com")
PROXY_TIMEOUT_SECONDS = 30
# Hop-by-hop headers, and ones requests recomputes or that describe the browser's origin rather than Webex's
PROXY_SKIPPED_REQUEST_HEADERS = {"host", "content-length", "connection", "origin", "referer", PROXY_TARGET_HEADER.lower()}
# requests decodes the body, so the encoding headers no longer apply to what is sent back
PROXY_SKIPPED_RESPONSE_HEADERS = {"content-length", "content-encoding", "transfer-encoding", "connection"}


def is_allowed_proxy_target(url):
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(host == domain or host.endswith(f".{domain}") for domain in PROXY_ALLOWED_DOMAINS)


class _WebexPageHandler(SimpleHTTPRequestHandler):
    # Whitelist of allowed files
    ALLOWED_FILES = {
        "/webex_chromedriver_page.html",
        "/webex_chromedriver_page.js",
    }

    def is_proxy_request(self):
        return urlparse(self.path).path == PROXY_PATH

    def proxy_to_webex(self):
        target = self.headers.get(PROXY_TARGET_HEADER)
        if not is_allowed_proxy_target(target):
            self.send_error(403, "Proxy target not allowed")
            return

        content_length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(content_length) if content_length else None
        headers = {name: value for name, value in self.headers.items() if name.lower() not in PROXY_SKIPPED_REQUEST_HEADERS}
        try:
            response = requests.request(self.command, target, data=body, headers=headers, timeout=PROXY_TIMEOUT_SECONDS, allow_redirects=False)
        except requests.RequestException as e:
            self.send_error(502, f"Could not reach Webex: {type(e).__name__}")
            return

        self.send_response(response.status_code)
        for name, value in response.headers.items():
            if name.lower() not in PROXY_SKIPPED_RESPONSE_HEADERS:
                self.send_header(name, value)
        self.send_header("Content-Length", str(len(response.content)))
        self.end_headers()
        self.wfile.write(response.content)

    def do_GET(self):
        if self.is_proxy_request():
            self.proxy_to_webex()
            return

        if self.path not in self.ALLOWED_FILES:
            self.send_error(404, "File not found...")
            return

        super().do_GET()

    def do_POST(self):
        if not self.is_proxy_request():
            self.send_error(404, "File not found...")
            return
        self.proxy_to_webex()

    do_PUT = do_POST
    do_DELETE = do_POST


# Super simple static server that serves the webex sdk HTML page
def start_webex_static_server() -> int:
    current_dir = os.path.dirname(os.path.abspath(__file__))
    handler_cls = partial(_WebexPageHandler, directory=current_dir)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)  # 0 = choose free port
    httpd_port = httpd.server_address[1]
    httpd_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    httpd_thread.start()

    def _shutdown():
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass

    # Schedule automatic shutdown after an hour if we're not on kubernetes.
    # In kubernetes, the server will be shutdown when the pod dies.
    # With celery, it will keep running after the task finishes.
    if settings.LAUNCH_BOT_METHOD != "kubernetes":
        timeout_seconds = 60 * 60  # 1 hour
        shutdown_timer = threading.Timer(timeout_seconds, _shutdown)
        shutdown_timer.daemon = True
        shutdown_timer.start()

    atexit.register(_shutdown)
    return httpd_port
