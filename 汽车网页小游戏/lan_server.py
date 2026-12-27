#!/usr/bin/env python3
"""Zero-dependency Python 3 LAN server for WRC Rally 3D (碰碰车·真).

Serves the bundled game HTML over HTTP and runs an RFC 6455 WebSocket relay
at /ws on the same port (default: 8080). Uses ONLY Python 3 stdlib.

Usage:
    python3 lan_server.py [port]
"""

import base64
import hashlib
import json
import mimetypes
import os
import socket
import struct
import sys
import threading
import math
import time
import random
import uuid
from urllib.parse import urlparse, unquote

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PORT = 8080

CLIENTS = {}  # client_id -> {"sock": sock, "lock": Lock, "info": dict}
CLIENTS_LOCK = threading.Lock()
ITEMS_LOCK = threading.Lock()
ARENA_RADIUS = 88.0
ITEM_BOX_COUNT = 4
ITEM_RESPAWN_SEC = 8.0
BOXES = []
MINES = {}


def random_box_spot(existing=None):
    existing = existing or []
    for _ in range(40):
        ang = random.uniform(0, math.tau)
        rad = math.sqrt(random.uniform(0.06, 0.70)) * (ARENA_RADIUS - 12.0)
        x = round(math.cos(ang) * rad, 2)
        z = round(math.sin(ang) * rad, 2)
        if all(math.hypot(x - b["x"], z - b["z"]) >= 16.0 for b in existing if b.get("active", True)):
            return x, z
    return round(random.uniform(-45, 45), 2), round(random.uniform(-45, 45), 2)


def init_boxes():
    with ITEMS_LOCK:
        BOXES.clear()
        for i in range(ITEM_BOX_COUNT):
            x, z = random_box_spot(BOXES)
            BOXES.append({"id": i, "x": x, "z": z, "active": True})


def snapshot_boxes():
    with ITEMS_LOCK:
        return [dict(b) for b in BOXES]


def snapshot_mines():
    with ITEMS_LOCK:
        return [dict(m) for m in MINES.values()]


def schedule_box_respawn(box_id: int):
    def _respawn():
        time.sleep(ITEM_RESPAWN_SEC)
        with ITEMS_LOCK:
            target = next((b for b in BOXES if b["id"] == box_id), None)
            if not target or target.get("active"):
                return
            x, z = random_box_spot(BOXES)
            target["x"] = x
            target["z"] = z
            target["active"] = True
            msg = {"type": "box_spawn", "id": box_id, "x": x, "z": z}
        broadcast_json(msg)

    t = threading.Thread(target=_respawn, daemon=True)
    t.start()
PLAYER_COLORS = ["#38bdf8", "#ef4444", "#eab308", "#22c55e", "#f472b6", "#a78bfa", "#fb923c"]


