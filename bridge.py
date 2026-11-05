#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["evdev", "websockets"]
# ///
"""Phones -> wss broadcast room -> one virtual Xbox pad per phone."""
import asyncio
import json
import re
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from evdev import AbsInfo, UInput, ecodes as e
from websockets.asyncio.client import connect

RELAY = "wss://broadcast.dogfetus.no/?app_id="
PAGE = (Path(__file__).parent / "pad.html").read_bytes()
MAX_PLAYERS = 8
RELEASE_AFTER = 3  # seconds without a heartbeat before a phone's buttons are released
MIN_HOLD = 0.034  # seconds each input state stays visible: 2 frames at 60 fps, raise if the game still misses taps
STICK = 32767
BUTTONS = {"a": e.BTN_SOUTH, "b": e.BTN_EAST, "x": e.BTN_X, "start": e.BTN_START}
AXES = {"left": (e.ABS_X, -STICK), "right": (e.ABS_X, STICK), "up": (e.ABS_Y, -STICK), "down": (e.ABS_Y, STICK)}
ID = re.compile(r"[0-9a-f]{8,32}")


def parse(raw):
    """Untrusted relay message -> (id, held) or None."""
    if len(raw) > 256:
        return None
    try:
        msg = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(msg, dict) or not isinstance(msg.get("id"), str) or not ID.fullmatch(msg["id"]):
        return None
    held = msg.get("b")
    if not isinstance(held, list) or not all(isinstance(x, str) and (x in BUTTONS or x in AXES) for x in held):
        return None
    return msg["id"], set(held)


class Pad:
    def __init__(self, n):
        stick = AbsInfo(0, -32768, 32767, 16, 128, 0)
        trigger = AbsInfo(0, 0, 255, 0, 0, 0)
        hat = AbsInfo(0, -1, 1, 0, 0, 0)
        # Full Xbox 360 layout, so SDL/Proton recognise it as a normal controller.
        self.ui = UInput(
            {
                e.EV_KEY: [e.BTN_SOUTH, e.BTN_EAST, e.BTN_NORTH, e.BTN_WEST, e.BTN_TL, e.BTN_TR, e.BTN_SELECT,
                           e.BTN_START, e.BTN_MODE, e.BTN_THUMBL, e.BTN_THUMBR],
                e.EV_ABS: [(e.ABS_X, stick), (e.ABS_Y, stick), (e.ABS_RX, stick), (e.ABS_RY, stick),
                           (e.ABS_Z, trigger), (e.ABS_RZ, trigger), (e.ABS_HAT0X, hat), (e.ABS_HAT0Y, hat)],
            },
            name=f"Microsoft X-Box 360 pad {n}", vendor=0x045e, product=0x028e, version=0x110, bustype=e.BUS_USB,
        )
        self.n = n
        self.held = set()
        self.seen = time.monotonic()
        self.acked = 0.0
        self.queued = set()
        self.queue = asyncio.Queue(maxsize=32)

    def push(self, held):
        """Queue a state change, so a burst from the network can't fall between game frames."""
        if held == self.queued:
            return
        self.queued = held
        if self.queue.full():
            self.queue.get_nowait()
        self.queue.put_nowait(held)

    async def pump(self):
        while True:
            self.set(await self.queue.get())
            await asyncio.sleep(MIN_HOLD)

    def set(self, held):
        if held == self.held:
            return
        for name, code in BUTTONS.items():
            if (name in held) != (name in self.held):
                self.ui.write(e.EV_KEY, code, name in held)
        for code, neg, pos in ((e.ABS_X, "left", "right"), (e.ABS_Y, "up", "down")):
            self.ui.write(e.EV_ABS, code, STICK * ((pos in held) - (neg in held)))
        self.ui.syn()
        self.held = held


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *_):
        pass


def serve_page():
    """Serve pad.html over a public HTTPS quick tunnel; return its URL."""
    http = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    tunnel = subprocess.Popen(
        # http2 runs over TCP; networks like eduroam may block the default QUIC (UDP).
        # An explicit metrics address, because cloudflared exits if "localhost" doesn't resolve (seen with Tailscale DNS).
        ["cloudflared", "tunnel", "--metrics", "127.0.0.1:0", "--protocol", "http2",
         "--url", f"http://127.0.0.1:{http.server_port}"],
        stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True,
    )
    timeout = threading.Timer(45, tunnel.kill)
    timeout.start()
    url, log = None, []
    for line in tunnel.stderr:
        log = [*log[-9:], line]
        match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
        if match and not url:
            url = match[0]
        # The URL is printed before the tunnel works; opening it early gives error 1033.
        if url and "Registered tunnel connection" in line:
            timeout.cancel()
            threading.Thread(target=lambda: [None for _ in tunnel.stderr], daemon=True).start()
            return url
    timeout.cancel()
    sys.exit("cloudflared never connected:\n" + "".join(log))


async def release_stale(pads):
    while True:
        await asyncio.sleep(1)
        for pad in pads.values():
            if time.monotonic() - pad.seen > RELEASE_AFTER:
                pad.push(set())


async def run(room):
    pads = {}
    asyncio.create_task(release_stale(pads))
    async for ws in connect(RELAY + room, max_size=4096):
        print("Relay connected.", flush=True)
        try:
            async for raw in ws:
                parsed = parse(raw)
                if not parsed:
                    continue
                phone, held = parsed
                pad = pads.get(phone)
                if not pad:
                    if len(pads) >= MAX_PLAYERS:
                        continue
                    pad = pads[phone] = Pad(len(pads) + 1)
                    pad.task = asyncio.create_task(pad.pump())
                    print(f"Player {pad.n} joined.", flush=True)
                pad.seen = time.monotonic()
                pad.push(held)
                if pad.seen - pad.acked > 5:
                    pad.acked = pad.seen
                    await ws.send(json.dumps({"to": phone, "n": pad.n}))
        except Exception as err:
            print(f"Relay lost ({err}), reconnecting.", flush=True)


def check():
    assert parse('{"id":"abcd1234","b":["left","a"]}') == ("abcd1234", {"left", "a"})
    assert parse('{"id":"abcd1234","b":["x"]}') == ("abcd1234", {"x"})
    for bad in ('nope', '[]', '{"id":"abcd1234"}', '{"id":"x","b":[]}', '{"id":"abcd1234","b":["KEY_ENTER"]}',
                '{"id":"abcd1234","b":[1]}', '{"id":"abcd1234","b":[]' + " " * 300 + "}"):
        assert parse(bad) is None, bad
    pad = Pad(1)
    time.sleep(0.2)
    dev = pad.ui.device
    pad.set({"right", "a"})
    assert pad.ui.device.active_keys() == [e.BTN_SOUTH]
    assert dev.absinfo(e.ABS_X).value == STICK
    pad.set({"left"})
    assert pad.ui.device.active_keys() == []
    assert dev.absinfo(e.ABS_X).value == -STICK
    pad.set(set())
    assert dev.absinfo(e.ABS_X).value == 0
    print("check ok")


def main():
    if "--check" in sys.argv:
        return check()
    room = sys.argv[sys.argv.index("--room") + 1] if "--room" in sys.argv else secrets.token_urlsafe(16)
    url = f"{serve_page()}/#{room}"
    print("\nScan or open on each phone:\n")
    subprocess.run(["qrencode", "-t", "ANSIUTF8", url])
    print(f"\n{url}\n", flush=True)
    try:
        asyncio.run(run(room))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
