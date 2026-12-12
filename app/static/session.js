/* Logika halaman sesi Remote Gateway.
 *
 * Satu halaman melayani dua adapter:
 *   ssh → xterm.js + WebSocket /ws/{token}
 *   rdp → noVNC + WebSocket /vnc/{session_id}
 *
 * Token sesi disisipkan server lewat window.__SESSION_TOKEN__ (didefinisikan
 * di session.html yang dikirim main.py).
 */
(function () {
  "use strict";

  const token = window.__SESSION_TOKEN__ || "";
  const $ = (id) => document.getElementById(id);

  const el = {
    dot: $("dot"),
    term: $("term"),
    screen: $("screen"),
    overlay: $("overlay"),
    loader: $("loader"),
    fatal: $("fatal"),
    fab: $("btn-menu"),
    drawer: $("drawer"),
    drawerTarget: $("d-target"),
    scrim: $("scrim"),
    panel: $("panel"),
    panelBody: $("panel-body"),
    toasts: $("toasts"),
  };

  let activeWs = null;
  let rfb = null;
  let term = null;
  let fontSize = 13.5;
  let startedAt = Date.now();
  let lastActivity = Date.now();
  let meta = null;
  let sessionState = "MENYIAPKAN";
  let lastServerCutText = "";

  // ---------------------------------------------------------------- util

  function setState(kind) {
    el.dot.className = "fab-dot " + kind;
  }

  function setSessionState(text) {
    sessionState = text;
  }

  function toast(message, kind) {
    const node = document.createElement("div");
    node.className = "toast" + (kind ? " " + kind : "");
    node.textContent = message;
    el.toasts.appendChild(node);
    setTimeout(() => node.remove(), 3200);
  }

  function fatal(message) {
    el.overlay.classList.remove("hide");
    el.loader.style.display = "none";
    el.fatal.style.display = "block";
    el.fatal.textContent = "";
    const title = document.createElement("b");
    title.textContent = "Sesi tidak dapat dibuka";
    el.fatal.appendChild(title);
    el.fatal.appendChild(document.createTextNode(String(message)));
    setState("err");
    setSessionState("GAGAL");
    if (panelOpen) renderPanel();
  }

  function hideOverlay() {
    el.overlay.classList.add("hide");
  }

  function fmtDuration(ms) {
    const s = Math.floor(ms / 1000);
    const m = Math.floor(s / 60);
    return String(m).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
  }

  async function readClipboard() {
    try {
      if (navigator.clipboard && navigator.clipboard.readText) {
        return await navigator.clipboard.readText();
      }
    } catch (err) {
      /* browser butuh izin; fallback ke selection di bawah */
    }
    return "";
  }

  async function writeClipboard(text) {
    if (!text) return false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (err) {
      /* di bawah ini pakai fallback execCommand */
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      ta.remove();
      return ok;
    } catch (err) {
      return false;
    }
  }

  // ------------------------------------------------------------ clipboard

  async function pasteIntoSession() {
    const text = await readClipboard();
    if (!text) {
      toast("Clipboard kosong atau tidak terbaca", "err");
      return;
    }
    if (meta && meta.gateway_type === "rdp" && rfb) {
      // noVNC meneruskan isi cut-text ke server lewat channel ClientCutText.
      rfb.clipboardPasteFrom(text);
      toast("Teks ditempel ke sesi RDP");
    } else if (term) {
      term.paste(text);
      toast("Teks ditempel ke terminal");
    }
  }

  async function copyFromSession() {
    let text = "";
    if (meta && meta.gateway_type === "rdp") {
      // Teks terakhir yang diterima server sebagai ServerCutText.
      text = lastServerCutText || "";
    } else if (term) {
      text = term.getSelection();
    }
    if (!text) {
      toast("Tidak ada teks untuk disalin", "err");
      return;
    }
    const ok = await writeClipboard(text);
    toast(ok ? "Disalin ke clipboard" : "Gagal menyalin ke clipboard", ok ? "ok" : "err");
  }

  // ------------------------------------------------------------- pintasan

  const SHORTCUTS = {
    ssh: [
      ["Tempel clipboard", "Ctrl+Shift+V"],
      ["Salin selection", "Ctrl+Shift+C"],
      ["Besarkan font", "Ctrl+ +"],
      ["Perkecil font", "Ctrl+ -"],
      ["Reset font", "Ctrl+0"],
      ["Layar penuh", "Ctrl+Shift+F"],
      ["Daftar pintasan", "?"],
    ],
    rdp: [
      ["Tempel clipboard", "Ctrl+Shift+V"],
      ["Salin dari sesi", "Ctrl+Shift+C"],
      ["Layar penuh", "Ctrl+Shift+F"],
      ["Daftar pintasan", "?"],
    ],
  };

  function shortcutRows() {
    return (SHORTCUTS[meta && meta.gateway_type] || SHORTCUTS.ssh)
      .map(([label, key]) => `<tr><td>${label}</td><td><kbd>${key}</kbd></td></tr>`)
      .join("");
  }

  // ------------------------------------------------------- panel (klik)

  let panelOpen = false;

  function kv(label, value) {
    return `<div class="kv"><span>${label}</span><b>${escapeHtml(value)}</b></div>`;
  }

  function escapeHtml(value) {
    return String(value == null ? "—" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[ch]);
  }

  function renderPanel() {
    const port = meta && (meta.port || (meta.gateway_type === "rdp" ? 3389 : 22));
    const m = String(Math.floor(remaining / 60)).padStart(2, "0");
    const s = String(remaining % 60).padStart(2, "0");
    el.panelBody.innerHTML =
      "<h3>Koneksi</h3>" +
      kv("Gateway", meta && meta.name) +
      kv("Tipe", meta && meta.gateway_type ? meta.gateway_type.toUpperCase() : "—") +
      kv("Host", meta && meta.host) +
      kv("Port", port) +
      kv("Pengguna", meta && meta.login_username) +
      "<h3>Sesi</h3>" +
      kv("Status", sessionState) +
      kv("Durasi", fmtDuration(Date.now() - startedAt)) +
      kv("Aktivitas", lastActivity ? fmtDuration(Date.now() - lastActivity) + " lalu" : "—") +
      kv("Sisa token", remaining > 0 ? m + ":" + s : "kedaluwarsa") +
      kv("Batas mutlak", hardExpiresAt
        ? fmtDuration(Math.max(0, hardExpiresAt - Date.now())) + " lagi"
        : "—") +
      "<h3>Clipboard</h3>" +
      "<p class='hint'>Tempel isi clipboard browser ke sesi dengan " +
      "<kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>V</kbd>. Salin teks dari sesi: " +
      "pilih teksnya dulu, lalu <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>C</kbd>.</p>" +
      `<div class="clip-preview">${
        lastServerCutText ? escapeHtml(lastServerCutText) : "Belum ada teks yang disalin dari sesi."
      }</div>` +
      "<h3>Pintasan keyboard</h3>" +
      `<table>${shortcutRows()}</table>`;
  }

  function togglePanel(force) {
    panelOpen = force === undefined ? !panelOpen : force;
    el.panel.classList.toggle("open", panelOpen);
    document.body.classList.toggle("chrome-open", panelOpen);
    if (panelOpen) renderPanel();
  }

  function adjustFont(delta) {
    fontSize = Math.min(24, Math.max(9, fontSize + delta));
    if (term) term.options.fontSize = fontSize;
    toast("Ukuran font " + fontSize + "px");
  }

  function toggleFullscreen() {
    if (document.fullscreenElement) {
      document.exitFullscreen();
    } else if (document.documentElement.requestFullscreen) {
      document.documentElement.requestFullscreen();
    }
  }

  // --------------------------------------------------------------- timer

  // Sesi punya dua batas: idle (digeser tiap penyegaran) dan batas
  // mutlak (tidak pernah digeser). Countdown memakai batas idle yang
  // nyata dari backend, bukan angka tebakan — begitu batas idle tinggal
  // sedikit, halaman memperpanjangnya diam-diam supaya user tidak
  // kehilangan sesi di tengah kerja.
  let sessionExpiresAt = 0;
  let hardExpiresAt = 0;
  let remaining = 0;
  let refreshTimer = null;

  function refreshCountdown() {
    const now = Date.now();
    remaining = sessionExpiresAt > now ? Math.floor((sessionExpiresAt - now) / 1000) : 0;
    if (panelOpen) renderPanel();
  }

  // Perpanjang sesi sebelum batas idle tercapai.
  const REFRESH_LEAD_SECONDS = 120;

  async function refreshSession() {
    try {
      const resp = await fetch("/api/session/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: token }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        if (data && data.error) sessionState = "GAGAL DISEGARKAN";
        return false;
      }
      sessionExpiresAt = (data.expires_at || 0) * 1000;
      hardExpiresAt = (data.hard_expires_at || 0) * 1000;
      refreshCountdown();
      return true;
    } catch (err) {
      return false;
    }
  }

  function scheduleRefresh() {
    if (refreshTimer) clearTimeout(refreshTimer);
    const waitMs = Math.max(0, remaining - REFRESH_LEAD_SECONDS) * 1000;
    refreshTimer = setTimeout(async () => {
      const ok = await refreshSession();
      if (ok) {
        scheduleRefresh();
      } else {
        // Gagal menyegarkan: coba lagi sebentar lagi. Sesi yang benar-
        // benar sudah mati akan ditolak backend dan ditampilkan sebagai
        // error di panel.
        refreshTimer = setTimeout(scheduleRefresh, 30000);
      }
    }, waitMs);
  }

  setInterval(refreshCountdown, 1000);

  // ----------------------------------------------------------------- SSH

  function startTerminal(label) {
    term = new Terminal({
      cursorBlink: true,
      fontSize: fontSize,
      lineHeight: 1.2,
      scrollback: 10000,
      fontFamily: "'JetBrains Mono', 'Fira Code', ui-monospace, Menlo, Consolas, monospace",
      theme: {
        background: "#0d1117",
        foreground: "#e6edf3",
        cursor: "#2dd4bf",
        selectionBackground: "rgba(45,212,191,.28)",
        black: "#1e2937",
        red: "#f87171",
        green: "#34d399",
        yellow: "#fbbf24",
        blue: "#60a5fa",
        magenta: "#c084fc",
        cyan: "#2dd4bf",
        white: "#e6edf3",
        brightBlack: "#64748b",
        brightRed: "#fca5a5",
        brightGreen: "#6ee7b7",
        brightYellow: "#fde68a",
        brightBlue: "#93c5fd",
        brightMagenta: "#d8b4fe",
        brightCyan: "#5eead4",
        brightWhite: "#ffffff",
      },
    });
    const fit = new FitAddon.FitAddon();
    term.loadAddon(fit);
    term.open(el.term);
    const doFit = () => {
      try {
        fit.fit();
      } catch (e) {
        /* container belum punya ukuran */
      }
    };
    doFit();

    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(proto + "//" + location.host + "/ws/" + encodeURIComponent(token));
    activeWs = ws;

    ws.onopen = () => {
      setState("ok");
      hideOverlay();
      term.focus();
      setSessionState("TERHUBUNG");
    };
    ws.onmessage = (ev) => {
      hideOverlay();
      lastActivity = Date.now();
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "output") term.write(msg.data);
        else if (msg.type === "error") {
          term.write("\r\n\x1b[31m" + msg.message + "\x1b[0m\r\n");
          setState("err");
          setSessionState("GAGAL");
        }
      } catch (e) {
        term.write(ev.data);
      }
    };
    ws.onclose = () => {
      hideOverlay();
      setState("closed");
      setSessionState("DITUTUP");
    };
    ws.onerror = () => {
      hideOverlay();
      setState("err");
      setSessionState("GAGAL");
    };

    term.onData((data) => {
      lastActivity = Date.now();
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "input", data: data }));
      }
    });

    window.addEventListener("resize", doFit);
    if (window.ResizeObserver) new ResizeObserver(doFit).observe(el.term);
    document.title = "SINF Gate — " + label;
  }

  // ----------------------------------------------------------------- RDP

  async function startRdp(label) {
    el.term.style.display = "none";
    el.screen.style.display = "block";

    const resp = await fetch("/api/rdp/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: token }),
    });
    const data = await resp.json();
    if (data.error) {
      fatal(data.error);
      return;
    }

    const mod = await import("/static/novnc-client.js?v=" + (window.__STATIC_VERSION__ || ""));
    rfb = await mod.connectRdp(data.session_id, el.screen, null, {
      onConnect: () => {
        hideOverlay();
        setState("ok");
        setSessionState("TERHUBUNG");
      },
      onDisconnect: () => {
        setState("closed");
        setSessionState("DITUTUP");
      },
      // Teks yang dikirim server lewat channel ServerCutText.
      onCutText: (text) => {
        lastServerCutText = text;
        writeClipboard(text);
      },
    });
    document.title = "SINF Gate — " + label;
  }

  // ---------------------------------------------------------------- boot

  async function boot() {
    const resp = await fetch("/api/session-meta?token=" + encodeURIComponent(token));
    const data = await resp.json();
    if (data.error) {
      fatal(data.error);
      return;
    }
    meta = data;
    sessionExpiresAt = (data.expires_at || 0) * 1000;
    hardExpiresAt = (data.hard_expires_at || 0) * 1000;
    refreshCountdown();
    scheduleRefresh();

    const port = data.port || (data.gateway_type === "rdp" ? 3389 : 22);
    const who = (data.login_username ? data.login_username + "@" : "") + data.host + ":" + port;
    const label = data.name || who;
    el.drawerTarget.textContent = label + " · " + who;

    setSessionState("MENYIAPKAN");

    if (data.gateway_type === "ssh") {
      startTerminal(label);
    } else if (data.gateway_type === "rdp") {
      await startRdp(label);
    } else {
      fatal(
        "Adapter untuk tipe '" + data.gateway_type + "' belum tersedia di proxy.\n" +
        "Saat ini baru SSH dan RDP yang didukung."
      );
    }
  }

  // ------------------------------------------------------------- kontrol

  // Tombol menu melayang bisa digeser ke posisi mana saja; posisinya diingat
  // di localStorage supaya tetap di tempat yang sama saat halaman dimuat ulang.
  const FAB_POS_KEY = "sinf-gate.fab.pos";
  const FAB_MARGIN = 12;

  function applyFabPosition(x, y) {
    const w = el.fab.offsetWidth || 38;
    const h = el.fab.offsetHeight || 38;
    const maxX = Math.max(FAB_MARGIN, window.innerWidth - w - FAB_MARGIN);
    const maxY = Math.max(FAB_MARGIN, window.innerHeight - h - FAB_MARGIN);
    const left = Math.min(maxX, Math.max(FAB_MARGIN, x));
    const top = Math.min(maxY, Math.max(FAB_MARGIN, y));
    el.fab.style.left = left + "px";
    el.fab.style.top = top + "px";
    el.fab.style.right = "auto";
    return { x: left, y: top };
  }

  function restoreFabPosition() {
    let saved = null;
    try {
      saved = JSON.parse(localStorage.getItem(FAB_POS_KEY) || "null");
    } catch (err) {
      saved = null;
    }
    if (saved && typeof saved.x === "number" && typeof saved.y === "number") {
      applyFabPosition(saved.x, saved.y);
    }
  }

  function initFabDrag() {
    let dragging = false;
    let moved = false;
    let startX = 0;
    let startY = 0;
    let originX = 0;
    let originY = 0;

    el.fab.addEventListener("pointerdown", (ev) => {
      dragging = true;
      moved = false;
      startX = ev.clientX;
      startY = ev.clientY;
      const rect = el.fab.getBoundingClientRect();
      originX = rect.left;
      originY = rect.top;
      el.fab.setPointerCapture(ev.pointerId);
    });

    el.fab.addEventListener("pointermove", (ev) => {
      if (!dragging) return;
      const dx = ev.clientX - startX;
      const dy = ev.clientY - startY;
      // Geseran kecil dianggap klik, bukan seret.
      if (!moved && Math.abs(dx) < 4 && Math.abs(dy) < 4) return;
      moved = true;
      ev.preventDefault();
      applyFabPosition(originX + dx, originY + dy);
    });

    el.fab.addEventListener("pointerup", () => {
      if (!dragging) return;
      dragging = false;
      if (!moved) return;
      const rect = el.fab.getBoundingClientRect();
      try {
        localStorage.setItem(FAB_POS_KEY, JSON.stringify({ x: rect.left, y: rect.top }));
      } catch (err) {
        /* penyimpanan penuh / diblokir — posisi tetap berlaku di sesi ini */
      }
      // Seruan yang digeser tidak boleh membuka menu. Flag dibaca oleh
      // penangan klik, yang dijalankan setelah pointerup.
      fabJustDragged = true;
    });

    // Klik ganda mengembalikan tombol ke pojok kanan atas.
    el.fab.addEventListener("dblclick", (ev) => {
      ev.preventDefault();
      try {
        localStorage.removeItem(FAB_POS_KEY);
      } catch (err) {
        /* diabaikan */
      }
      el.fab.style.left = "";
      el.fab.style.top = "";
      el.fab.style.right = "";
      toast("Menu dikembalikan ke pojok kanan atas");
    });
  }

  let fabJustDragged = false;

  function toggleDrawer(force) {
    const open = force === undefined ? !el.drawer.classList.contains("open") : force;
    el.drawer.classList.toggle("open", open);
    el.scrim.classList.toggle("open", open);
    $("btn-menu").setAttribute("aria-expanded", open ? "true" : "false");
    document.body.classList.toggle("chrome-open", open || panelOpen);
    if (open) {
      togglePanel(false);
      if (term) term.blur();
    } else if (term) {
      term.focus();
    }
  }

  $("btn-menu").addEventListener("click", (ev) => {
    ev.stopPropagation();
    // Klik yang menyusul selesai drag tidak boleh membuka menu.
    if (fabJustDragged) {
      fabJustDragged = false;
      return;
    }
    toggleDrawer();
  });

  $("btn-drawer-close").addEventListener("click", () => toggleDrawer(false));
  $("scrim").addEventListener("click", () => toggleDrawer(false));

  $("mi-info").addEventListener("click", () => {
    toggleDrawer(false);
    togglePanel();
  });
  $("mi-paste").addEventListener("click", () => {
    toggleDrawer(false);
    pasteIntoSession();
  });
  $("mi-copy").addEventListener("click", () => {
    toggleDrawer(false);
    copyFromSession();
  });
  $("mi-font").addEventListener("click", () => {
    toggleDrawer(false);
    adjustFont(1);
  });
  $("mi-full").addEventListener("click", () => {
    toggleDrawer(false);
    toggleFullscreen();
  });
  // "Putuskan sesi" harus benar-benar memutus akses: token dicabut di
  // backend (supaya URL sesi tidak bisa dipakai siapa pun lagi) dan
  // sesi RDP di worker ditutup (supaya sesi Windows ikut mati).
  $("mi-close").addEventListener("click", async () => {
    toggleDrawer(false);
    try {
      await fetch("/api/session/close", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: token }),
      });
    } catch (err) {
      // Gagal menghubungi proxy tidak boleh menahan penutupan lokal.
    }
    if (activeWs) activeWs.close();
    if (rfb && rfb.close) rfb.close();
    setState("closed");
    setSessionState("DITUTUP");
    toast("Sesi diputus.");
    window.close();
  });
  $("btn-panel-close").addEventListener("click", () => togglePanel(false));

  document.addEventListener("keydown", (ev) => {
    const ctrl = ev.ctrlKey || ev.metaKey;
    const shift = ev.shiftKey;

    if (ev.key === "Escape") {
      toggleDrawer(false);
      togglePanel(false);
      return;
    }

    if (ctrl && shift && (ev.key === "V" || ev.key === "v")) {
      ev.preventDefault();
      pasteIntoSession();
      return;
    }
    if (ctrl && shift && (ev.key === "C" || ev.key === "c")) {
      ev.preventDefault();
      copyFromSession();
      return;
    }
    if (ctrl && shift && (ev.key === "F" || ev.key === "f")) {
      ev.preventDefault();
      toggleFullscreen();
      return;
    }
    if (ctrl && (ev.key === "=" || ev.key === "+")) {
      ev.preventDefault();
      adjustFont(1);
      return;
    }
    if (ctrl && ev.key === "-") {
      ev.preventDefault();
      adjustFont(-1);
      return;
    }
    if (ctrl && ev.key === "0") {
      ev.preventDefault();
      fontSize = 13.5;
      if (term) term.options.fontSize = fontSize;
      toast("Ukuran font direset");
      return;
    }
    if (ev.key === "?" && !ctrl && !ev.metaKey) {
      ev.preventDefault();
      togglePanel();
    }
  });

  // Pintasan keyboard harus tetap jalan walau fokus ada di canvas noVNC.
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "F11") {
      ev.preventDefault();
      toggleFullscreen();
    }
  });

  // Posisi tombol melayang dipulihkan sebelum sesi dibuka.
  restoreFabPosition();
  initFabDrag();

  boot().catch((err) => fatal(err && err.message ? err.message : err));
})();
