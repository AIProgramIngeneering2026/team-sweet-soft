import json
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import sleep
from urllib.parse import parse_qs, urlsplit


@dataclass(frozen=True)
class ArenaResponse:
    status: int = 200
    content_types: tuple[str, ...] = ("application/json",)
    retry_after: str | None = None
    delay: float = 0.0
    next_page: str | None = None


@contextmanager
def serve_arena(matches, *, status=200, content_types=("application/json",), responses=()):
    requests = []
    responses = responses or (ArenaResponse(status=status, content_types=content_types),)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            response = responses[min(len(requests), len(responses) - 1)]
            requests.append((url.path, parse_qs(url.query), self.headers.get("Authorization")))
            if url.path != "/api/matches/":
                self.send_error(404)
                return

            if response.delay:
                sleep(response.delay)
            body = json.dumps({
                "count": len(matches), "next": response.next_page, "previous": None, "results": matches,
            }).encode()
            try:
                self.send_response(response.status)
                for content_type in response.content_types:
                    self.send_header("Content-Type", content_type)
                if response.retry_after is not None:
                    self.send_header("Retry-After", response.retry_after)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # Для сценария таймаута клиент может закрыть сокет во время паузы.
                pass

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()
