"""Deterministic model endpoints for the isolated native Matrix scenarios."""
import json
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


def sse(events):
    return "".join(
        f"event: {kind}\ndata: {json.dumps({'type': kind, **body})}\n\n"
        for kind, body in events
    ).encode()


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def respond(self, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.respond({"object": "list", "data": [{
            "id": "claude-sonnet-4-6", "object": "model", "type": "model",
            "display_name": "isolated fixture", "created_at": "2026-01-01T00:00:00Z",
        }]})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        prompt = json.dumps(request.get("messages", request.get("input", "")))
        markers = re.findall(r"AT1814-[A-Za-z0-9-]+", prompt)
        marker = markers[-1] if markers else "ready"
        os.write(1, (json.dumps({"path": self.path, "marker": marker}) + "\n").encode())
        answer = f"reply-{marker}"
        model = request.get("model", "claude-sonnet-4-6")
        request_id = str(time.time_ns())
        stream = request.get("stream")
        path = urlsplit(self.path).path
        if path.endswith("/count_tokens"):
            self.respond({"input_tokens": 5})
        elif path.endswith("/responses"):
            part = {"type": "output_text", "text": answer, "annotations": []}
            message = {"type": "message", "id": f"msg_{request_id}", "status": "completed",
                       "role": "assistant", "content": [part]}
            response = {"id": f"resp_{request_id}", "object": "response", "status": "completed",
                        "created_at": int(time.time()), "model": model, "output": [message],
                        "parallel_tool_calls": False,
                        "usage": {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8}}
            if stream:
                self.respond(sse([
                    ("response.created", {"response": {**response, "output": [], "status": "in_progress"}}),
                    ("response.output_item.added", {"item": {**message, "content": [], "status": "in_progress"},
                                                   "output_index": 0}),
                    ("response.content_part.added", {"part": {**part, "text": ""},
                                                     "item_id": message["id"], "output_index": 0, "content_index": 0}),
                    ("response.output_text.delta", {"delta": answer, "item_id": message["id"],
                                                     "output_index": 0, "content_index": 0}),
                    ("response.output_item.done", {"item": message, "output_index": 0}),
                    ("response.completed", {"response": response}),
                ]), "text/event-stream")
            else:
                self.respond(response)
        elif path.endswith("/messages"):
            usage = {"input_tokens": 5, "output_tokens": 3}
            message = {"id": f"msg_{request_id}", "type": "message", "role": "assistant", "model": model,
                       "content": [{"type": "text", "text": answer}], "stop_reason": "end_turn", "usage": usage}
            if stream:
                self.respond(sse([
                    ("message_start", {"message": {**message, "content": [], "stop_reason": None}}),
                    ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": answer}}),
                    ("content_block_stop", {"index": 0}),
                    ("message_delta", {"delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": usage}),
                    ("message_stop", {}),
                ]), "text/event-stream")
            else:
                self.respond(message)
        else:
            envelope = {"id": f"chatcmpl-{request_id}", "created": int(time.time()), "model": model}
            usage = {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
            if stream:
                payload = {**envelope, "object": "chat.completion.chunk"}
                chunks = [
                    {**payload, "choices": [{"index": 0, "delta": {"role": "assistant", "content": answer},
                                             "finish_reason": None}]},
                    {**payload, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                    {**payload, "choices": [], "usage": usage},
                ]
                self.respond(("".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
                              + "data: [DONE]\n\n").encode(), "text/event-stream")
            else:
                self.respond({**envelope, "object": "chat.completion", "usage": usage,
                              "choices": [{"index": 0, "message": {"role": "assistant", "content": answer},
                                           "finish_reason": "stop"}]})


ThreadingHTTPServer(("0.0.0.0", 8080), Model).serve_forever()
