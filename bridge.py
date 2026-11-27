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
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from evdev import AbsInfo, UInput, ecodes as e
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

RELAY = "wss://broadcast.dogfetus.no/?app_id="
PAGE = (Path(__file__).parent / "pad.html").read_bytes()
LAN_PORT = 8765
HOTSPOT_SSID = "picopad"
MAX_PLAYERS = 8
# Phones repeat their state every 30 ms while a button is held; this long without one and the buttons let go,
# so a release stuck in a Wi-Fi stall can't leave the player running. Raise it if walking stutters on bad Wi-Fi.
HOLD_TIMEOUT = 0.1
LATE = 0.05  # log inputs that arrive this much slower than the phone's fastest delivery
MIN_HOLD = 0.034  # seconds each input state stays visible: 2 frames at 60 fps, raise if the game still misses taps
STICK = 32767
BUTTONS = {"a": e.BTN_SOUTH, "b": e.BTN_EAST, "x": e.BTN_X, "start": e.BTN_START}
AXES = {"left": (e.ABS_X, -STICK), "right": (e.ABS_X, STICK), "up": (e.ABS_Y, -STICK), "down": (e.ABS_Y, STICK)}
ID = re.compile(r"[0-9a-f]{8,32}")


def controls(held):
    """Held names -> {(event type, code): value}, one entry per physical control."""
    out = {(e.EV_KEY, code): int(name in held) for name, code in BUTTONS.items()}
    out[e.EV_ABS, e.ABS_X] = STICK * (("right" in held) - ("left" in held))
    out[e.EV_ABS, e.ABS_Y] = STICK * (("down" in held) - ("up" in held))
    return out


def parse(raw):
    """Untrusted relay message -> (id, held, phone send time in ms) or None."""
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
    t = msg.get("t")
    if not isinstance(t, (int, float)) or isinstance(t, bool) or not 0 <= t < 1e12:
        return None
    return msg["id"], set(held), t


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
        self.state = controls(set())
        self.changed = dict.fromkeys(self.state, 0.0)  # when each control last changed
        self.seen = time.monotonic()
        self.acked = 0.0
        self.got = None  # last state the phone sent
        self.sent = 0.0  # phone clock of its last message, seconds
        self.base = float("inf")  # PC clock minus phone clock for the fastest delivery
        self.cut = 0.0  # when HOLD_TIMEOUT last let go of this phone's buttons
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
            held = await self.queue.get()
            # Only a control that changed less than MIN_HOLD ago has to wait; everything else goes out at once.
            want = controls(held)
            due = max((self.changed[k] for k in want if want[k] != self.state[k]), default=0) + MIN_HOLD
            if (wait := due - time.monotonic()) > 0:
                await asyncio.sleep(wait)
            self.set(held)

    def set(self, held):
        now = time.monotonic()
        for key, value in controls(held).items():
            if value != self.state[key]:
                self.ui.write(*key, value)
                self.state[key] = value
                self.changed[key] = now
        self.ui.syn()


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
        await asyncio.sleep(0.01)
        now = time.monotonic()
        for pad in pads.values():
            if pad.queued and now - pad.seen > HOLD_TIMEOUT:
                print(f"Player {pad.n}: nothing for {(now - pad.seen) * 1000:.0f} ms, released.", flush=True)
                pad.cut = now
                pad.push(set())


def handle(pads, raw):
    """Apply one phone message; return the player-number ack to send back, if one is due."""
    parsed = parse(raw)
    if not parsed:
        return None
    phone, held, t = parsed
    pad = pads.get(phone)
    if not pad:
        if len(pads) >= MAX_PLAYERS:
            return None
        pad = pads[phone] = Pad(len(pads) + 1)
        pad.task = asyncio.create_task(pad.pump())
        print(f"Player {pad.n} joined.", flush=True)
    now, sent = time.monotonic(), t / 1000
    offset = now - sent
    # The clock offset creeps up 1 ms/s so drift between the clocks can't build up; a reloaded page restarts its clock.
    pad.base = offset if sent < pad.sent else min(offset, pad.base + (now - pad.seen) * 0.001)
    pad.sent, pad.seen = sent, now
    if (late := offset - pad.base) > LATE:
        print(f"Player {pad.n}: input {late * 1000:.0f} ms late (network).", flush=True)
    # A repeat sent before HOLD_TIMEOUT let go is stalled backlog: replaying it would press the button a second time.
    if not (held == pad.got and sent + pad.base < pad.cut):
        pad.push(held)
    pad.got = held
    if now - pad.acked > 1:
        pad.acked = now
        return json.dumps({"to": phone, "n": pad.n, "t": t})  # t lets the phone show its round trip


