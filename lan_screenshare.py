"""LAN Screen Share (Windows 11)

功能：
- 同一 WiFi / 局域网内，A 端共享屏幕，B 端观看。
- 4 位共享码 + 局域网自动发现（UDP 广播）。
- 共享端提供悬浮控制窗：暂停/继续、停止。
- 观看端支持窗口/全屏切换。

注意：
- 这是“屏幕画面直播”，不包含音频，也不支持远程控制鼠标键盘。
- 默认不做加密，仅建议用于可信局域网 & 获得对方同意的场景。
"""

from __future__ import annotations

import json
import os
import random
import socket
import struct
import sys
import threading
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Dict, Optional, Tuple, List

import numpy as np
import mss
from PIL import Image

from PyQt6.QtCore import Qt, QObject, pyqtSignal, QTimer, QSize, QSettings, QPoint, QEvent
from PyQt6.QtGui import QImage, QKeySequence, QPixmap, QAction, QGuiApplication, QIcon, QColor, QPainter, QFont
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpacerItem,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
    QComboBox,
    QSpinBox,
    QCheckBox,
    QFormLayout,
    QGroupBox,
    QStyle,
)


# ----------------------------- 配置 -----------------------------

@dataclass(frozen=True)
class NetConfig:
    discovery_port: int = 50000       # UDP 自动发现端口
    tcp_port: int = 50001             # TCP 屏幕流端口（可被占用时自动递增）
    fps: int = 12                     # 目标帧率
    max_width: int = 1280             # 发送端最大宽度（会等比缩小）
    jpeg_quality: int = 70            # JPEG 质量 1-95
    share_ttl_sec: float = 3.5        # 多久未收到 announce 视为离线
    presence_interval: float = 1.0    # 广播间隔


CFG = NetConfig()

# ----------------------------- UI 样式 & 画质档位 -----------------------------

APP_QSS = r"""
QMainWindow { background: #F6F7FB; }
QDialog { background: #F6F7FB; }
QFrame#Card { background: white; border: 1px solid #E6E8EF; border-radius: 16px; }
QLabel#H1 { font-size: 22px; font-weight: 700; color: #111827; }
QLabel#Hint { color: #6B7280; }
QPushButton#PrimaryBtn {
    background: #2563EB; color: white; border: none; border-radius: 14px;
    padding: 14px 18px; font-size: 16px; font-weight: 700;
}
QPushButton#PrimaryBtn:hover { background: #1D4ED8; }
QPushButton#GhostBtn {
    background: #EEF2FF; color: #1E40AF; border: none; border-radius: 14px;
    padding: 14px 18px; font-size: 16px; font-weight: 700;
}
QPushButton#GhostBtn:hover { background: #E0E7FF; }
QLineEdit, QComboBox, QSpinBox {
    background: white; border: 1px solid #D1D5DB; border-radius: 10px;
    padding: 8px 10px; font-size: 13px;
}
QListWidget {
    background: white; border: 1px solid #D1D5DB; border-radius: 12px;
}
QPushButton { padding: 8px 12px; border-radius: 10px; }
"""

STREAM_PROFILES = {
    "流畅": {"fps": 30, "max_width": 960,  "jpeg_quality": 60},
    "平衡": {"fps": 30, "max_width": 1280, "jpeg_quality": 70},
    "清晰": {"fps": 30, "max_width": 1920, "jpeg_quality": 80},
    "超清": {"fps": 30, "max_width": 2560, "jpeg_quality": 85},
}


# ----------------------------- QMessageBox：统一“OK”等按钮风格 -----------------------------

def _polish_widget(w: QWidget) -> None:
    """让 Qt 重新应用样式（对象名后设也能生效）。"""
    try:
        st = w.style()
        st.unpolish(w)
        st.polish(w)
        w.update()
    except Exception:
        pass


def show_styled_msgbox(
    parent: Optional[QWidget],
    icon: QMessageBox.Icon,
    title: str,
    text: str,
    buttons: QMessageBox.StandardButton = QMessageBox.StandardButton.Ok,
    default: Optional[QMessageBox.StandardButton] = QMessageBox.StandardButton.Ok,
) -> QMessageBox.StandardButton:
    """统一 QMessageBox 按钮风格：主操作=PrimaryBtn，次操作=GhostBtn。"""
    m = QMessageBox(parent)
    m.setIcon(icon)
    m.setWindowTitle(title)
    m.setText(text)
    m.setStandardButtons(buttons)
    if default is not None:
        try:
            m.setDefaultButton(default)
        except Exception:
            pass

    primary_set = {
        QMessageBox.StandardButton.Ok,
        QMessageBox.StandardButton.Yes,
        QMessageBox.StandardButton.Save,
        QMessageBox.StandardButton.Open,
        QMessageBox.StandardButton.Apply,
    }
    ghost_set = {
        QMessageBox.StandardButton.Cancel,
        QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.Close,
        QMessageBox.StandardButton.Discard,
        QMessageBox.StandardButton.Ignore,
        QMessageBox.StandardButton.Abort,
        QMessageBox.StandardButton.Retry,
    }

    # 先给所有按钮一个基础风格，避免“没命中映射”的按钮突兀
    for b in m.buttons():
        b.setObjectName("GhostBtn")
        _polish_widget(b)

    for sb in primary_set:
        b = m.button(sb)
        if b is not None:
            b.setObjectName("PrimaryBtn")
            _polish_widget(b)

    for sb in ghost_set:
        b = m.button(sb)
        if b is not None:
            b.setObjectName("GhostBtn")
            _polish_widget(b)

    return QMessageBox.StandardButton(m.exec())


def msg_info(parent: Optional[QWidget], title: str, text: str) -> QMessageBox.StandardButton:
    return show_styled_msgbox(parent, QMessageBox.Icon.Information, title, text, QMessageBox.StandardButton.Ok)


def msg_warn(parent: Optional[QWidget], title: str, text: str) -> QMessageBox.StandardButton:
    return show_styled_msgbox(parent, QMessageBox.Icon.Warning, title, text, QMessageBox.StandardButton.Ok)


def msg_critical(parent: Optional[QWidget], title: str, text: str) -> QMessageBox.StandardButton:
    return show_styled_msgbox(parent, QMessageBox.Icon.Critical, title, text, QMessageBox.StandardButton.Ok)

def clamp_int(v: int, lo: int, hi: int) -> int:
    try:
        v = int(v)
    except Exception:
        v = lo
    return max(lo, min(hi, v))

