/**
 * Sambungkan browser ke sesi RDP yang sudah disiapkan proxy.
 *
 * Stream VNC datang lewat WebSocket /vnc/{session_id}. Clipboard RDP
 * bekerja dua arah:
 *   - browser → sesi : RFB.clipboardPasteFrom() mengirim ClientCutText
 *   - sesi → browser : event 'clipboard' membawa isi ServerCutText
 */
export async function connectRdp(sessionId, container, statusEl, hooks = {}) {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const url = `${proto}//${location.host}/vnc/${encodeURIComponent(sessionId)}`;

  // Versi ikut di URL supaya CDN/browser tidak memakai modul lama.
  const { default: RFB } = await import(
    `/static/novnc/core/rfb.js?v=${window.__STATIC_VERSION__ || ''}`
  );

  const rfb = new RFB(container, url, {});
  rfb.scaleViewport = true;
  rfb.resizeSession = false;
  rfb.background = '#0b0f14';
  rfb.clipViewport = false;
  // Kirim keystroke ke server secepat mungkin; queue bawaan noVNC menumpuk
  // saat koneksi lambat sehingga terasa "lambat mengetik".
  rfb.viewOnly = false;

  rfb.addEventListener('connect', () => {
    if (statusEl) statusEl.textContent = 'terhubung';
    container.focus();
    if (hooks.onConnect) hooks.onConnect();
  });

  rfb.addEventListener('disconnect', () => {
    if (statusEl) statusEl.textContent = 'sesi ditutup';
    if (hooks.onDisconnect) hooks.onDisconnect();
  });

  rfb.addEventListener('clipboard', (ev) => {
    const text = ev.detail && ev.detail.text;
    if (text && hooks.onCutText) hooks.onCutText(text);
  });

  return rfb;
}
