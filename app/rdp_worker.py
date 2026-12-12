"""Worker RDP — menjalankan klien RDP di jaringan bridge.

Kenapa service terpisah: koneksi ke port RDP target dari namespace *host*
menghantung di tahap negosiasi (balasan tidak pernah datang), sedangkan dari
namespace *bridge* lancar. Jadi yang menjalankan `xfreerdp3` harus ada di
jaringan bridge, sementara proxy utama tetap di host network supaya tetap
menerima trafik dari tunnel Cloudflare.

Rantai yang dipakai:

    xfreerdp3 → target RDP
    Xvfb      ← tampilan RDP
    x11vnc   → mengekspor display X sebagai VNC (127.0.0.1:59xx)
    worker ini → bridge WebSocket ↔ VNC, dibaca proxy utama

Kredensial masuk lewat HTTP POST (loopback saja dari proxy), tidak pernah
ditulis ke disk dan tidak pernah dikembalikan ke browser.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import shutil
import socket
import tempfile
import time
from dataclasses import dataclass, field

from fastapi import FastAPI, Header, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, PlainTextResponse

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("sinf-gate.rdp")

RDP_PORT_DEFAULT = 3389
VNC_PORT_RANGE = range(5910, 5990)
DISPLAY_BASE = 20
SESSION_TTL_SECONDS = 900
# Seberapa sering `last_used` disegarkan selama stream VNC hidup.
HEARTBEAT_SECONDS = 60
# Worker hidup di jaringan bridge yang juga dipakai container lain, jadi
# setiap request harus bawa shared secret yang sama dengan proxy.
WORKER_TOKEN = os.getenv("RDP_WORKER_TOKEN", "")


class RdpError(Exception):
    """Gagal menyiapkan sesi RDP (auth ditolak, tool tidak ada, dll)."""


@dataclass
class RdpSession:
    session_id: str
    host: str
    port: int
    vnc_port: int
    display: int
    processes: list[asyncio.subprocess.Process] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)


_sessions: dict[str, RdpSession] = {}
# Sesi yang masih hidup dikelompokkan per token sesi gateway, supaya reload
# halaman memakai sesi RDP yang sama (tidak memaksa login ulang ke Windows).
_sessions_by_token: dict[str, str] = {}


def _binary(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RdpError(f"Tool '{name}' tidak tersedia di image proxy.")
    return path


def _free_vnc_port() -> int:
    for port in VNC_PORT_RANGE:
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise RdpError("Tidak ada port VNC yang bebas untuk sesi RDP.")


def _display_in_use(display: int) -> bool:
    return os.path.exists(f"/tmp/.X11-unix/X{display}")


async def _wait_for(predicate, timeout: float, interval: float = 0.15) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return False


async def _spawn(cmd: list[str], **kwargs) -> asyncio.subprocess.Process:
    log.debug("spawn: %s", " ".join(cmd))
    return await asyncio.create_subprocess_exec(*cmd, **kwargs)


async def _teardown(session: RdpSession) -> None:
    for proc in reversed(session.processes):
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
    for proc in reversed(session.processes):
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=5)
    for proc in session.processes:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
    with contextlib.suppress(OSError):
        os.unlink(f"/tmp/.X11-unix/X{session.display}")
    session.processes.clear()


async def start_session(host: str, port: int | None, username: str, password: str) -> RdpSession:
    """Menyalakan Xvfb + xfreerdp + x11vnc untuk satu target RDP."""
    if not password:
        raise RdpError("Gateway ini tidak punya kredensial untuk dipakai.")

    port = port or RDP_PORT_DEFAULT

    xvfb_bin = _binary("Xvfb")
    x11vnc_bin = _binary("x11vnc")
    rdp_bin = _binary("xfreerdp3") if shutil.which("xfreerdp3") else _binary("xfreerdp")

    display = DISPLAY_BASE
    while display < DISPLAY_BASE + 40 and _display_in_use(display):
        display += 1
    if _display_in_use(display):
        raise RdpError("Tidak ada display X virtual yang bebas.")

    vnc_port = _free_vnc_port()
    session = RdpSession(
        session_id=secrets.token_urlsafe(18),
        host=host,
        port=port,
        vnc_port=vnc_port,
        display=display,
    )

    env = {**os.environ, "DISPLAY": f":{display}"}

    xvfb = await _spawn(
        [xvfb_bin, f":{display}", "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
        env=env,
    )
    session.processes.append(xvfb)

    if not await _wait_for(lambda: _display_in_use(display), timeout=15):
        await _teardown(session)
        raise RdpError("Xvfb gagal siap dalam 15 detik.")

    # x11vnc mengekspor display X sebagai server VNC, hanya listens di loopback
    # sehingga tidak bisa diakses dari luar container.
    #
    # Clipboard: FreeRDP (+clipboard) memakai selektor X CLIPBOARD, jadi x11vnc
    # juga harus memakai CLIPBOARD saja. PRIMARY dipakai x11vnc sebagai
    # fallback untuk clipboard teks biasa dan bisa menimpa isi clipboard RDP
    # dengan string kosong — karena itu dinonaktifkan.
    x11vnc = await _spawn(
        [
            x11vnc_bin,
            "-display",
            f":{display}",
            "-rfbport",
            str(vnc_port),
            "-localhost",
            "-forever",
            "-shared",
            "-nopw",
            "-quiet",
            "-xkb",
            "-noprimary",
            "-nosetprimary",
        ],
        env=env,
    )
    session.processes.append(x11vnc)

    def vnc_ready() -> bool:
        with socket.socket() as sock:
            sock.settimeout(0.4)
            try:
                sock.connect(("127.0.0.1", vnc_port))
            except OSError:
                return False
        return True

    if not await _wait_for(vnc_ready, timeout=20):
        await _teardown(session)
        raise RdpError("x11vnc gagal siap dalam 20 detik.")

    # Kredensial lewat stdin, bukan argumen proses: argumen bisa dibaca siapa
    # pun yang bisa melihat /proc.
    #
    # Dengan `/u:` sudah diisi, FreeRDP membaca sisanya dari stdin dalam
    # urutan: domain, lalu password — bukan username, domain, password.
    # FreeRDP 3 memakai sintaks "+opsi" untuk flag boolean.
    rdp_args = [
        rdp_bin,
        f"/v:{host}:{port}",
        f"/u:{username}",
        "/from-stdin",
        "/cert:ignore",
        "/f",
        "+clipboard",
        "+auto-reconnect",
        # Tanpa ini FreeRDP mencoba Kerberos lebih dulu dan gagal (tidak ada
        # KDC di jaringan lab), sehingga NTLM tidak pernah dipakai.
        "/auth-pkg-list:!kerberos",
        "/log-level:ERROR",
    ]
    # stderr ditulis ke file, bukan PIPE: kalau xfreerdp menulis besar tanpa
    # consumer, pipe penuh dan prosesnya tertahan.
    stderr_file = tempfile.TemporaryFile()
    rdp = await _spawn(
        rdp_args,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=stderr_file,
    )
    session.processes.append(rdp)

    try:
        rdp.stdin.write(f"\n{password}\n".encode())
        await rdp.stdin.drain()
        rdp.stdin.close()
    except (BrokenPipeError, ConnectionResetError):
        pass

    # Kalau xfreerdp keluar dalam 12 detik (kredensial ditolak, host mati),
    # sesi tidak berguna — lempar error supaya browser bisa menampilkan
    # penyebabnya.
    try:
        await asyncio.wait_for(rdp.wait(), timeout=12)
    except asyncio.TimeoutError:
        pass
    else:
        detail = ""
        with contextlib.suppress(Exception):
            stderr_file.seek(0)
            lines = stderr_file.read().decode(errors="replace").strip().splitlines()
            # Baris paling useful biasanya yang menyebut ERRCONNECT atau
            # credential; baris terakhir sering cuma efek samping.
            useful = [ln for ln in lines if "ERRCONNECT" in ln or "logon" in ln.lower()]
            detail = (useful[-1] if useful else (lines[-1] if lines else "")).strip()
        await _teardown(session)
        raise RdpError(detail or f"xfreerdp keluar dengan kode {rdp.returncode}.")

    _sessions[session.session_id] = session
    log.info(
        "sesi RDP disiapkan: %s@%s:%s display=:%s vnc=%s session=%s",
        username,
        host,
        port,
        display,
        vnc_port,
        session.session_id,
    )
    return session


def get_session(session_id: str) -> RdpSession | None:
    session = _sessions.get(session_id)
    if session is None:
        return None
    session.last_used = time.time()
    return session


def get_session_by_token(token: str) -> RdpSession | None:
    """Sesi RDP yang masih hidup untuk token sesi gateway ini, kalau ada."""
    session_id = _sessions_by_token.get(token)
    if not session_id:
        return None
    session = _sessions.get(session_id)
    if session is None:
        _sessions_by_token.pop(token, None)
        return None
    session.last_used = time.time()
    return session


async def close_session(session_id: str) -> None:
    session = _sessions.pop(session_id, None)
    if session is not None:
        for token, sid in list(_sessions_by_token.items()):
            if sid == session_id:
                _sessions_by_token.pop(token, None)
        await _teardown(session)


async def reap_expired() -> None:
    """Sapu sesi yang sudah lama tidak dipakai.

    `last_used` disegarkan selama stream VNC hidup, jadi sesi yang sedang
    dipakai user tidak ikut tersapu walau tidak ada attach baru.
    """
    now = time.time()
    for session_id, session in list(_sessions.items()):
        if now - session.last_used > SESSION_TTL_SECONDS:
            _sessions.pop(session_id, None)
            for token, sid in list(_sessions_by_token.items()):
                if sid == session_id:
                    _sessions_by_token.pop(token, None)
            await _teardown(session)
            log.info("sesi RDP kedaluwarsa: %s", session_id)


async def _attach(websocket, session: RdpSession) -> None:
    """Bridge WebSocket ↔ TCP x11vnc (stream VNC mentah)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", session.vnc_port)

    async def heartbeat() -> None:
        # Reaper menyapu sesi yang `last_used`-nya sudah tua. Stream VNC
        # yang sedang hidup harus terus menandainya sebagai dipakai,
        # kalau tidak sesi user akan dibunuh di tengah kerja.
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            current = _sessions.get(session.session_id)
            if current is not None:
                current.last_used = time.time()

    async def ws_to_tcp() -> None:
        try:
            while True:
                data = await websocket.receive_bytes()
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    async def tcp_to_ws() -> None:
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                await websocket.send_bytes(data)
        except Exception:
            pass

    await asyncio.gather(
        heartbeat(), ws_to_tcp(), tcp_to_ws(), return_exceptions=True
    )
    with contextlib.suppress(Exception):
        writer.close()


