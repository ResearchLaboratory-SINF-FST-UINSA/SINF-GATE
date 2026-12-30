# SINF Gate — proxy Remote Gateway

Service terpisah dari **SINF One Gate Auth** (`sinf-auth`). Tugasnya satu:
menerima token sesi dari browser, menukarnya dengan kredensial (di backend),
lalu membuka koneksi ke target milik user dan menyalakan sesinya di browser.

```
Browser (sinflab.my.id)
  │  POST /api/gateways/{id}/session  → backend → token 15 menit
  ▼
https://gw.sinflab.my.id/session/<token>
  │  tunnel Cloudflare
  ▼
SINF Gate (port 8090, host network)
  │  POST /api/gateways/internal/session-exchange  (X-Service-Token)
  │  → secret + host + username
  ├──► SSH shell ke target  ──► xterm.js di browser
  └──► POST /sessions ke worker ──► xfreerdp3 → target RDP
                                     Xvfb ← x11vnc ──► noVNC di browser
```

## Aturan main

- **Secret tidak pernah sampai ke browser.** Minta hanya ke backend lewat
  endpoint internal yang dilindungi `X-Service-Token`.
- **Token sesi berumur pendek** (default 15 menit) dan mati otomatis begitu
  kredensial dirotasi (backend menolak token dengan `cv` yang tidak cocok).
- **Proxy tidak pegang database.** Satu-satunya sumber kebenaran tetap
  backend SINF One Gate.

## Dua service, dua jaringan

| Service | Jaringan | Tugas |
|---|---|---|
| `sinf-gate` | `network_mode: host` | tukar token,SSH adapter, relay VNC ke browser |
| `sinf-gate-rdp` | bridge | menjalankan `xfreerdp3` + Xvfb + x11vnc |

Pembagian ini bukan pilihan gaya: **koneksi ke port RDP target dari
namespace host menggantung di tahap negosiasi X.224** (TCP connect berhasil,
tapi server tidak pernah menjawab), sedangkan dari namespace bridge lancar.
Jadi yang menjalankan `xfreerdp` harus hidup di bridge, sementara proxy utama
tetap di host network supaya tetap menerima trafik dari tunnel Cloudflare.

Proxy dan worker bicara lewat loopback host (`127.0.0.1:8091`) dengan header
`X-Worker-Token`. Worker RDP adalah satu-satunya sumber kebenaran tentang
sesi yang hidup — proxy tidak menyimpan peta sesinya sendiri, sehingga restart
proxy tidak membuat sesi yang masih hidup menjadi tidak terjangkau.

## Menjalankan

```bash
cd /home/sinf10/deploy/prod/sinf-gate
cp .env.example .env   # isi GATEWAY_SERVICE_TOKEN, RDP_WORKER_TOKEN, BACKEND_URL, LISTEN_PORT, RDP_WORKER_PORT
docker compose up -d --build
curl -fsS http://127.0.0.1:8090/healthz   # proxy
curl -fsS http://127.0.0.1:8091/healthz   # worker RDP
```

Env:

| Variabel | Wajib | Default | Keterangan |
|---|---|---|---|
| `BACKEND_URL` | ya | — | backend SINF One Gate. **Pakai `127.0.0.1` kalau satu host** — lihat catatan hairpin di bawah |
| `API_PREFIX` | ya | — | prefix route API backend, **harus sama** dengan `API_PREFIX` di stack sinf-auth |
| `GATEWAY_SERVICE_TOKEN` | ya | — | **wajib**, sama dengan nilai di backend |
| `RDP_WORKER_TOKEN` | ya | — | **wajib**, shared secret proxy ↔ worker |
| `LISTEN_PORT` | ya | — | port HTTP service proxy |
| `RDP_WORKER_PORT` | ya | — | port worker RDP |
| `RDP_WORKER_URL` | tidak | `http://127.0.0.1:${RDP_WORKER_PORT}` | worker RDP |
| `LOG_LEVEL` | tidak | `INFO` | |

> **Semua port ada di `.env`** — compose tidak punya default port lagi. Kalau
> env file lupa diisi, compose menolak dengan pesan jelas
> (`LISTEN_PORT wajib diisi`), bukan diam-diam bind port yang salah.

