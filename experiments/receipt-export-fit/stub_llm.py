"""OpenAI-compatible chat-completions stub for the MLflow judge fit test.

Records every request body to a JSONL file and answers with a fixed verdict, so the test
needs no model key and shows exactly what the judge was given.
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

port, log_path = int(sys.argv[1]), sys.argv[2]
VERDICT = json.dumps({"result": 4, "rationale": "stub verdict: arguments and result look consistent"})


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        with open(log_path, "a") as f:
            f.write(json.dumps({"path": self.path, "body": json.loads(body or b"{}")}) + "\n")
        reply = {
            "id": "stub-1",
            "object": "chat.completion",
            "created": 0,
            "model": "stub-judge",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": VERDICT},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


HTTPServer(("127.0.0.1", port), Handler).serve_forever()
