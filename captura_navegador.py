"""Captura desde el navegador: detecta el vídeo que se reproduce en una web cualquiera.

Abre Edge (o Chrome) con una sonda (sonda.js) que observa por dónde entra el vídeo:
  - <video src="…">                       -> enlace directo
  - manifiestos HLS (.m3u8) o DASH (.mpd) -> se descargan con yt-dlp o ffmpeg
  - MediaSource / SourceBuffer            -> copia de lo que el reproductor cargó en memoria

Cada flujo recibe una puntuación de «anuncio» (VAST, rutas y servidores publicitarios,
interfaz de anuncio en pantalla, marcas SCTE-35/CUE en el manifiesto, duración…).
Los flujos con DRM (Widevine, PlayReady, FairPlay, ClearKey) se detectan y NO se descargan.
"""

import base64
import copy
import math
import re
import shutil
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

SONDA = Path(__file__).with_name("sonda.js")

MENSAJE_DRM = ("Este vídeo está protegido con DRM (cifrado por la plataforma) y no se puede "
               "descargar. El programa no elude protecciones anticopia.")

RUTAS_ANUNCIO = {"preroll", "midroll", "postroll", "vast", "vmap", "video-ads", "videoads", "adserver"}
SERVIDORES_ANUNCIO = (
    "doubleclick.net", "googlesyndication.com", "imasdk.googleapis.com", "googleadservices.com",
    "g.doubleclick.net", "adnxs.com", "springserve.com", "spotxchange.com", "spotx.tv",
    "adsrvr.org", "amazon-adsystem.com", "pubmatic.com", "rubiconproject.com", "teads.tv",
    "fwmrm.net", "freewheel.tv", "tremorhub.com", "smartadserver.com", "innovid.com",
    "serving-sys.com", "moatads.com", "adform.net", "criteo.com", "yieldmo.com", "connatix.com",
    "aniview.com", "vidazoo.com", "primis.tech", "ads.stickyadstv.com", "adsafeprotected.com",
)
PALABRAS_ANUNCIO = {"ad", "ads", "advert", "advertisement", "preroll", "midroll", "postroll",
                    "anuncio", "publicidad", "commercial", "sponsor"}
LIMITE_MEMORIA = 8 * 1024 ** 3  # no copiar más de 8 GB de un mismo reproductor


# --------------------------------------------------------------------------- utilidades

def palabras(texto):
    normal = unicodedata.normalize("NFKD", str(texto).casefold())
    return set(re.findall(r"[a-z0-9]+", "".join(c for c in normal if not unicodedata.combining(c))))


def url_publicitaria(url):
    """Ruta con carpetas típicas de anuncios (/preroll/, /vast/…)."""
    ruta = urlsplit(url or "").path
    directorios = unquote(ruta).casefold().split("/")[:-1]
    return any(d in RUTAS_ANUNCIO for d in directorios)


def servidor_publicitario(url):
    host = (urlsplit(url or "").hostname or "").casefold()
    return any(host == s or host.endswith("." + s) for s in SERVIDORES_ANUNCIO)


def segundos_iso(texto):
    """'PT1H2M3.5S', 'P0DT…', '125', '01:02:03' -> segundos (o None)."""
    texto = str(texto or "").strip()
    if not texto:
        return None
    try:
        return float(texto)
    except ValueError:
        pass
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?", texto, re.I)
    if m and any(m.groups()):
        d, h, mi, s = (float(x or 0) for x in m.groups())
        return d * 86400 + h * 3600 + mi * 60 + s
    m = re.fullmatch(r"(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)", texto)
    if m:
        return float(m.group(1) or 0) * 3600 + float(m.group(2)) * 60 + float(m.group(3))
    return None


def unir_intervalos(intervalos):
    resultado = []
    for ini, fin in sorted(intervalos):
        if resultado and ini <= resultado[-1][1] + 0.3:
            resultado[-1][1] = max(resultado[-1][1], fin)
        else:
            resultado.append([ini, fin])
    return resultado


def cubierto(intervalos):
    return sum(fin - ini for ini, fin in unir_intervalos(intervalos))


# --------------------------------------------------------------------------- HLS