class ClientPref:
    __slots__ = ("fps", "max_width", "jpeg_quality")
    def __init__(self, fps: int, max_width: int, jpeg_quality: int):
        self.fps = int(fps)
        self.max_width = int(max_width)
        self.jpeg_quality = int(jpeg_quality)

    def as_dict(self) -> dict:
        return {"fps": self.fps, "max_width": self.max_width, "jpeg_quality": self.jpeg_quality}




# ----------------------------- 工具函数 -----------------------------

def get_local_ip() -> str:
    """尽量靠谱地拿到局域网 IP。"""
    # 方法 1：UDP connect 到公网地址不会真正发包，但能选出默认出口网卡
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass

    # 方法 2：hostname
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass

    # 兜底
    return "127.0.0.1"


def now_ms() -> int:
    return int(time.time() * 1000)


def recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    """精确读取 n 字节；连接断开返回 None。"""
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except socket.timeout:
            continue
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def pack_json(payload: dict) -> bytes:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(raw) > 65535:
        raise ValueError("JSON payload too large")
    return struct.pack("!H", len(raw)) + raw


def recv_json(sock: socket.socket) -> Optional[dict]:
    hdr = recv_exact(sock, 2)
    if hdr is None:
        return None
    (ln,) = struct.unpack("!H", hdr)
    raw = recv_exact(sock, ln)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


# ----------------------------- 自动发现/房间（UDP） -----------------------------

