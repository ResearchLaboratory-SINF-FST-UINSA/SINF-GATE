"""Tukar token sesi → kredensial gateway lewat backend SINF One Gate.

Backend memverifikasi signature token, masa berlaku, dan versi kredensial;
proxy tidak memegang kunci enkripsi apa pun. Semua error dari backend
disampaikan apa adanya ke browser (tanpa membocorkan secret).
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

import httpx

BACKEND_URL = os.getenv("BACKEND_URL", "http://127.0.0.1:8001").rstrip("/")
SERVICE_TOKEN = os.getenv("GATEWAY_SERVICE_TOKEN", "")
# Prefix route API backend — harus sama dengan API_PREFIX di backend
# (sinf-auth), kalau tidak tukar token akan 404.
API_PREFIX = os.getenv("API_PREFIX", "/api").rstrip("/") or "/api"
EXCHANGE_PATH = f"{API_PREFIX}/gateways/internal/session-exchange"
REFRESH_PATH = f"{API_PREFIX}/gateways/internal/session-refresh"
CLOSE_PATH = f"{API_PREFIX}/gateways/internal/session-close"

# Halaman sesi butuh info target (untuk memilih adapter) sebelum membuka
# WebSocket, dan RDP butuh target lagi saat menyiapkan sesi. Cache singkat
# supaya satu klik "Buka Sesi" tidak menghasilkan dua kali tukar token
# (backend menulis audit log tiap penukaran).
CACHE_TTL_SECONDS = 120
_cache: dict[str, tuple[float, "SessionTarget"]] = {}


class ExchangeError(Exception):
    """Token tidak bisa ditukar (tidak valid, kadaluarsa, atau ditolak)."""


@dataclass(slots=True)
class SessionTarget:
    gateway_id: str
    gateway_type: str
    name: str | None
    host: str
    port: int | None
    login_username: str | None
    credential_type: str | None
    secret: str | None


async def exchange_session(token: str) -> SessionTarget:
    cached = _cache.get(token)
    if cached and time.time() - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    if not SERVICE_TOKEN:
        raise ExchangeError("Service proxy belum dikonfigurasi (GATEWAY_SERVICE_TOKEN kosong).")

    payload = {"token": token}
    headers = {"X-Service-Token": SERVICE_TOKEN}

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{BACKEND_URL}{EXCHANGE_PATH}", json=payload, headers=headers
            )
    except httpx.HTTPError as exc:
        raise ExchangeError(f"Tidak bisa menghubungi backend: {exc}") from exc

    if resp.status_code != 200:
        detail = _extract_detail(resp)
        raise ExchangeError(detail or f"Backend menolak tukar token (HTTP {resp.status_code}).")

    data = resp.json()
    target = SessionTarget(
        gateway_id=data.get("gateway_id", ""),
        gateway_type=data.get("gateway_type", ""),
        name=data.get("name"),
        host=data.get("host", ""),
        port=data.get("port"),
        login_username=data.get("login_username"),
        credential_type=data.get("credential_type"),
        secret=data.get("secret"),
    )
    _cache[token] = (time.time(), target)
    return target


def _extract_detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:200]
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, str):
            return detail
    return ""


async def _post_internal(path: str, token: str) -> dict:
    """Kirim POST ke endpoint internal backend (dilindungi service-token)."""
    if not SERVICE_TOKEN:
        raise ExchangeError("Service proxy belum dikonfigurasi (GATEWAY_SERVICE_TOKEN kosong).")

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{BACKEND_URL}{path}",
                json={"token": token},
                headers={"X-Service-Token": SERVICE_TOKEN},
            )
    except httpx.HTTPError as exc:
        raise ExchangeError(f"Tidak bisa menghubungi backend: {exc}") from exc

    if resp.status_code != 200:
        detail = _extract_detail(resp)
        raise ExchangeError(detail or f"Backend menolak (HTTP {resp.status_code}).")
    return resp.json()


async def refresh_session(token: str) -> dict:
    """Perpanjang masa hidup idle sesi di backend.

    Dipanggil saat halaman sesi sudah aktif dan mendekati batas idle,
    supaya user tidak kehilangan sesi di tengah kerja.
    """
    return await _post_internal(REFRESH_PATH, token)


async def close_session(token: str) -> dict:
    """Cabut sesi di backend.

    Setelah ini token tidak bisa lagi menukar kredensial — termasuk oleh
    siapa pun yang menyimpan URL sesi.
    """
    return await _post_internal(CLOSE_PATH, token)