app = FastAPI(title="SINF Gate RDP Worker", docs_url=None, redoc_url=None)


def _authorized(token: str | None) -> bool:
    return bool(WORKER_TOKEN) and token == WORKER_TOKEN


@app.get("/healthz", response_class=PlainTextResponse)
async def healthz() -> str:
    return "ok"


@app.post("/sessions")
async def create_session(request: dict, x_worker_token: str | None = Header(default=None)) -> JSONResponse:
    if not _authorized(x_worker_token):
        return JSONResponse({"error": "Token worker tidak valid."}, status_code=403)

    host = request.get("host") or ""
    username = request.get("username") or ""
    password = request.get("password") or ""
    port = request.get("port")
    token = request.get("token") or ""

    if not host:
        return JSONResponse({"error": "Host target tidak diberikan."}, status_code=400)

    # Sesi yang masih hidup untuk token ini dipakai ulang: reload halaman tidak
    # boleh memaksa login ulang ke Windows.
    if token:
        existing = get_session_by_token(token)
        if existing is not None:
            log.info("sesi RDP dipakai ulang: session=%s", existing.session_id)
            return JSONResponse({"session_id": existing.session_id})

    try:
        session = await start_session(host, port, username, password)
    except RdpError as exc:
        log.warning("gagal menyiapkan sesi RDP: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=502)

    if token:
        _sessions_by_token[token] = session.session_id

    return JSONResponse({"session_id": session.session_id})


@app.delete("/sessions/{session_id}")
async def delete_session(
    session_id: str, x_worker_token: str | None = Header(default=None)
) -> JSONResponse:
    if not _authorized(x_worker_token):
        return JSONResponse({"error": "Token worker tidak valid."}, status_code=403)
    await close_session(session_id)
    return JSONResponse({"ok": True})


@app.delete("/sessions-by-token/{token}")
async def delete_session_by_token(
    token: str, x_worker_token: str | None = Header(default=None)
) -> JSONResponse:
    """Tutup sesi RDP milik token sesi gateway tertentu.

    Dipanggil proxy saat user menekan "Putuskan sesi" — tanpa ini sesi
    Windows di target masih hidup sampai reaper menyapuinya.
    """
    if not _authorized(x_worker_token):
        return JSONResponse({"error": "Token worker tidak valid."}, status_code=403)
    session_id = _sessions_by_token.get(token)
    if not session_id:
        return JSONResponse({"ok": True, "closed": False})
    await close_session(session_id)
    log.info("sesi RDP dicabut: session=%s", session_id)
    return JSONResponse({"ok": True, "closed": True})


@app.websocket("/vnc/{session_id}")
async def vnc_ws(websocket: WebSocket, session_id: str) -> None:
    token = websocket.query_params.get("token", "")
    if not _authorized(token):
        await websocket.close(code=4403)
        return

    session = get_session(session_id)
    if session is None:
        await websocket.close(code=4404)
        return

    await websocket.accept()
    log.info("VNC attach: session=%s %s:%s", session_id, session.host, session.port)
    try:
        await _attach(websocket, session)
    except WebSocketDisconnect:
        pass


@app.on_event("startup")
async def _start_reaper() -> None:
    async def loop() -> None:
        while True:
            await asyncio.sleep(60)
            with contextlib.suppress(Exception):
                await reap_expired()

    asyncio.create_task(loop())
