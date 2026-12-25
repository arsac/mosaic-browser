#!/usr/bin/env python3
"""Smoke-test the patches in a built chrome, over CDP.

  smoke.py [--headed] <path/to/chrome>

Launches chrome with persona switches and probes a page. Standard library only
(a minimal WebSocket client is inlined), so it runs on a bare runner. Stock
Chromium on Linux fails the platform, userAgent and hardwareConcurrency checks,
so a build without the series (or with its switches not reaching the renderer,
patch 0050) fails. webdriver and plugins already pass on stock headless; they
guard regressions.

--headed runs chrome on the current DISPLAY (e.g. under xvfb-run) and also
checks the WebGL spoof, which reads as empty without a display.

The page is served by a local HTTP proxy that wants a login, so a build whose
proxy login does not work has no page to probe.

A second launch names only a seed and the platform, and checks that the browser
makes up the rest of the computer itself.

Exit code is the number of failed checks.
"""
import base64
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

PORT = 9444

# Answered by the proxy alone. A .localhost name, because navigator.share,
# bluetooth and keyboard need a secure context and http is one only there.
PAGE = "http://smoke.localhost/"
LOGIN = "user:pa:ss"  # only the first colon separates
SERVED = "through the proxy"

PROBE = """(async () => {
  const gl = document.createElement("canvas").getContext("webgl");
  const dbg = gl && gl.getExtension("WEBGL_debug_renderer_info");
  return {
    webdriver: navigator.webdriver,
    platform: navigator.platform,
    userAgent: navigator.userAgent,
    architecture: (await navigator.userAgentData?.getHighEntropyValues(["architecture"]))?.architecture,
    hardwareConcurrency: navigator.hardwareConcurrency,
    screen: [screen.width, screen.height],
    free: [screen.availWidth, screen.availHeight],
    window: [outerWidth, outerHeight],
    plugins: navigator.plugins.length,
    webglVendor: dbg ? gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) : null,
    webglRenderer: dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : null,
    body: document.body.textContent,
    drive: new URL("c:\\\\foo.txt", location.href).href,
    pipe: new URL("Z|foo.txt", location.href).href,
    unc: new URL("\\\\\\\\server\\\\foo.txt", location.href).href,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    lastModifiedSkew: Math.abs(new Date(document.lastModified) - Date.now()),
    share: typeof navigator.share,
    bluetooth: navigator.bluetooth ? await navigator.bluetooth.getAvailability().catch(String) : null,
    intlBackslash: navigator.keyboard ? await navigator.keyboard.getLayoutMap().then((m) => m.get("IntlBackslash"), String) : null,
  };
})()"""

# Keeps what the page sees of a click and of a turn of the wheel.
LISTEN = """window.events = new Promise((resolve) => {
  let pressure;
  const buttons = {};
  addEventListener("pointerdown", (e) => { pressure = e.pressure; });
  for (const name of ["dragenter", "dragover", "drop"])
    addEventListener(name, (e) => { e.preventDefault(); buttons[name] = e.buttons; });
  addEventListener("wheel", (e) => resolve({pressure, buttons, deltaY: e.deltaY, wheelDelta: e.wheelDelta}));
}); null"""
CLICK = [
    {"type": "mousePressed", "button": "left", "clickCount": 1},
    {"type": "mouseReleased", "button": "left", "clickCount": 1},
]
MOUSE = [*CLICK, {"type": "mouseWheel", "deltaX": 0, "deltaY": 250}]

# Where the page sees its window, and the next click on the screen.
PLACE = """window.place = new Promise((resolve) => addEventListener("mousedown", (e) =>
  resolve([screenX, screenY, outerWidth, outerHeight, e.screenX - e.clientX, e.screenY - e.clientY]), {once: true}));
null"""

GPU_VENDOR = "Google Inc. (Intel)"
GPU_RENDERER = "ANGLE (Intel, Intel(R) UHD Graphics 620 (0x00003EA0) Direct3D11 vs_5_0 ps_5_0, D3D11)"
SWITCHES = [
    "--ignore-gpu-blocklist",
    f"--fingerprint-gpu-vendor={GPU_VENDOR}",
    f"--fingerprint-gpu-renderer={GPU_RENDERER}",
    # Fewer than any runner has, so the CPU limit shows.
    "--fingerprint-hardware-concurrency=2",
]