async def run(room):
    pads = {}
    asyncio.create_task(release_stale(pads))
    async for ws in connect(RELAY + room, max_size=4096, compression=None):
        print("Relay connected.", flush=True)
        try:
            async for raw in ws:
                if reply := handle(pads, raw):
                    await ws.send(reply)
        except Exception as err:
            print(f"Relay lost ({err}), reconnecting.", flush=True)


def lan_ip():
    """The address other devices on the LAN reach this PC at (no packet is actually sent).
    Routes toward the default gateway, so a VPN grabbing 0.0.0.0/1 doesn't hijack the answer.
    A NetworkManager hotspot (always 10.42.0.1) wins: phones on it can't reach any other address."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.bind(("10.42.0.1", 0))
            return "10.42.0.1"
        except OSError:
            pass
    gw = "10.255.255.255"
    for line in Path("/proc/net/route").read_text().splitlines()[1:]:
        f = line.split()
        if f[1] == f[7] == "00000000" and f[2] != "00000000":
            gw = socket.inet_ntoa(int(f[2], 16).to_bytes(4, "little"))
            break
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((gw, 1))
        return s.getsockname()[0]


async def run_lan(room):
    """Serve the page and the WebSocket on one LAN port, no relay or tunnel."""
    pads = {}
    asyncio.create_task(release_stale(pads))

    def page_or_upgrade(conn, req):
        if req.headers.get("Upgrade", "").lower() != "websocket":
            resp = conn.respond(200, PAGE.decode())
            resp.headers["Content-Type"] = "text/html; charset=utf-8"
            resp.headers["Cache-Control"] = "no-store"
            return resp
        if parse_qs(urlsplit(req.path).query).get("app_id") != [room]:
            return conn.respond(403, "Wrong room\n")

    async def phone(ws):
        try:
            async for raw in ws:
                if reply := handle(pads, raw):
                    await ws.send(reply)
        except ConnectionClosed:
            pass  # phone locked or lost Wi-Fi; the page reconnects and release_stale lets go of its buttons

    async with serve(phone, "0.0.0.0", LAN_PORT, process_request=page_or_upgrade, max_size=4096,
                     compression=None) as server:
        await server.serve_forever()


def check():
    assert parse('{"id":"abcd1234","b":["left","a"],"t":5}') == ("abcd1234", {"left", "a"}, 5)
    assert parse('{"id":"abcd1234","b":["x"],"t":1.5}') == ("abcd1234", {"x"}, 1.5)
    for bad in ('nope', '[]', '{"id":"abcd1234"}', '{"id":"x","b":[],"t":1}', '{"id":"abcd1234","b":["KEY_ENTER"],"t":1}',
                '{"id":"abcd1234","b":[1],"t":1}', '{"id":"abcd1234","b":[]}', '{"id":"abcd1234","b":[],"t":true}',
                '{"id":"abcd1234","b":[],"t":NaN}', '{"id":"abcd1234","b":[],"t":1}' + " " * 300):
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

    async def timing():
        a = e.EV_KEY, e.BTN_SOUTH
        await asyncio.sleep(MIN_HOLD)
        task = asyncio.create_task(pad.pump())
        start = time.monotonic()
        for held in ({"right"}, {"right", "a"}, {"right"}):
            pad.push(held)
        await asyncio.sleep(MIN_HOLD / 2)
        assert pad.state[a] == 1, "a press on another control must not wait"
        await asyncio.sleep(MIN_HOLD)
        assert pad.state[a] == 0 and pad.changed[a] - start >= MIN_HOLD, "a quick tap must stay held for MIN_HOLD"
        task.cancel()

    asyncio.run(timing())

    async def stall():
        pads = {}
        msg = lambda b, at: json.dumps({"id": "abcd1234", "b": b, "t": at * 1000})
        pressed = time.monotonic()
        handle(pads, msg(["a"], pressed))
        stale = pads["abcd1234"]
        await asyncio.sleep(0.05)
        stale.cut = time.monotonic()  # HOLD_TIMEOUT let go mid-hold
        stale.push(set())
        handle(pads, msg(["a"], pressed + 0.03))  # backlog sent before the cut arrives late
        assert stale.queued == set(), "a stalled repeat must not press again"
        handle(pads, msg(["a"], time.monotonic()))
        assert stale.queued == {"a"}, "a fresh repeat means the button is still held"
        stale.task.cancel()

    asyncio.run(stall())
    print("check ok")


def nmcli(*args):
    run = subprocess.run(["nmcli", *args], capture_output=True, text=True)
    if run.returncode:
        raise RuntimeError(f"nmcli {' '.join(args)}: {run.stderr.strip()}")
    return run.stdout


def wifi_device():
    return next((line.split(":")[0] for line in nmcli("-t", "-f", "DEVICE,TYPE", "dev").splitlines()
                 if line.endswith(":wifi")), None)


def fast_wifi():
    """Wi-Fi power saving lets the router park packets for the PC for up to ~0.5 s. NetworkManager can't switch
    it off on a live connection, so set it on the saved profile once and reconnect."""
    try:
        dev = wifi_device()
        con = dev and nmcli("-g", "GENERAL.CONNECTION", "dev", "show", dev).strip()
        if con and nmcli("-g", "802-11-wireless.powersave", "con", "show", con).strip() != "disable":
            print(f"Turning off Wi-Fi power saving for {con} (reconnects once)...", flush=True)
            nmcli("con", "modify", con, "802-11-wireless.powersave", "2")
            nmcli("con", "up", con)
    except (OSError, RuntimeError) as err:
        print(f"Couldn't turn off Wi-Fi power saving, expect lag spikes: {err}", flush=True)


def start_hotspot():
    """Make the PC's Wi-Fi an access point the phones join (it leaves its current network); return
    (password, connection uuid). Networks like eduroam block phone-to-PC traffic, so --lan needs its own."""
    password = secrets.token_hex(5)
    out = nmcli("dev", "wifi", "hotspot", "ifname", wifi_device(), "ssid", HOTSPOT_SSID, "password", password)
    return password, re.search(r"with '([0-9a-f-]+)'", out)[1]


def qr(title, text):
    print(f"\n{title}\n", flush=True)
    subprocess.run(["qrencode", "-t", "ANSIUTF8", text])


def main():
    if "--check" in sys.argv:
        return check()
    room = sys.argv[sys.argv.index("--room") + 1] if "--room" in sys.argv else secrets.token_urlsafe(16)
    lan = "--lan" in sys.argv
    hotspot = None
    try:
        if lan:
            try:
                password, hotspot = start_hotspot()
            except (OSError, RuntimeError, TypeError) as err:
                sys.exit(f"Couldn't start the hotspot: {err}")
            qr("1. Join the PC's Wi-Fi:", f"WIFI:T:WPA;S:{HOTSPOT_SSID};P:{password};;")
            print(f"\n{HOTSPOT_SSID} / {password}")
            url = f"http://{lan_ip()}:{LAN_PORT}/#{room}"
            qr("2. Then open the controller:", url)
        else:
            fast_wifi()  # an access point doesn't power-save, so only the relay path needs this
            url = f"{serve_page()}/#{room}"
            qr("Scan or open on each phone:", url)
        print(f"\n{url}\n", flush=True)
        asyncio.run(run_lan(room) if lan else run(room))
    except KeyboardInterrupt:
        pass
    finally:
        if hotspot:
            nmcli("con", "down", hotspot)  # NetworkManager then rejoins the usual Wi-Fi by itself


if __name__ == "__main__":
    main()
