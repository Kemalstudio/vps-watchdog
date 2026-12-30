"""A tiny stand-in for the Telegram API, used by integration.sh.

Sent messages are appended to the file given as the first argument.
GET /say?text=... pretends that user 42 wrote to the bot.
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

LOG = sys.argv[1]
UPDATES = []


class Handler(BaseHTTPRequestHandler):
    def reply(self):
        url = urlparse(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        params = parse_qs(body or url.query)
        method, result = url.path.rsplit("/", 1)[-1], True
        if method == "getMe":
            result = {"username": "fake_bot"}
        elif method == "getUpdates":
            result = UPDATES
        elif method == "say":
            UPDATES.append({"update_id": len(UPDATES) + 1,
                            "message": {"chat": {"id": 42}, "text": params["text"][0]}})
        elif method in ("sendMessage", "heartbeat"):
            with open(LOG, "a", encoding="utf-8") as log:
                log.write("[%s] %s\n" % (params.get("chat_id", [method])[0],
                                         params.get("text", ["ping"])[0]))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True, "result": result}).encode())

    do_GET = do_POST = reply

    def log_message(self, *args):
        pass


HTTPServer(("127.0.0.1", 8081), Handler).serve_forever()