class DiscoveryService(QObject):
    shares_changed = pyqtSignal(dict)   # code -> info
    peers_changed = pyqtSignal(dict)    # peer_id -> info

    def __init__(self, user_name: Optional[str] = None, cfg: NetConfig = CFG):
        if not user_name:
            try:
                import getpass
                user_name = getpass.getuser() or socket.gethostname()
            except Exception:
                user_name = socket.gethostname()
        super().__init__()
        self.cfg = cfg
        self.user_name = user_name
        self.peer_id = f"{random.randint(100000, 999999)}-{now_ms()}"
        self.ip = get_local_ip()

        self._running = threading.Event()
        self._running.set()

        self._lock = threading.Lock()
        self._shares: Dict[str, dict] = {}
        self._peers: Dict[str, dict] = {}

        # 共享信息（由共享端设置）
        self._share_info: Optional[dict] = None

        self._rx_thread = threading.Thread(target=self._rx_loop, daemon=True)
        self._tx_thread = threading.Thread(target=self._tx_loop, daemon=True)
        self._gc_thread = threading.Thread(target=self._gc_loop, daemon=True)

        self._rx_thread.start()
        self._tx_thread.start()
        self._gc_thread.start()

    def start(self):

        """兼容旧调用：DiscoveryService 在构造时已启动线程。"""

        return


    def stop(self):
        self._running.clear()

    def set_share(self, code: Optional[str], port: Optional[int]):
        with self._lock:
            if code and port:
                self._share_info = {
                    "type": "share_announce",
                    "peer_id": self.peer_id,
                    "name": self.user_name,
                    "ip": self.ip,
                    "port": int(port),
                    "code": str(code),
                    "ts": now_ms(),
                }
            else:
                self._share_info = None

    def snapshot_shares(self) -> Dict[str, dict]:
        with self._lock:
            return dict(self._shares)

    def _udp_socket(self) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("", self.cfg.discovery_port))
        except OSError:
            # 端口被占用时，仍然可以用 recvfrom 不绑定；不过这里直接 bind 失败就换策略
            # Windows 上不 bind 就无法 recv，这里兜底绑定到随机端口只做发送
            s.bind(("", 0))
        return s

    def _tx_loop(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        while self._running.is_set():
            try:
                # presence
                msg = {
                    "type": "presence",
                    "peer_id": self.peer_id,
                    "name": self.user_name,
                    "ip": self.ip,
                    "ts": now_ms(),
                }
                raw = json.dumps(msg, ensure_ascii=False).encode("utf-8")
                s.sendto(raw, ("255.255.255.255", self.cfg.discovery_port))

                # share announce
                with self._lock:
                    info = dict(self._share_info) if self._share_info else None
                if info:
                    info["ts"] = now_ms()
                    raw2 = json.dumps(info, ensure_ascii=False).encode("utf-8")
                    s.sendto(raw2, ("255.255.255.255", self.cfg.discovery_port))
            except Exception:
                pass

            time.sleep(self.cfg.presence_interval)

        try:
            s.close()
        except Exception:
            pass

    def _rx_loop(self):
        s = self._udp_socket()
        s.settimeout(0.5)

        while self._running.is_set():
            try:
                data, addr = s.recvfrom(65535)
            except socket.timeout:
                continue
            except Exception:
                continue

            try:
                msg = json.loads(data.decode("utf-8"))
            except Exception:
                continue

            mtype = msg.get("type")
            if not mtype:
                continue

            # 忽略自己
            if msg.get("peer_id") == self.peer_id:
                continue

            changed_shares = False
            changed_peers = False

            with self._lock:
                if mtype == "presence":
                    pid = str(msg.get("peer_id", ""))
                    if pid:
                        self._peers[pid] = {
                            "peer_id": pid,
                            "name": msg.get("name", "Unknown"),
                            "ip": msg.get("ip", addr[0]),
                            "last_seen": time.time(),
                        }
                        changed_peers = True
                elif mtype == "share_announce":
                    code = str(msg.get("code", ""))
                    if code:
                        self._shares[code] = {
                            "code": code,
                            "peer_id": msg.get("peer_id", ""),
                            "name": msg.get("name", "Unknown"),
                            "ip": msg.get("ip", addr[0]),
                            "port": int(msg.get("port", CFG.tcp_port)),
                            "last_seen": time.time(),
                        }
                        changed_shares = True

            if changed_peers:
                self.peers_changed.emit(self.snapshot_peers())
            if changed_shares:
                self.shares_changed.emit(self.snapshot_shares())

        try:
            s.close()
        except Exception:
            pass

    def snapshot_peers(self) -> Dict[str, dict]:
        with self._lock:
            return dict(self._peers)

    def _gc_loop(self):
        while self._running.is_set():
            time.sleep(0.8)
            changed_shares = False
            changed_peers = False
            now = time.time()

            with self._lock:
                # shares
                dead_codes = [
                    c for c, v in self._shares.items()
                    if now - v.get("last_seen", 0) > self.cfg.share_ttl_sec
                ]
                for c in dead_codes:
                    self._shares.pop(c, None)
                    changed_shares = True

                # peers
                dead_peers = [
                    p for p, v in self._peers.items()
                    if now - v.get("last_seen", 0) > max(6.0, self.cfg.share_ttl_sec * 2)
                ]
                for p in dead_peers:
                    self._peers.pop(p, None)
                    changed_peers = True

            if changed_peers:
                self.peers_changed.emit(self.snapshot_peers())
            if changed_shares:
                self.shares_changed.emit(self.snapshot_shares())


# ----------------------------- 共享端：屏幕采集 & TCP 发送 -----------------------------

class ScreenShareServer(QObject):
    started = pyqtSignal(str, str, int)     # code, ip, port
    stopped = pyqtSignal()
    client_count = pyqtSignal(int)
    error = pyqtSignal(str)

    def __init__(self, code: str, monitor_index: int = 1, cfg: NetConfig = CFG, cap_profile: dict | None = None):
        super().__init__()
        self.cfg = cfg
        self.code = str(code)
        self.monitor_index = int(monitor_index)
        self.ip = get_local_ip()

        # 共享端上限（观看端请求不会超过这个上限）
        cap_profile = cap_profile or {"fps": cfg.fps, "max_width": cfg.max_width, "jpeg_quality": cfg.jpeg_quality}
        self.cap_pref = ClientPref(
            clamp_int(cap_profile.get("fps", cfg.fps), 5, 30),
            clamp_int(cap_profile.get("max_width", cfg.max_width), 640, 3840),
            clamp_int(cap_profile.get("jpeg_quality", cfg.jpeg_quality), 40, 90),
        )

        self._running = threading.Event()
        self._paused = threading.Event()
        self._running.set()
        self._paused.clear()

        self._clients_lock = threading.Lock()
        self._clients: List[socket.socket] = []
        self._client_prefs: Dict[socket.socket, ClientPref] = {}
        self._client_last_send: Dict[socket.socket, float] = {}

        self._srv_sock: Optional[socket.socket] = None
        self.port = self._bind_port(cfg.tcp_port)

        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._capture_thread = threading.Thread(target=self._capture_loop, daemon=True)

    def _bind_port(self, base: int) -> int:
        for p in range(base, base + 20):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("", p))
                s.listen(5)
                s.settimeout(0.5)
                self._srv_sock = s
                return p
            except OSError:
                continue
        raise RuntimeError("无法绑定 TCP 端口，请检查是否有占用")

    def start(self):
        self._accept_thread.start()
        self._capture_thread.start()
        self.started.emit(self.code, self.ip, self.port)

    def pause(self, on: bool):
        if on:
            self._paused.set()
        else:
            self._paused.clear()

    def stop(self):
        self._running.clear()
        self._paused.clear()

        try:
            if self._srv_sock:
                self._srv_sock.close()
        except Exception:
            pass

        with self._clients_lock:
            for c in self._clients:
                self._client_prefs.pop(c, None)
                self._client_last_send.pop(c, None)
                try:
                    c.close()
                except Exception:
                    pass
            self._clients.clear()
        self.client_count.emit(0)
        self.stopped.emit()

    def _accept_loop(self):
        assert self._srv_sock is not None
        while self._running.is_set():
            try:
                conn, addr = self._srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            conn.settimeout(1.0)
            ok = False
            try:
                hello = recv_json(conn)
                if not hello:
                    conn.close()
                    continue
                if str(hello.get("code", "")) != self.code:
                    conn.sendall(pack_json({"ok": False, "msg": "共享码错误"}))
                    conn.close()
                    continue
                ok = True
                req = hello.get("pref") or {}
                req_pref = ClientPref(
                    clamp_int(req.get("fps", self.cfg.fps), 5, 30),
                    clamp_int(req.get("max_width", self.cfg.max_width), 640, 3840),
                    clamp_int(req.get("jpeg_quality", self.cfg.jpeg_quality), 40, 90),
                )
                applied = ClientPref(
                    min(req_pref.fps, self.cap_pref.fps),
                    min(req_pref.max_width, self.cap_pref.max_width),
                    min(req_pref.jpeg_quality, self.cap_pref.jpeg_quality),
                )
                conn.sendall(pack_json({
                    "ok": True,
                    "msg": "connected",
                    "applied": applied.as_dict(),
                    "cap": self.cap_pref.as_dict(),
                }))
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass

            if ok:
                # TCP 低延迟
                try:
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except Exception:
                    pass
                with self._clients_lock:
                    self._clients.append(conn)
                    try:
                        ap = locals().get("applied")
                        if ap is None:
                            ap = ClientPref(self.cfg.fps, self.cfg.max_width, self.cfg.jpeg_quality)
                        self._client_prefs[conn] = ap
                        self._client_last_send[conn] = 0.0
                    except Exception:
                        pass
                    self.client_count.emit(len(self._clients))

        # 退出
        try:
            if self._srv_sock:
                self._srv_sock.close()
        except Exception:
            pass

    def _capture_loop(self):
        sct = mss.mss()
        mon_idx = self.monitor_index
        if mon_idx >= len(sct.monitors):
            mon_idx = 1
        monitor = sct.monitors[mon_idx]

        last_capture = 0.0

        while self._running.is_set():
            with self._clients_lock:
                clients = list(self._clients)
                if not clients:
                    time.sleep(0.15)
                    continue
                prefs = {c: self._client_prefs.get(c, ClientPref(self.cfg.fps, self.cfg.max_width, self.cfg.jpeg_quality)) for c in clients}
                last_send = dict(self._client_last_send)

            if self._paused.is_set():
                time.sleep(0.05)
                continue

            base_fps = max(5, min(30, max(p.fps for p in prefs.values())))
            cap_interval = 1.0 / base_fps

            t0 = time.time()
            if t0 - last_capture < cap_interval:
                time.sleep(max(0.0, cap_interval - (t0 - last_capture)))
                continue
            last_capture = time.time()

            try:
                shot = sct.grab(monitor)
                frame = np.array(shot)  # BGRA
                rgb = frame[:, :, :3][:, :, ::-1]
                base_img = Image.fromarray(rgb, mode="RGB")

                base_w = min(self.cap_pref.max_width, max(p.max_width for p in prefs.values()))
                if base_img.width > base_w:
                    ratio = base_w / base_img.width
                    base_img = base_img.resize((base_w, int(base_img.height * ratio)), Image.BILINEAR)

                resized_cache: dict[int, Image.Image] = {base_img.width: base_img}
                encoded_cache: dict[tuple[int, int], bytes] = {}

                dead: list[socket.socket] = []

                for c in clients:
                    pref = prefs.get(c) or ClientPref(self.cfg.fps, self.cfg.max_width, self.cfg.jpeg_quality)
                    interval = 1.0 / max(1, pref.fps)
                    if t0 - last_send.get(c, 0.0) < interval:
                        continue

                    target_w = min(pref.max_width, base_img.width)
                    if target_w not in resized_cache:
                        if base_img.width > target_w:
                            ratio = target_w / base_img.width
                            resized_cache[target_w] = base_img.resize((target_w, int(base_img.height * ratio)), Image.BILINEAR)
                        else:
                            resized_cache[target_w] = base_img
                    img = resized_cache[target_w]

                    key = (target_w, pref.jpeg_quality)
                    payload = encoded_cache.get(key)
                    if payload is None:
                        buf = BytesIO()
                        img.save(buf, format="JPEG", quality=pref.jpeg_quality, optimize=True)
                        payload = buf.getvalue()
                        encoded_cache[key] = payload

                    packet = struct.pack("!I", len(payload)) + payload
                    try:
                        c.sendall(packet)
                        last_send[c] = t0
                    except Exception:
                        dead.append(c)

                if dead:
                    with self._clients_lock:
                        for d in dead:
                            try:
                                d.close()
                            except Exception:
                                pass
                            try:
                                self._clients.remove(d)
                            except ValueError:
                                pass
                            self._client_prefs.pop(d, None)
                            self._client_last_send.pop(d, None)
                        self.client_count.emit(len(self._clients))

                with self._clients_lock:
                    for c, ts in last_send.items():
                        if c in self._client_last_send:
                            self._client_last_send[c] = ts

            except Exception as e:
                self.error.emit(f"采集/发送异常：{e}")
                time.sleep(0.2)


