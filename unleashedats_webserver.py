#!/usr/bin/env python3
"""UnleashedATS Webserver: share an ATS-Mini running UnleashedATS on the network.

The receiver is read and controlled over USB (ad hoc protocol, JSON monitor),
its audio is taken from a line input of the PC, and both are served on a
configurable port with the FM-DX style /remote page of the firmware.

    python unleashedats_webserver.py --setup      first run: choose input, port...
    python unleashedats_webserver.py              serve with config.json
    python unleashedats_webserver.py --list       list audio inputs and serial ports
"""
import argparse
import asyncio
import hmac
import json
import logging
import os
import queue
import sys
import threading
import time
import wave

import numpy as np
import serial
import serial.tools.list_ports
import sounddevice as sd
from aiohttp import WSMsgType, web

__version__ = "1.0.0"

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
PAGE_PATH = os.path.join(HERE, "web", "remote.html")
ESPRESSIF_VID = 0x303A

DEFAULTS = {
    "server_name": "My ATS-Mini",
    "http_host": "0.0.0.0",
    "http_port": 8073,
    "serial_port": "auto",
    "audio_device": None,
    "audio_rate": 24000,
    "audio_channels": 1,
    "control_password": "",
    "recordings_dir": "recordings",
}

log = logging.getLogger("unleashedats")


def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")


#
# Receiver over USB
#

def find_receiver_port():
    for p in serial.tools.list_ports.comports():
        if p.vid == ESPRESSIF_VID:
            return p.device
    return None


class Receiver:
    """Keeps the latest JSON status of the receiver and sends it commands.
    Runs its own thread; reconnects when the cable comes back."""

    def __init__(self, port):
        self.port_setting = port
        self.status = {}
        self.status_time = 0.0
        self.connected = False
        self.port = None
        self._serial = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._last_freq = {}           # Last frequency heard in each range
        threading.Thread(target=self._run, daemon=True).start()

    def _open(self):
        port = find_receiver_port() if self.port_setting == "auto" else self.port_setting
        if not port:
            return False
        try:
            self._serial = serial.Serial(port, 115200, timeout=0.5)
        except serial.SerialException as e:
            log.warning("Cannot open %s: %s", port, e)
            return False
        self.port = port
        log.info("Receiver on %s", port)
        return True

    def _run(self):
        while not self._stop.is_set():
            if not self._serial and not self._open():
                self.connected = False
                time.sleep(2)
                continue
            try:
                self._session()
            except (serial.SerialException, OSError) as e:
                log.warning("Receiver disconnected: %s", e)
            self.connected = False
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None
            time.sleep(1)

    def _session(self):
        ser = self._serial
        ser.reset_input_buffer()
        asked = 0.0
        buf = b""
        while not self._stop.is_set():
            # J toggles the JSON monitor: ask again while nothing arrives
            if time.time() - self.status_time > 3 and time.time() - asked > 3:
                self.send("J")
                asked = time.time()
            chunk = ser.read(ser.in_waiting or 1)
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line.startswith(b"{"):
                    continue
                try:
                    status = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                self.status = status
                self.status_time = time.time()
                self.connected = True
                if "range" in status:
                    self._last_freq[status["range"]] = status["freq"]

    def send(self, text):
        with self._lock:
            if self._serial:
                self._serial.write(text.encode("ascii"))

    # Web commands, mapped onto the ad hoc protocol
    def command(self, c, args):
        d = 1 if int(args.get("d", 1) or 1) > 0 else -1
        if c == "tune":
            freq = int(float(args["f"]))
            self.send(f"F{freq}\r")
        elif c == "step":
            self.send("R" if d > 0 else "r")
        elif c == "seek":
            self.send("G" if d > 0 else "g")
        elif c == "mode":
            self.send("M")
        elif c == "dx":
            self.send("X")
        elif c == "mono":
            self.send("Z")
        elif c == "vol":
            target = max(0, min(63, int(args["v"])))
            diff = target - int(self.status.get("vol", target))
            self.send(("V" if diff > 0 else "v") * abs(diff))
        elif c == "band":
            # Back to where that range was last listened to
            name = args.get("name", "FM")
            default = {"FM": 98000000, "MW": 999000, "SW": 9500000, "LW": 198000}.get(name)
            if default and self.status.get("range") != name:
                self.send(f"F{self._last_freq.get(name, default)}\r")
        else:
            return False
        return True


