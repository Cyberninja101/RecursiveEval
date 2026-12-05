"""Run the gateway in a background thread (local dev, tests, or inside a Modal function)."""
from __future__ import annotations

import threading
import time

import uvicorn


class GatewayServer:
    def __init__(self, app, host: str = "127.0.0.1", port: int = 0):
        self.server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
        self.host = host
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self, timeout: float = 15) -> str:
        self.thread.start()
        t0 = time.time()
        while not self.server.started:
            if time.time() - t0 > timeout:
                raise RuntimeError("gateway did not start")
            time.sleep(0.02)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        return f"http://{self.host}:{port}"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)
