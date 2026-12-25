#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import time
import json
import socket
import struct
import signal
import base64
import urllib.request
import urllib.parse
import subprocess
import threading
import random
import socketio
from urllib.parse import urlparse

# 사용자 정의 config
import config as cfg
from config import ca_id, to_id

AP_INFO = {
    1: {'ap_id':1, 'bssid': 'ec:5a:31:99:ee:99'},
    2: {'ap_id':2, 'bssid': 'ec:5a:31:a1:4a:a9'},
    3: {'ap_id':3, 'bssid': '84:e8:cb:37:75:59'}, # previous nict demo (yrp)
    # 1: {'ap_id':1, 'bssid': '96:5a:31:5d:62:92'},
    # 1: {'ap_id':1, 'bssid': '20:23:51:55:0f:77'},  # home IP,previous nict demo (yrp)
    # 2: {'ap_id':2, 'bssid': 'ec:5a:31:a1:4a:a9'}, # previous nict demo (yrp)
    # 3: {'ap_id':3, 'bssid': '84:e8:cb:37:75:59'}, # previous nict demo (yrp)
    # 1: {'ap_id':1, 'bssid': '84:E8:CB:83:86:A2'},  #  ap 0
    # 2: {'ap_id':2, 'bssid': '84:E8:CB:3A:C5:62'},  #  ap 1
    # 3: {'ap_id':3, 'bssid': 'F0:F8:4A:D2:DC:E2'},  #  ap 1
}

TO_IP_LIST = [
    # previous nict demo (yrp)
    {"to_id": 2, "to_ip": "10.100.30.21"},
    {"to_id": 3, "to_ip": "10.100.30.22"},
    {"to_id": 4, "to_ip": "10.100.30.23"},
    {"to_id": 5, "to_ip": "10.100.30.24"},
    {"to_id": 6, "to_ip": "10.100.30.25"},
    {"to_id": 7, "to_ip": "10.100.30.26"},
    {"to_id": 8, "to_ip": "10.100.30.27"},
    {"to_id": 9, "to_ip": "10.100.30.28"},
    # {"to_id": 10, "to_ip": "10.100.30.21"}
]

# 설정 상수
SERVER_URL = "http://10.100.30.241:6789"  # JGN (NeuroRAT Server)
# SERVER_URL = "https://877fe9913d2c.ngrok.app" # JGN (NeuroRAT Server)
WEBNAV_URL = "http://127.0.0.1:8081"      # local webnav web server (per-Pi UI)
STATUS_PERIOD_S = 3.0                      # compact telemetry push to central dashboard
USE_INTERFACE_ETH = getattr(cfg, "eth_iface", "eth0")
# robot-own Wi-Fi (WiFi2). MentorPi image: wlan0. Native Ubuntu image: the PCIe/USB
# adapter keeps its predictable name (e.g. wlp1s0) -> set `wlan_iface` in config.py
USE_INTERFACE_WLAN = getattr(cfg, "wlan_iface", "wlan0")


def _detect_camera_device(preferred="/dev/video2"):
    """H.264-capable V4L2 node for the TO stream. MentorPi image: /dev/video2.
    Native image (one USB camera): the first /dev/videoN that lists an H264
    format (v4l2-ctl). config.py `camera_device` overrides."""
    forced = getattr(cfg, "camera_device", None)
    if forced:
        return forced
    if os.path.exists(preferred):
        return preferred
    for n in range(0, 10):
        dev = f"/dev/video{n}"
        if not os.path.exists(dev):
            continue
        try:
            out = subprocess.run(["v4l2-ctl", "-d", dev, "--list-formats"],
                                 capture_output=True, text=True, timeout=5).stdout
        except Exception:
            continue
        if "H264" in out:
            return dev
    return preferred


CAMERA_DEVICE = _detect_camera_device()
CAMERA_WIDTH = 1280
CAMERA_HEIGHT = 720
CAMERA_FPS = 30
CAMERA_PORT = 5000
CAMERA_TO_STREAM = True     # H.264 (/dev/video2) -> TO:5000 for the TO-side GStreamer screen
UDP_PORT = 6001
UDP_BITRATE_MBPS = 10.0
# Constant TOTAL uplink load: camera (H.264, varies with scene brightness) + udpgen
# are kept at TOTAL_TARGET_MBPS by re-tuning udpgen every second to fill what the
# camera is not using. The dashboard "Mbps" sets this total when TRAFFIC_MODE="total".
TOTAL_TARGET_MBPS = 25.0
TRAFFIC_MODE = "total"          # "total" (camera+udp = target) | "udp" (udpgen fixed rate)
# by NICT_01: eth0 (MQoS tunnel) and wlan0 (Wi-Fi AP2) use different TO IP tables.
TO_IP_LIST_ETH = [
    {"to_id": 2, "to_ip": "192.168.25.17"},
    {"to_id": 3, "to_ip": "192.168.25.18"},
    {"to_id": 4, "to_ip": "192.168.25.19"},
    {"to_id": 5, "to_ip": "192.168.25.20"},
    {"to_id": 6, "to_ip": "192.168.25.21"},
    {"to_id": 7, "to_ip": "192.168.25.22"},
    {"to_id": 8, "to_ip": "192.168.25.23"},
    {"to_id": 9, "to_ip": "192.168.25.24"},
]
TARGET_TO_IP_WIFI = next((item['to_ip'] for item in TO_IP_LIST if item['to_id'] == to_id), None)
TARGET_TO_IP_ETH = next((item['to_ip'] for item in TO_IP_LIST_ETH if item['to_id'] == to_id), None)
TARGET_TO_IP = TARGET_TO_IP_ETH  # by NICT_01: initial uplink is eth0


def select_to_destination(iface):
    """by NICT_01: select destination for eth0 or wlan0 and remove old host route."""
    global TARGET_TO_IP
    destination = TARGET_TO_IP_WIFI if iface == USE_INTERFACE_WLAN else TARGET_TO_IP_ETH
    if not destination:
        raise ValueError(f"TO IP not configured for to_id={to_id}, iface={iface}")
    if TARGET_TO_IP != destination:
        old_destination = TARGET_TO_IP
        if old_destination:
            sh(["sudo", "ip", "route", "del", f"{old_destination}/32"], check=False)
        TARGET_TO_IP = destination
        # by NICT_01: prevent mixing iptables counter values from two destinations.
        video_meter.update({"mbps": 0.0, "bytes": None, "t": None, "ok": False})
        print(f"[TO] destination changed: {old_destination} -> {destination} ({iface})")
    return destination

# 인터페이스별 GW 오버라이드
GW_OVERRIDE = {
    USE_INTERFACE_WLAN: "10.100.61.141",   # WiFi2 (robot's own Wi-Fi) gateway
    # eth0: "" = use the eth0 default gateway (CA terminal LAN, e.g. 192.168.31.1);
    # the fleet image keeps its historical value via the default below
    USE_INTERFACE_ETH: getattr(cfg, "eth_gw", "192.168.11.1"),
}
print(f"[init] CA{ca_id} TO{to_id} -> {TARGET_TO_IP}  eth={USE_INTERFACE_ETH} wlan={USE_INTERFACE_WLAN} camera={CAMERA_DEVICE}")