# ----------------------------- 观看端：TCP 接收 -----------------------------

class ScreenReceiver(QObject):
    frame = pyqtSignal(QImage)
    status = pyqtSignal(str)
    disconnected = pyqtSignal(str)

    def __init__(self, ip: str, port: int, code: str, pref: dict | None = None, cfg: NetConfig = CFG):
        super().__init__()
        self.cfg = cfg
        self.ip = ip
        self.port = int(port)
        self.code = str(code)
        self.pref = dict(pref) if pref else {"fps": cfg.fps, "max_width": cfg.max_width, "jpeg_quality": cfg.jpeg_quality}

        self._running = threading.Event()
        self._running.set()

        # 避免重复发出 disconnected 信号（原来会发两次，导致弹窗/关闭重复）
        self._disc_lock = threading.Lock()
        self._disc_emitted = False

        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._running.clear()

    def _emit_disconnected(self, msg: str):
        with self._disc_lock:
            if self._disc_emitted:
                return
            self._disc_emitted = True
        self.disconnected.emit(msg)

    def _loop(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1.0)
        try:
            self.status.emit(f"连接到 {self.ip}:{self.port} ...")
            s.connect((self.ip, self.port))
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

            s.sendall(pack_json({"code": self.code, "ts": now_ms(), "pref": self.pref}))
            resp = recv_json(s)
            if not resp or not resp.get("ok"):
                msg = (resp or {}).get("msg", "连接失败")
                self._emit_disconnected(msg)
                try:
                    s.close()
                except Exception:
                    pass
                return

            self.status.emit("已连接，开始接收画面")

            while self._running.is_set():
                hdr = recv_exact(s, 4)
                if hdr is None:
                    break
                (ln,) = struct.unpack("!I", hdr)
                if ln <= 0 or ln > 50_000_000:
                    break
                data = recv_exact(s, ln)
                if data is None:
                    break

                # JPEG -> QImage
                try:
                    img = Image.open(BytesIO(data))
                    img = img.convert("RGB")
                    w, h = img.size
                    arr = np.array(img, dtype=np.uint8)
                    qimg = QImage(arr.data, w, h, w * 3, QImage.Format.Format_RGB888).copy()
                    self.frame.emit(qimg)
                except Exception:
                    continue

        except Exception as e:
            self._emit_disconnected(f"连接异常：{e}")
        finally:
            try:
                s.close()
            except Exception:
                pass
            # 正常断开 / 共享端停止 / 网络中断都会走到这里
            self._emit_disconnected("\r\r温馨提示：共享已结束\r\r\n\n")

# ----------------------------- UI：共享端悬浮控制窗 -----------------------------

class FloatingControls(QFrame):
    pause_clicked = pyqtSignal(bool)
    stop_clicked = pyqtSignal()

    def __init__(self, code: str):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.Tool |
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint
        )
        # 兼容性优先：部分 Windows + 高 DPI/显卡驱动环境下，透明顶层窗口可能出现“看不见/不刷新”。
        # 因此这里默认使用不透明背景（仍保持置顶与无边框）。
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)

        self._settings = QSettings("Kudimi", "LanScreenShare")
        self._drag_pos = None
        try:
            p = self._settings.value("floating_pos")
            if isinstance(p, QPoint):
                # 如果保存的位置在当前屏幕外（分辨率/缩放变化常见），就忽略它，避免窗口“跑到屏幕外看不见”
                ok = False
                for sc in QGuiApplication.screens():
                    if sc.availableGeometry().contains(p):
                        ok = True
                        break
                if ok:
                    self.move(p)
        except Exception:
            pass
        self._paused = False

        outer = QFrame()
        outer.setStyleSheet(
            "QFrame{background: #1E1E1E; border-radius: 12px;}"
            "QLabel{color: white;}"
            "QPushButton{background: rgba(255,255,255,25); color: white; border-radius: 10px; padding: 6px 10px;}"
            "QPushButton:hover{background: rgba(255,255,255,45);}"
        )

        lbl = QLabel(f"正在共享  共享码：{code}")

        self.btn_pause = QPushButton("暂停")
        self.btn_stop = QPushButton("停止")

        self.btn_pause.clicked.connect(self._toggle_pause)
        self.btn_stop.clicked.connect(lambda: self.stop_clicked.emit())

        row = QHBoxLayout()
        row.addWidget(lbl)
        row.addItem(QSpacerItem(10, 10, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum))
        row.addWidget(self.btn_pause)
        row.addWidget(self.btn_stop)

        outer.setLayout(row)

        layout = QVBoxLayout()
        layout.setContentsMargins(8, 8, 8, 8)
        layout.addWidget(outer)
        self.setLayout(layout)
        self.resize(360, 52)

    def _toggle_pause(self):
        self._paused = not self._paused
        self.btn_pause.setText("继续" if self._paused else "暂停")
        self.pause_clicked.emit(self._paused)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event):
        self._drag_pos = None
        try:
            self._settings.setValue("floating_pos", self.pos())
        except Exception:
            pass