#
# Audio from the line input
#

class Audio:
    """Captures the chosen input and fans PCM16 blocks out to the listeners."""

    def __init__(self, device, rate, channels):
        self.rate = rate
        self.channels = channels
        self.listeners = set()
        self.recorder = None
        self.error = None
        self._loop = None
        info = sd.query_devices(device, "input")
        self.device_name = info["name"]
        self.capture_rate = int(info["default_samplerate"])
        self._stream = sd.InputStream(device=device, channels=channels, samplerate=self.capture_rate,
                                      dtype="float32", blocksize=self.capture_rate // 10,
                                      callback=self._callback)

    def start(self, loop):
        self._loop = loop
        self._stream.start()
        log.info("Audio from \"%s\" at %d Hz, served at %d Hz", self.device_name, self.capture_rate, self.rate)

    def _callback(self, data, frames, time_info, status):
        # Linear resampling is plenty for broadcast audio
        if self.capture_rate != self.rate:
            n = int(round(len(data) * self.rate / self.capture_rate))
            x = np.linspace(0, len(data) - 1, n)
            data = np.stack([np.interp(x, np.arange(len(data)), data[:, c])
                             for c in range(self.channels)], axis=1)
        pcm = (np.clip(data, -1, 1) * 32767).astype("<i2").tobytes()
        if self.recorder:
            self.recorder.writeframes(pcm)
        for q in list(self.listeners):
            self._loop.call_soon_threadsafe(self._offer, q, pcm)

    @staticmethod
    def _offer(q, pcm):
        # A slow listener drops audio instead of building up delay
        if q.qsize() < 20:
            q.put_nowait(pcm)

    def toggle_recording(self, folder):
        if self.recorder:
            self.recorder.close()
            self.recorder = None
            return False
        os.makedirs(folder, exist_ok=True)
        name = time.strftime("recording-%Y%m%d-%H%M%S.wav")
        rec = wave.open(os.path.join(folder, name), "wb")
        rec.setnchannels(self.channels)
        rec.setsampwidth(2)
        rec.setframerate(self.rate)
        self.recorder = rec
        log.info("Recording to %s", name)
        return True


#
# Web server
#

def make_app(cfg, receiver, audio):
    page = open(PAGE_PATH, encoding="utf-8").read()

    def allowed(request):
        key = cfg.get("control_password") or ""
        return not key or hmac.compare_digest(request.headers.get("X-Control-Key", ""), key)

    async def index(request):
        raise web.HTTPFound("/remote")

    async def remote(request):
        return web.Response(text=page, content_type="text/html")

    async def status(request):
        s = dict(receiver.status) if receiver.connected else {
            "fw": "Receiver not connected", "freq": 0, "band": "-", "mode": "FM", "step": "-", "bw": "-",
            "agc": 0, "vol": 0, "rssi": 0, "snr": 0, "stereo": False, "dx": False, "mono": False,
            "name": "", "ps": "", "listed": "", "pi": "", "pty": "", "rt": "", "af": [], "eon": []}
        s.update(audio=audio is not None, users=len(audio.listeners) if audio else 0,
                 host=cfg["server_name"], recording=bool(audio and audio.recorder))
        return web.json_response(s, headers={"Cache-Control": "no-store"})

    async def command(request):
        if not allowed(request):
            return web.Response(status=401, text="Control password required")
        c = request.query.get("c", "")
        if c == "record":
            if audio:
                audio.toggle_recording(cfg["recordings_dir"])
            return web.Response(status=204)
        try:
            ok = receiver.command(c, request.query)
        except (KeyError, ValueError):
            ok = False
        return web.Response(status=204) if ok else web.Response(status=400, text="Bad command")

    async def audio_ws(request):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        if not audio:
            await ws.close()
            return ws
        await ws.send_str(json.dumps({"rate": audio.rate, "channels": audio.channels}))
        q = asyncio.Queue()
        audio.listeners.add(q)
        log.info("Listener %s connected (%d)", request.remote, len(audio.listeners))

        async def drain():
            async for msg in ws:
                if msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break

        reader = asyncio.create_task(drain())
        try:
            while not ws.closed and not reader.done():
                try:
                    pcm = await asyncio.wait_for(q.get(), 1.0)
                except asyncio.TimeoutError:
                    continue
                await ws.send_bytes(pcm)
        except (ConnectionResetError, RuntimeError):
            pass
        finally:
            audio.listeners.discard(q)
            reader.cancel()
            log.info("Listener %s left (%d)", request.remote, len(audio.listeners))
        return ws

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/remote", remote)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/cmd", command)
    app.router.add_get("/audio", audio_ws)
    return app


