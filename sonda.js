// Sonda que se inyecta en cada página (y en cada iframe) antes que el reproductor.
// Observa por dónde entra el vídeo: <video src>, MediaSource/SourceBuffer y EME (DRM).
// Solo copia los bytes que el reproductor ya ha cargado y que NO están cifrados:
// si un elemento usa DRM, se deja de copiar y se avisa para descartar lo copiado.
(() => {
  if (window.__dvSonda) return;
  window.__dvSonda = true;

  const marco = Math.random().toString(36).slice(2, 8);
  let contador = 0;
  const ids = new WeakMap();
  const idDe = (obj, prefijo) => {
    if (!ids.has(obj)) ids.set(obj, `${prefijo}${marco}-${++contador}`);
    return ids.get(obj);
  };

  // Envío a Python. Los «bindings» pueden no estar listos en el primer instante: se encola.
  const pendientes = [];
  const enviar = (tipo, datos) => {
    pendientes.push([tipo, datos]);
    vaciar();
  };
  const vaciar = () => {
    if (typeof window.__dvEvento !== "function") {
      setTimeout(vaciar, 50);
      return;
    }
    while (pendientes.length) {
      const [tipo, datos] = pendientes.shift();
      try { window.__dvEvento(tipo, datos); } catch (e) { /* página cerrándose */ }
    }
  };

  // ---------------------------------------------------------------- MediaSource
  const fuentesBlob = new Map();          // blob: -> id de MediaSource
  const mediaSources = new Map();         // id -> MediaSource
  const buffers = new Map();              // id SourceBuffer -> {sb, ms, mime}
  const msBloqueadas = new Set();         // MediaSource con DRM: no se copia nada
  let secuencia = 0;

  const crearURL = URL.createObjectURL;
  URL.createObjectURL = function (obj) {
    const url = crearURL.apply(this, arguments);
    if (window.MediaSource && obj instanceof MediaSource) {
      const id = idDe(obj, "ms");
      fuentesBlob.set(url, id);
      mediaSources.set(id, obj);
      enviar("mediasource", { ms: id, blob: url });
    }
    return url;
  };

  if (window.MediaSource) {
    const anadir = MediaSource.prototype.addSourceBuffer;
    MediaSource.prototype.addSourceBuffer = function (mime) {
      const sb = anadir.apply(this, arguments);
      const ms = idDe(this, "ms");
      mediaSources.set(ms, this);
      const id = idDe(sb, "sb");
      buffers.set(id, { sb, ms, mime: String(mime) });
      enviar("buffer", { sb: id, ms, mime: String(mime) });
      return sb;
    };

    const anexar = SourceBuffer.prototype.appendBuffer;
    SourceBuffer.prototype.appendBuffer = function (datos) {
      const id = idDe(this, "sb");
      const info = buffers.get(id);
      const n = ++secuencia;
      if (info && !msBloqueadas.has(info.ms) && window.__dvGrabar !== false) {
        try {
          const vista = datos instanceof ArrayBuffer ? new Uint8Array(datos)
            : new Uint8Array(datos.buffer, datos.byteOffset, datos.byteLength);
          const copia = new Blob([vista]);  // copia síncrona, antes de que cambie el buffer
          const lector = new FileReader();
          lector.onload = () => {
            const texto = String(lector.result);
            enviar("datos", { sb: id, ms: info.ms, n, b64: texto.slice(texto.indexOf(",") + 1) });
          };
          lector.readAsDataURL(copia);
        } catch (e) { /* tipo inesperado: se ignora */ }
      }
      return anexar.apply(this, arguments);
    };
  }

  // ---------------------------------------------------------------- EME (DRM)
  const elementosDRM = new WeakSet();
  const marcarDRM = (el, motivo) => {
    if (!el || elementosDRM.has(el)) return;
    elementosDRM.add(el);
    const ms = fuentesBlob.get(el.src || el.currentSrc || "");
    if (ms) msBloqueadas.add(ms);
    enviar("drm", { el: idDe(el, "el"), ms: ms || null, motivo });
  };

  if (navigator.requestMediaKeySystemAccess) {
    const pedir = navigator.requestMediaKeySystemAccess.bind(navigator);
    navigator.requestMediaKeySystemAccess = function (sistema) {
      enviar("eme", { sistema: String(sistema) });
      return pedir.apply(navigator, arguments);
    };
  }
  if (window.HTMLMediaElement && HTMLMediaElement.prototype.setMediaKeys) {
    const poner = HTMLMediaElement.prototype.setMediaKeys;
    HTMLMediaElement.prototype.setMediaKeys = function (claves) {
      if (claves) marcarDRM(this, "setMediaKeys");
      return poner.apply(this, arguments);
    };
  }
  // «encrypted» no sube por el árbol, pero la fase de captura sí lo ve.
  document.addEventListener("encrypted", (e) => marcarDRM(e.target, "encrypted"), true);

  const saltos = new WeakMap();
  document.addEventListener("seeking", (e) => {
    const el = e.target;
    if (el instanceof HTMLMediaElement && el.currentTime > 0.5) saltos.set(el, (saltos.get(el) || 0) + 1);
  }, true);

  // ---------------------------------------------------------------- anuncios en la interfaz
  const SELECTORES_ANUNCIO = [
    ".ad-showing", ".ad-interrupting", ".vjs-ad-playing", ".jw-flag-ads", ".ima-ad-container",
    "[data-ad-playing='true']", "[class*='ad-overlay']", "[class*='ad-countdown']",
    "[class*='preroll']", "[class*='advert']", "[id*='preroll']", "[aria-label*='anuncio' i]",
  ];
  const TEXTO_SALTAR = /(saltar|omitir|skip)\s*(el\s*)?(anuncio|ad|ads|publicidad)|anuncio\s*\d|^\s*ad\s*\d/i;
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity) > 0.05;
  };
  const anuncioEnPantalla = () => {
    for (const sel of SELECTORES_ANUNCIO) {
      for (const el of document.querySelectorAll(sel)) {
        if (el instanceof HTMLMediaElement || visible(el)) return sel;
      }
    }
    for (const el of document.querySelectorAll("button, [role=button], div, span")) {
      const t = el.childElementCount === 0 ? el.textContent : "";
      if (t && t.length < 40 && TEXTO_SALTAR.test(t) && visible(el)) return "texto: " + t.trim();
    }
    return null;
  };
  const CONTENEDOR_ANUNCIO = "[class*='ima-ad'], [id*='ad-container'], [class*='preroll'], " +
    "[id*='preroll'], [class*='advert'], [data-ad], [class*='video-ad']";

  const metadatos = () => {
    const meta = (sel) => document.querySelector(sel)?.getAttribute("content") || null;
    const duraciones = [meta('meta[property="og:video:duration"]'), meta('meta[itemprop="duration"]'),
      meta('meta[name="duration"]')];
    for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
      const m = (s.textContent || "").match(/"duration"\s*:\s*"([^"]+)"/);
      if (m) duraciones.push(m[1]);
    }
    return { duraciones: duraciones.filter(Boolean), titulo: document.title || "" };
  };

  const rangos = (tr) => {
    const r = [];
    try { for (let i = 0; i < tr.length; i++) r.push([tr.start(i), tr.end(i)]); } catch (e) {}
    return r;
  };

  // Campos que piden datos delicados (para avisar de posibles páginas de phishing).
  const camposSensibles = () => {
    const tipos = [];
    const alguno = (sel) => [...document.querySelectorAll(sel)].some(visible);
    if (alguno("input[type=password]")) tipos.push("una contraseña");
    if (alguno('input[autocomplete^="cc-"], input[name*="card" i], input[id*="card" i], ' +
               'input[name*="tarjeta" i], input[id*="tarjeta" i], input[name*="cvv" i], input[name*="cvc" i]')) {
      tipos.push("datos de tarjeta");
    }
    return tipos;
  };

  // ---------------------------------------------------------------- informe periódico
  const informar = () => {
    const anuncio = anuncioEnPantalla();
    const sensibles = camposSensibles();
    const elementos = [];
    for (const el of document.querySelectorAll("video, audio")) {
      const r = el.getBoundingClientRect();
      let src = el.currentSrc || el.getAttribute("src") && el.src || "";
      if (src === location.href) src = "";  // src vacío: apunta a la propia página
      const ms = fuentesBlob.get(src) || null;
      if (el.mediaKeys) marcarDRM(el, "mediaKeys");
      elementos.push({
        el: idDe(el, "el"), video: el.tagName === "VIDEO", src: ms ? null : src, ms,
        duracion: Number.isFinite(el.duration) ? el.duration : null, tiempo: el.currentTime,
        pausado: el.paused, terminado: el.ended, velocidad: el.playbackRate,
        area: visible(el) ? Math.round(r.width * r.height) : 0,
        ancho: el.videoWidth || 0, alto: el.videoHeight || 0,
        drm: elementosDRM.has(el), saltos: saltos.get(el) || 0,
        enContenedorAnuncio: !!el.closest(CONTENEDOR_ANUNCIO),
      });
    }
    const sbs = [];
    for (const [id, info] of buffers) {
      let cargado = [];
      try { cargado = rangos(info.sb.buffered); } catch (e) { /* SourceBuffer retirado */ }
      const ms = mediaSources.get(info.ms);
      sbs.push({ sb: id, ms: info.ms, cargado, duracion: ms && Number.isFinite(ms.duration) ? ms.duration : null });
    }
    if (elementos.length || sbs.length || anuncio || sensibles.length) {
      enviar("estado", { elementos, buffers: sbs, anuncio, sensibles, meta: metadatos(), url: location.href });
    }
  };
  setInterval(informar, 400);

  // Órdenes desde el programa (acelerar la reproducción del vídeo principal).
  window.__dvAcelerar = (idElemento, velocidad) => {
    for (const el of document.querySelectorAll("video, audio")) {
      if (idDe(el, "el") === idElemento) {
        el.muted = true;
        el.playbackRate = velocidad;
        el.play().catch(() => {});
      }
    }
  };
})();
