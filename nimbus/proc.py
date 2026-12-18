"""starting a fresh agent process, the evaluation and the load run always own their server"""
import os
import socket
import subprocess
import sys
import time

import httpx


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class AgentProcess:
    def __init__(self, preset):
        self.preset = preset
        self.proc = None
        self.port = None
        self.base = None

    def start(self):
        self.port = free_port()
        env = dict(os.environ)
        env["AGENT_HOST"] = "127.0.0.1"
        env["AGENT_PORT"] = str(self.port)
        env["NIMBUS_PRESET"] = self.preset
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "nimbus.api.agent"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.base = f"http://127.0.0.1:{self.port}"
        for _ in range(90):
            try:
                if httpx.get(f"{self.base}/health", timeout=2).status_code == 200:
                    return self.base
            except Exception:
                pass
            time.sleep(1)
        self.stop()
        raise RuntimeError("the agent process did not become ready")

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None