def detect_lan_ip() -> str:
    """Detect primary local LAN IP without sending external traffic."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        s.close()
    try:
        host_ip = socket.gethostbyname(socket.gethostname())
        if host_ip and not host_ip.startswith("127."):
            return host_ip
    except OSError:
        pass
    return "127.0.0.1"


def ws_encode_text(text: str) -> bytes:
    payload = text.encode("utf-8")
    n = len(payload)
    header = bytearray([0x81])  # FIN + text frame
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    return bytes(header) + payload


def ws_encode_ctrl(opcode: int, payload: bytes = b"") -> bytes:
    return bytes([0x80 | (opcode & 0x0F), len(payload)]) + payload


def recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            return b""
        buf.extend(chunk)
    return bytes(buf)


def ws_read_frame(sock: socket.socket):
    hdr = recv_exact(sock, 2)
    if not hdr:
        return None, b""
    b0, b1 = hdr[0], hdr[1]
    opcode = b0 & 0x0F
    masked = (b1 & 0x80) != 0
    length = b1 & 0x7F
    if length == 126:
        ext = recv_exact(sock, 2)
        if not ext:
            return None, b""
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = recv_exact(sock, 8)
        if not ext:
            return None, b""
        length = struct.unpack("!Q", ext)[0]
    if length > 2 * 1024 * 1024:  # 2 MB safety cap
        return 8, b""
    mask_key = recv_exact(sock, 4) if masked else b""
    if masked and not mask_key:
        return None, b""
    payload = recv_exact(sock, length) if length > 0 else b""
    if length > 0 and len(payload) < length:
        return None, b""
    if masked:
        payload = bytes(payload[i] ^ mask_key[i & 3] for i in range(length))
    return opcode, payload


def send_raw(client_id: str, frame: bytes) -> bool:
    with CLIENTS_LOCK:
        entry = CLIENTS.get(client_id)
    if not entry:
        return False
    try:
        with entry["lock"]:
            entry["sock"].sendall(frame)
        return True
    except OSError:
        return False


def send_json(client_id: str, obj: dict) -> bool:
    return send_raw(client_id, ws_encode_text(json.dumps(obj, ensure_ascii=False)))


def broadcast_json(obj: dict, exclude_id: str = None):
    frame = ws_encode_text(json.dumps(obj, ensure_ascii=False))
    with CLIENTS_LOCK:
        targets = [cid for cid in CLIENTS.keys() if cid != exclude_id]
    dead = []
    for cid in targets:
        if not send_raw(cid, frame):
            dead.append(cid)
    for cid in dead:
        cleanup_client(cid)


def snapshot_players():
    with CLIENTS_LOCK:
        return [dict(v["info"]) for v in CLIENTS.values()]


def cleanup_client(client_id: str):
    with CLIENTS_LOCK:
        entry = CLIENTS.pop(client_id, None)
        remaining = len(CLIENTS)
    if entry:
        try:
            entry["sock"].close()
        except OSError:
            pass
        broadcast_json({"type": "leave", "id": client_id})
        broadcast_json({"type": "presence", "count": remaining, "players": snapshot_players()})
        print(f"[-] 断开连接: {entry['info'].get('name', client_id)} (在线 {remaining} 人)")


def handle_websocket(sock: socket.socket, headers: dict):
    key = headers.get("sec-websocket-key", "").strip()
    if not key:
        sock.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
        sock.close()
        return

    accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
    resp = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
        "\r\n"
    )
    sock.sendall(resp.encode("ascii"))

    client_id = uuid.uuid4().hex[:8]
    with CLIENTS_LOCK:
        idx = len(CLIENTS)
        color = PLAYER_COLORS[idx % len(PLAYER_COLORS)]
        info = {
            "id": client_id,
            "name": f"玩家 {idx + 1:02d}",
            "color": color,
            "x": (idx % 2) * 20 - 10,
            "z": 26 - (idx // 2) * 16,
            "yaw": 3.14159,
            "speed": 0,
            "hp": 100,
            "alive": True,
            "shieldActive": False,
            "nitroActive": False,
        }
        CLIENTS[client_id] = {"sock": sock, "lock": threading.Lock(), "info": info}
        count = len(CLIENTS)

    print(f"[+] 新玩家加入: {info['name']} ({client_id}) · 在线 {count} 人")
    send_json(client_id, {"type": "welcome", "id": client_id, "players": snapshot_players(), "boxes": snapshot_boxes(), "mines": snapshot_mines()})
    broadcast_json({"type": "presence", "count": count, "players": snapshot_players()})

    try:
        while True:
            opcode, payload = ws_read_frame(sock)
            if opcode is None or opcode == 8:  # EOF or close
                break
            if opcode == 9:  # ping -> pong
                send_raw(client_id, ws_encode_ctrl(10, payload))
                continue
            if opcode == 10:  # pong
                continue
            if opcode != 1:  # only text JSON frames
                continue
            try:
                msg = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(msg, dict):
                continue

            mtype = msg.get("type")
            if mtype == "join":
                with CLIENTS_LOCK:
                    if client_id in CLIENTS:
                        name = str(msg.get("name") or CLIENTS[client_id]["info"]["name"])[:16]
                        CLIENTS[client_id]["info"]["name"] = name
                        if msg.get("color"):
                            CLIENTS[client_id]["info"]["color"] = str(msg["color"])[:16]
                broadcast_json({"type": "presence", "count": len(CLIENTS), "players": snapshot_players()})
            elif mtype == "state":
                with CLIENTS_LOCK:
                    if client_id in CLIENTS:
                        ci = CLIENTS[client_id]["info"]
                        for k in ("x", "z", "yaw", "speed", "hp", "alive", "name", "color", "shieldActive", "nitroActive"):
                            if k in msg:
                                ci[k] = msg[k]
                        try:
                            px, pz = float(ci.get("x", 0.0)), float(ci.get("z", 0.0))
                            max_r = ARENA_RADIUS * math.cos(math.pi / 48.0) - 1.06
                            d = math.hypot(px, pz)
                            if not math.isfinite(d):
                                px, pz = 0.0, 0.0
                            elif d > max_r:
                                px = px / d * max_r
                                pz = pz / d * max_r
                            ci["x"], ci["z"] = px, pz
                        except (TypeError, ValueError):
                            pass
                        out = {"type": "state", "id": client_id, **ci}
                    else:
                        out = None
                if out:
                    broadcast_json(out, exclude_id=client_id)
            elif mtype == "hit":
                out = {
                    "type": "hit",
                    "targetId": msg.get("targetId"),
                    "dmg": msg.get("dmg", 0),
                    "attackerId": msg.get("attackerId") or client_id,
                    "crit": bool(msg.get("crit", False)),
                    "ko": bool(msg.get("ko", False)),
                }
                broadcast_json(out, exclude_id=client_id)
            elif mtype == "box_spawn":
                bid = msg.get("id")
                bx = msg.get("x")
                bz = msg.get("z")
                if isinstance(bid, int) and bx is not None and bz is not None:
                    with ITEMS_LOCK:
                        target = next((b for b in BOXES if b["id"] == bid), None)
                        if target:
                            target["x"] = bx
                            target["z"] = bz
                            target["active"] = True
                        else:
                            BOXES.append({"id": bid, "x": bx, "z": bz, "active": True})
                    broadcast_json({"type": "box_spawn", "id": bid, "x": bx, "z": bz}, exclude_id=client_id)
            elif mtype == "box_pickup":
                bid = msg.get("boxId")
                if isinstance(bid, int):
                    accepted = False
                    with ITEMS_LOCK:
                        target = next((b for b in BOXES if b["id"] == bid), None)
                        if target and target.get("active", True):
                            target["active"] = False
                            accepted = True
                    if accepted:
                        out = {
                            "type": "box_pickup",
                            "boxId": bid,
                            "byId": msg.get("byId") or client_id,
                            "itemType": msg.get("itemType"),
                        }
                        broadcast_json(out, exclude_id=client_id)
                        schedule_box_respawn(bid)
            elif mtype == "item_use":
                out = {
                    "type": "item_use",
                    "byId": msg.get("byId") or client_id,
                    "itemType": msg.get("itemType"),
                    "x": msg.get("x"),
                    "z": msg.get("z"),
                }
                broadcast_json(out, exclude_id=client_id)
            elif mtype == "mine_drop":
                mid = str(msg.get("mineId") or f"{client_id}_{int(time.time() * 1000)}")
                mine_rec = {
                    "mineId": mid,
                    "ownerId": msg.get("ownerId") or client_id,
                    "x": float(msg.get("x", 0)),
                    "z": float(msg.get("z", 0)),
                    "createdAt": time.time(),
                }
                with ITEMS_LOCK:
                    MINES[mid] = mine_rec
                broadcast_json({"type": "mine_drop", **mine_rec}, exclude_id=client_id)
            elif mtype == "mine_explode":
                mid = str(msg.get("mineId") or "")
                with ITEMS_LOCK:
                    MINES.pop(mid, None)
                out = {
                    "type": "mine_explode",
                    "mineId": mid,
                    "targetId": msg.get("targetId"),
                    "ownerId": msg.get("ownerId"),
                    "dmg": msg.get("dmg", 28),
                    "x": msg.get("x"),
                    "z": msg.get("z"),
                }
                broadcast_json(out, exclude_id=client_id)
            elif mtype == "reset":
                with CLIENTS_LOCK:
                    for c in CLIENTS.values():
                        c["info"]["hp"] = 100
                        c["info"]["alive"] = True
                        c["info"]["shieldActive"] = False
                        c["info"]["nitroActive"] = False
                init_boxes()
                with ITEMS_LOCK:
                    MINES.clear()
                broadcast_json({"type": "reset", "by": client_id, "boxes": snapshot_boxes()}, exclude_id=client_id)
    except OSError:
        pass
    finally:
        cleanup_client(client_id)


def find_index_html() -> str:
    # Prefer the historical names, then the actual archive filename.
    for candidate in ("WRC_Rally_3D.html", "wrc_rally_3d.html", "index.html", "汽车网页小游戏.html"):
        p = os.path.join(BASE_DIR, candidate)
        if os.path.isfile(p):
            return p
    return ""


def handle_http(sock: socket.socket, path: str, method: str = "GET"):
    parsed = unquote(urlparse(path).path)
    if parsed in ("/", "/index.html", "/WRC_Rally_3D.html", "/wrc_rally_3d.html", "/汽车网页小游戏.html"):
        target = find_index_html()
    else:
        rel = parsed.lstrip("/").replace("\\", "/")
        base = os.path.realpath(BASE_DIR)
        candidate = os.path.realpath(os.path.join(base, rel))
        try:
            inside_base = os.path.commonpath((base, candidate)) == base
        except ValueError:
            inside_base = False
        target = candidate if inside_base and os.path.isfile(candidate) else ""

    if not target:
        body = b"404 Not Found"
        hdr = (
            "HTTP/1.1 404 Not Found\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        )
        sock.sendall(hdr.encode("ascii") + body)
        sock.close()
        return

    ctype, _ = mimetypes.guess_type(target)
    if target.endswith(".html"):
        ctype = "text/html; charset=utf-8"
    elif not ctype:
        ctype = "application/octet-stream"

    with open(target, "rb") as f:
        body = f.read()
    hdr = (
        "HTTP/1.1 200 OK\r\n"
        f"Content-Type: {ctype}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n\r\n"
    )
    # HEAD returns the same headers as GET, but never sends the response body.
    sock.sendall(hdr.encode("ascii") + (b"" if method == "HEAD" else body))
    sock.close()


def handle_connection(sock: socket.socket, addr):
    try:
        sock.settimeout(30.0)
        raw = bytearray()
        while b"\r\n\r\n" not in raw and len(raw) < 16384:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                return
            raw.extend(chunk)
        head_bytes = bytes(raw).split(b"\r\n\r\n", 1)[0]
        lines = head_bytes.decode("latin-1").split("\r\n")
        if not lines or len(lines[0].split(" ")) < 2:
            sock.close()
            return
        method, path = lines[0].split(" ", 2)[:2]
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        parsed_path = urlparse(path).path
        upgrade = headers.get("upgrade", "").lower()
        if method == "GET" and parsed_path == "/ws" and upgrade == "websocket":
            sock.settimeout(None)
            handle_websocket(sock, headers)
        elif method in ("GET", "HEAD"):
            handle_http(sock, path, method)
        else:
            sock.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n")
            sock.close()
    except OSError:
        try:
            sock.close()
        except OSError:
            pass


def main():
    port = DEFAULT_PORT
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            print(f"无效端口号: {sys.argv[1]}，使用默认端口 {DEFAULT_PORT}")
            port = DEFAULT_PORT

    init_boxes()
    lan_ip = detect_lan_ip()
    html_file = find_index_html()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", port))
    srv.listen(32)

    print("=" * 60)
    print("  WRC 拉力赛 3D · 碰碰车·真 局域网联机服务器 (零依赖版)")
    print("=" * 60)
    print(f"  游戏文件  : {os.path.basename(html_file) if html_file else '未找到 HTML!'}")
    if not html_file:
        print("  错误      : 当前目录没有可用的游戏 HTML 文件，请检查解压是否完整。")
    print(f"  本机打开  : http://127.0.0.1:{port}")
    print(f"  局域网打开: http://{lan_ip}:{port}")
    print(f"  WS 地址   : ws://{lan_ip}:{port}/ws")
    print("-" * 60)
    print("  提示：让同一 Wi-Fi 下的手机/电脑浏览器访问上方「局域网打开」地址，")
    print("        进入「休闲娱乐模式 → 碰碰车·真 → 局域网联机 (LAN)」点击连接即可！")
    print("  按 Ctrl+C 停止服务器。")
    print("=" * 60)

    try:
        while True:
            conn, addr = srv.accept()
            t = threading.Thread(target=handle_connection, args=(conn, addr), daemon=True)
            t.start()
    except KeyboardInterrupt:
        print("\n正在关闭服务器...")
    finally:
        srv.close()


if __name__ == "__main__":
    main()