def atributos(texto):
    return {k: v.strip('"') for k, v in re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', texto)}


def clave_con_drm(attrs):
    metodo = attrs.get("METHOD", "NONE").upper()
    formato = attrs.get("KEYFORMAT", "identity").lower()
    return metodo.startswith("SAMPLE-AES") or (metodo != "NONE" and formato != "identity")


def absolutizar_uri(linea, base):
    return re.sub(r'URI="([^"]+)"', lambda m: f'URI="{urljoin(base, m.group(1))}"', linea)


def leer_hls(texto, base):
    """Analiza una lista HLS. Devuelve un dict con tipo 'maestra' o 'media'."""
    lineas = [l.strip() for l in texto.splitlines() if l.strip()]
    if any(l.startswith("#EXT-X-STREAM-INF") for l in lineas):
        variantes, audios, drm = [], [], False
        for i, linea in enumerate(lineas):
            if linea.startswith("#EXT-X-STREAM-INF"):
                a = atributos(linea.split(":", 1)[1])
                uri = next((l for l in lineas[i + 1:] if not l.startswith("#")), None)
                if not uri:
                    continue
                ancho, _, alto = a.get("RESOLUTION", "0x0").partition("x")
                variantes.append({"uri": urljoin(base, uri), "bw": int(a.get("BANDWIDTH") or 0),
                                  "ancho": int(ancho or 0), "alto": int(alto or 0),
                                  "audio": a.get("AUDIO")})
            elif linea.startswith("#EXT-X-MEDIA:"):
                a = atributos(linea.split(":", 1)[1])
                if a.get("TYPE") == "AUDIO" and a.get("URI"):
                    audios.append({"uri": urljoin(base, a["URI"]), "grupo": a.get("GROUP-ID"),
                                   "defecto": a.get("DEFAULT") == "YES"})
            elif linea.startswith("#EXT-X-SESSION-KEY"):
                drm = drm or clave_con_drm(atributos(linea.split(":", 1)[1]))
        return {"tipo": "maestra", "variantes": variantes, "audios": audios, "drm": drm}

    segmentos, drm = [], False
    secuencia = 0
    duracion = None
    en_anuncio, restante = False, None
    mapa = clave = None
    discontinuidad = False
    fin = False
    for linea in lineas:
        if linea.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            secuencia = int(linea.split(":", 1)[1] or 0)
        elif linea.startswith("#EXTINF:"):
            duracion = float(linea.split(":", 1)[1].split(",")[0] or 0)
        elif linea.startswith("#EXT-X-CUE-OUT-CONT"):
            en_anuncio = True
        elif linea.startswith("#EXT-X-CUE-OUT"):
            en_anuncio = True
            resto = linea.partition(":")[2]
            valor = atributos(resto).get("DURATION") or resto
            try:
                restante = float(valor)
            except ValueError:
                restante = None
        elif linea.startswith("#EXT-X-CUE-IN"):
            en_anuncio, restante = False, None
        elif linea.startswith("#EXT-X-DATERANGE"):
            a = atributos(linea.split(":", 1)[1])
            clase = palabras(a.get("CLASS", "") + " " + a.get("ID", ""))
            if "SCTE35-OUT" in a or clase & PALABRAS_ANUNCIO:
                en_anuncio = True
                try:
                    restante = float(a.get("DURATION") or a.get("PLANNED-DURATION"))
                except (TypeError, ValueError):
                    restante = None
            elif "SCTE35-IN" in a:
                en_anuncio, restante = False, None
        elif linea.startswith("#EXT-X-KEY"):
            a = atributos(linea.split(":", 1)[1])
            drm = drm or clave_con_drm(a)
            clave = None if a.get("METHOD", "NONE").upper() == "NONE" else absolutizar_uri(linea, base)
        elif linea.startswith("#EXT-X-MAP"):
            mapa = absolutizar_uri(linea, base)
        elif linea.startswith("#EXT-X-DISCONTINUITY") and not linea.startswith("#EXT-X-DISCONTINUITY-"):
            discontinuidad = True
        elif linea.startswith("#EXT-X-ENDLIST"):
            fin = True
        elif not linea.startswith("#"):
            uri = urljoin(base, linea)
            segmentos.append({"uri": uri, "dur": duracion or 0.0, "seq": secuencia + len(segmentos),
                              "anuncio": en_anuncio or url_publicitaria(uri) or servidor_publicitario(uri),
                              "mapa": mapa, "clave": clave, "discont": discontinuidad})
            discontinuidad = False
            if restante is not None:
                restante -= duracion or 0.0
                if restante <= 0.05:
                    en_anuncio, restante = False, None
            duracion = None
    inicio = 0.0
    for s in segmentos:
        s["ini"] = inicio
        inicio += s["dur"]
    return {"tipo": "media", "segmentos": segmentos, "drm": drm, "en_vivo": not fin,
            "duracion": inicio, "anuncio_seg": sum(s["dur"] for s in segmentos if s["anuncio"])}


def tramos_sin_anuncio(segmentos):
    """Agrupa los segmentos de contenido en tramos contiguos (cada anuncio corta un tramo)."""
    tramos, actual = [], []
    for s in segmentos:
        if s["anuncio"]:
            if actual:
                tramos.append(actual)
            actual = []
        else:
            actual.append(s)
    if actual:
        tramos.append(actual)
    return tramos


def escribir_hls(segmentos, destino):
    lineas = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-PLAYLIST-TYPE:VOD",
              f"#EXT-X-TARGETDURATION:{math.ceil(max(s['dur'] for s in segmentos) or 1)}",
              f"#EXT-X-MEDIA-SEQUENCE:{segmentos[0]['seq']}"]  # conserva el IV implícito de AES-128
    mapa = clave = None
    for s in segmentos:
        if s["mapa"] and s["mapa"] != mapa:
            lineas.append(s["mapa"])
            mapa = s["mapa"]
        if s["clave"] != clave:
            lineas.append(s["clave"] or "#EXT-X-KEY:METHOD=NONE")
            clave = s["clave"]
        lineas += [f"#EXTINF:{s['dur']:.6f},", s["uri"]]
    lineas.append("#EXT-X-ENDLIST")
    destino.write_text("\n".join(lineas) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- DASH

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _hijos(nodo, nombre):
    return [h for h in nodo if _local(h.tag) == nombre]


def leer_dash(texto, base):
    raiz = ET.fromstring(texto)
    drm = any(_local(e.tag) == "ContentProtection" for e in raiz.iter())
    total = segundos_iso(raiz.get("mediaPresentationDuration"))
    periodos = []
    base_mpd = urljoin(base, (_hijos(raiz, "BaseURL")[0].text or "").strip()) if _hijos(raiz, "BaseURL") else base
    inicio = 0.0
    for p in _hijos(raiz, "Period"):
        base_p = base_mpd
        if _hijos(p, "BaseURL"):
            base_p = urljoin(base_mpd, (_hijos(p, "BaseURL")[0].text or "").strip())
        ini = segundos_iso(p.get("start"))
        ini = inicio if ini is None else ini
        dur = segundos_iso(p.get("duration"))
        anuncio = bool(palabras(p.get("id", "")) & PALABRAS_ANUNCIO) or url_publicitaria(base_p) \
            or servidor_publicitario(base_p)
        periodos.append({"nodo": p, "base": base_p, "ini": ini, "dur": dur, "anuncio": anuncio})
        if dur is not None:
            inicio = ini + dur
    for i, p in enumerate(periodos):  # duración del periodo = inicio del siguiente - el suyo
        if p["dur"] is None:
            siguiente = periodos[i + 1]["ini"] if i + 1 < len(periodos) else total
            p["dur"] = (siguiente - p["ini"]) if siguiente is not None else None
    duracion = total or sum(p["dur"] or 0 for p in periodos) or None
    alto = ancho = 0
    for r in raiz.iter():
        if _local(r.tag) == "Representation" and r.get("height"):
            if int(r.get("height")) > alto:
                alto, ancho = int(r.get("height")), int(r.get("width") or 0)
    return {"raiz": raiz, "periodos": periodos, "drm": drm, "duracion": duracion,
            "en_vivo": raiz.get("type") == "dynamic", "ancho": ancho, "alto": alto,
            "anuncio_seg": sum(p["dur"] or 0 for p in periodos if p["anuncio"])}


def escribir_dash_periodo(dash, periodo, destino):
    """MPD local con un solo periodo, las rutas en absoluto y la mejor calidad (≤1080p)."""
    raiz = copy.deepcopy(dash["raiz"])
    for b in _hijos(raiz, "BaseURL"):
        raiz.remove(b)
    for p in _hijos(raiz, "Period"):
        raiz.remove(p)
    nuevo = copy.deepcopy(periodo["nodo"])
    for b in _hijos(nuevo, "BaseURL"):
        nuevo.remove(b)
    espacio = raiz.tag[:-len("MPD")]
    base = ET.Element(espacio + "BaseURL")
    base.text = periodo["base"]
    nuevo.insert(0, base)
    nuevo.set("start", "PT0S")
    nuevo.attrib.pop("duration", None)
    raiz.attrib.pop("mediaPresentationDuration", None)
    if periodo["dur"]:
        raiz.set("mediaPresentationDuration", f"PT{periodo['dur']:.3f}S")
    raiz.set("type", "static")
    for conjunto in _hijos(nuevo, "AdaptationSet"):
        reps = _hijos(conjunto, "Representation")
        if len(reps) > 1:
            aptas = [r for r in reps if int(r.get("height") or 0) <= 1080] or reps
            mejor = max(aptas, key=lambda r: int(r.get("bandwidth") or 0))
            for r in reps:
                if r is not mejor:
                    conjunto.remove(r)
    raiz.append(nuevo)
    ET.register_namespace("", espacio.strip("{}"))
    destino.write_bytes(ET.tostring(raiz, encoding="utf-8", xml_declaration=True))


# --------------------------------------------------------------------------- archivos

def analizar_archivo(ffmpeg, ruta):
    """Datos básicos de un archivo leyendo la cabecera que imprime «ffmpeg -i»."""
    import subprocess

    salida = subprocess.run([ffmpeg, "-hide_banner", "-i", str(ruta)], capture_output=True,
                            text=True, encoding="utf-8", errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stderr
    datos = {"ancho": None, "alto": None, "fps": None, "vcodec": "", "acodec": "", "asr": None,
             "duracion": 0.0}
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", salida)
    if m:
        datos["duracion"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    m = re.search(r"Stream #\S+.*?: Video: (\w+).*?, (\d{2,5})x(\d{2,5})", salida)
    if m:
        datos["vcodec"] = {"h264": "avc1"}.get(m.group(1), m.group(1))
        datos["ancho"], datos["alto"] = int(m.group(2)), int(m.group(3))
        f = re.search(r"Video: .*?([\d.]+) fps", salida)
        datos["fps"] = float(f.group(1)) if f else None
    m = re.search(r"Stream #\S+.*?: Audio: (\w+).*?, (\d+) Hz", salida)
    if m:
        datos["acodec"] = {"aac": "mp4a"}.get(m.group(1), m.group(1))
        datos["asr"] = int(m.group(2))
    return datos


def init_cifrado(ruta):
    """True si el segmento de inicio declara pistas cifradas (CENC/CBCS)."""
    with open(ruta, "rb") as f:
        cabecera = f.read(256 * 1024)
    return any(caja in cabecera for caja in (b"encv", b"enca", b"tenc", b"pssh", b"sinf"))


def extension_de(mime):
    mime = (mime or "").lower()
    if "webm" in mime:
        return ".webm"
    if "mp2t" in mime:
        return ".ts"
    if "mpeg" in mime and mime.startswith("audio"):
        return ".mp3"
    if "aac" in mime and mime.startswith("audio") and "mp4" not in mime:
        return ".aac"
    return ".mp4"


# --------------------------------------------------------------------------- captura

class Captura:
    """Abre el navegador, observa la reproducción y devuelve el plan de descarga elegido.

    avisar(tipo, dato): envía a la interfaz ("flujos", {...}).
    ordenes: cola con ("elegir", id) o ("acelerar", None) desde la interfaz.
    automatico: elige solo (pruebas) y abre el navegador sin ventana.
    """

    def __init__(self, enlace, carpeta, *, log, estado, avisar, ordenes, cancelado,
                 automatico=False, perfil=None, limite=180, error_cancelado=KeyboardInterrupt):
        self.enlace = enlace
        self.carpeta = Path(carpeta)
        self.log, self.estado, self.avisar = log, estado, avisar
        self.ordenes, self.cancelado = ordenes, cancelado
        self.automatico = automatico
        self.perfil = perfil
        self.limite = limite
        self.error_cancelado = error_cancelado
        self.bloqueo = threading.Lock()
        self.respuestas = []
        self.manifiestos = {}       # url -> info
        self.hijos = set()          # listas HLS referenciadas por una maestra
        self.cuerpos = {}           # url -> texto del manifiesto tal como lo recibió la página
        self.vast_media = set()
        self.vast_visto = 0
        self.peticiones_anuncio = 0
        self.eme = set()
        self.elementos = {}         # «elemento|fuente» -> estado + historial de esa fuente
        self.marcos = {}            # id del elemento en la página -> frame de Playwright
        self.drm_dom = set()        # elementos de la página que usan claves DRM
        self.mediasources = {}      # id -> {"buffers": {...}, "drm": bool, "bytes": int}
        self.meta_duraciones = []
        self.titulo = ""
        self.anuncio_arriba = None
        self.ultimo_anuncio = 0.0
        self.agente = ""
        self.pagina_url = enlace
        self.eleccion = None
        self.estable = (None, 0.0)
        self.drm_desde = None
        self.notificado = None

    # ---------------------------------------------------------------- eventos de la sonda
    def evento(self, origen, tipo, datos):
        try:
            with self.bloqueo:
                getattr(self, "_ev_" + tipo, lambda *_: None)(origen, datos)
        except Exception as e:  # noqa: BLE001 - un evento raro no debe parar la captura
            self.log(f"Detalle técnico (sonda): {e!r}")

    def _ms(self, ms):
        return self.mediasources.setdefault(ms, {"buffers": {}, "drm": False, "bytes": 0,
                                                 "duracion": None, "elemento": None})

    def _ev_mediasource(self, origen, d):
        self._ms(d["ms"])

    def _ev_buffer(self, origen, d):
        info = self._ms(d["ms"])
        carpeta = self.carpeta / "memoria" / d["sb"]
        carpeta.mkdir(parents=True, exist_ok=True)
        info["buffers"][d["sb"]] = {"mime": d["mime"], "carpeta": carpeta, "cargado": [], "trozos": 0}

    def _ev_datos(self, origen, d):
        info = self._ms(d["ms"])
        buf = info["buffers"].get(d["sb"])
        if info["drm"] or not buf or info["bytes"] > LIMITE_MEMORIA:
            return
        datos = base64.b64decode(d["b64"])
        (buf["carpeta"] / f"{d['n']:010d}.bin").write_bytes(datos)
        buf["trozos"] += 1
        info["bytes"] += len(datos)
        if buf["trozos"] == 1 and init_cifrado(buf["carpeta"] / f"{d['n']:010d}.bin"):
            self._bloquear_ms(d["ms"], "el segmento de inicio declara pistas cifradas")

    def _bloquear_ms(self, ms, motivo):
        info = self._ms(ms)
        if not info["drm"]:
            info["drm"] = True
            self.log(f"DRM detectado ({motivo}): no se copia nada de ese reproductor.")
            for buf in info["buffers"].values():
                shutil.rmtree(buf["carpeta"], ignore_errors=True)

    def _ev_drm(self, origen, d):
        self.drm_dom.add(d["el"])
        if d.get("ms"):
            self._bloquear_ms(d["ms"], d.get("motivo", "EME"))
        else:
            self.log(f"DRM detectado en un reproductor ({d.get('motivo')}).")
        self.drm_desde = self.drm_desde or time.time()

    def _ev_eme(self, origen, d):
        if d["sistema"] not in self.eme:
            self.eme.add(d["sistema"])
            self.log(f"La página consulta un sistema DRM: {d['sistema']}")

    def _ev_estado(self, origen, d):
        frame = origen.get("frame")
        arriba = frame is None or frame.parent_frame is None
        if arriba:
            self.anuncio_arriba = d.get("anuncio")
            self.titulo = d["meta"].get("titulo") or self.titulo
            self.pagina_url = d.get("url") or self.pagina_url
        for texto in d["meta"].get("duraciones", []):
            valor = segundos_iso(texto)
            if valor and valor not in self.meta_duraciones:
                self.meta_duraciones.append(valor)
        anuncio = d.get("anuncio") or self.anuncio_arriba
        if anuncio:
            self.ultimo_anuncio = time.time()
        for sb in d.get("buffers", []):
            info = self._ms(sb["ms"])
            info["duracion"] = sb["duracion"] or info["duracion"]
            buf = info["buffers"].get(sb["sb"])
            if buf is not None:
                buf["cargado"] = unir_intervalos(buf["cargado"] + [list(r) for r in sb["cargado"]])
        visibles = [e for e in d["elementos"] if e["video"] and e["area"] > 0]
        mayor = max((e["area"] for e in visibles), default=0)
        for e in d["elementos"]:
            if not (e["src"] or e["ms"]):
                continue
            if e["drm"]:
                self.drm_dom.add(e["el"])
            clave = f"{e['el']}|{e['src'] or e['ms']}"
            el = self.elementos.setdefault(clave, {"id": clave, "dom": e["el"]})
            previo = el.get("tiempo", 0.0)
            reproduce = not e["pausado"] and e["tiempo"] > previo + 0.05
            el.update({k: e[k] for k in ("video", "src", "ms", "duracion", "tiempo", "pausado",
                                         "terminado", "area", "ancho", "alto", "saltos", "velocidad")})
            el["drm"] = e["el"] in self.drm_dom
            self.marcos[e["el"]] = frame
            if e["ms"]:
                info = self._ms(e["ms"])
                info["elemento"] = clave
                if el["drm"]:
                    self._bloquear_ms(e["ms"], "el elemento usa claves DRM")
            if not reproduce:
                continue
            es_anuncio = bool(anuncio) or e["enContenedorAnuncio"]
            if es_anuncio:
                el["veces_anuncio"] = el.get("veces_anuncio", 0) + 1
                el.setdefault("cortes", []).append([previo, e["tiempo"]])
            elif e["video"] and e["area"] and e["area"] >= 0.8 * mayor:
                el["veces_principal"] = el.get("veces_principal", 0) + 1

    # ---------------------------------------------------------------- red
    def procesar_red(self, contexto):
        with self.bloqueo:
            pendientes, self.respuestas = self.respuestas, []
        for r in pendientes:
            try:
                self._respuesta(contexto, r)
            except Exception as e:  # noqa: BLE001
                self.log(f"Detalle técnico (red): {type(e).__name__}: {str(e)[:160]}")

    def _respuesta(self, contexto, r):
        url = r.url
        if not url.startswith("http"):
            return
        tipo = (r.headers.get("content-type") or "").lower()
        ruta = urlsplit(url).path.lower()
        if servidor_publicitario(url):
            self.peticiones_anuncio += 1
        es_hls = ruta.endswith(".m3u8") or "mpegurl" in tipo
        es_dash = ruta.endswith(".mpd") or "dash+xml" in tipo
        es_xml = "xml" in tipo or ruta.endswith(".xml") or "vast" in url.lower() or "vmap" in url.lower()
        if not (es_hls or es_dash or es_xml) or not r.ok or r.status in (204, 206):
            return
        texto = r.text()
        if es_hls and texto.lstrip().startswith("#EXTM3U"):
            self._manifiesto_hls(contexto, url, texto, r.request.headers)
        elif es_dash and "<MPD" in texto:
            self._manifiesto_dash(url, texto, r.request.headers)
        elif "<VAST" in texto or "VMAP" in texto[:2000]:
            self.vast_visto += 1
            for m in re.finditer(r"<MediaFile[^>]*>\s*(?:<!\[CDATA\[)?\s*(\S+?)\s*(?:\]\]>)?\s*</MediaFile>", texto):
                # Lo normal es una URL absoluta; si es relativa, la página puede resolverla
                # contra el XML o contra el documento: se guardan las dos.
                self.vast_media.update({urljoin(url, m.group(1)), urljoin(self.pagina_url, m.group(1))})
            for m in re.finditer(r"<(?:VASTAdTagURI|vmap:AdTagURI)[^>]*>\s*(?:<!\[CDATA\[)?\s*(\S+?)\s*(?:\]\]>)?\s*<", texto):
                self.vast_media.add(urljoin(url, m.group(1)))
            self.log(f"Anuncio VAST detectado ({len(self.vast_media)} archivo(s) publicitario(s)).")

    def _cabeceras(self, peticion):
        util = {}
        for k, v in (peticion or {}).items():
            if k.lower() in ("referer", "origin", "authorization") or k.lower().startswith("x-"):
                util[k.title()] = v
        return util

    def _manifiesto_hls(self, contexto, url, texto, cabeceras):
        self.cuerpos[url] = texto
        datos = leer_hls(texto, url)
        if datos["tipo"] == "maestra":
            for v in datos["variantes"]:
                self.hijos.add(v["uri"])
            for a in datos["audios"]:
                self.hijos.add(a["uri"])
            aptas = [v for v in datos["variantes"] if v["alto"] <= 1080] or datos["variantes"]
            if not aptas:
                return
            mejor = max(aptas, key=lambda v: (v["alto"], v["bw"]))
            audio = next((a for a in datos["audios"] if a["grupo"] == mejor["audio"] and a["defecto"]),
                         next((a for a in datos["audios"] if a["grupo"] == mejor["audio"]), None))
            info = {"url": url, "tipo": "hls", "maestra": datos, "variante": mejor, "audio": audio,
                    "cabeceras": self._cabeceras(cabeceras), "drm": datos["drm"],
                    "ancho": mejor["ancho"], "alto": mejor["alto"]}
            self.manifiestos[url] = info
            for clave, uri in (("media", mejor["uri"]), ("media_audio", audio and audio["uri"])):
                if not uri:
                    continue
                if uri not in self.cuerpos:  # la página aún no la pidió: se pide con sus cookies
                    respuesta = contexto.request.get(uri, headers=info["cabeceras"], timeout=30000)
                    if respuesta.ok:
                        self.cuerpos[uri] = respuesta.text()
                if uri in self.cuerpos:
                    info[clave] = leer_hls(self.cuerpos[uri], uri)
            self._resumir_hls(info)
        else:
            if url in self.hijos:
                for info in self.manifiestos.values():
                    if info.get("variante", {}).get("uri") == url:
                        info["media"] = datos
                        self._resumir_hls(info)
                    elif (info.get("audio") or {}).get("uri") == url:
                        info["media_audio"] = datos
                return
            info = {"url": url, "tipo": "hls", "media": datos, "variante": {"uri": url},
                    "cabeceras": self._cabeceras(cabeceras), "drm": datos["drm"]}
            self.manifiestos[url] = info
            self._resumir_hls(info)

    def _resumir_hls(self, info):
        if info["drm"]:
            self.drm_desde = self.drm_desde or time.time()
        media = info.get("media")
        if not media:
            return
        info["drm"] = info["drm"] or media["drm"] or bool((info.get("media_audio") or {}).get("drm"))
        if info["drm"]:
            self.drm_desde = self.drm_desde or time.time()
        info["duracion"] = media["duracion"]
        info["en_vivo"] = media["en_vivo"]
        info["anuncio_seg"] = media["anuncio_seg"]
        info["todo_anuncio"] = media["segmentos"] and all(s["anuncio"] for s in media["segmentos"])
        if media["anuncio_seg"] and not info.get("avisado"):
            info["avisado"] = True
            self.log(f"El manifiesto HLS lleva {media['anuncio_seg']:.0f} s de anuncios insertados "
                     "(marcas CUE/SCTE-35): se recortarán.")

    def _manifiesto_dash(self, url, texto, cabeceras):
        self.cuerpos[url] = texto
        datos = leer_dash(texto, url)
        self.manifiestos[url] = {
            "url": url, "tipo": "dash", "dash": datos, "cabeceras": self._cabeceras(cabeceras),
            "drm": datos["drm"], "duracion": datos["duracion"], "en_vivo": datos["en_vivo"],
            "ancho": datos["ancho"], "alto": datos["alto"], "anuncio_seg": datos["anuncio_seg"],
            "todo_anuncio": bool(datos["periodos"]) and all(p["anuncio"] for p in datos["periodos"]),
        }
        if datos["drm"]:
            self.drm_desde = self.drm_desde or time.time()
            self.log("El manifiesto DASH declara protección DRM (ContentProtection).")
        if datos["anuncio_seg"]:
            self.log(f"El manifiesto DASH lleva {datos['anuncio_seg']:.0f} s en periodos de anuncio: se recortarán.")

    # ---------------------------------------------------------------- clasificación
    def opciones(self):
        with self.bloqueo:
            return self._opciones()

    def _opciones(self):
        opciones = []
        for url, m in self.manifiestos.items():
            if url in self.hijos and m.get("maestra") is None:
                continue
            opciones.append({"id": "m:" + url, "tipo": m["tipo"], "url": url, "manifiesto": m,
                             "duracion": m.get("duracion"), "ancho": m.get("ancho"), "alto": m.get("alto"),
                             "drm": m["drm"], "ms": None, "el": None})
        for ms, info in self.mediasources.items():
            if not info["buffers"] and not info["drm"]:
                continue
            dur = info["duracion"]
            pareja = next((o for o in opciones if o["manifiesto"] and o["ms"] is None and dur and o["duracion"]
                           and abs(o["duracion"] - dur) <= 1.5), None)
            if pareja is None:
                pareja = {"id": "ms:" + ms, "tipo": "memoria", "url": None, "manifiesto": None,
                          "duracion": dur, "ancho": None, "alto": None, "drm": False, "el": None}
                opciones.append(pareja)
            pareja["ms"] = ms
            pareja["drm"] = pareja["drm"] or info["drm"]
            pareja["el"] = info["elemento"]
        vistos = set()
        for el in self.elementos.values():
            src = el.get("src")
            if not src or not src.startswith("http") or src in vistos:
                continue
            vistos.add(src)
            nativo = next((o for o in opciones if o["url"] == src), None)
            if nativo:
                nativo["el"] = el["id"]
                continue
            opciones.append({"id": "d:" + src, "tipo": "directo", "url": src, "manifiesto": None,
                             "duracion": el.get("duracion"), "ancho": el.get("ancho"), "alto": el.get("alto"),
                             "drm": False, "ms": None, "el": el["id"]})

        for o in opciones:
            el = self.elementos.get(o["el"]) or {}
            o["drm"] = o["drm"] or el.get("dom") in self.drm_dom
            if not o["ancho"] and el.get("ancho"):
                o["ancho"], o["alto"] = el["ancho"], el["alto"]
            if not o["duracion"] and el.get("duracion"):
                o["duracion"] = el["duracion"]
            puntos, motivos = 0, []
            url = o["url"] or ""
            if url and (url_publicitaria(url) or servidor_publicitario(url)):
                puntos += 3
                motivos.append("ruta o servidor publicitario")
            if url and url in self.vast_media:
                puntos += 6
                motivos.append("archivo de un anuncio VAST")
            if (o["manifiesto"] or {}).get("todo_anuncio"):
                puntos += 3
                motivos.append("manifiesto marcado entero como anuncio")
            dur = o["duracion"] or 0
            if 0 < dur < 90 and any((p["duracion"] or 0) > max(300, 3 * dur) for p in opciones if p is not o):
                puntos += 2
                motivos.append("corto frente a otro vídeo largo")
            anuncio, principal = el.get("veces_anuncio", 0), el.get("veces_principal", 0)
            if anuncio >= 2 and anuncio >= principal:
                puntos += 3 if principal == 0 else 2
                motivos.append("se reprodujo con la interfaz de anuncio")
            if principal >= 2 and principal > anuncio:
                puntos -= 3
                motivos.append("reproductor principal en pantalla")
            if dur and any(abs(dur - m) <= 3 for m in self.meta_duraciones):
                puntos -= 3
                motivos.append("duración igual a la que publica la página")
            o["puntos"], o["motivos"] = puntos, motivos
            o["estado"] = "drm" if o["drm"] else "anuncio" if puntos >= 3 else "candidato"
            o["cortes"] = unir_intervalos([c for c in el.get("cortes", []) if c[1] > c[0]])
            o["memoria"], o["completo"] = self._memoria(o)
        return opciones

    def _memoria(self, opcion):
        info = self.mediasources.get(opcion["ms"])
        if not info or info["drm"] or not info["buffers"]:
            return 0.0, False
        dur = info["duracion"] or opcion["duracion"] or 0
        cargado = min(cubierto(b["cargado"]) for b in info["buffers"].values())
        return cargado, bool(dur) and cargado >= dur - 1.0

    @staticmethod
    def principal(opciones):
        """La mejor opción no publicitaria. Devuelve (opción, ambigua)."""
        candidatos = [o for o in opciones if o["estado"] == "candidato"
                      and (o["tipo"] != "memoria" or o["memoria"] > 0)]
        if not candidatos:
            return None, False
        candidatos.sort(key=lambda o: (o["puntos"], -(o["duracion"] or 0)))
        primero = candidatos[0]
        ambigua = len(candidatos) > 1 and candidatos[1]["puntos"] == primero["puntos"] \
            and abs((candidatos[1]["duracion"] or 0) - (primero["duracion"] or 0)) > 1.5
        return primero, ambigua

    # ---------------------------------------------------------------- navegador
    def abrir(self, pw):
        argumentos = ["--autoplay-policy=no-user-gesture-required"] if self.automatico else []
        errores = []
        for canal in ("msedge", "chrome", None):
            try:
                if self.automatico or not self.perfil:
                    navegador = pw.chromium.launch(channel=canal, headless=self.automatico, args=argumentos)
                    return navegador, navegador.new_context(no_viewport=not self.automatico)
                Path(self.perfil).mkdir(parents=True, exist_ok=True)
                contexto = pw.chromium.launch_persistent_context(
                    str(self.perfil), channel=canal, headless=False, no_viewport=True, args=argumentos)
                return None, contexto
            except Exception as e:  # noqa: BLE001 - se prueba el siguiente navegador
                errores.append(f"{canal or 'chromium'}: {str(e).splitlines()[0][:150]}")
        raise RuntimeError("No se pudo abrir Edge ni Chrome para detectar el vídeo.\n" + "\n".join(errores))

    def ejecutar(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:
            raise RuntimeError("Falta el componente para controlar el navegador. Ejecuta:\n"
                               "python -m pip install playwright") from e

        self.carpeta.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as pw:
            navegador, contexto = self.abrir(pw)
            cerrado = threading.Event()
            contexto.on("close", lambda *_: cerrado.set())
            try:
                contexto.add_init_script(path=str(SONDA))
                contexto.expose_binding("__dvEvento", self.evento)
                contexto.on("response", lambda r: self.respuestas.append(r))
                pagina = contexto.pages[0] if contexto.pages else contexto.new_page()
                self.estado("Abriendo la página en el navegador...")
                try:
                    pagina.goto(self.enlace, wait_until="domcontentloaded", timeout=60000)
                except Exception as e:  # noqa: BLE001 - la página puede seguir cargando
                    self.log(f"La página tardó en cargar ({type(e).__name__}); se sigue observando.")
                self.agente = pagina.evaluate("navigator.userAgent")
                if not self.automatico:
                    self.log("Reproduce el vídeo en la ventana del navegador; aquí verás lo que se detecta.")
                inicio = time.time()
                while True:
                    if self.cancelado.is_set():
                        raise self.error_cancelado
                    abiertas = [p for p in contexto.pages if not p.is_closed()] if not cerrado.is_set() else []
                    if not abiertas:
                        raise RuntimeError("Se cerró el navegador antes de elegir el vídeo.")
                    abiertas[-1].wait_for_timeout(300)
                    self.procesar_red(contexto)
                    opciones = self.opciones()
                    elegido = self.decidir(opciones, inicio)
                    if elegido:
                        return self.plan(contexto, elegido)
            finally:
                try:
                    contexto.close()
                    if navegador:
                        navegador.close()
                except Exception:  # noqa: BLE001 - ya cerrado por el usuario
                    pass

    def _notificar(self, opciones, principal, ambigua, nota):
        vista = [{k: o[k] for k in ("id", "tipo", "url", "duracion", "ancho", "alto", "puntos",
                                    "motivos", "estado", "memoria", "completo")} for o in opciones]
        clave = repr((vista, principal and principal["id"], nota))
        if clave != self.notificado:
            self.notificado = clave
            self.avisar("flujos", {"opciones": vista, "principal": principal and principal["id"],
                                   "ambigua": ambigua, "nota": nota})

    def decidir(self, opciones, inicio):
        principal, ambigua = self.principal(opciones)
        reproduciendo_anuncio = time.time() - self.ultimo_anuncio < 1.0
        nota = ""
        if self.eleccion and self.eleccion["tipo"] == "memoria" and not self.eleccion["completo"]:
            actual = next((o for o in opciones if o["id"] == self.eleccion["id"]), self.eleccion)
            if actual["completo"]:
                return actual
            nota = (f"Esperando a que el reproductor cargue el vídeo entero: "
                    f"{actual['memoria']:.0f} de {actual['duracion'] or 0:.0f} s.")
            self.estado(nota)
            self._notificar(opciones, principal, ambigua, nota)
            self._ordenes(opciones)
            return None
        if self.automatico:
            if time.time() - inicio > self.limite:
                if any(o["estado"] == "drm" for o in opciones):
                    raise RuntimeError(MENSAJE_DRM)
                raise RuntimeError("No se detectó ningún vídeo reproduciéndose en la página.")
            if principal is None:
                if self.drm_desde and time.time() - self.drm_desde > 4:
                    raise RuntimeError(MENSAJE_DRM)
                return None
            if ambigua:
                if time.time() - inicio > 20:
                    raise RuntimeError("Hay varios vídeos posibles en la página; no se puede elegir solo.")
                return None
            if self.estable[0] != principal["id"] or reproduciendo_anuncio:
                self.estable = (principal["id"], time.time())
                return None
            if time.time() - self.estable[1] < 2.0:
                return None
            if principal["ms"] and not principal["completo"]:
                return None  # en modo automático se espera también la copia de memoria (respaldo)
            return principal
        if reproduciendo_anuncio:
            principal, nota = None, "Se está reproduciendo un anuncio: espera a que empiece el vídeo."
        self._notificar(opciones, principal, ambigua, nota)
        return self._ordenes(opciones)

    def _ordenes(self, opciones):
        while True:
            try:
                orden, dato = self.ordenes.get_nowait()
            except Exception:  # noqa: BLE001 - cola vacía
                return None
            if orden == "acelerar":
                self._acelerar(opciones)
            elif orden == "elegir":
                elegido = next((o for o in opciones if o["id"] == dato), None)
                if elegido is None:
                    continue
                if elegido["estado"] == "drm":
                    raise RuntimeError(MENSAJE_DRM)
                if elegido["estado"] == "anuncio":
                    self.log("Ese vídeo es un anuncio (" + "; ".join(elegido["motivos"]) + "): elige otro.")
                    self.notificado = None  # vuelve a enviar la lista para reactivar el botón
                    continue
                if elegido["tipo"] == "memoria" and not elegido["completo"]:
                    self.eleccion = elegido
                    self.log("Se copiará desde la memoria del reproductor: deja que se reproduzca "
                             "hasta el final (puedes pulsar «Reproducir rápido»).")
                    return None
                return elegido

    def _acelerar(self, opciones):
        principal, _ = self.principal(opciones)
        objetivo = (self.elementos.get((self.eleccion or principal or {}).get("el")) or {}).get("dom")
        marco = self.marcos.get(objetivo)
        if marco is None:
            self.log("Todavía no hay un vídeo principal que acelerar.")
            return
        try:
            marco.evaluate("([e, v]) => window.__dvAcelerar && window.__dvAcelerar(e, v)", [objetivo, 8])
            self.log("Reproducción acelerada (×8, sin sonido) para copiar el vídeo antes.")
        except Exception as e:  # noqa: BLE001
            self.log(f"No se pudo acelerar: {e}")

    # ---------------------------------------------------------------- plan de descarga
    def plan(self, contexto, opcion):
        if opcion["estado"] == "drm":
            raise RuntimeError(MENSAJE_DRM)
        self.log(f"Vídeo elegido: {self.describir(opcion)}")
        if opcion["motivos"]:
            self.log("   señales: " + "; ".join(opcion["motivos"]))
        cookies = contexto.cookies()
        archivo_cookies = self.carpeta / "cookies.txt"
        lineas = ["# Netscape HTTP Cookie File"]
        for c in cookies:
            dominio = c["domain"]
            lineas.append("\t".join([dominio, "TRUE" if dominio.startswith(".") else "FALSE", c["path"],
                                     "TRUE" if c["secure"] else "FALSE",
                                     str(int(c["expires"])) if c.get("expires", -1) > 0 else "0",
                                     c["name"], c["value"]]))
        archivo_cookies.write_text("\n".join(lineas) + "\n", encoding="utf-8")
        cabeceras = {"User-Agent": self.agente, "Referer": self.pagina_url}
        cabeceras.update((opcion["manifiesto"] or {}).get("cabeceras") or {})
        info_ms = self.mediasources.get(opcion["ms"]) or {}
        el = self.elementos.get(opcion["el"]) or {}
        return {
            "opcion": opcion, "titulo": self.titulo or "video", "cabeceras": cabeceras,
            "cookies": archivo_cookies, "cuerpos": dict(self.cuerpos),
            "cookie_por_url": {o: "; ".join(f"{c['name']}={c['value']}" for c in contexto.cookies(o))
                               for o in [opcion["url"]] if o},
            "buffers": [dict(b) for b in info_ms.get("buffers", {}).values()],
            "saltos": el.get("saltos", 0),
        }

    @staticmethod
    def describir(o):
        nombres = {"hls": "HLS", "dash": "DASH", "directo": "enlace directo", "memoria": "copia de memoria"}
        partes = [nombres.get(o["tipo"], o["tipo"])]
        if o.get("alto"):
            partes.append(f"{o['ancho']}x{o['alto']}")
        if o.get("duracion"):
            partes.append(f"{o['duracion']:.0f} s")
        return ", ".join(partes)


# --------------------------------------------------------------------------- descargas sin yt-dlp

def _cabeceras_ffmpeg(plan, url):
    cab = dict(plan["cabeceras"])
    agente = cab.pop("User-Agent", "")
    cookie = plan["cookie_por_url"].get(url)
    if cookie:
        cab["Cookie"] = cookie
    argumentos = ["-user_agent", agente] if agente else []
    if cab:
        argumentos += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in cab.items())]
    return argumentos


ENTRADA_RED = ["-protocol_whitelist", "http,https,tcp,tls,crypto,data,httpproxy"]


class ServidorLocal:
    """Sirve las listas filtradas por HTTP en 127.0.0.1: así ffmpeg acepta las cabeceras
    (User-Agent, Referer, Cookie) y las reenvía a los segmentos reales."""

    def __init__(self, carpeta):
        import functools
        from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

        class Manejador(SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

        self.servidor = ThreadingHTTPServer(("127.0.0.1", 0),
                                            functools.partial(Manejador, directory=str(carpeta)))
        threading.Thread(target=self.servidor.serve_forever, daemon=True).start()

    def url(self, archivo):
        return f"http://127.0.0.1:{self.servidor.server_port}/{Path(archivo).name}"

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.servidor.shutdown()
        self.servidor.server_close()


def descargar_hls_local(plan, carpeta, ffmpeg):
    """Descarga desde las listas que recibió la página, sin los segmentos de anuncio."""
    m = plan["opcion"]["manifiesto"]
    media, audio = m.get("media"), m.get("media_audio")
    if not media:
        raise RuntimeError("No se pudo leer la lista de segmentos del vídeo.")
    tramos = tramos_sin_anuncio(media["segmentos"])
    if not tramos:
        raise RuntimeError("El manifiesto solo contiene anuncios.")
    partes, total = [], 0.0
    with ServidorLocal(carpeta) as local:
        for i, tramo in enumerate(tramos):
            parte, duracion = _tramo_hls(plan, m, audio, tramo, i, carpeta, ffmpeg, local)
            partes.append(parte)
            total += duracion
    return _concatenar(partes, carpeta, ffmpeg, total), total


def _tramo_hls(plan, m, audio, tramo, i, carpeta, ffmpeg, local):
    """Descarga un tramo contiguo de contenido (vídeo y, si va aparte, su audio)."""
    hls_entrada = [*_cabeceras_ffmpeg(plan, m["url"]), *ENTRADA_RED, "-allowed_extensions", "ALL",
                   "-extension_picky", "0"]
    lista_v = carpeta / f"tramo{i}_v.m3u8"
    escribir_hls(tramo, lista_v)
    ini, fin = tramo[0]["ini"], tramo[-1]["ini"] + tramo[-1]["dur"]
    entradas = [*hls_entrada, "-i", local.url(lista_v)]
    mapas = ["-map", "0:v:0", "-map", "0:a:0?"]
    if audio:
        segs_a = [s for s in audio["segmentos"] if not s["anuncio"]
                  and s["ini"] >= ini - 0.05 and s["ini"] < fin - 0.05]
        if segs_a:
            lista_a = carpeta / f"tramo{i}_a.m3u8"
            escribir_hls(segs_a, lista_a)
            entradas += [*hls_entrada, "-i", local.url(lista_a)]
            mapas = ["-map", "0:v:0", "-map", "1:a:0"]
    parte = carpeta / f"tramo{i}.mp4"
    ffmpeg([*entradas, *mapas, "-c", "copy", "-movflags", "+faststart", str(parte)], fin - ini)
    return parte, fin - ini


def descargar_dash_local(plan, carpeta, ffmpeg):
    m = plan["opcion"]["manifiesto"]
    periodos = [p for p in m["dash"]["periodos"] if not p["anuncio"]]
    if not periodos:
        raise RuntimeError("El manifiesto solo contiene anuncios.")
    partes, total = [], 0.0
    with ServidorLocal(carpeta) as local:
        for i, periodo in enumerate(periodos):
            mpd = carpeta / f"periodo{i}.mpd"
            escribir_dash_periodo(m["dash"], periodo, mpd)
            parte = carpeta / f"periodo{i}.mp4"
            ffmpeg([*_cabeceras_ffmpeg(plan, m["url"]), *ENTRADA_RED, "-i", local.url(mpd),
                    "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart", str(parte)],
                   periodo["dur"] or 0)
            partes.append(parte)
            total += periodo["dur"] or 0
    return _concatenar(partes, carpeta, ffmpeg, total), total


def reconstruir_memoria(plan, carpeta, ffmpeg, log):
    """Une lo que el reproductor metió en sus SourceBuffer y quita los cortes de anuncio."""
    opcion = plan["opcion"]
    pistas = []
    for i, buf in enumerate(plan["buffers"]):
        trozos = sorted(buf["carpeta"].glob("*.bin"))
        if not trozos:
            continue
        if init_cifrado(trozos[0]):
            raise RuntimeError(MENSAJE_DRM)
        pista = carpeta / f"pista{i}{extension_de(buf['mime'])}"
        with open(pista, "wb") as salida:
            for t in trozos:
                with open(t, "rb") as f:
                    shutil.copyfileobj(f, salida)
        pistas.append(pista)
    if not pistas:
        raise RuntimeError("El reproductor no cargó datos del vídeo.")
    if plan["saltos"]:
        log("Aviso: hubo saltos en la reproducción; si falta algún tramo, reprodúcelo entero sin saltar.")
    webm = all(p.suffix == ".webm" for p in pistas)
    unido = carpeta / ("memoria.mkv" if webm else "memoria.mp4")
    entradas = []
    for p in pistas:
        entradas += ["-i", str(p)]
    mapas = []
    for i in range(len(pistas)):
        mapas += ["-map", str(i)]
    duracion = opcion["duracion"] or 0
    ffmpeg([*entradas, *mapas, "-c", "copy", *([] if webm else ["-movflags", "+faststart"]), str(unido)], duracion)
    cortes = [c for c in opcion.get("cortes", []) if c[1] - c[0] >= 0.5]
    if not cortes or not duracion or sum(c[1] - c[0] for c in cortes) > duracion * 0.5:
        return unido, duracion
    log("Se quitan los anuncios insertados en el mismo reproductor: "
               + ", ".join(f"{a:.0f}-{b:.0f} s" for a, b in cortes))
    lista, posicion, conservado = [], 0.0, 0.0
    for ini, fin in cortes + [[duracion, duracion]]:
        if ini - posicion >= 0.3:
            lista += [f"file '{unido.as_posix()}'", f"inpoint {posicion:.3f}", f"outpoint {ini:.3f}"]
            conservado += ini - posicion
        posicion = max(posicion, fin)
    texto = carpeta / "sin_anuncios.txt"
    texto.write_text("\n".join(lista) + "\n", encoding="utf-8")
    final = carpeta / ("sin_anuncios" + unido.suffix)
    ffmpeg(["-f", "concat", "-safe", "0", "-i", str(texto), "-c", "copy", str(final)], conservado)
    return final, conservado


def _concatenar(partes, carpeta, ffmpeg, total):
    if len(partes) == 1:
        return partes[0]
    lista = carpeta / "partes.txt"
    lista.write_text("\n".join(f"file '{p.as_posix()}'" for p in partes) + "\n", encoding="utf-8")
    destino = carpeta / "unido.mp4"
    ffmpeg(["-f", "concat", "-safe", "0", "-i", str(lista), "-c", "copy", "-movflags", "+faststart",
            str(destino)], total)
    return destino