> **`API_PREFIX` harus sama persis dengan stack sinf-auth.** Gate memanggil
> backend di `{API_PREFIX}/gateways/internal/session-exchange` (dan
> `session-refresh` / `session-close`). Kalau prefixnya beda, tukar token
> akan 404.

> **`BACKEND_URL` jangan pakai IP publik host kalau satu host.** Service
> `sinf-gate` jalan dengan `network_mode: host`, jadi request-nya keluar dari
> host network namespace. Kalau tujuannya IP publik host sendiri, paketnya
> masuk ke hairpin NAT dan biasanya diblokir (timeout). Pakai
> `http://127.0.0.1:<port>` — tidak lewat hairpin, selalu aman.
> Kalau backend ada di host lain, IP/host host itu boleh.

## Deploy di Portainer

Image dibangun GitHub Actions (`.github/workflows/build.yml`) lalu ditarik dari
`ghcr.io/researchlaboratory-sinf-fst-uinsa/sinf-gate` (tag `latest` / `dev` /
`sha-<commit>`).

1. Registry → add `ghcr.io` (PAT scope `read:packages`).
2. Stacks → Add stack → upload `docker-compose.portainer.yml`.
3. Environment variables → tempel isi `portainer.env.example`.
4. Deploy.

> **Upload `docker-compose.portainer.yml`, BUKAN `docker-compose.yml`.**
> `docker-compose.yml` itu untuk jalankan lokal (`docker compose up`) dan punya
> `build:`. Kalau yang ke-upload file itu, Portainer mencoba build image dan
> gagal dengan:
>
> ```
> compose build operation failed: listing workers for Build:
> failed to list workers: Unavailable: connection error: ...
> ```
>
> Portainer tidak bisa build image — image harus ditarik dari GHCR.

`GATEWAY_SERVICE_TOKEN` di stack ini **harus sama** dengan
`GATEWAY_SERVICE_TOKEN` di stack sinf-auth (backend), kalau tidak tukar token
ditolak.

## Deploy tanpa Portainer (`docker run`)

Kalau Portainer tidak bisa dipakai (mis. image belum ada di registry lokal,
atau build worker bermasalah), pakai skrip `deploy-gate.sh`. Skrip ini
menjalankan dua container persis seperti compose, tapi tanpa Docker Compose.

Di VM baru:

```bash
# 1. Ambil skrip + template env
curl -fsSL -o deploy-gate.sh \
  https://raw.githubusercontent.com/ResearchLaboratory-SINF-FST-UINSA/SINF-GATE/main/deploy-gate.sh
curl -fsSL -o .env \
  https://raw.githubusercontent.com/ResearchLaboratory-SINF-FST-UINSA/SINF-GATE/main/.env.example

# 2. Isi .env (WAJIB: GATEWAY_SERVICE_TOKEN, RDP_WORKER_TOKEN, BACKEND_URL)
nano .env

# 3. Jalankan
chmod +x deploy-gate.sh
./deploy-gate.sh
```

Skrip akan: pull image dari GHCR → jalankan worker RDP (bridge, publish
loopback) → jalankan proxy utama (host network) → tunggu health check →
cetak status.

Perintah manual bila perlu:

```bash
# Worker RDP (bridge, hanya loopback host)
docker run -d --name sinf-gate-rdp --restart unless-stopped \
  -p 127.0.0.1:8091:8091 \
  -e LISTEN_PORT=8091 -e RDP_WORKER_TOKEN=<TOKEN> \
  ghcr.io/researchlaboratory-sinf-fst-uinsa/sinf-gate:latest \
  uvicorn app.rdp_worker:app --host 0.0.0.0 --port 8091 --proxy-headers

# Proxy utama (host network)
docker run -d --name sinf-gate --restart unless-stopped --network host \
  -e BACKEND_URL=http://127.0.0.1:8002 \
  -e API_PREFIX=/api \
  -e GATEWAY_SERVICE_TOKEN=<TOKEN> \
  -e RDP_WORKER_TOKEN=<TOKEN> \
  -e RDP_WORKER_URL=http://127.0.0.1:8091 \
  -e LISTEN_PORT=8090 \
  ghcr.io/researchlaboratory-sinf-fst-uinsa/sinf-gate:latest
```

Cek:

```bash
curl -fsS http://127.0.0.1:8090/healthz   # proxy
curl -fsS http://127.0.0.1:8091/healthz   # worker
docker logs -f sinf-gate
```