robot_id = ca_id
scan_lock = threading.Lock()
last_handover_time = 0
rssi_history = {}
MOVING_AVG_N = 4

# 전역 객체
camera = None
udpgen = None

# ----------- Utils --------------
def sh(cmd: list, check=True, capture=False):
    """작은 헬퍼: 쉘 커맨드 실행"""
    try:
        if capture:
            out = subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT)
            return out.strip()
        else:
            subprocess.run(cmd, check=check, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return ""
    except subprocess.CalledProcessError as e:
        print(f"[sh] error: {' '.join(cmd)}\n{e.output if hasattr(e, 'output') else e}")
        if check:
            raise
        return ""

def get_ip_from_interface(iface):
    result = subprocess.getoutput(f"ip addr show dev {iface}")
    for line in result.splitlines():
        if "inet " in line:
            return line.strip().split()[1].split("/")[0]
    return "0.0.0.0"

def host_from_url(url: str) -> str:
    try:
        return urlparse(url).hostname or ""
    except Exception:
        return ""

def resolve_host_to_ip(host: str) -> str:
    # host가 이미 IP면 그대로 반환
    try:
        socket.inet_aton(host)
        return host
    except OSError:
        pass
    # DNS → IPv4
    try:
        return socket.gethostbyname(host)
    except Exception:
        return host

def get_gw_for_iface(iface: str) -> str:
    """
    해당 인터페이스의 default gateway(IP) 조회.
    """
    out = subprocess.getoutput("ip -4 route show default")
    for line in out.splitlines():
        # 예: "default via 10.100.30.1 dev eth0 proto dhcp ..."
        if f" dev {iface} " in f" {line} " or line.strip().endswith(f" dev {iface}"):
            parts = line.split()
            if "via" in parts:
                return parts[parts.index("via")+1]
    return ""  # 게이트웨이 없으면 빈 문자열

def route_replace_host(dest_ip: str, iface: str):
    """
    목적지 단일 IP를 지정 NIC로 라우트 강제.
    - iface에 대한 GW 오버라이드가 있으면 그걸 via로 사용
    - 없으면 해당 iface의 default gateway를 탐색
    - 둘 다 없으면 on-link 전송(scope link)
    """
    if not dest_ip or not iface:
        return

    # ① 오버라이드 우선
    gw = GW_OVERRIDE.get(iface, "")

    # ② 오버라이드 없으면 시스템 라우팅 테이블에서 GW 추출
    if not gw:
        gw = get_gw_for_iface(iface)

    if gw:
        cmd = ["sudo", "ip", "route", "replace", f"{dest_ip}/32", "via", gw, "dev", iface]
    else:
        cmd = ["sudo", "ip", "route", "replace", f"{dest_ip}/32", "dev", iface, "scope", "link"]

    sh(cmd, check=False)
    got = sh(["ip", "route", "get", dest_ip], check=False, capture=True)
    if got:
        print(f"[ROUTE] {dest_ip} -> {got}")

# ----------- Camera Streamer ----------------------
class CameraStreamer:
    def __init__(self):
        self.proc = None
        self.lock = threading.Lock()
        self.enabled = True           # dashboard traffic control (camera on/off)
        self.iface = None             # last start() args, for resume()
        self.bind_ip = None

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def resume(self):
        if self.iface and self.bind_ip:
            self.start(self.iface, self.bind_ip)

    def start(self, iface, bind_ip):
        self.iface, self.bind_ip = iface, bind_ip
        self.stop()
        if not self.enabled:
            print("[Camera] disabled by dashboard, not launching")
            return
        # 스트림 목적지 IP를 지정 인터페이스로 강제 라우팅
        route_replace_host(TARGET_TO_IP, iface)

        cmd = [
            "gst-launch-1.0",
            "v4l2src", f"device={CAMERA_DEVICE}", "!",
            f"video/x-h264,width={CAMERA_WIDTH},height={CAMERA_HEIGHT},framerate={CAMERA_FPS}/1",
            "!",
            "h264parse", "!",
            "rtph264pay", "config-interval=1", "pt=96", "!",
            "udpsink", f"host={TARGET_TO_IP}", f"port={CAMERA_PORT}",
                       f"bind-address={bind_ip}", "sync=false"
        ]
        print(f"[Camera] launching: {' '.join(cmd)}")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.proc = None

# ----------- Video byte meter + constant-total controller ----------------
video_meter = {"mbps": 0.0, "ts": 0.0, "bytes": None, "t": None, "ok": False}
_TOTAL = {"target": TOTAL_TARGET_MBPS, "mode": TRAFFIC_MODE, "udp_set": None, "total_mbps": 0.0}


def _video_rule_args():
    return ["OUTPUT", "-p", "udp", "-d", TARGET_TO_IP, "--dport", str(CAMERA_PORT), "-j", "ACCEPT"]


def _video_bytes():
    """Bytes the camera stream sent to TO:CAMERA_PORT, from an iptables counter
    (no extra hop, no sudo password: robots have passwordless sudo)."""
    chk = subprocess.run(["sudo", "-n", "iptables", "-w", "-C"] + _video_rule_args(),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if chk.returncode != 0:
        subprocess.run(["sudo", "-n", "iptables", "-w", "-I"] + _video_rule_args()[:1] + ["1"] + _video_rule_args()[1:],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    out = subprocess.run(["sudo", "-n", "iptables", "-w", "-L", "OUTPUT", "-v", "-x", "-n"],
                         capture_output=True, text=True, timeout=5).stdout
    for line in out.splitlines():
        if f"dpt:{CAMERA_PORT}" in line and TARGET_TO_IP in line and "udp" in line:
            parts = line.split()
            return int(parts[1])
    return None


def video_meter_loop():
    """1 s: video Mbps (EWMA 3 s); then in total mode set udpgen = target - video."""
    global video_meter
    alpha = 1.0 / 3.0
    while True:
        try:
            b = _video_bytes(); t = time.time()
            if b is not None and video_meter["bytes"] is not None and t > video_meter["t"]:
                inst = max(0.0, (b - video_meter["bytes"]) * 8.0 / (t - video_meter["t"]) / 1e6)
                video_meter["mbps"] = video_meter["mbps"] + alpha * (inst - video_meter["mbps"])
                video_meter["ok"] = True
            if b is not None:
                video_meter["bytes"], video_meter["t"], video_meter["ts"] = b, t, int(t)
            # actual udpgen rate over the last second (payload bytes -> +Ethernet/IP/UDP headers, 42 B, as the TO NIC counts them)
            if udpgen is not None:
                sb = udpgen.sent_bytes
                if _TOTAL.get("sb_last") is not None and t > _TOTAL.get("sb_t", 0):
                    actual = (sb - _TOTAL["sb_last"]) * (1 + 42.0 / udpgen.packet_size) * 8.0 / (t - _TOTAL["sb_t"]) / 1e6
                    _TOTAL["udp_actual"] = _TOTAL.get("udp_actual", actual) * 0.5 + actual * 0.5
                    # closed loop: nudge the calibration so actual -> nominal (bounded, slow)
                    if udpgen.enabled and udpgen.mbps > 0.5 and _TOTAL["udp_actual"] > 0.1:
                        udpgen.calib = max(0.5, min(2.5, udpgen.calib * (udpgen.mbps / _TOTAL["udp_actual"]) ** 0.3))
                        udpgen.set_rate(udpgen.mbps, quiet=True)
                _TOTAL["sb_last"], _TOTAL["sb_t"] = sb, t
            if _TOTAL["mode"] == "total" and udpgen is not None and udpgen.enabled:
                want = max(0.2, min(100.0, _TOTAL["target"] - (video_meter["mbps"] if video_meter["ok"] else 0.0)))
                if _TOTAL["udp_set"] is None or abs(want - _TOTAL["udp_set"]) > 0.15:
                    udpgen.set_rate(want, quiet=True); _TOTAL["udp_set"] = want
            _TOTAL["total_mbps"] = round((video_meter["mbps"] if video_meter["ok"] else 0.0)
                                         + (_TOTAL.get("udp_actual", udpgen.mbps) if udpgen and udpgen.enabled else 0.0), 2)
        except Exception as e:
            print(f"[Total] meter error: {e}")
        time.sleep(1.0)


# ----------- UDP Generator ------------------------
class UDPGenerator(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.running = True
        self.iface = USE_INTERFACE_ETH
        self.packet_size = 1200
        self.mbps = UDP_BITRATE_MBPS
        self.calib = 1.0              # >1 shortens the sleep: compensates sleep()/loop overhead
        self.interval = (self.packet_size * 8) / (UDP_BITRATE_MBPS * 1e6)
        self.sent_bytes = 0           # for the closed-loop rate check (video_meter_loop)
        self.enabled = True           # dashboard traffic control (udp on/off)
        self.lock = threading.Lock()
        self.sock = None  # 소켓 멤버 유지

    def set_rate(self, mbps, quiet=False):
        """Change the generated bitrate (Mbps) on the fly; clamped 0.1..100."""
        mbps = max(0.1, min(100.0, float(mbps)))
        with self.lock:
            self.mbps = mbps
            self.interval = (self.packet_size * 8) / (mbps * 1e6) / self.calib
        if not quiet:
            print(f"[UDP] rate -> {mbps:.2f} Mbps (interval {self.interval*1000:.3f} ms)")
        return mbps

    def update(self, iface):
        with self.lock:
            self.iface = iface
            if self.sock:
                try:
                    self.sock.close()
                except:
                    pass
                self.sock = None

    def run(self):
        while self.running:
            try:
                if not self.enabled:
                    time.sleep(0.2)
                    continue
                with self.lock:
                    if self.sock is None:
                        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                        # never block forever on a stalled link (wlan0 hiccup): a send
                        # that waits > 1 s raises and the socket is re-bound
                        self.sock.settimeout(1.0)
                        # SO_BINDTODEVICE: 해당 NIC로 강제 송신 (linux에서 번호 25)
                        self.sock.setsockopt(socket.SOL_SOCKET, 25, bytes(f"{self.iface}\0", "utf-8"))
                        ip = get_ip_from_interface(self.iface)
                        if ip == "0.0.0.0":
                            print(f"[UDP] No IP for {self.iface}")
                            time.sleep(1)
                            continue
                        self.sock.bind((ip, 0))
                        print(f"[UDP] New socket bound to {self.iface} ({ip})")

                    dst = (TARGET_TO_IP, UDP_PORT)

                timestamp = time.time()
                ts_bytes = struct.pack('!d', timestamp)
                payload = ts_bytes + os.urandom(self.packet_size - 8)
                # send loop
                self.sock.sendto(payload, dst)
                self.sent_bytes += len(payload)
                time.sleep(self.interval)
            except Exception as e:
                # e.g. ENETUNREACH after the wlan0 host-route vanished (NM
                # re-activation drops manual routes) or EBADF after update():
                # drop the socket so the next iteration re-binds on the
                # interface the current uplink path wants.
                print(f"[UDP] Error: {e} -> re-bind")
                with self.lock:
                    try:
                        if self.sock:
                            self.sock.close()
                    except Exception:
                        pass
                    self.sock = None
                time.sleep(1)

    def stop(self):
        self.running = False
        if self.sock:
            self.sock.close()
            self.sock = None

# ----------- WiFi Functions -----------------------
def get_current_bssid():
    try:
        output = subprocess.check_output(["sudo", "wpa_cli", "status"], text=True)
        for line in output.splitlines():
            if line.startswith("bssid="):
                return line.split("=", 1)[1].strip().lower()
    except subprocess.CalledProcessError:
        pass
    return None

def get_ap_id_from_bssid(bssid):
    for ap in AP_INFO.values():
        if ap['bssid'].lower() == bssid.lower():
            return ap['ap_id']
    return None

def get_rssi_map_from_scan_results():
    global rssi_history
    try:
        output = subprocess.check_output(["sudo", "wpa_cli", "scan_results"], text=True)
    except subprocess.CalledProcessError:
        return {}

    rssi_map = {}
    for line in output.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 3:
            bssid, signal = parts[0], parts[2]
            try:
                rssi_val = float(signal)
                history = rssi_history.setdefault(bssid, [])
                history.append(rssi_val)
                if len(history) > MOVING_AVG_N:
                    history.pop(0)
                avg = sum(history) / len(history)
                rssi_map[bssid.lower()] = avg
            except:
                continue
    return rssi_map

def handover_ap(target_bssid):
    global last_handover_time, camera, udpgen
    try:
        print(f"[HO] Trying roam → {target_bssid}")
        subprocess.run(["sudo", "wpa_cli", "roam", target_bssid], check=True)
        subprocess.run(["sudo", "wpa_cli", "set_network", "0", "bssid", target_bssid], check=True)
        subprocess.run(["sudo", "wpa_cli", "set_network", "0", "bgscan", ""], check=True)

        # ✅ 연결 확인 루프
        success = False
        for _ in range(10):  # 최대 10초 대기
            cur_bssid = get_current_bssid()
            if cur_bssid and cur_bssid.lower() == target_bssid.lower():
                success = True
                break
            time.sleep(1)

        if not success:
            print(f"❌ Handover to {target_bssid} failed (timeout)")
            return

        print(f"✅ Handover completed to {target_bssid}")
        last_handover_time = time.time()

        # ✅ IP 확인 대기 (DHCP 환경이면 더 길게 필요)
        new_ip = None
        for _ in range(10):
            new_ip = get_ip_from_interface(USE_INTERFACE_WLAN)
            if new_ip and new_ip != "0.0.0.0":
                break
            time.sleep(1)

        if not new_ip:
            print(f"⚠️ Got BSSID {target_bssid}, but no IP on wlan0 yet")
            return

        print(f"[HO] Camera bind_ip={new_ip}, UDP iface={USE_INTERFACE_WLAN}")

        # by NICT_01: Wi-Fi AP2 uses the original 10.100.30.x destination table.
        select_to_destination(USE_INTERFACE_WLAN)
        # 라우트 및 경로 전환
        route_replace_host(TARGET_TO_IP, USE_INTERFACE_WLAN)
        if camera: camera.start(iface=USE_INTERFACE_WLAN, bind_ip=new_ip)
        udpgen.update(iface=USE_INTERFACE_WLAN)

    except Exception as e:
        print(f"[HO] Error during handover: {e}")

# ----------- Socket.IO ----------------------------
# 내장 재연결은 끔: 중복/폭주 방지 (우리가 watchdog으로 제어)
sio = socketio.Client(
    reconnection=False
)

# 재연결 제어 플래그/락
_reconnect_lock = threading.Lock()
_is_connecting = False
_backoff_base = 2      # seconds
_backoff_max = 30      # seconds

def reconnect_socket():
    """
    안전한 단발성 재연결 시도 (지수백오프는 watchdog 쪽에서 관리)
    """
    global _is_connecting
    with _reconnect_lock:
        if _is_connecting or sio.connected:
            return
        _is_connecting = True
    try:
        # 단발로 1회 트라이 (실패하면 watchdog이 다음 backoff 주기 때 다시 호출)
        print("[Reconnect] trying to connect...")
        # sio.connect(SERVER_URL, auth={'robot_id': str(robot_id)})
        sio.connect(SERVER_URL, transports=["websocket"], auth={'type': 'robot', 'id': str(robot_id)})
        print("✅ Connected to server")
    except Exception as e:
        print(f"[Reconnect] failed: {e}")
    finally:
        _is_connecting = False

def socketio_reconnect_watchdog():
    """
    연결 끊긴 상태에서만 지수백오프로 재연결 시도.
    연결에 성공하면 backoff 초기화.
    """
    backoff = _backoff_base
    while True:
        if not sio.connected:
            reconnect_socket()
            # 연결되었는지 확인 후 백오프
            if not sio.connected:
                sleep_s = min(backoff, _backoff_max) + random.uniform(0, 1.0)
                print(f"[Watchdog] still disconnected, sleep {sleep_s:.1f}s")
                time.sleep(sleep_s)
                backoff = min(backoff * 2, _backoff_max)
            else:
                backoff = _backoff_base  # 성공 시 초기화
        else:
            time.sleep(3)

# Keepalive: 서버 idle timeout 회피
def keepalive_ping_loop():
    while True:
        try:
            if sio.connected:
                sio.emit("robot_keepalive", {"robot_id": str(robot_id), "ts": int(time.time())})
        except Exception as e:
            print(f"[Keepalive] error: {e}")
        time.sleep(20)

# @sio.event
# def connect():
#     print('✅ Connected to server')

@sio.event
def connect():
    print('✅ Connected to server')
    time.sleep(1)  # 서버 핸드셰이크 대기
    try:
        sio.emit("robot_keepalive", {"robot_id": str(robot_id), "ts": int(time.time())})
        print("[Init] Sent initial keepalive")
    except Exception as e:
        print(f"[Init] keepalive emit failed: {e}")

@sio.event
def disconnect():
    print('❌ Disconnected from server')

@sio.event
def reboot(data):
    # 안전: robot_id 필터링
    if isinstance(data, dict) and data.get('robot_id') == str(robot_id):
        print(f"[CMD] 🔁 Reboot command received for robot_id={robot_id}")
        try:
            subprocess.run(["sudo", "reboot"])
        except Exception as e:
            print(f"[CMD] ⚠️ Failed to reboot: {e}")

@sio.event
def command(data):
    """
    data 예시:
    {
      "robot_id": "7",
      "handover": 2  # 0이면 유선복귀, 1/2/3이면 AP_INFO의 BSSID
    }
    """
    try:
        if not isinstance(data, dict):
            print(f"[CMD] invalid payload type: {type(data)}")
            return
        if data.get('robot_id') != str(robot_id):
            return

        # 핸드오버 명령
        handover = data.get('handover')
        if handover is None:
            print("[CMD] no 'handover' field")
            return

        try:
            handover_id = int(handover)
        except Exception:
            print(f"[CMD] invalid handover value: {handover}")
            return

        if handover_id == 0:
            # 유선으로 복귀
            print(f"[{robot_id}] Handover ID is 0 → Use eth0, no Wi-Fi handover")
            iface = USE_INTERFACE_ETH
            local_ip = get_ip_from_interface(iface)
            # by NICT_01: eth0 uses MQoS tunneling destination addresses.
            select_to_destination(iface)
            # 스트림 목적지 라우트 eth0으로 강제
            route_replace_host(TARGET_TO_IP, iface)
            if camera: camera.start(iface=iface, bind_ip=local_ip)
            udpgen.update(iface=iface)
            return

        # Wi-Fi로 핸드오버
        target_bssid = AP_INFO.get(handover_id, {}).get('bssid', '').lower()
        if not target_bssid:
            print(f"[CMD] unknown handover id: {handover_id}")
            return

        print(f"[{robot_id}] Received handover request to BSSID: {target_bssid}")

        if scan_lock.acquire(timeout=5):
            try:
                print(f"[{robot_id}] Starting handover_ap() ...")
                handover_ap(target_bssid)
            finally:
                scan_lock.release()
        else:
            print(f"[{robot_id}] ⚠️ Scan loop busy, forcing handover anyway")
            # 락 못 잡아도 handover는 강제로 실행
            handover_ap(target_bssid)

    except Exception as e:
        print(f"[CMD] handler error: {e}")

# ===========================================================================
# Central dashboard bridge
# ---------------------------------------------------------------------------
# The rich robot state (pose/battery/maps/mission/camera) lives in the local
# webnav web server (:8081), not in this process. We poll a COMPACT summary
# and push it over the existing socket.io link (~every 3s), answer snapshot
# requests with a single JPEG (no streaming), forward nav commands to webnav,
# and run code-update+restart on demand. All server->robot events are filtered
# by robot_id, matching the existing reboot/command handlers.
# ===========================================================================
REPO_DIR = os.path.dirname(os.path.abspath(__file__))


def _webnav_get_json(path, timeout=3.0):
    with urllib.request.urlopen(WEBNAV_URL + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _webnav_get_bytes(path, timeout=5.0):
    with urllib.request.urlopen(WEBNAV_URL + path, timeout=timeout) as r:
        return r.read()


def _webnav_post(path, payload, timeout=8.0):
    body = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(WEBNAV_URL + path, data=body,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        try:
            return json.loads(r.read().decode("utf-8"))
        except Exception:
            return {"ok": True}


def _webnav_delete(path, timeout=8.0):
    req = urllib.request.Request(WEBNAV_URL + path, method="DELETE")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        try:
            return json.loads(r.read().decode("utf-8"))
        except Exception:
            return {"ok": True}


def _compact_status():
    """Trim webnav /api/state to a small payload for the dashboard."""
    s = _webnav_get_json("/api/state")
    st = s.get("state", {}) or {}
    sen = s.get("sensing", {}) or {}
    mis = s.get("mission", {}) or {}
    rep = (s.get("recorder", {}) or {}).get("replay", {}) or {}
    return {
        "robot_id": str(robot_id),
        "ts": int(time.time()),
        "pose": {"x": st.get("x"), "y": st.get("y"), "yaw": st.get("yaw")},
        "battery": st.get("battery"),
        "net": {"ap_id": sen.get("connected_ap_id"), "bssid": sen.get("connected_bssid")},
        "current_map": s.get("current_map"),
        "default_map": s.get("default_map"),
        "maps": s.get("maps", []),
        "mission": {"running": mis.get("running"), "message": mis.get("message"),
                    "index": mis.get("index")},
        "replay": {"running": rep.get("running"), "name": rep.get("name"),
                   "lap": rep.get("lap")},
        "camera": s.get("camera"),
        "traffic": _traffic_state(),
        "rssi": wifi_rssi,
        "uplink": uplink_path,
    }


def _traffic_state():
    return {
        "camera": bool(camera and camera.enabled),
        "camera_running": bool(camera and camera.running()),
        "udp": bool(udpgen and udpgen.enabled),
        "mbps": round(_TOTAL["target"], 2) if _TOTAL["mode"] == "total" else (round(udpgen.mbps, 2) if udpgen else None),
        "mode": _TOTAL["mode"],
        "udp_mbps": round(_TOTAL.get("udp_actual", udpgen.mbps), 2) if udpgen else None,
        "udp_calib": round(udpgen.calib, 3) if udpgen else None,
        "video_mbps": round(video_meter["mbps"], 2) if video_meter["ok"] else None,
        "total_mbps": _TOTAL["total_mbps"],
    }


@sio.event
def traffic_control(data):
    """Dashboard: start/stop the camera stream and the UDP generator, set Mbps.
    {robot_id, camera: on|off, udp: on|off, mbps: <number>} (all optional)."""
    if not isinstance(data, dict) or str(data.get("robot_id")) != str(robot_id):
        return
    ok, detail = True, []
    try:
        if data.get("camera") in ("on", "off"):
            want = data["camera"] == "on"
            if camera is None:
                ok = False; detail.append("camera streamer not available")
            else:
                camera.enabled = want
                if want:
                    camera.resume()
                else:
                    camera.stop()
                detail.append(f"camera {'on' if want else 'off'}")
        if data.get("udp") in ("on", "off"):
            want = data["udp"] == "on"
            udpgen.enabled = want
            detail.append(f"udp {'on' if want else 'off'}")
        if data.get("mode") in ("total", "udp"):
            _TOTAL["mode"] = data["mode"]; _TOTAL["udp_set"] = None
            detail.append(f"mode {data['mode']}")
        if data.get("mbps") is not None:
            if _TOTAL["mode"] == "total":
                _TOTAL["target"] = max(0.5, min(100.0, float(data["mbps"]))); _TOTAL["udp_set"] = None
                detail.append(f"total target {_TOTAL['target']:.2f} Mbps (camera+udp)")
            else:
                detail.append(f"udp {udpgen.set_rate(data['mbps']):.2f} Mbps")
    except Exception as e:
        ok = False; detail.append(str(e))
    print(f"[Traffic] {data} -> {ok} {detail}")
    sio.emit("traffic_ack", {"robot_id": str(robot_id), "ok": ok,
                             "detail": ", ".join(detail), **_traffic_state()})


def status_forward_loop():
    """Push a compact status to the central dashboard every STATUS_PERIOD_S."""
    while True:
        try:
            if sio.connected:
                sio.emit("robot_status", _compact_status())
        except Exception as e:
            print(f"[Status] forward error: {e}")
        time.sleep(STATUS_PERIOD_S)


@sio.event
def snapshot_request(data):
    """Server asks for a single photo -> grab one JPEG from webnav, send base64."""
    if not isinstance(data, dict) or str(data.get("robot_id")) != str(robot_id):
        return
    try:
        jpg = _webnav_get_bytes("/camera/snapshot")
        sio.emit("robot_snapshot", {
            "robot_id": str(robot_id), "ts": int(time.time()),
            "jpg_b64": base64.b64encode(jpg).decode("ascii"),
        })
        print(f"[Snapshot] sent ({len(jpg)} bytes)")
    except Exception as e:
        print(f"[Snapshot] failed: {e}")


# nav action -> (webnav path, payload builder)
_NAV_ROUTES = {
    "load_map":      lambda d: ("/api/map",           {"name": d.get("name")}),
    "goto":          lambda d: ("/api/goto",          {k: d[k] for k in ("x", "y", "yaw", "name") if k in d}),
    "set_pose":      lambda d: ("/api/set_pose",      {"x": d.get("x", 0.0), "y": d.get("y", 0.0), "yaw": d.get("yaw", 0.0)}),
    "mission_start": lambda d: ("/api/mission/start", {**({"route": d["route"]} if d.get("route") else {}), "loop": bool(d.get("loop", False))}),
    "mission_stop":  lambda d: ("/api/mission/stop",  {}),
    "replay_start":  lambda d: ("/api/replay/start",  {"name": d.get("name"), "loop": d.get("loop", True)}),
    "replay_stop":   lambda d: ("/api/replay/stop",   {}),
    "stop":          lambda d: ("/api/stop",          {}),
    "add_waypoint":  lambda d: ("/api/waypoints",     {k: d[k] for k in ("name", "x", "y") if k in d}),
    "save_route":    lambda d: ("/api/route",         {"route": d.get("route", [])}),
}


_seq_stop = threading.Event()


def _exec_sequence(steps):
    """Run a teleop choreography: a list of {linear, angular, duration} steps,
    republishing drive every 0.3s (cmd_vel timeout) then stopping."""
    _seq_stop.clear()
    try:
        for s in steps:
            if _seq_stop.is_set():
                break
            lin = float(s.get("linear", 0.0))
            ang = float(s.get("angular", 0.0))
            dur = float(s.get("duration", 0.0))
            t_end = time.time() + dur
            while time.time() < t_end and not _seq_stop.is_set():
                try:
                    _webnav_post("/api/drive", {"linear": lin, "angular": ang})
                except Exception:
                    pass
                time.sleep(0.3)
    finally:
        try:
            _webnav_post("/api/stop", {})
        except Exception:
            pass


@sio.event
def run_sequence(data):
    """Dashboard demo: execute a timed teleop sequence (robot_id-filtered)."""
    if not isinstance(data, dict) or str(data.get("robot_id")) != str(robot_id):
        return
    steps = data.get("steps") or []
    print(f"[Seq] run_sequence: {len(steps)} steps")
    threading.Thread(target=_exec_sequence, args=(steps,), daemon=True).start()


@sio.event
def stop_sequence(data):
    if isinstance(data, dict) and str(data.get("robot_id")) not in (str(robot_id), "None"):
        return
    _seq_stop.set()
    print("[Seq] stop_sequence")


@sio.event
def nav_command(data):
    """Forward a nav action from the dashboard to the local webnav server."""
    if not isinstance(data, dict) or str(data.get("robot_id")) != str(robot_id):
        return
    action = data.get("action")
    if action == "stop":
        _seq_stop.set()          # also halt any running choreography
    ok, detail = True, None
    # delete uses HTTP DELETE, handled separately from the POST route table
    if action == "del_waypoint":
        try:
            res = _webnav_delete("/api/waypoints/" + urllib.parse.quote(str(data.get("name", ""))))
            ok, detail = bool(res.get("ok", True)), res.get("error")
        except Exception as e:
            ok, detail = False, str(e)
        print(f"[Nav] del_waypoint ok={ok}")
        try:
            sio.emit("nav_ack", {"robot_id": str(robot_id), "action": action, "ok": ok, "detail": detail})
        except Exception:
            pass
        return
    route = _NAV_ROUTES.get(action)
    if not route:
        print(f"[Nav] unknown action: {action}")
        return
    path, payload = route(data)
    try:
        res = _webnav_post(path, payload)
        ok = bool(res.get("ok", True))
        detail = res.get("error") or res.get("detail")
    except Exception as e:
        ok, detail = False, str(e)
    print(f"[Nav] {action} -> {path} ok={ok}")
    try:
        sio.emit("nav_ack", {"robot_id": str(robot_id), "action": action,
                             "ok": ok, "detail": detail})
    except Exception:
        pass


_GET_ROUTES = {
    "waypoints": "/api/waypoints",
    "route":     "/api/route",
}


@sio.event
def get_request(data):
    """Dashboard nav-config asks for robot data (waypoints/route); reply with robot_data."""
    if not isinstance(data, dict) or str(data.get("robot_id")) != str(robot_id):
        return
    what = data.get("what")
    path = _GET_ROUTES.get(what)
    if not path:
        return
    try:
        payload = _webnav_get_json(path)
    except Exception as e:
        payload = {"error": str(e)}
    try:
        sio.emit("robot_data", {"robot_id": str(robot_id), "what": what, "data": payload})
    except Exception:
        pass


# ===========================================================================
# 3-way uplink switching (fast handover): L5G / WiFi1 (module, via eth0) vs
# WiFi2 (robot's own wlan0). L5G/WiFi1 are switched module-side by OCACDB NW-IF;
# the robot only needs to route its data via eth0 for those. WiFi2 routes data
# via wlan0 (robot's own Wi-Fi kept associated to a fixed AP for fast switching).
# The server drives this over OUR socket.io link (not OCACDB) with `set_uplink`.
# ===========================================================================
ROBOT_WIFI_SSID = "wifi_ap"              # WiFi2 = 2.4 GHz radio (ch 1) for the 2.4 GHz experiment (2026-09-29); 5 GHz twin: wifi_ap_5G
WIFI1_BSSID = "84:E8:CB:83:86:A2"        # module Wi-Fi AP (OCACDB NW-IF type 3)
ROBOT_WIFI_BSSID = "84:E8:CB:3A:C5:62"   # robot's own Wi-Fi target (WiFi2, 2.4 GHz ch 1); 5 GHz twin is 84:E8:CB:3A:C5:69
ROBOT_WIFI_GW = "10.100.61.141"          # WiFi2 gateway
ROBOT_WIFI_DNS = "8.8.8.8"
# password is passed by the server per-command; fallback to env (never in git)
ROBOT_WIFI_PASSWORD = os.environ.get("CA_WIFI2_PASS", "")
# static IP per robot: 10.100.61.23<robot_id>  (CA4->.234, CA5->.235, ...)
ROBOT_WIFI_IP = f"10.100.61.23{robot_id}"
_wlan_ready = {"connected": False, "bssid": None}


def ensure_wlan_connected(ssid, bssid, password=None):
    """Bring wlan0 up and keep it associated to (ssid,bssid) via nmcli with a
    STATIC ip (10.100.61.23<robot_id>), so a later switch to WiFi2 is just a
    route change (no re-association/DHCP delay). never-default so wlan0 does NOT
    steal the module (eth0) default route. Idempotent."""
    try:
        cur = get_ip_from_interface(USE_INTERFACE_WLAN)
        if _wlan_ready["connected"] and cur == ROBOT_WIFI_IP:
            return True
        pw = password or ROBOT_WIFI_PASSWORD
        con = "ca_wifi2"
        subprocess.run(["sudo", "nmcli", "connection", "delete", con],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        add = ["sudo", "nmcli", "connection", "add", "type", "wifi",
               "con-name", con, "ifname", USE_INTERFACE_WLAN,
               "ssid", ssid,
               "802-11-wireless.bssid", bssid,
               "connection.autoconnect", "yes",
               "ipv4.method", "manual",
               "ipv4.addresses", f"{ROBOT_WIFI_IP}/24",
               "ipv4.gateway", ROBOT_WIFI_GW,
               "ipv4.dns", ROBOT_WIFI_DNS,
               "ipv4.never-default", "yes",       # don't hijack default route
               "wifi-sec.key-mgmt", "wpa-psk",
               "wifi-sec.psk", pw]
        subprocess.run(add, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["sudo", "nmcli", "connection", "up", con],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        ip = None
        for _ in range(12):
            ip = get_ip_from_interface(USE_INTERFACE_WLAN)
            if ip and ip != "0.0.0.0":
                break
            time.sleep(1)
        ok = (ip == ROBOT_WIFI_IP)
        _wlan_ready.update({"connected": ok, "bssid": bssid if ok else None})
        print(f"[Uplink] wlan0 assoc {bssid} static {ROBOT_WIFI_IP} -> ip={ip} ok={ok}")
        return ok
    except Exception as e:
        print(f"[Uplink] ensure_wlan_connected error: {e}")
        return False


uplink_path = "l5g"            # last applied path: l5g | wifi1 | wifi2
UPLINK_GUARD_S = 5.0
UPLINK_WIFI2_GRACE_S = 30.0    # wlan0 down this long while on wifi2 -> fall back to eth0


def _wlan0_route_ok():
    got = sh(["ip", "route", "get", TARGET_TO_IP], check=False, capture=True) or ""
    return f"dev {USE_INTERFACE_WLAN}" in got and get_ip_from_interface(USE_INTERFACE_WLAN) == ROBOT_WIFI_IP


def uplink_guard_loop():
    """While on wifi2: re-add the wlan0 host route if NetworkManager dropped it
    (it does on re-activation) and re-associate if needed; after
    UPLINK_WIFI2_GRACE_S without a usable wlan0, fall back to eth0 and tell
    the server (uplink_ack ok=False) so its state follows reality."""
    global uplink_path
    lost_since = None
    while True:
        time.sleep(UPLINK_GUARD_S)
        try:
            if uplink_path != "wifi2" or globals().get("uplink_iface") != USE_INTERFACE_WLAN:
                lost_since = None
                continue
            if _wlan0_route_ok():
                lost_since = None
                continue
            if get_ip_from_interface(USE_INTERFACE_WLAN) == ROBOT_WIFI_IP:
                print("[Uplink] wifi2: wlan0 up but host-route missing -> re-adding")
                route_replace_host(TARGET_TO_IP, USE_INTERFACE_WLAN)
                udpgen.update(iface=USE_INTERFACE_WLAN)
                continue
            lost_since = lost_since or time.time()
            print(f"[Uplink] wifi2: wlan0 not usable for {int(time.time() - lost_since)}s")
            if time.time() - lost_since < UPLINK_WIFI2_GRACE_S:
                try:
                    ensure_wlan_connected(ROBOT_WIFI_SSID, ROBOT_WIFI_BSSID, ROBOT_WIFI_PASSWORD)
                except Exception as e:
                    print(f"[Uplink] re-associate failed: {e}")
                continue
            print("[Uplink] wifi2 lost -> falling back to eth0 (module path)")
            # by NICT_01: restore MQoS tunnel destination on fallback.
            select_to_destination(USE_INTERFACE_ETH)
            route_replace_host(TARGET_TO_IP, USE_INTERFACE_ETH)
            udpgen.update(iface=USE_INTERFACE_ETH)
            if camera:
                camera.start(iface=USE_INTERFACE_ETH, bind_ip=get_ip_from_interface(USE_INTERFACE_ETH))
            uplink_path = "l5g"
            lost_since = None
            sio.emit("uplink_ack", {"robot_id": str(robot_id), "path": "wifi2", "ok": False,
                                    "detail": "wifi2 lost -> fallback to module path (l5g/wifi1)",
                                    "fallback": "l5g"})
        except Exception as e:
            print(f"[Uplink] guard error: {e}")


@sio.event
def set_uplink(data):
    """Switch the robot's data uplink path (robot_id-filtered).
    payload: {robot_id, path: 'l5g'|'wifi1'|'wifi2', mode?, ssid?, bssid?, password?}
      mode 'hybrid' (default): l5g/wifi1 -> eth0 (module; OCACDB); wifi2 -> wlan0 (robot's own Wi-Fi)
      mode 'nwif_all'        : l5g/wifi1/wifi2 ALL -> eth0; the CA terminal selects the network via NW-IF"""
    if not isinstance(data, dict) or str(data.get("robot_id")) != str(robot_id):
        return
    path = data.get("path")
    mode = data.get("mode", "hybrid")
    try:
        if path == "wifi2" and mode != "nwif_all":
            ssid = data.get("ssid", ROBOT_WIFI_SSID)
            bssid = data.get("bssid", ROBOT_WIFI_BSSID)
            if not ensure_wlan_connected(ssid, bssid, data.get("password")):
                sio.emit("uplink_ack", {"robot_id": str(robot_id), "path": path,
                                        "ok": False, "detail": "wlan0 not connected"})
                return
            iface = USE_INTERFACE_WLAN
        elif path in ("l5g", "wifi1") or (path == "wifi2" and mode == "nwif_all"):
            # module path (eth0): in nwif_all the CA terminal selects WiFi2 too,
            # so the robot just routes over eth0. drop the wlan0 host-route so
            # data falls back to the default route (eth0 -> module).
            iface = USE_INTERFACE_ETH
            # by NICT_01: remove Wi-Fi route and switch to MQoS tunnel destination.
            select_to_destination(iface)
            sh(["sudo", "ip", "route", "del", f"{TARGET_TO_IP}/32"], check=False)
        else:
            print(f"[Uplink] unknown path: {path}")
            return
        # by NICT_01: Wi-Fi AP2 (wlan0) -> original table; eth0 -> MQoS tunnel table.
        select_to_destination(iface)
        ip = get_ip_from_interface(iface)
        if iface == USE_INTERFACE_WLAN:
            route_replace_host(TARGET_TO_IP, iface)
        # by NICT_01: restart GStreamer to apply changed destination (UDP reads TARGET_TO_IP each loop).
        if camera:
            camera.start(iface=iface, bind_ip=ip)
        try:
            udpgen.update(iface=iface)
        except Exception:
            pass
        got = sh(["ip", "route", "get", TARGET_TO_IP], check=False, capture=True)
        print(f"[Uplink] path={path} mode={mode} -> data via {iface} (ip={ip}) route={got}")
        globals()["uplink_path"] = path
        globals()["uplink_iface"] = iface
        sio.emit("uplink_ack", {"robot_id": str(robot_id), "path": path, "mode": mode,
                                "iface": iface, "ip": ip, "ok": True})
    except Exception as e:
        print(f"[Uplink] set_uplink error: {e}")
        sio.emit("uplink_ack", {"robot_id": str(robot_id), "path": path,
                                "ok": False, "detail": str(e)})


@sio.event
def prime_wifi2(data):
    """Pre-associate wlan0 to the robot's Wi-Fi (WiFi2) WITHOUT switching the
    data path, so a later set_uplink('wifi2') is instant. robot_id-filtered."""
    if not isinstance(data, dict) or str(data.get("robot_id")) != str(robot_id):
        return
    ok = ensure_wlan_connected(data.get("ssid", ROBOT_WIFI_SSID),
                               data.get("bssid", ROBOT_WIFI_BSSID),
                               data.get("password"))
    sio.emit("uplink_ack", {"robot_id": str(robot_id), "path": "prime_wifi2", "ok": ok})


@sio.event
def update_restart(data):
    """Pull latest code and restart the whole stack (detached, survives kill)."""
    if not isinstance(data, dict) or str(data.get("robot_id")) != str(robot_id):
        return
    script = os.path.join(REPO_DIR, "automation", "update_restart.sh")
    print(f"[CMD] update+restart requested -> {script}")
    try:
        log = open("/tmp/update_restart.log", "ab")
        subprocess.Popen(["/bin/bash", script], stdout=log, stderr=log,
                         start_new_session=True)   # detach so it outlives us
    except Exception as e:
        print(f"[CMD] update_restart failed to launch: {e}")


# ----------- Sensing & Scan -----------------------
def sensing_loop():
    while True:
        try:
            cur_bssid = get_current_bssid()
            cur_ap_id = get_ap_id_from_bssid(cur_bssid) if cur_bssid else None
            rssi_map = get_rssi_map_from_scan_results()

            connections = [
                {
                    "gateway_id": gw_id,
                    "mac_address": AP_INFO[gw_id]['bssid'],
                    "connected": str(gw_id == cur_ap_id).lower(),
                    "rssi": rssi_map.get(AP_INFO[gw_id]['bssid'].lower(), -100),
                }
                for gw_id in AP_INFO.keys()
            ]

            sensing_data = {
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                "data": {
                    "robot_id": robot_id,
                    "connections": connections
                }
            }
            # 디버그 출력
            print(json.dumps(sensing_data, indent=4))

            if sio.connected:
                sio.emit("robot_ss_data", sensing_data)
            else:
                print("[Sensing] Socket.IO not connected. Skipping emit.")
        except Exception as e:
            print(f"[Sensing] error: {e}")
        time.sleep(10.0)

def scan_loop():
    while True:
        try:
            if time.time() - last_handover_time < 3:
                time.sleep(1)
                continue
            if scan_lock.acquire(blocking=False):
                try:
                    subprocess.run(["sudo", "wpa_cli", "scan"],
                                   check=True,
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
                except Exception:
                    pass
                finally:
                    scan_lock.release()
            time.sleep(10.0)
        except Exception as e:
            print(f"[Scan] error: {e}")
            time.sleep(2)

# ---- Wi-Fi RSSI of the two candidate APs (WiFi1 / WiFi2) for the server's
# RSSI / NeuroRAT decisions. Read from NetworkManager's scan cache (no rescan,
# no sudo) so the data path is never pulled off-channel. dBm ~= signal%/2 - 100.
WIFI_RSSI_PERIOD_S = 10.0
wifi_rssi = {"wifi1": None, "wifi2": None, "assoc": None, "ts": 0}


def _read_wifi_rssi_iw():
    """Real dBm of both APs from the kernel scan cache (iw scan dump = no new
    scan). nmcli's SIGNAL % saturates at 100 (= anything better than -50 dBm)
    and compresses the rest, which made WiFi1 read a flat -50 on every robot."""
    out = subprocess.run(["sudo", "-n", "iw", "dev", USE_INTERFACE_WLAN, "scan", "dump"],
                         capture_output=True, text=True, timeout=8).stdout
    want = {ROBOT_WIFI_BSSID.lower(): "wifi2", WIFI1_BSSID.lower(): "wifi1"}
    res = {}
    bss = None
    for line in out.splitlines():
        t = line.strip()
        if t.startswith("BSS "):
            bss = t.split()[1].split("(")[0].lower()
        elif t.startswith("signal:") and bss in want:
            try:
                res[want[bss]] = round(float(t.split()[1]), 1)
            except ValueError:
                pass
    return res


def _read_wifi_rssi():
    out = subprocess.run(["nmcli", "-t", "-f", "BSSID,SIGNAL,ACTIVE", "dev", "wifi", "list",
                          "--rescan", "no"], capture_output=True, text=True, timeout=8).stdout
    want = {ROBOT_WIFI_BSSID.lower(): "wifi2", WIFI1_BSSID.lower(): "wifi1"}
    res = {"wifi1": None, "wifi2": None, "assoc": None, "ts": int(time.time()), "src": "nm"}
    for line in out.splitlines():
        # nmcli escapes ':' in the BSSID as '\:'
        parts = line.replace("\\:", "|").split(":")
        if len(parts) < 3:
            continue
        bssid = parts[0].replace("|", ":").lower()
        key = want.get(bssid)
        if not key:
            continue
        try:
            pct = int(parts[1])
        except ValueError:
            continue
        res[key] = round(pct / 2.0 - 100.0, 1)
        if parts[2].strip().lower() == "yes":
            res["assoc"] = key
    # keep the nmcli-derived numbers (the GNN was trained on them) and report the
    # real dBm on top when the kernel scan cache has both APs
    res["nm"] = {"wifi1": res["wifi1"], "wifi2": res["wifi2"]}
    try:
        iw = _read_wifi_rssi_iw()
        for k in ("wifi1", "wifi2"):
            if iw.get(k) is not None:
                res[k] = iw[k]
        if iw:
            res["src"] = "iw"
    except Exception as e:
        res["iw_error"] = str(e)[:60]
    return res


def wifi_rssi_loop():
    global wifi_rssi
    while True:
        try:
            wifi_rssi = _read_wifi_rssi()
        except Exception as e:
            print(f"[RSSI] read failed: {e}")
        time.sleep(WIFI_RSSI_PERIOD_S)


def camera_keepalive_loop():
    """Relaunch the camera stream if it died while enabled (device busy at
    startup, USB hiccup, ...). Checks every 5 s."""
    while True:
        time.sleep(5)
        try:
            if camera and camera.enabled and camera.iface and not camera.running():
                print("[Camera] stream not running -> relaunch")
                camera.resume()
        except Exception as e:
            print(f"[Camera] keepalive error: {e}")


# ----------- MAIN ----------------------------
def main():
    global camera, udpgen
    # 4) 최초 연결 (실패 시 watchdog이 책임짐)
    reconnect_socket()

    camera = CameraStreamer() if CAMERA_TO_STREAM else None
    udpgen = UDPGenerator()

    # 1) Socket.IO 서버 IP는 항상 eth0로 라우팅 고정
    server_host = host_from_url(SERVER_URL)
    server_ip = resolve_host_to_ip(server_host) if server_host else ""
    if server_ip:
        route_replace_host(server_ip, USE_INTERFACE_ETH)

    # 2) 초기 스트림은 eth0 사용
    default_iface = USE_INTERFACE_ETH
    default_ip = get_ip_from_interface(default_iface)
    # by NICT_01: initial eth0 stream uses MQoS tunnel destination.
    route_replace_host(TARGET_TO_IP, default_iface)
    if camera:
        camera.start(iface=default_iface, bind_ip=default_ip)
    udpgen.start()

    # 3) 백그라운드 스레드 시작
    threading.Thread(target=socketio_reconnect_watchdog, daemon=True).start()
    threading.Thread(target=keepalive_ping_loop, daemon=True).start()
    threading.Thread(target=sensing_loop, daemon=True).start()
    threading.Thread(target=scan_loop, daemon=True).start()
    threading.Thread(target=status_forward_loop, daemon=True).start()  # central dashboard
    threading.Thread(target=camera_keepalive_loop, daemon=True).start()
    threading.Thread(target=wifi_rssi_loop, daemon=True).start()
    threading.Thread(target=uplink_guard_loop, daemon=True).start()
    threading.Thread(target=video_meter_loop, daemon=True).start()

    # stop the camera child on SIGTERM/SIGINT: a restart of this process must
    # not leave an orphan gst-launch holding /dev/video2 (the new instance
    # would then fail with "device busy" and the TO screen goes dark)
    def _on_term(signum, frame):
        try:
            if camera:
                camera.stop()
        finally:
            os._exit(0)
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    # 5) 메인 루프 유지
    while True:
        time.sleep(10)

if __name__ == "__main__":
    signal.signal(signal.SIGINT, lambda s, f: sys.exit(0))
    # (SIGTERM handled by _on_term above: stops the camera child, then exits)
    main()