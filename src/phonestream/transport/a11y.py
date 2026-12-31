"""Persistent per-device on-device UiAutomation client and daemon lifecycle."""

import json
import os
import secrets
import select
import socket
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

from filelock import FileLock

from .adb import Adb
from .daemon import root_for

DEX = Path(__file__).parent / "a11y_server" / "a11y-server.dex"


def available() -> bool:
    return DEX.is_file() and DEX.stat().st_size > 1000


def serve(serial: str) -> None:
    root = root_for(serial)
    info = root / "a11y.json"
    adb = Adb(serial)
    scid = secrets.token_hex(4)
    token = secrets.token_hex(32)
    remote = f"/data/local/tmp/phonestream-a11y-{scid}.dex"
    sock_name = f"phonestream_a11y_{scid}"
    proc = None
    port = None
    with FileLock(str(root / "a11y.lock"), timeout=0):
        try:
            adb.run("push", str(DEX), remote, timeout=10)
            port = int(
                adb.run("forward", "tcp:0", f"localabstract:{sock_name}", timeout=5)
                .decode()
                .strip()
            )
            proc = subprocess.Popen(
                [
                    *adb.command,
                    "shell",
                    f"ANDROID_DATA=/data/local/tmp CLASSPATH={remote} app_process /system/bin A11yServer {sock_name}",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            assert proc.stdin and proc.stdout
            proc.stdin.write(token + "\n")
            proc.stdin.flush()
            ready_r, _, _ = select.select([proc.stdout], [], [], 3.5)
            ready = proc.stdout.readline().strip() if ready_r else ""
            if ready != "READY":
                raise RuntimeError(f"A11yServer did not become ready: {ready!r}")
            temp = info.with_suffix(".tmp")
            temp.write_text(json.dumps([port, token]), encoding="utf8")
            os.replace(temp, info)
            proc.wait()
        finally:
            info.unlink(missing_ok=True)
            if proc and proc.poll() is None:
                with suppress(OSError, subprocess.TimeoutExpired):
                    proc.terminate()
                    proc.wait(timeout=1)
            if port:
                with suppress(Exception):
                    adb.run("forward", "--remove", f"tcp:{port}", timeout=3)
            with suppress(Exception):
                adb.shell("rm", "-f", remote, timeout=3)


class A11yClient:
    """Fast persistent loopback TCP client for the on-device A11yServer."""

    def __init__(self, adb: Adb):
        self.adb = adb
        self.root = root_for(adb.serial)
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._file = None
        self._token: str = ""
        self._disabled_until: float = 0.0

    def _close_sock(self) -> None:
        for obj in (self._file, self._sock):
            if obj is not None:
                with suppress(OSError):
                    obj.close()
        self._file = None
        self._sock = None

    def close(self) -> None:
        with self._lock:
            self._close_sock()

    def _endpoint(self) -> tuple[int, str] | None:
        info = self.root / "a11y.json"
        if info.is_file():
            with suppress(OSError, ValueError, TypeError):
                port, token = json.loads(info.read_text("utf8"))
                if isinstance(port, int) and isinstance(token, str) and token:
                    return port, token
        return None

    def _spawn_and_connect(self) -> bool:
        if not available() or time.monotonic() < self._disabled_until:
            return False
        ep = self._endpoint()
        if ep and self._connect_ep(*ep):
            return True
        with FileLock(str(self.root / "a11y-spawn.lock"), timeout=5):
            ep = self._endpoint()
            if ep and self._connect_ep(*ep):
                return True
            (self.root / "a11y.json").unlink(missing_ok=True)
            subprocess.Popen(
                [sys.executable, "-m", "phonestream.transport.a11y", self.adb.serial],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            deadline = time.monotonic() + 3.5
            while time.monotonic() < deadline:
                ep = self._endpoint()
                if ep and self._connect_ep(*ep):
                    return True
                time.sleep(0.04)
        self._disabled_until = time.monotonic() + 15.0
        return False

    def _connect_ep(self, port: int, token: str) -> bool:
        self._close_sock()
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=1.5)
            sock.settimeout(4.0)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            f = sock.makefile("rwb")
            f.write(f"{token}\tping\n".encode("utf8"))
            f.flush()
            raw = f.readline()
            if not raw:
                sock.close()
                return False
            data = json.loads(raw.decode("utf8"))
            if not data.get("ok"):
                sock.close()
                return False
            self._sock = sock
            self._file = f
            self._token = token
            return True
        except (OSError, ValueError, TypeError):
            self._close_sock()
            return False

    def _call(self, cmd: str, *args: str, timeout: float = 4.0) -> dict | None:
        if time.monotonic() < self._disabled_until:
            return None
        with self._lock:
            for attempt in range(2):
                if self._sock is None or self._file is None:
                    if not self._spawn_and_connect():
                        return None
                try:
                    assert self._sock is not None and self._file is not None
                    self._sock.settimeout(timeout)
                    payload = "\t".join([self._token, cmd, *args]) + "\n"
                    self._file.write(payload.encode("utf8"))
                    self._file.flush()
                    raw = self._file.readline()
                    if not raw:
                        raise EOFError("A11yServer closed connection")
                    resp = json.loads(raw.decode("utf8"))
                    if resp.get("ok"):
                        return resp
                    return None
                except (OSError, EOFError, ValueError, TypeError):
                    self._close_sock()
                    if attempt == 0:
                        continue
                    return None
        return None

    def focus(self) -> str | None:
        resp = self._call("focus", timeout=1.5)
        if not resp:
            return None
        pkg = resp.get("package")
        return pkg if isinstance(pkg, str) and pkg else None

    def seq(self) -> int | None:
        resp = self._call("seq", timeout=1.5)
        return int(resp["seq"]) if resp and "seq" in resp else None

    def dump(self) -> dict | None:
        return self._call("dump", timeout=3.0)

    def wait_change(
        self, after_seq: int, timeout_ms: int = 1500, settle_ms: int = 140
    ) -> dict | None:
        return self._call(
            "wait_change",
            str(after_seq),
            str(timeout_ms),
            str(settle_ms),
            timeout=(timeout_ms / 1000.0) + 1.5,
        )

    def wait_node(self, text: str = "", node_id: str = "", timeout_ms: int = 1500) -> dict | None:
        clean_text = text.replace("\t", " ").replace("\n", " ")
        clean_id = node_id.replace("\t", " ").replace("\n", " ")
        return self._call(
            "wait_node",
            clean_text,
            clean_id,
            str(timeout_ms),
            timeout=(timeout_ms / 1000.0) + 1.5,
        )


def scale_nodes(nodes: list[dict], frame_size: tuple[int, int], physical_size: tuple[int, int]) -> list[dict]:
    """Normalize A11yServer raw nodes into PhoneStream item dicts scaled to frame_size."""
    fw, fh = frame_size
    pw, ph = physical_size
    sx = fw / pw if pw else 1.0
    sy = fh / ph if ph else 1.0
    items: list[dict] = []
    for node in nodes:
        bounds = node.get("bounds")
        if not isinstance(bounds, list) or len(bounds) != 4:
            continue
        x1, y1, x2, y2 = (
            max(0, min(fw, round(bounds[0] * sx))),
            max(0, min(fh, round(bounds[1] * sy))),
            max(0, min(fw, round(bounds[2] * sx))),
            max(0, min(fh, round(bounds[3] * sy))),
        )
        if x1 >= x2 or y1 >= y2:
            continue
        pwd = bool(node.get("pwd"))
        text = "" if pwd else (node.get("text") or node.get("desc") or "").strip()
        if not text and not pwd:
            continue
        item: dict = {
            "text": text,
            "bounds": [x1, y1, x2, y2],
            "confidence": 1.0,
            "source": "a11y",
        }
        if node.get("id"):
            item["id"] = node["id"]
        if node.get("desc") and not pwd:
            item["desc"] = node["desc"]
        if node.get("cls"):
            item["cls"] = node["cls"]
        if node.get("click"):
            item["clickable"] = True
        if node.get("check"):
            item["checkable"] = True
            item["checked"] = bool(node.get("checked"))
        if node.get("enabled") is False:
            item["enabled"] = False
        if pwd:
            item["password"] = True
        items.append(item)
    items.sort(key=lambda it: (it["bounds"][1], it["bounds"][0]))
    return items


if __name__ == "__main__":
    serve(sys.argv[1])
