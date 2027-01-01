"""
OpenDisplay receiver: lets any OpenDisplay client (Home Assistant,
py-opendisplay, ...) draw on the Inky display over the local network.

Runs as background threads inside main.py, next to the web server:

- a TCP server (default port 2446) that speaks the OpenDisplay LAN protocol
- an mDNS announcement (_opendisplay._tcp) so clients can find it

Only the minimum is implemented: identify, read the config and receive one
uncompressed full frame. The config is fixed and read-only, and there is no
Bluetooth, so this is not a fully conforming OpenDisplay display.

Protocol: https://github.com/OpenDisplay/opendisplay-protocol
(src/opendisplay_protocol.h, sections 9 and 11)
"""
import os
import re
import socket
import struct
import subprocess
import threading
import time

from config import DEFAULT_IMAGE_SIZE
from display_image_on_inky import display_opendisplay_frame_on_inky

PORT = int(os.getenv("OPENDISPLAY_PORT", "2446"))
WIDTH, HEIGHT = DEFAULT_IMAGE_SIZE
FRAME_SIZE = WIDTH * HEIGHT // 2  # 4 bits per pixel

MAX_PAYLOAD = 4094
IDLE_TIMEOUT = 30  # seconds
# Home Assistant only uses WiFi if it saw an mDNS change in the last 10 minutes
ANNOUNCE_INTERVAL = 240  # seconds

COLOR_SCHEME_SEVEN_COLOR = 7
PANEL_IC_7_COLOR_800X480 = 34
TARGET_THIRD_PARTY = 0x80
PROTO_MINOR = 8  # 9 and up would claim full conformance, which needs Bluetooth
VERSION = (3, 0, 0)  # the major version has to be at least 3
BUILD = b"frame"  # normally a git SHA, clients don't accept an empty one

CONFIG_READ = 0x40
CONFIG_WRITE = 0x41
CONFIG_CHUNK = 0x42
FIRMWARE_VERSION = 0x43
READ_IDENT = 0x46
WRITE_START = 0x70
WRITE_DATA = 0x71
WRITE_END = 0x72
REFRESH_DONE = 0x73
REFRESH_FAILED = 0x74


