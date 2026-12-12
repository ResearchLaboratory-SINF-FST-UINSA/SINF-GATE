"""SINF Gate — proxy Remote Gateway.

Tugas service ini (sisi "proksi"), bukan otorisasi:

1. Menerima token sesi yang dibuat backend SINF One Gate.
2. Menukar token → kredensial (host, port, username, secret) lewat endpoint
   internal backend yang dilindungi header `X-Service-Token`.
3. Membuka koneksi ke target milik user dan menyalakan display-nya di browser:
   SSH lewat web terminal (xterm.js), RDP lewat noVNC (VNC mentah di-bridge
   ke WebSocket).

Aturan main:
- Secret hanya hidup di memory service ini. Tidak pernah ditulis ke disk,
  tidak pernah dikirim ke browser.
- Token sesi selalu berumur pendek (default 15 menit) dan mati begitu
  kredensial dirotasi (claim `cv` tidak cocok).
- Proxy tidak pernah bicara langsung dengan database.

Env:
- BACKEND_URL          → base URL backend SINF One Gate (mis. http://75.75.75.200:8001)
- GATEWAY_SERVICE_TOKEN → shared secret yang sama dengan backend
- RDP_WORKER_URL       → base URL worker RDP (default http://127.0.0.1:8091)
- RDP_WORKER_TOKEN     → shared secret proxy ↔ worker RDP
- LISTEN_PORT          → port HTTP service ini (default 8090)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from app import rdp_bridge
from app import exchange
from app.exchange import ExchangeError, exchange_session
from app.ssh_bridge import run_ssh_session

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("sinf-gate")

STATIC_DIR = Path(__file__).parent / "static"
SESSION_PAGE_PATH = STATIC_DIR / "session.html"


app = FastAPI(title="SINF Gate", docs_url=None, redoc_url=None)


class NoCacheStaticFiles(StaticFiles):
    """Aset statis tanpa cache jangka panjang.

    Halaman sesi sering diperbarui saat UI berubah. Tanpa `no-store`, CDN
    (Cloudflare) menahan CSS/JS versi lama selama berjam-jam sehingga browser
    menampilkan tampilan yang tidak cocok dengan HTML baru.
    """

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        return response


app.mount("/static", NoCacheStaticFiles(directory=STATIC_DIR), name="static")


@app.get("/healthz", response_class=PlainTextResponse)
async def healthz() -> str:
    return "ok"


@app.get("/")
async def index() -> JSONResponse:
    return JSONResponse(
        {
            "service": "SINF Gate — Remote Gateway proxy",
            "endpoints": {
                "healthz": "/healthz",
                "session": "/session/{token}",
                "websocket": "/ws/{token}",
                "vnc": "/vnc/{session_id}",
            },
        }
    )


@app.get("/api/session-meta")
async def session_meta(token: str) -> JSONResponse:
    """Info target untuk memilih adapter (tanpa secret).

    Sertakan masa berlaku sesi supaya browser bisa menampilkan hit
    mundur yang nyata dan menyegarkan sesi sebelum batas idle tercapai.
    """
    try:
        target = await exchange_session(token)
    except ExchangeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    expires_at = 0
    hard_expires_at = 0
    try:
        refreshed = await exchange.refresh_session(token)
        expires_at = int(refreshed.get("expires_at") or 0)
        hard_expires_at = int(refreshed.get("hard_expires_at") or 0)
    except exchange.ExchangeError:
        # Gagal menyegarkan bukan berarti target tidak ada; halaman tetap
        # dibuka, tapi hit mundur tetap berjalan dari batas yang diketahui.
        pass

    return JSONResponse(
        {
            "gateway_type": target.gateway_type,
            "name": target.name,
            "host": target.host,
            "port": target.port,
            "login_username": target.login_username,
            "expires_at": expires_at,
            "hard_expires_at": hard_expires_at,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/rdp/start")
async def rdp_start(request: Request) -> JSONResponse:
    """Siapkan sesi RDP (Xvfb + xfreerdp + x11vnc) dan kembalikan id sesi."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Body permintaan tidak valid."}, status_code=400)

    token = body.get("token", "") if isinstance(body, dict) else ""
    if not token or not isinstance(token, str):
        return JSONResponse({"error": "Token sesi tidak diberikan."}, status_code=400)

    try:
        target = await exchange_session(token)
    except ExchangeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    if target.gateway_type != "rdp":
        return JSONResponse(
            {"error": f"Tipe gateway '{target.gateway_type}' bukan RDP."}, status_code=400
        )

    try:
        session_id = await rdp_bridge.start_session(target, token=token)
    except rdp_bridge.RdpError as exc:
        log.warning("gagal menyiapkan sesi RDP: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=502)

    return JSONResponse({"session_id": session_id})


@app.post("/api/session/refresh")
async def session_refresh(request: Request) -> JSONResponse:
    """Perpanjang masa hidup idle sesi.

    Dipanggil browser saat halaman sesi mendekati batas idle, supaya user
    tidak kehilangan sesi di tengah kerja. Batas mutlak token tidak
    digeser — token bocor tetap punya umur maksimum yang pasti.
    """
    token = await _token_from_body(request)
    if not token:
        return JSONResponse({"error": "Token sesi tidak diberikan."}, status_code=400)

    try:
        data = await exchange.refresh_session(token)
    except exchange.ExchangeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    return JSONResponse(
        {
            "expires_at": data.get("expires_at"),
            "hard_expires_at": data.get("hard_expires_at"),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/session/close")
async def session_close(request: Request) -> JSONResponse:
    """Putuskan sesi.

    Minta backend mencabut token sesi (supaya URL sesi tidak bisa dipakai
    siapa pun lagi) dan tutup sesi RDP di worker (supaya sesi Windows di
    target ikut mati, bukan menunggu reaper).
    """
    token = await _token_from_body(request)
    if not token:
        return JSONResponse({"error": "Token sesi tidak diberikan."}, status_code=400)

    revoked = True
    detail = ""
    try:
        await exchange.close_session(token)
    except exchange.ExchangeError as exc:
        revoked = False
        detail = str(exc)

    closed_rdp = await rdp_bridge.close_session_by_token(token)

    return JSONResponse(
        {"revoked": revoked, "rdp_closed": closed_rdp, "detail": detail},
        headers={"Cache-Control": "no-store"},
    )


async def _token_from_body(request: Request) -> str:
    try:
        body = await request.json()
    except Exception:
        return ""
    if not isinstance(body, dict):
        return ""
    token = body.get("token", "")
    return token if isinstance(token, str) else ""


@app.get("/session/{token}", response_class=HTMLResponse)
async def session_page(token: str) -> HTMLResponse:
    """Halaman sesi. Token ada di URL agar tidak perlu round-trip tambahan
    sebelum koneksi dibuka."""
    return HTMLResponse(
        _render_session_page(token),
        headers={
            # Token ada di URL: jangan di-cache dan jangan bocor lewat Referer.
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )

@app.websocket("/ws/{token}")
async def session_ws(websocket: WebSocket, token: str) -> None:
    await websocket.accept()

    try:
        target = await exchange_session(token)
    except ExchangeError as exc:
        log.warning("session exchange gagal: %s", exc)
        await websocket.send_json({"type": "error", "message": str(exc)})
        await websocket.close(code=4401)
        return

    log.info(
        "sesi dibuka: type=%s host=%s:%s user=%s",
        target.gateway_type,
        target.host,
        target.port,
        target.login_username,
    )

    if target.gateway_type == "rdp":
        await websocket.send_json(
            {
                "type": "error",
                "message": (
                    "Sesi RDP dibuka lewat halaman sesi, bukan lewat terminal. "
                    "Muat ulang halaman sesi."
                ),
            }
        )
        await websocket.close(code=4400)
        return

    if target.gateway_type != "ssh":
        await websocket.send_json(
            {
                "type": "error",
                "message": (
                    f"Adapter untuk tipe '{target.gateway_type}' belum tersedia di proxy. "
                    "Saat ini baru SSH dan RDP yang didukung."
                ),
            }
        )
        await websocket.close(code=4400)
        return

    try:
        await run_ssh_session(websocket, target)
    except WebSocketDisconnect:
        pass


@app.websocket("/vnc/{session_id}")
async def vnc_ws(websocket: WebSocket, session_id: str) -> None:
    """Bridge VNC mentah (x11vnc) ke browser.

    Validasi sesi dilakukan worker, jadi proxy tidak perlu menyimpan peta
    sesi: restart proxy tidak membuat sesi yang masih hidup jadi tak terjangkau.
    """
    await websocket.accept()
    log.info("VNC attach: session=%s", session_id)
    try:
        await rdp_bridge.attach(websocket, session_id)
    except WebSocketDisconnect:
        pass
    # Sesi RDP tidak langsung dimatikan saat browser menutup koneksi: reload
    # halaman akan memakai sesi yang sama. Masa hidup dibatasi reaper worker.


# ---------------------------------------------------------------------------
# Halaman sesi
# ---------------------------------------------------------------------------


_static_version_cache: str | None = None


def _static_version() -> str:
    """Versi aset statis, diturunkan dari isi file.

    URL aset diberi `?v=<versi>` supaya CDN dan browser tidak memakai versi
    lama: halaman sesi berubah sering, dan CSS versi lama membuat tampilan
    berantakan (ikon tanpa ukuran, panel meleset).
    """
    global _static_version_cache
    if _static_version_cache is None:
        digest = hashlib.sha256()
        for path in sorted(STATIC_DIR.rglob("*")):
            if path.is_file():
                digest.update(path.name.encode())
                digest.update(path.read_bytes())
        _static_version_cache = digest.hexdigest()[:12]
    return _static_version_cache


def _render_session_page(token: str) -> str:
    """Halaman sesi + token yang disisipkan sebagai literal JS.

    Token di-escape supaya tidak bisa menutup tag <script> lebih awal.
    """
    html = SESSION_PAGE_PATH.read_text(encoding="utf-8")
    safe = json.dumps(token).replace("<", "\\u003c")
    version = _static_version()
    script = (
        "<script>window.__SESSION_TOKEN__ = " + safe + ";"
        "window.__STATIC_VERSION__ = " + json.dumps(version) + ";</script>"
    )
    html = html.replace("</head>", script + "\n</head>")

    html = re.sub(r'(/static/[A-Za-z0-9._/-]+?)(["\'?])', rf"\1?v={version}\2", html)
    return html