> **Host yang sama?** Pakai `BACKEND_URL=http://127.0.0.1:<port>`. Proxy jalan
> dengan `--network host`, jadi akses ke IP publik host sendiri masuk hairpin
> NAT yang diblokir (timeout). Kalau backend ada di host lain, pakai IP host
> itu — tidak ada hairpin.

## Endpoint

| Method | Path | Keterangan |
|---|---|---|
| GET | `/healthz` | health check |
| GET | `/` | info service |
| GET | `/api/session-meta?token=` | metadata target (tanpa secret) |
| GET | `/session/{token}` | halaman sesi |
| POST | `/api/rdp/start` | siapkan sesi RDP di worker |
| WS | `/ws/{token}` | bridge input/output terminal ↔ shell SSH |
| WS | `/vnc/{session_id}` | bridge stream VNC mentah ↔ browser |

## Adapter per tipe gateway

- **SSH** — `app/ssh_bridge.py` (`asyncssh`), web terminal xterm.js.
- **RDP** — `app/rdp_worker.py` (Xvfb + xfreerdp3 + x11vnc), dirender noVNC.

Tipe `db`, `compute`, `containers`, `storage`, `tunnel` dijawab dengan pesan
"adapter belum tersedia". Menambah tipe baru = menulis adapter baru di `app/`
yang mengembalikan stream ke browser.

## Sesi RDP

- `xfreerdp3` membaca kredensial dari **stdin**, bukan argumen proses
  (argumen bisa dibaca siapa pun yang bisa melihat `/proc`). Dengan `/u:`
  sudah diisi, FreeRDP membaca sisanya dari stdin dalam urutan **domain lalu
  password**. Flag boolean FreeRDP 3 memakai sintaks `+opsi`.
- `/auth-pkg-list:!kerberos` memaksa NTLM; tanpa itu FreeRDP mencoba
  Kerberos lebih dulu dan gagal (tidak ada KDC di jaringan lab).
- Clipboard dua arah: FreeRDP (`+clipboard`) ↔ selektor X `CLIPBOARD` ↔
  x11vnc ↔ noVNC. x11vnc dijalankan dengan `-noprimary -nosetprimary` supaya
  selektor `PRIMARY` tidak menimpa isi clipboard RDP dengan string kosong.

## Antarmuka

Halaman sesi tanpa branding: konten memenuhi layar, satu tombol menu
melayang di pojok (bisa **diseret** ke posisi mana saja; klik ganda
mengembalikannya ke pojok kanan atas, posisi disimpan di `localStorage`).
Semua informasi detail — koneksi, sesi, clipboard, pintasan — ada di
**Papan informasi**, yang dibuka dari menu tersebut.

Pintasan: `Ctrl+Shift+V` tempel, `Ctrl+Shift+C` salin, `Ctrl+Shift+F` layar
penuh, `Ctrl +/-/0` ukuran font, `?` daftar pintasan, `Esc` menutup.

## Catatan jaringan

Proxy **harus** jalan dengan `network_mode: host`:

- Dari container berjaringan bridge, IP host sendiri (75.75.75.200) di-drop
  firewall → proxy tak bisa menjangkau backend, dan tunnel (juga bridge)
  tak bisa menjangkau proxy (Cloudflare balas 502).
- Dengan host network: backend dijangkau `127.0.0.1:8001`, tunnel menjangkau
  `75.75.75.200:8090`.

Worker RDP justru **harus** di bridge (lihat di atas).

## Aset statis & cache

Halaman sesi berubah sering, jadi aset statis disajikan dengan
`Cache-Control: no-store` dan URL-nya diberi `?v=<hash isi file>`. Tanpa itu,
Cloudflare menahan CSS versi lama beberapa jam dan tampilan jadi berantakan
(ikon tanpa ukuran, panel meleset) walau HTML-nya sudah baru.

## Cloudflare

Published application di dashboard Cloudflare:

- Subdomain: `gw`, Domain: `sinflab.my.id`, Type: `HTTP`,
  URL: `http://75.75.75.200:8090`.

Sertifikat TLS Cloudflare otomatis (mode Full/Strict). Halaman sesi
disajikan dari origin `gw.sinflab.my.id` sendiri, jadi tidak ada masalah
CORS lintas origin.
# SINF-GATE