def log(message: str):
    print(f"OpenDisplay: {message}", flush=True)


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE"""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1) & 0xFFFF
    return crc


def build_config() -> bytes:
    """The fixed configuration that tells clients what this display is."""
    no_pin = 0xFF

    # ic_type 0 (not a listed microcontroller), communication mode: WiFi
    system = struct.pack("<HBBB", 0, 0x04, 0, no_pin).ljust(22, b"\0")
    # Byte 16, firmware_flags: third-party firmware, read-only config
    manufacturer = bytes(16) + bytes([0x03]) + bytes(5)
    # power_mode 2: USB powered
    power = bytearray(30)
    power[0] = 2
    power[8] = power[9] = no_pin
    display = struct.pack(
        "<BBHHHHHHBBBBBBBBBBB",
        0,  # instance number
        1,  # e-paper
        PANEL_IC_7_COLOR_800X480,
        WIDTH, HEIGHT,
        160, 96,  # active area in mm
        0,  # legacy tag type
        0,  # rotation
        no_pin, no_pin, no_pin, no_pin, no_pin,  # reset, busy, dc, cs, data
        0,  # no partial updates
        COLOR_SCHEME_SEVEN_COLOR,
        0,  # no compression or other transfer modes
        no_pin, no_pin,  # clock, second cs
    ) + bytes([no_pin] * 6)
    display = display.ljust(46, b"\0")
    # Only the port matters: the Pi manages its own WiFi connection
    wifi = (bytes(32 + 32 + 1 + 64) + struct.pack(">H", PORT)).ljust(160, b"\0")

    body = bytes([1])  # config version
    for packet_id, packet in ((0x01, system), (0x02, manufacturer), (0x04, bytes(power)),
                              (0x20, display), (0x26, wifi)):
        body += bytes([0, packet_id]) + packet

    length = 2 + len(body) + 2
    # The CRC is calculated as if the length field were zero
    return struct.pack("<H", length) + body + struct.pack("<H", crc16(b"\0\0" + body))


class Session:
    """One connected client."""

    def __init__(self, connection: socket.socket, draw):
        self.connection = connection
        self.draw = draw
        self.frame = None  # bytearray while an upload is in progress

    def run(self):
        self.connection.settimeout(IDLE_TIMEOUT)
        while True:
            header = self.receive(2)
            if header is None:
                return
            length = struct.unpack("<H", header)[0]
            if not 1 <= length <= MAX_PAYLOAD:
                return
            message = self.receive(length)
            if message is None:
                return
            self.handle(message)

    def receive(self, size: int):
        """Read exactly size bytes, or return None if the client is gone."""
        data = bytearray()
        while len(data) < size:
            part = self.connection.recv(size - len(data))
            if not part:
                return None
            data += part
        return bytes(data)

    def send(self, *payload: int, data: bytes = b""):
        message = bytes(payload) + data
        self.connection.sendall(struct.pack("<H", len(message)) + message)

    def handle(self, message: bytes):
        if len(message) < 2 or message[0] != 0:
            self.send(0xFF, message[-1])
            return
        command, payload = message[1], message[2:]

        if command == FIRMWARE_VERSION:
            major, minor, patch = VERSION
            self.send(0, command, major, minor, len(BUILD), data=BUILD + bytes([patch]))
        elif command == READ_IDENT:
            self.send(0, command, PROTO_MINOR, TARGET_THIRD_PARTY, 1, data=struct.pack(
                "<HHHB", PANEL_IC_7_COLOR_800X480, WIDTH, HEIGHT, COLOR_SCHEME_SEVEN_COLOR
            ) + bytes(7))  # no extensions, no board name
        elif command == CONFIG_READ:
            self.send_config()
        elif command in (CONFIG_WRITE, CONFIG_CHUNK):
            self.send(0xFF, command, 0x02, 0x00)  # read-only
        elif command == WRITE_START:
            self.start_upload(payload)
        elif command == WRITE_DATA:
            self.add_data(payload)
        elif command == WRITE_END:
            self.finish_upload()
        else:
            self.send(0xFF, command)

    def send_config(self):
        config = build_config()
        chunk, offset = 0, 0
        while offset < len(config):
            header = struct.pack("<H", chunk)
            if chunk == 0:
                header += struct.pack("<H", len(config))
            data = config[offset:offset + 98 - len(header)]
            self.send(0, CONFIG_READ, data=header + data)
            offset += len(data)
            chunk += 1

    def start_upload(self, payload: bytes):
        if payload:  # compressed or malformed
            self.frame = None
            self.send(0xFF, WRITE_START)
            return
        self.frame = bytearray()
        self.send(0, WRITE_START)

    def add_data(self, payload: bytes):
        if self.frame is None or not payload:
            self.frame = None
            self.send(0xFF, WRITE_DATA)
            return
        # Bytes beyond the frame size are dropped
        self.frame += payload[:FRAME_SIZE - len(self.frame)]
        self.send(0, WRITE_DATA)

    def finish_upload(self):
        frame, self.frame = self.frame, None
        if frame is None or len(frame) < FRAME_SIZE:
            self.send(0xFF, WRITE_END)
            return
        self.send(0, WRITE_END)
        try:
            self.draw(bytes(frame))
        except Exception as e:
            log(f"drawing failed: {e!r}")
            self.send(0, REFRESH_FAILED)
        else:
            self.send(0, REFRESH_DONE)


def serve(server: socket.socket, draw):
    """Accept clients forever, one at a time. Further clients are refused."""
    busy = threading.Lock()

    def run_session(connection, address):
        try:
            with connection:
                Session(connection, draw).run()
        except OSError as e:  # includes the idle timeout
            log(f"connection with {address[0]} ended: {e!r}")
        except Exception as e:
            log(f"error while serving {address[0]}: {e!r}")
        finally:
            busy.release()

    while True:
        try:
            connection, address = server.accept()
        except OSError as e:
            log(f"accept failed: {e!r}")
            time.sleep(1)
            continue
        if not busy.acquire(blocking=False):
            connection.close()
            continue
        threading.Thread(target=run_session, args=(connection, address), daemon=True).start()


def get_bluetooth_address():
    """
    OpenDisplay identifies a display by its Bluetooth address, also over WiFi.
    Returns None when it isn't known (yet), for example early during boot.
    """
    address = os.getenv("OPENDISPLAY_MAC")
    if not address:
        try:
            output = subprocess.run(["bluetoothctl", "list"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        match = re.search(r"Controller ((?:[0-9A-F]{2}:){5}[0-9A-F]{2})", output, re.IGNORECASE)
        address = match.group(1) if match else None
    return address.lower() if address else None


def get_ip_address() -> str:
    """The address of the interface that has the default route."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))  # UDP: nothing is sent
        return s.getsockname()[0]


def announce():
    """Announce the display over mDNS, and refresh that regularly."""
    from zeroconf import IPVersion, ServiceInfo, Zeroconf

    service_type = "_opendisplay._tcp.local."
    zeroconf = None
    sequence = 0
    while True:
        try:
            mac = get_bluetooth_address()
            if mac is None:
                raise RuntimeError("no Bluetooth address found, set OPENDISPLAY_MAC in .env")
            name = "OD" + mac.replace(":", "")[-6:].upper()
            info = ServiceInfo(
                service_type,
                f"{name}.{service_type}",
                addresses=[socket.inet_aton(get_ip_address())],
                port=PORT,
                properties={
                    "mac": mac,
                    "tls": "0",
                    "fw": f"{VERSION[0]}.{VERSION[1]}",
                    "cm": "04",
                    # Not part of OpenDisplay. Clients only notice an
                    # announcement that differs from the previous one.
                    "seq": str(sequence),
                },
                server=f"{name.lower()}.local.",
            )
            if zeroconf is None:
                new_zeroconf = Zeroconf(ip_version=IPVersion.V4Only)
                try:
                    new_zeroconf.register_service(info)
                except Exception:
                    new_zeroconf.close()
                    raise
                zeroconf = new_zeroconf
                log(f"announced as {name} ({mac})")
            else:
                zeroconf.update_service(info)
            sequence += 1
            delay = ANNOUNCE_INTERVAL
        except Exception as e:
            log(f"mDNS announcement failed, retrying: {e!r}")
            delay = 15
        time.sleep(delay)


def start_opendisplay_receiver():
    """Start the receiver in the background. Never raises: the web app goes first."""
    try:
        server = socket.create_server(("0.0.0.0", PORT))
        threading.Thread(target=serve, args=(server, display_opendisplay_frame_on_inky), daemon=True).start()
        threading.Thread(target=announce, daemon=True).start()
        log(f"listening on port {PORT}")
    except Exception as e:
        log(f"receiver not started: {e!r}")