# ----------------------------- UI：观看窗口 -----------------------------

class ViewerWindow(QMainWindow):
    def __init__(self, receiver: ScreenReceiver):
        super().__init__()
        self.receiver = receiver
        self.setWindowTitle("LAN Screen Share - Viewer")

        self.label = QLabel("等待画面...")
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setStyleSheet("background: black; color: #ddd;")

        self._last_qimg: Optional[QImage] = None

        central = QWidget()
        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.label)
        central.setLayout(layout)
        self.setCentralWidget(central)

        # 快捷键：F11 全屏 / ESC 退出全屏
        self._is_fullscreen = False
        self._setup_shortcuts()

        self.receiver.frame.connect(self.on_frame)
        self.receiver.status.connect(self.on_status)
        self.receiver.disconnected.connect(self.on_disconnected)

    def _setup_shortcuts(self):
        # F11
        self._act_fs = QAction(self)
        self._act_fs.setShortcut(QKeySequence("F11"))
        self._act_fs.triggered.connect(self.toggle_fullscreen)
        self.addAction(self._act_fs)

        # ESC
        self._act_esc = QAction(self)
        self._act_esc.setShortcut(QKeySequence("Esc"))
        self._act_esc.triggered.connect(self.exit_fullscreen)
        self.addAction(self._act_esc)

    def toggle_fullscreen(self):
        if self._is_fullscreen:
            self.exit_fullscreen()
        else:
            self._is_fullscreen = True
            self.showFullScreen()
            self._rescale()

    def exit_fullscreen(self):
        if self._is_fullscreen:
            self._is_fullscreen = False
            self.showNormal()
            self._rescale()

    def on_frame(self, qimg: QImage):
        self._last_qimg = qimg
        self._rescale()

    def _rescale(self):
        if not self._last_qimg:
            return
        pix = QPixmap.fromImage(self._last_qimg)
        if pix.isNull():
            return
        target = self.label.size()
        scaled = pix.scaled(target, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self.label.setPixmap(scaled)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rescale()

    def mouseDoubleClickEvent(self, event):
        self.toggle_fullscreen()

    def on_status(self, msg: str):
        self.statusBar().showMessage(msg)

    def on_disconnected(self, msg: str):
        # 共享端停止 / 网络中断时：关闭观看窗口并提示
        if getattr(self, "_disc_handled", False):
            return
        self._disc_handled = True

        # 先关窗（符合“直接关闭”的体验），再弹提示
        try:
            self.receiver.stop()
        except Exception:
            pass

        try:
            self.close()
        except Exception:
            pass

        def _show_tip():
            friendly = str(msg)
            # if not friendly.startswith("共享已结束"):
            #     friendly = "共享已结束或网络中断。" + chr(10) + chr(10) + "原因： " + friendly
            msg_info(None, "观看已结束", friendly)

        QTimer.singleShot(0, _show_tip)

    def closeEvent(self, event):
        try:
            self.receiver.stop()
        except Exception:
            pass
        super().closeEvent(event)


# ----------------------------- UI：观看对话框（选人/输入共享码） -----------------------------


# ----------------------------- UI：多屏幕选择 & 编号提示 -----------------------------

class WatchDialog(QDialog):
    def __init__(self, discovery: DiscoveryService, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.discovery = discovery
        self.setWindowTitle("观看他人共享")
        self.setMinimumSize(640, 420)

        self._items: Dict[str, QListWidgetItem] = {}
        self._freeze_until = 0.0

        self.list = QListWidget()
        self.list.setSpacing(6)
        self.list.itemDoubleClicked.connect(self._connect_selected)
        self.list.itemPressed.connect(lambda *_: self._freeze_for_click())
        self.list.setStyleSheet("QListWidget::item { padding: 8px; }")

        self.code_input = QLineEdit()
        self.code_input.setPlaceholderText("输入 4 位共享码（也可从列表双击）")

        self.ip_input = QLineEdit()
        self.ip_input.setPlaceholderText("（可选）手动输入 IP，例如 192.168.1.23")

        self.profile_combo = QComboBox()
        for k in STREAM_PROFILES.keys():
            self.profile_combo.addItem(k)
        self.profile_combo.setCurrentText("平衡")

        self.btn_connect = QPushButton("连接观看")
        self.btn_connect.setObjectName("PrimaryBtn")
        self.btn_connect.clicked.connect(self._connect_by_code)

        self.chk_keep_list = QCheckBox("连接后保留列表窗口（方便切换）")
        self.chk_keep_list.setChecked(False)

        hint = QLabel(
            "提示：列表不会再按“最新心跳”自动排序，因此不会跳动；只会新增/移除。" + chr(10)
            + "若看不到共享者，可能是 Windows 防火墙拦截了 UDP 广播或 TCP 端口。"
        )
        hint.setObjectName("Hint")
        hint.setWordWrap(True)

        card = QFrame()
        card.setObjectName("Card")
        v = QVBoxLayout()
        v.setContentsMargins(18, 18, 18, 18)
        v.setSpacing(12)

        title = QLabel("发现并连接共享")
        title.setObjectName("H1")

        form = QFormLayout()
        form.addRow("清晰度/帧率：", self.profile_combo)
        form.addRow("共享码：", self.code_input)
        form.addRow("共享端 IP：", self.ip_input)

        box = QGroupBox("连接信息")
        box.setLayout(form)

        v.addWidget(title)
        v.addWidget(hint)
        v.addWidget(QLabel("正在共享的设备："))
        v.addWidget(self.list, 1)
        v.addWidget(box)
        v.addWidget(self.chk_keep_list)

        row = QHBoxLayout()
        row.addItem(QSpacerItem(10, 10, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum))
        row.addWidget(self.btn_connect)
        v.addLayout(row)

        card.setLayout(v)

        root = QVBoxLayout()
        root.setContentsMargins(18, 18, 18, 18)
        root.addWidget(card)
        self.setLayout(root)

        self.discovery.peers_changed.connect(self._on_peers)
        self.discovery.shares_changed.connect(self._on_shares)

        self._peers: Dict[str, dict] = {}
        self._shares: Dict[str, dict] = {}

    def _freeze_for_click(self):
        import time as _t
        self._freeze_until = _t.time() + 1.2

    def _on_peers(self, peers: Dict[str, dict]):
        self._peers = peers

    def _on_shares(self, shares: Dict[str, dict]):
        import time as _t
        if _t.time() < self._freeze_until:
            return
        self._shares = shares
        self._refresh_list()

    def _refresh_list(self):
        existing_codes = set(self._items.keys())
        new_codes = set(self._shares.keys())

        for code in list(existing_codes - new_codes):
            it = self._items.pop(code, None)
            if it is not None:
                row = self.list.row(it)
                self.list.takeItem(row)

        for code in list(new_codes):
            info = self._shares.get(code, {}) or {}
            name = info.get("name", "Unknown")
            ip = info.get("ip", "")
            port = info.get("port", CFG.tcp_port)
            text = f"{name}  |  共享码 {code}  |  {ip}:{port}"

            if code in self._items:
                it = self._items[code]
                if it.text() != text:
                    it.setText(text)
                it.setData(Qt.ItemDataRole.UserRole, info)
            else:
                it = QListWidgetItem(text)
                it.setData(Qt.ItemDataRole.UserRole, info)
                self.list.addItem(it)
                self._items[code] = it

    def _connect_selected(self, item: QListWidgetItem):
        info = item.data(Qt.ItemDataRole.UserRole) or {}
        code = str(info.get("code", "")).strip()
        self.code_input.setText(code)
        self.ip_input.setText(str(info.get("ip", "")))
        self._connect_to(info)

    def _connect_by_code(self):
        code = self.code_input.text().strip()
        ip = self.ip_input.text().strip()

        if not code or len(code) != 4 or not code.isdigit():
            msg_warn(self, "提示", "请输入 4 位数字共享码。")
            return

        info = self._shares.get(code, {})
        if not info:
            if not ip:
                msg_warn(self, "提示", "没有在列表里找到该共享码，请手动输入共享端 IP。")
                return
            info = {"code": code, "ip": ip, "port": CFG.tcp_port, "name": "Unknown"}
        else:
            if ip:
                info = dict(info)
                info["ip"] = ip

        self._connect_to(info)

    def _connect_to(self, info: dict):
        ip = str(info.get("ip", "")).strip()
        port = int(info.get("port", CFG.tcp_port))
        code = str(info.get("code", "")).strip()
        name = str(info.get("name", "Viewer"))

        if not ip:
            msg_warn(self, "提示", "IP 为空，无法连接")
            return

        profile = STREAM_PROFILES.get(str(self.profile_combo.currentText()), STREAM_PROFILES["平衡"])
        pref = dict(profile)

        mw = self.parent()
        if mw is not None and hasattr(mw, "open_viewer"):
            ok = False
            try:
                ok = mw.open_viewer(ip, port, code, name, pref)  # type: ignore[attr-defined]
            except Exception as e:
                msg_critical(self, "连接失败", f"打开观看窗口失败：{e}")
                ok = False

            if ok and not self.chk_keep_list.isChecked():
                self.accept()
            return

        try:
            self._receiver = ScreenReceiver(ip, port, code, pref=pref)  # noqa: attribute-defined-outside-init
            self._viewer = ViewerWindow(self._receiver)                # noqa: attribute-defined-outside-init
            self._viewer.show()
            self._receiver.start()
            if not self.chk_keep_list.isChecked():
                self.accept()
        except Exception as e:
            msg_critical(self, "连接失败", str(e))




# ----------------------------- UI：共享端上限档位选择 -----------------------------

class ShareCapDialog(QDialog):
    """共享端手动选择“上限清晰度/帧率”。
    为了稳定性：不做屏幕预览、不做半透明叠层，仅提供档位选择。
    """

    def __init__(self, parent: Optional[QWidget] = None, default_profile: str = "清晰"):
        super().__init__(parent)
        self.setWindowTitle("开始共享")
        self.setMinimumSize(520, 260)

        self.combo = QComboBox()
        for k in STREAM_PROFILES.keys():
            self.combo.addItem(k)
        if default_profile in STREAM_PROFILES:
            self.combo.setCurrentText(default_profile)

        self.desc = QLabel("")
        self.desc.setWordWrap(True)
        self.desc.setObjectName("Hint")

        self._update_desc()
        self.combo.currentTextChanged.connect(lambda *_: self._update_desc())

        btn_ok = QPushButton("开始共享")
        btn_ok.setObjectName("PrimaryBtn")
        btn_cancel = QPushButton("取消")
        btn_cancel.setObjectName("GhostBtn")
        btn_ok.clicked.connect(self.accept)
        btn_cancel.clicked.connect(self.reject)

        form = QFormLayout()
        form.addRow("共享上限档位：", self.combo)

        tips = QLabel(
            "说明：" + chr(10) +
            "• 上限档位由共享端决定：观看者的清晰度/帧率请求不会超过该上限。" + chr(10) +
            "• 选得越高越清晰，但更吃带宽/CPU；多人观看时建议选“平衡/清晰”。"
        )
        tips.setObjectName("Hint")
        tips.setWordWrap(True)

        card = QFrame()
        card.setObjectName("Card")
        v = QVBoxLayout()
        v.setContentsMargins(18, 18, 18, 18)
        v.setSpacing(10)

        title = QLabel("开始共享（默认主屏）")
        title.setObjectName("H1")

        box = QGroupBox("共享参数")
        box.setLayout(form)

        v.addWidget(title)
        v.addWidget(tips)
        v.addWidget(box)
        v.addWidget(QLabel("参数预览："))
        v.addWidget(self.desc)

        row = QHBoxLayout()
        row.addItem(QSpacerItem(10, 10, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum))
        row.addWidget(btn_cancel)
        row.addWidget(btn_ok)
        v.addLayout(row)

        card.setLayout(v)

        root = QVBoxLayout()
        root.setContentsMargins(18, 18, 18, 18)
        root.addWidget(card)
        self.setLayout(root)

    def _update_desc(self):
        name = str(self.combo.currentText())
        prof = STREAM_PROFILES.get(name, STREAM_PROFILES["清晰"])
        self.desc.setText(
            f"档位：{name}   |   "
            f"fps≤{prof['fps']}   |   "
            f"宽度≤{prof['max_width']}px   |   "
            f"JPEG质量≈{prof['jpeg_quality']}"
        )

    def selected_profile(self) -> Tuple[str, dict]:
        name = str(self.combo.currentText())
        return name, dict(STREAM_PROFILES.get(name, STREAM_PROFILES["清晰"]))

# ----------------------------- UI：主窗口 -----------------------------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("ICDL同屏")

        # discovery
        self.discovery = DiscoveryService(socket.gethostname())
        self.discovery.start()

        # share
        self._share_server: Optional[ScreenShareServer] = None
        self._floating: Optional[FloatingControls] = None
        self._viewer_windows: List[ViewerWindow] = []
        self._share_monitor_index: int = 1  # 默认主屏

        # watch panel state
        self._peers: Dict[str, dict] = {}
        self._shares: Dict[str, dict] = {}
        self._watch_items: Dict[str, QListWidgetItem] = {}
        self._freeze_until: float = 0.0

        self._build_ui()

        self.discovery.peers_changed.connect(self._on_peers)
        self.discovery.shares_changed.connect(self._on_shares)

    # ----------------------------- UI -----------------------------

    def _build_ui(self):
        root = QWidget()
        outer = QVBoxLayout()
        outer.setContentsMargins(18, 18, 18, 18)
        outer.setSpacing(14)

        # --- Top card: share ---
        share_card = QFrame()
        share_card.setObjectName("Card")
        lay = QVBoxLayout()
        lay.setContentsMargins(18, 18, 18, 18)
        lay.setSpacing(12)

        h1 = QLabel("屏幕共享")
        h1.setObjectName("H1")
        hint = QLabel("请连接到WiFi：ICDL_A")
        hint.setObjectName("Hint")
        hint.setWordWrap(True)

        row = QHBoxLayout()
        self.btn_share = QPushButton("共享我的屏幕")
        self.btn_share.setObjectName("PrimaryBtn")
        self.btn_share.clicked.connect(self.start_share)
        row.addWidget(self.btn_share, 0)
        row.addItem(QSpacerItem(10, 10, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum))

        self.lbl_info = QLabel("正在搜索共享信号...")
        self.lbl_info.setObjectName("Hint")
        self.lbl_info.setWordWrap(True)

        lay.addWidget(h1)
        lay.addWidget(hint)
        lay.addLayout(row)
        lay.addWidget(self.lbl_info)
        share_card.setLayout(lay)

        # --- Watch card: embedded panel ---
        watch_card = QFrame()
        watch_card.setObjectName("Card")
        wv = QVBoxLayout()
        wv.setContentsMargins(18, 18, 18, 18)
        wv.setSpacing(10)

        wt = QLabel("观看他人共享")
        wt.setObjectName("H1")

        whint = QLabel(
            "• 选择清晰度后双击对应共享信号源" + chr(10) +
            "• 如未搜索到，请手动输入连接信息或检查防火墙"
        )
        whint.setObjectName("Hint")
        whint.setWordWrap(True)

        self.watch_list = QListWidget()
        self.watch_list.setSpacing(6)
        self.watch_list.setStyleSheet("QListWidget::item { padding: 8px; }")
        self.watch_list.itemDoubleClicked.connect(self._connect_selected)
        self.watch_list.itemPressed.connect(lambda *_: self._freeze_for_click())

        self.profile_combo = QComboBox()
        for k in STREAM_PROFILES.keys():
            self.profile_combo.addItem(k)
        self.profile_combo.setCurrentText("超清")

        self.code_input = QLineEdit()
        self.code_input.setPlaceholderText("输入 4 位共享码（可选）")
        self.code_input.setMaxLength(4)
        self.code_input.returnPressed.connect(self._connect_by_code)

        self.ip_input = QLineEdit()
        self.ip_input.setPlaceholderText("（可选）手动输入共享端 IP，例如 192.168.1.23")
        self.ip_input.returnPressed.connect(self._connect_by_code)

        form = QFormLayout()
        form.addRow("清晰度/帧率：", self.profile_combo)
        form.addRow("共享码：", self.code_input)
        form.addRow("共享端 IP：", self.ip_input)

        box = QGroupBox("连接信息")
        box.setLayout(form)

        self.btn_connect = QPushButton("连接观看")
        self.btn_connect.setObjectName("PrimaryBtn")
        self.btn_connect.clicked.connect(self._connect_by_code)

        btn_row = QHBoxLayout()
        btn_row.addItem(QSpacerItem(10, 10, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum))
        btn_row.addWidget(self.btn_connect)

        wv.addWidget(wt)
        wv.addWidget(whint)
        wv.addWidget(QLabel("共享信号源："))
        wv.addWidget(self.watch_list, 1)
        wv.addWidget(box)
        wv.addLayout(btn_row)

        watch_card.setLayout(wv)

        outer.addWidget(share_card)
        outer.addWidget(watch_card, 1)

        root.setLayout(outer)
        self.setCentralWidget(root)
        self.statusBar().showMessage("就绪")

    # ----------------------------- discovery updates -----------------------------

    def _on_peers(self, peers: Dict[str, dict]):
        self._peers = peers
        self._update_info()

    def _on_shares(self, shares: Dict[str, dict]):
        self._shares = shares
        self._update_info()
        import time as _t
        if _t.time() < self._freeze_until:
            return
        self._refresh_share_list()

    def _update_info(self):
        self.lbl_info.setText(
            f"在线成员：{len(self._peers)}    正在共享：{len(self._shares)}" + chr(10)
            + "提示：若发现/连接异常，请检查 Windows 防火墙是否允许专用网络通信。"
        )

    def _freeze_for_click(self):
        import time as _t
        self._freeze_until = _t.time() + 1.2

    def _refresh_share_list(self):
        existing_codes = set(self._watch_items.keys())
        new_codes = set(self._shares.keys())

        # remove disappeared
        for code in list(existing_codes - new_codes):
            it = self._watch_items.pop(code, None)
            if it is not None:
                row = self.watch_list.row(it)
                self.watch_list.takeItem(row)

        # add/update
        for code in list(new_codes):
            info = self._shares.get(code, {}) or {}
            name = info.get("name", "Unknown")
            ip = info.get("ip", "")
            port = info.get("port", CFG.tcp_port)
            text = f"{name}  |  共享码 {code}  |  {ip}:{port}"

            if code in self._watch_items:
                it = self._watch_items[code]
                if it.text() != text:
                    it.setText(text)
                it.setData(Qt.ItemDataRole.UserRole, info)
            else:
                it = QListWidgetItem(text)
                it.setData(Qt.ItemDataRole.UserRole, info)
                self.watch_list.addItem(it)
                self._watch_items[code] = it

    # ----------------------------- watch connect -----------------------------

    def _connect_selected(self, item: QListWidgetItem):
        info = item.data(Qt.ItemDataRole.UserRole) or {}
        code = str(info.get("code", "")).strip()
        self.code_input.setText(code)
        self.ip_input.setText(str(info.get("ip", "")))
        self._connect_to(info)

    def _connect_by_code(self):
        code = self.code_input.text().strip()
        ip = self.ip_input.text().strip()

        if not code or len(code) != 4 or not code.isdigit():
            msg_warn(self, "提示", "请输入 4 位数字共享码。")
            return

        info = self._shares.get(code, {})
        if not info:
            if not ip:
                msg_warn(self, "提示", "没有在名单里找到该共享码，请手动输入共享端 IP。")
                return
            info = {"code": code, "ip": ip, "port": CFG.tcp_port, "name": "Unknown"}
        else:
            if ip:
                info = dict(info)
                info["ip"] = ip

        self._connect_to(info)

    def _connect_to(self, info: dict):
        ip = str(info.get("ip", "")).strip()
        port = int(info.get("port", CFG.tcp_port))
        code = str(info.get("code", "")).strip()
        name = str(info.get("name", "Viewer"))

        if not ip:
            msg_warn(self, "提示", "IP 为空，无法连接。")
            return

        profile = STREAM_PROFILES.get(str(self.profile_combo.currentText()), STREAM_PROFILES["平衡"])
        pref = dict(profile)

        try:
            self.open_viewer(ip, port, code, name, pref)
        except Exception as e:
            msg_critical(self, "连接失败", f"打开观看窗口失败：{e}")

    def open_viewer(self, ip: str, port: int, code: str, name: str, pref: dict) -> bool:
        receiver = ScreenReceiver(ip, port, code, pref=pref)
        viewer = ViewerWindow(receiver)
        viewer.setWindowTitle(f"观看：{name}（{ip}）")
        viewer.show()
        receiver.start()
        self._viewer_windows.append(viewer)
        viewer.destroyed.connect(lambda *_: self._cleanup_viewers())
        return True

    def _cleanup_viewers(self):
        self._viewer_windows = [w for w in self._viewer_windows if w is not None and not w.isHidden()]

    # ----------------------------- share -----------------------------

    def start_share(self):
        if self._share_server is not None:
            msg_info(self, "提示", "你已经在共享中。若要重新开始，请先停止共享。")
            return

        # 默认共享主屏（monitor 1）
        monitor_index = 1
        self._share_monitor_index = monitor_index

        settings = QSettings("Kudimi", "LanScreenShare")
        default_profile = str(settings.value("share_cap_profile", "清晰"))
        if default_profile not in STREAM_PROFILES:
            default_profile = "清晰"
        dlg = ShareCapDialog(parent=self, default_profile=default_profile)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        cap_name, cap = dlg.selected_profile()
        try:
            settings.setValue("share_cap_profile", cap_name)
        except Exception:
            pass

        code = str(random.randint(1000, 9999))

        cfg = NetConfig(
            discovery_port=CFG.discovery_port,
            tcp_port=CFG.tcp_port,
            fps=int(cap["fps"]),
            max_width=int(cap["max_width"]),
            jpeg_quality=int(cap["jpeg_quality"]),
            share_ttl_sec=CFG.share_ttl_sec,
            presence_interval=CFG.presence_interval,
        )

        server = ScreenShareServer(code, monitor_index=monitor_index, cfg=cfg, cap_profile=cap)
        self._share_server = server

        def on_started(code2: str, ip: str, port: int):
            self.discovery.set_share(code2, port)
            self._show_floating(code2, monitor_index)
            msg_info(
                self,
                "开始共享",
                "已开始共享。" + chr(10)
                + f"共享码：{code2}" + chr(10)
                + "对方可在主页下方的“观看他人共享”区域双击名单或输入共享码连接。" + chr(10)
                + f"本机地址：{ip}:{port}" + chr(10)
                + f"屏幕：{monitor_index}（默认主屏）    上限档位：{cap_name}"
            )

        def on_stopped():
            self.discovery.set_share(None, None)
            self._hide_floating()
            self._share_server = None

        server.started.connect(on_started)
        server.stopped.connect(on_stopped)
        server.error.connect(lambda m: self.statusBar().showMessage(m))
        server.client_count.connect(lambda n: self.statusBar().showMessage(f"观众连接数：{n}"))

        try:
            server.start()
        except Exception as e:
            self._share_server = None
            msg_critical(self, "启动失败", str(e))

    def _show_floating(self, code: str, monitor_index: int):
        self._hide_floating()
        w = FloatingControls(code)
        w.pause_clicked.connect(lambda on: self._share_server.pause(on) if self._share_server else None)
        w.stop_clicked.connect(self.stop_share)

        # 用 Qt 屏幕几何定位到右上角（避免高 DPI 偏移到屏幕外）
        try:
            settings = QSettings("Kudimi", "LanScreenShare")
            if settings.value("floating_pos") is None:
                screens = QGuiApplication.screens()
                screen = None
                if screens:
                    idx = max(0, min(len(screens) - 1, int(monitor_index) - 1))
                    screen = screens[idx]
                if screen is None:
                    screen = QGuiApplication.primaryScreen()
                if screen is not None:
                    geom = screen.availableGeometry()
                    margin = 18
                    x = geom.x() + geom.width() - w.width() - margin
                    y = geom.y() + margin
                    w.move(int(x), int(y))
        except Exception:
            pass

        w.show()
        try:
            w.raise_()
        except Exception:
            pass
        self._floating = w

    def _hide_floating(self):
        if self._floating is not None:
            try:
                self._floating.close()
            except Exception:
                pass
            self._floating = None

    def stop_share(self):
        if self._share_server is not None:
            self._share_server.stop()

import os, sys
from PyQt6.QtGui import QIcon

def resource_path(rel_path: str) -> str:
    # 兼容 PyInstaller onefile
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel_path)
def main():
    # Windows 高 DPI 适配
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")

    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(resource_path("assets/app.ico")))
    app.setStyleSheet(APP_QSS)

    w = MainWindow()
    w.resize(760, 760)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":

    main()