#
# Setup and listing
#

def input_devices():
    return [(i, d) for i, d in enumerate(sd.query_devices()) if d["max_input_channels"] > 0]


def list_all():
    print("Audio inputs:")
    for i, d in input_devices():
        api = sd.query_hostapis(d["hostapi"])["name"]
        print(f"  [{i}] {d['name']}  ({api}, {int(d['default_samplerate'])} Hz)")
    print("\nSerial ports:")
    for p in serial.tools.list_ports.comports():
        mark = "  <- ESP32-S3 (ATS-Mini?)" if p.vid == ESPRESSIF_VID else ""
        print(f"  {p.device}  {p.description}{mark}")


def ask(prompt, default):
    text = input(f"{prompt} [{default}]: ").strip()
    return text or default


def setup():
    cfg = load_config()
    print("UnleashedATS Webserver setup. Press Enter to keep the value in brackets.\n")
    list_all()
    print()
    devices = input_devices()
    if not devices:
        print("No audio inputs found. Plug the receiver's headphone output into a line input first.")
    else:
        current = cfg.get("audio_device")
        default = current if current is not None else sd.default.device[0]
        cfg["audio_device"] = int(ask("Audio input number (receiver headphone out -> PC line in)", default))
    cfg["serial_port"] = ask("Serial port of the receiver, or auto", cfg["serial_port"])
    cfg["http_port"] = int(ask("Web port", cfg["http_port"]))
    cfg["http_host"] = ask("Listen address (0.0.0.0 = every network)", cfg["http_host"])
    cfg["server_name"] = ask("Server name shown on the page", cfg["server_name"])
    cfg["audio_rate"] = int(ask("Audio sample rate for listeners (16000, 24000 or 48000)", cfg["audio_rate"]))
    cfg["control_password"] = ask("Control password (empty = anyone can tune)", cfg["control_password"] or "")
    save_config(cfg)
    print(f"\nSaved {CONFIG_PATH}.")
    print("Remember: on the receiver, Settings -> USB Port -> Ad hoc.")
    print(f"Start with: python {os.path.basename(__file__)}")


def main():
    ap = argparse.ArgumentParser(description="Share an UnleashedATS receiver on the network, with audio.")
    ap.add_argument("--setup", action="store_true", help="interactive configuration")
    ap.add_argument("--list", action="store_true", help="list audio inputs and serial ports")
    ap.add_argument("--port", type=int, help="web port, overrides the configuration")
    ap.add_argument("--no-audio", action="store_true", help="control only, no audio stream")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    if args.list:
        return list_all()
    if args.setup or not os.path.exists(CONFIG_PATH):
        setup()
        if args.setup:
            return

    cfg = load_config()
    if args.port:
        cfg["http_port"] = args.port

    receiver = Receiver(cfg["serial_port"])
    audio = None
    if not args.no_audio:
        try:
            audio = Audio(cfg["audio_device"], cfg["audio_rate"], cfg["audio_channels"])
        except Exception as e:
            log.error("Audio input unavailable (%s); serving control only", e)

    async def run():
        if audio:
            audio.start(asyncio.get_running_loop())
        runner = web.AppRunner(make_app(cfg, receiver, audio))
        await runner.setup()
        await web.TCPSite(runner, cfg["http_host"], cfg["http_port"]).start()
        log.info("Serving \"%s\" on http://%s:%d/remote", cfg["server_name"],
                 "localhost" if cfg["http_host"] == "0.0.0.0" else cfg["http_host"], cfg["http_port"])
        await asyncio.Event().wait()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
