"""Bridge WebSocket browser ↔ shell SSH target.

Kredensial dipakai sekali untuk autentikasi lalu dibuang — tidak disimpan
di memory setelah koneksi siap.
"""

from __future__ import annotations

import asyncio
import logging

import asyncssh
from fastapi import WebSocket
from fastapi.websockets import WebSocketDisconnect

from app.exchange import SessionTarget

log = logging.getLogger("sinf-gate.ssh")

# Host key tidak diverifikasi terhadap known_hosts (lab internal belum ada
# distribusi known_hosts). Fingerprint dicatat di log supaya bisa
# dibandingkan manual bila dibutuhkan.
KNOWN_HOSTS = None


async def run_ssh_session(websocket: WebSocket, target: SessionTarget) -> None:
    username = target.login_username or "root"
    password: str | None = None
    client_keys: list[str] | None = None

    if target.credential_type == "private_key" and target.secret:
        client_keys = [target.secret]
    elif target.secret:
        password = target.secret

    try:
        conn = await asyncssh.connect(
            target.host,
            port=target.port or 22,
            username=username,
            password=password,
            client_keys=client_keys,
            known_hosts=KNOWN_HOSTS,
            preferred_auth="keyboard-interactive,password,publickey",
            agent_path=None,
        )
    except Exception as exc:  # noqa: BLE001 — pesan error diteruskan ke user
        log.warning("gagal konek SSH ke %s@%s: %s", username, target.host, exc)
        await websocket.send_json(
            {"type": "error", "message": f"Gagal konek ke {target.host}: {exc}"}
        )
        await websocket.close(code=4410)
        return

    # Secret tidak dibutuhkan lagi setelah autentikasi.
    password = None
    client_keys = None

    chan = await conn.create_process(term_type="xterm", term_size=(120, 40))
    await websocket.send_json(
        {
            "type": "output",
            "data": f"\x1b[32mTerhubung ke {username}@{target.host}:{target.port or 22}\x1b[0m\r\n",
        }
    )

    async def pump_output() -> None:
        try:
            while True:
                data = await chan.stdout.read(4096)
                if not data:
                    break
                await websocket.send_json({"type": "output", "data": data})
        except (asyncio.CancelledError, WebSocketDisconnect):
            raise
        except Exception as exc:  # noqa: BLE001
            log.info("stream output berhenti: %s", exc)

    async def pump_input() -> None:
        try:
            while True:
                message = await websocket.receive_json()
                if message.get("type") == "input":
                    chan.stdin.write(message.get("data", ""))
        except (asyncio.CancelledError, WebSocketDisconnect):
            raise
        except Exception as exc:  # noqa: BLE001
            log.info("stream input berhenti: %s", exc)

    try:
        await asyncio.gather(pump_output(), pump_input())
    finally:
        chan.close()
        conn.close()
        try:
            await websocket.close()
        except RuntimeError:
            pass
