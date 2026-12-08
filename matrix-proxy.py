"""Forward the lab's Matrix traffic and selectively lose successful reply receipts."""
import http.client
import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit


class MatrixProxy(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def forward(self):
        size = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(size) if size else None
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in {"connection", "host", "accept-encoding"}}
        server = http.client.HTTPConnection("127.0.0.1", 6167, timeout=75)
        try:
            server.request(self.command, self.path, body, headers)
            reply = server.getresponse()
            data = reply.read()
            if self.command == "PUT" and "/send/m.room.message/" in self.path and reply.status == 200:
                content = json.loads(body or "{}")
                text = content.get("body", "")
                rule = Path("/lab/faults") / str(text)
                if text.startswith("reply-AT1814-") and rule.parent == Path("/lab/faults") and rule.is_file():
                    transaction = unquote(urlsplit(self.path).path.rsplit("/", 1)[1])
                    print(json.dumps({"fault": "reply-ack-dropped", "reply": text, "transaction": transaction,
                                      "event_id": json.loads(data)["event_id"]}), flush=True)
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
            self.send_response(reply.status)
            for k, v in reply.getheaders():
                if k.lower() not in {"transfer-encoding", "connection", "content-length"}:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (OSError, http.client.HTTPException):
            self.close_connection = True
        finally:
            server.close()

    do_GET = do_POST = do_PUT = do_DELETE = forward


ThreadingHTTPServer(("0.0.0.0", 6168), MatrixProxy).serve_forever()
