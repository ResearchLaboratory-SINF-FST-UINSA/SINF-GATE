"""Adapter RDP sisi proxy.

Proxy utama tidak menjalankan klien RDP; itu tugasnya `app.rdp_worker` yang
dipakai pada service terpisah di jaringan bridge. Alasannya: koneksi ke port
RDP target dari namespace *host* menggantung di tahap negosiasi X.224 (TCP
connect berhasil, tapi server tidak pernah menjawab), sedangkan dari namespace
*bridge* lancar. Jadi yang menjalankan `xfreerdp` harus hidup di bridge.

Proxy talking ke worker lewat loopback:

    POST /sessions      → mulai sesi RDP (host, port, username, password, token)
    WS   /vnc/{id}      → stream VNC mentah untuk browser (noVNC)

Worker adalah satu-satunya sumber kebenaran tentang sesi yang hidup: proxy
tidak menyimpan peta sesinya sendiri, sehingga restart proxy tidak membuat
sesi yang masih hidup di worker menjadi tidak terjangkau.

Kredensial hanya travels di jaringan loopback host dan hanya sampai ke
service proxy — tidak pernah ke browser dan tidak pernah ke admin.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from urllib.parse import quote

import httpx

from app.exchange import SessionTarget

log = logging.getLogger("sinf-gate.rdp")

WORKER_URL = os.getenv("RDP_WORKER_URL", "http://127.0.0.1:8091").rstrip("/")
WORKER_TOKEN = os.getenv("RDP_WORKER_TOKEN", "")
RDP_PORT_DEFAULT = 3389

# Batas waktu total saat menyiapkan sesi di worker: Xvfb (15s) + x11vnc (20s)
# + jendela login FreeRDP (12s), plus cadangan.
START_TIMEOUT_SECONDS = 90


class RdpError(Exception):
    """Gagal menyiapkan sesi RDP (auth ditolak, tool tidak ada, dll)."""


async def start_session(target: SessionTarget, token: str = "") -> str:
    """Minta worker menyiapkan sesi RDP untuk target ini dan kembalikan id sesi.

    Sesi yang masih hidup untuk token yang sama dipakai ulang, supaya reload
    halaman tidak memaksa login ulang ke Windows.
    """
    if not target.secret:
        raise RdpError("Gateway ini tidak punya kredensial untuk dipakai.")

    payload = {
        "host": target.host,
        "port": target.port or RDP_PORT_DEFAULT,
        "username": target.login_username or "",
        "password": target.secret,
        "token": token,
    }

    try:
        async with httpx.AsyncClient(timeout=START_TIMEOUT_SECONDS) as client:
            resp = await client.post(
                f"{WORKER_URL}/sessions",
                json=payload,
                headers={"X-Worker-Token": WORKER_TOKEN},
            )
    except httpx.HTTPError as exc:
        raise RdpError(f"Tidak bisa menghubungi worker RDP: {exc}") from exc

    if resp.status_code != 200:
        detail = ""
        with contextlib.suppress(Exception):
            detail = resp.json().get("error", "")
        raise RdpError(detail or f"Worker RDP menolak permintaan (HTTP {resp.status_code}).")

    try:
        session_id = resp.json()["session_id"]
    except Exception as exc:
        raise RdpError("Balasan worker RDP tidak lengkap.") from exc

    log.info(
        "sesi RDP disiapkan di worker: %s@%s:%s session=%s",
        payload["username"],
        payload["host"],
        payload["port"],
        session_id,
    )
    return session_id


async def close_session_by_token(token: str) -> bool:
    """Tutup sesi RDP milik token sesi gateway ini.

    Dipanggil proxy saat user menekan "Putuskan sesi". Tanpa ini sesi
    Windows di target masih hidup sampai reaper menyapuinya (15 menit),
    dan siapa pun yang menyimpan URL sesi bisa masuk lagi.
    """
    if not token:
        return False
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.delete(
                f"{WORKER_URL}/sessions-by-token/{quote(token, safe='')}",
                headers={"X-Worker-Token": WORKER_TOKEN},
            )
    except httpx.HTTPError as exc:
        log.warning("gagal menutup sesi RDP di worker: %s", exc)
        return False

    if resp.status_code != 200:
        log.warning("worker RDP menolak permintaan tutup sesi: HTTP %s", resp.status_code)
        return False

    try:
        return bool(resp.json().get("closed"))
    except Exception:
        return False


async def attach(websocket, session_id: str) -> None:
    """Bridge WebSocket browser ↔ WebSocket worker (stream VNC mentah).

    Keberadaan sesi divalidasi worker; kalau tidak dikenal, worker menutup
    koneksi dan proxy meneruskan kode close yang sama ke browser supaya
    noVNC bisa menampilkan "sesi tidak ditemukan" alih-alih diam saja.
    """
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed

    worker_url = WORKER_URL.replace("http://", "ws://").replace("https://", "wss://")
    uri = f"{worker_url}/vnc/{session_id}?token={WORKER_TOKEN}"

    async with connect(uri, max_size=None) as worker_ws:

        async def browser_to_worker() -> None:
            try:
                while True:
                    data = await websocket.receive_bytes()
                    if not data:
                        break
                    await worker_ws.send(data)
            except Exception:
                pass

        async def worker_to_browser() -> None:
            try:
                while True:
                    data = await worker_ws.recv()
                    if isinstance(data, str):
                        data = data.encode()
                    if not data:
                        break
                    await websocket.send_bytes(data)
            except ConnectionClosed as exc:
                # Worker menutup sesi (mis. tidak dikenal / kedaluwarsa).
                code = exc.rcvd.code if exc.rcvd else 1011
                with contextlib.suppress(Exception):
                    await websocket.close(code=code)
            except Exception:
                pass

        await asyncio.gather(browser_to_worker(), worker_to_browser(), return_exceptions=True)