CHECKS = [
    ("navigator.webdriver is false", lambda r: r["webdriver"] is False),
    ("navigator.platform is Win32", lambda r: r["platform"] == "Win32"),
    ("userAgent claims Windows", lambda r: "Windows NT 10.0; Win64; x64" in r["userAgent"]),
    ("userAgent has no HeadlessChrome", lambda r: "HeadlessChrome" not in r["userAgent"]),
    ("five PDF plugins", lambda r: r["plugins"] == 5),
    ("hardwareConcurrency follows the switch", lambda r: r["hardwareConcurrency"] == 2),
    ("chrome runs on as many CPUs as it claims", lambda r: r["cpus"] == 2),
    ("the proxy accepted the login", lambda r: r["body"] == SERVED),
    ("an http page comes through a tunnel", lambda r: r["tunnel"]),
    ("a drive letter is a file URL", lambda r: r["drive"] == "file:///C:/foo.txt" and r["pipe"] == "file:///Z:/foo.txt"),
    ("a network path is a file URL", lambda r: r["unc"] == "file://server/foo.txt"),
    ("lastModified is in the persona's timezone",
     lambda r: r["timezone"] == "Asia/Tokyo" and r["lastModifiedSkew"] < 600_000),
    ("navigator.share exists", lambda r: r["share"] == "function"),
    ("Bluetooth exists, without an adapter", lambda r: r["bluetooth"] is False),
    ("the keyboard map is Windows' US one", lambda r: r["intlBackslash"] == "\\"),
    ("the processor is an x86 one", lambda r: r["architecture"] == "x86"),
    ("a click has a mouse's pressure", lambda r: r["pressure"] == 0.5),
    # A notch has a wheelDelta of 120, and scrolls 100 px in Chrome on Windows.
    ("a drag holds the left button until the drop",
     lambda r: r["buttons"] == {"dragenter": 1, "dragover": 1, "drop": 0}),
    ("wheelDelta fits the distance", lambda r: r["deltaY"] == 250 and r["wheelDelta"] == -300),
    # So says any Chrome, once the tab was in front.
    ("a hidden tab has nothing above its page", lambda r: r["hidden"] == ["hidden", 0]),
    ("a tab in the background keeps its window", lambda r: r["behind"] == r["front"]),
]
HEADED_CHECKS = [
    ("WebGL vendor follows the switch", lambda r: r["webglVendor"] == GPU_VENDOR),
    ("WebGL renderer follows the switch", lambda r: r["webglRenderer"] == GPU_RENDERER),
]

SEED_CHECKS = [
    ("the User-Agent header is the page's", lambda r: r["header"] == r["userAgent"]),
    ("the window fills the screen above the taskbar",
     lambda r: r["window"] == r["free"] == [r["screen"][0], r["screen"][1] - 48]),
]
# Threads of the laptop processors that have the graphics chip with this PCI id.
THREADS = {"9A49": [8], "46A6": [16], "A7A0": [16, 20], "9B41": [8], "3EA0": [8], "1638": [12, 16]}
SEED_HEADED_CHECKS = [
    ("the graphics chip belongs to such a processor",
     lambda r: r["hardwareConcurrency"] in THREADS.get((r["webglRenderer"] or "").partition("(0x0000")[2][:4], [])),
]


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("websocket closed")
        buf += chunk
    return buf


