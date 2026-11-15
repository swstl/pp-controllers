# pp-controllers

Use phones as controllers for PICO PARK 2 (or any game that takes Xbox controllers) on Linux, without the phones needing to be on the same network as the PC.

Each phone opens a web page with a gamepad on it. Its button presses go through a WebSocket relay (`wss://broadcast.dogfetus.no`) to `bridge.py` on the PC, which creates one virtual Xbox 360 controller per phone.

## Requirements

- Linux with write access to `/dev/uinput` (for example, be in the `uinput` group)
- [uv](https://docs.astral.sh/uv/) (installs the Python dependencies automatically)
- `cloudflared` (serves the controller page to the phones over HTTPS)
- `qrencode` (prints the QR code)

## Usage

```
./bridge.py
```

1. Everyone scans the QR code and holds their phone sideways, then taps "Tap to start" to go fullscreen.
2. Wait until every phone shows its player number, then launch the game.
3. In PICO PARK 2, press Start on the title screen, pick Local Play with Start, and set the player count with left/right.

Keep the game window focused, or it ignores the input.

`./bridge.py --check` runs a self-test that creates a virtual controller.

`./bridge.py --lan` skips the relay and cloudflared: the bridge serves the page and the WebSocket itself on port 8765, so phones must be on the same network as the PC (and the firewall must allow that port).

## Notes

- Each run makes a new random room, so old links stop working. Anyone with the link can join as a player, but phones can only press controller buttons.
- Up to 8 players. A slot stays taken until the bridge restarts.
- iPhones can't hide the Safari address bar from a web page. Use aA, then Hide Toolbar.
- `MIN_HOLD` in `bridge.py` sets how long each input is held so the game doesn't miss quick taps. Raise it if taps still get lost.