class WebSocket:
    """Just enough RFC 6455 for CDP: masked text frames out, whole messages in."""

    def __init__(self, url: str):
        u = urllib.parse.urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=60)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            f"GET {u.path} HTTP/1.1\r\nHost: {u.netloc}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += recv_exact(self.sock, 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"websocket upgrade refused: {head!r}")

    def send(self, text: str) -> None:
        payload = text.encode()
        n = len(payload)
        if n < 126:
            header = struct.pack("!BB", 0x81, 0x80 | n)
        elif n < 1 << 16:
            header = struct.pack("!BBH", 0x81, 0x80 | 126, n)
        else:
            header = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
        mask = os.urandom(4)
        self.sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def recv(self) -> str:
        message = b""
        while True:
            b0, b1 = recv_exact(self.sock, 2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack("!H", recv_exact(self.sock, 2))[0]
            elif n == 127:
                n = struct.unpack("!Q", recv_exact(self.sock, 8))[0]
            message += recv_exact(self.sock, n)
            if b0 & 0x80:
                return message.decode()


class LoginProxy:
    """A proxy that answers every request itself, but only after LOGIN."""

    def __init__(self):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.address = f"127.0.0.1:{self.sock.getsockname()[1]}"
        self.user_agent = None  # of the last request that was served
        self.tunnel = False  # that carried it
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self) -> None:
        while True:
            conn, _ = self.sock.accept()
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn: socket.socket) -> None:
        with conn:
            try:
                tunnel = False
                while True:
                    tunnel = self.respond(conn, tunnel)
            except OSError:
                pass  # chrome dropped the connection

    def respond(self, conn: socket.socket, tunnel: bool) -> bool:
        """Answer one request, and say whether the next one comes through a tunnel."""
        head = b""
        while b"\r\n\r\n" not in head:
            head += recv_exact(conn, 1)
        want = b"proxy-authorization: basic " + base64.b64encode(LOGIN.encode()).lower()
        if not tunnel and want not in head.lower():
            status, body = b"407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"smoke\"", b"login"
        elif head.startswith(b"CONNECT "):
            conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            return True
        else:
            status, body = b"200 OK\r\nContent-Type: text/html", SERVED.encode()
            self.tunnel = tunnel
            self.user_agent = next((line.split(b": ", 1)[1].decode() for line in head.split(b"\r\n")
                                    if line.lower().startswith(b"user-agent: ")), None)
        conn.sendall(b"HTTP/1.1 " + status + b"\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        return tunnel


class Page:
    """One session with the first page."""

    def __init__(self, base: str):
        with urllib.request.urlopen(f"{base}/json/list", timeout=10) as r:
            page = next(t for t in json.load(r) if t["type"] == "page")
        # The target's own URL names the browser's address; ours is the one we reached.
        path = urllib.parse.urlparse(page["webSocketDebuggerUrl"]).path
        self.ws = WebSocket(base.replace("http", "ws", 1) + path)

    def call(self, method: str, params: dict) -> dict:
        self.ws.send(json.dumps({"id": 1, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == 1:
                return msg.get("result", {})

    def evaluate(self, expression: str) -> dict | None:
        # None when the page changed meanwhile, which chrome answers with an error.
        answer = self.call("Runtime.evaluate",
                           {"expression": expression, "awaitPromise": True, "returnByValue": True})
        return answer.get("result", {}).get("value")

    def mouse(self, *events: dict) -> None:
        for event in events:
            self.call("Input.dispatchMouseEvent", {"x": 50, "y": 50, **event})


def wait_for_cdp(base: str, proc: subprocess.Popen | None = None) -> None:
    for _ in range(120):
        if proc and proc.poll() is not None:
            raise RuntimeError(f"chrome exited before CDP came up (rc={proc.returncode})")
        try:
            with urllib.request.urlopen(f"{base}/json/version", timeout=2):
                return
        except OSError:
            time.sleep(0.5)
    raise RuntimeError(f"no CDP at {base}")


def launch(chrome: str, headed: bool, proxy: LoginProxy, login_for: str, switches: list[str]) -> dict:
    with tempfile.TemporaryDirectory() as profile:
        proc = subprocess.Popen(
            [
                chrome,
                *([] if headed else ["--headless=new"]),
                *switches,
                # Headed, the first-run flow blocks DevTools from starting.
                "--no-first-run",
                "--no-default-browser-check",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                # The first request waits for the cookie store, which must not
                # wait for a keyring.
                "--password-store=basic",
                "--use-mock-keychain",
                f"--remote-debugging-port={PORT}",
                f"--user-data-dir={profile}",
                "--fingerprint=42069",
                "--fingerprint-platform=windows",
                "--fingerprint-timezone=Asia/Tokyo",
                f"--proxy-server=http://{proxy.address}",
                "--proxy-bypass-list=<-loopback>",
                PAGE,
            ],
            env={**os.environ, "MOSAIC_PROXY_AUTH": f"{LOGIN}@{login_for}"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            base = f"http://127.0.0.1:{PORT}"
            wait_for_cdp(base, proc)
            page = Page(base)
            for _ in range(60):
                if page.evaluate("document.readyState === 'complete' && location.href !== 'about:blank'"):
                    break
                time.sleep(0.5)
            result = {**page.evaluate(PROBE), "cpus": len(os.sched_getaffinity(proc.pid)),
                      "header": proxy.user_agent, "tunnel": proxy.tunnel}
            if result["body"] != SERVED:
                return result  # chrome's login prompt covers the page, and no event reaches it
            page.evaluate(LISTEN)
            for kind in ("dragEnter", "dragOver", "drop"):
                page.call("Input.dispatchDragEvent",
                          {"type": kind, "x": 50, "y": 50, "data": {"items": [], "dragOperationsMask": 1}})
            page.mouse(*MOUSE)
            result |= page.evaluate("events")
            page.evaluate(PLACE)
            page.mouse(*CLICK)
            result["front"] = page.evaluate("place")
            page.call("Target.createTarget", {"url": "about:blank"})
            time.sleep(1)
            result["hidden"] = page.evaluate("[document.visibilityState, outerHeight - innerHeight]")
            # As with Playwright: the page is visible although another tab is in front.
            page.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
            time.sleep(1)
            page.evaluate(PLACE)
            page.mouse(*CLICK)
            result["behind"] = page.evaluate("place")
            return result
        finally:
            # The whole group: renderers left behind would still be writing to
            # the profile while it is deleted.
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def main() -> int:
    args = sys.argv[1:]
    headed = args[:1] == ["--headed"]
    if headed:
        args = args[1:]
    if len(args) != 1:
        sys.exit(f"usage: {sys.argv[0]} [--headed] <path/to/chrome>")
    failed = 0
    proxy = LoginProxy()
    for switches, checks in (
            (SWITCHES, CHECKS + (HEADED_CHECKS if headed else [])),
            ([], SEED_CHECKS + (SEED_HEADED_CHECKS if headed else []))):
        result = launch(args[0], headed, proxy, proxy.address, switches)
        print(json.dumps(result, indent=2))
        for label, check in checks:
            ok = check(result)
            failed += not ok
            print(f"{'PASS' if ok else 'FAIL'}  {label}")
    kept = launch(args[0], headed, proxy, "other.test:3128", SWITCHES)["body"] != SERVED
    failed += not kept
    print(f"{'PASS' if kept else 'FAIL'}  another proxy's login is not sent")
    return failed


if __name__ == "__main__":
    sys.exit(main())
