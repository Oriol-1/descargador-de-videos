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
import ipaddress
import socket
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
    "googletagservices.com", "adservice.google.com", "taboola.com", "outbrain.com", "mgid.com",
    "revcontent.com", "ezoic.net",
    # Redes de ventanas emergentes y publicidad engañosa (fuente habitual de phishing y malware)
    "popads.net", "popcash.net", "propellerads.com", "adsterra.com", "exoclick.com", "juicyads.com",
    "trafficjunky.net", "adcash.com", "hilltopads.net", "clickadu.com", "onclickads.net",
    "onclkds.com", "galaksion.com", "admaven.com", "ad-maven.com", "a-ads.com", "zeropark.com",
    "realsrv.com", "tsyndicate.com", "adspyglass.com", "bidgear.com", "monetag.com",
    "richads.com", "evadav.com", "pushground.com", "clickaine.com", "trafficstars.com",
)
# Peticiones a estos servidores se cortan en el navegador de captura (si la protección está activa).
PATRON_BLOQUEO = re.compile(r"^[a-z]+://([^/?#]*\.)?(" + "|".join(re.escape(s) for s in SERVIDORES_ANUNCIO)
                            + r")(:\d+)?([/?#]|$)", re.I)
# Playwright lanza el navegador sin estas protecciones; en uso real se recuperan.
PROTECCIONES_DESACTIVADAS = ["--disable-popup-blocking", "--disable-client-side-phishing-detection",
                             "--disable-background-networking", "--disable-component-update"]
PALABRAS_ANUNCIO = {"ad", "ads", "advert", "advertisement", "preroll", "midroll", "postroll",
                    "anuncio", "publicidad", "commercial", "sponsor"}
LIMITE_MEMORIA = 8 * 1024 ** 3  # no copiar más de 8 GB en total desde los reproductores
# Identificadores que genera la sonda. La página también puede llamar al canal de la sonda,
# así que TODO lo que llega por él se valida antes de usarlo (nunca se usa como ruta sin comprobar).
ID_SONDA = re.compile(r"^(ms|sb|el)[a-z0-9]{1,12}-\d{1,9}$")
MAX_ELEMENTOS = 300


# --------------------------------------------------------------------------- utilidades

def palabras(texto):
    normal = unicodedata.normalize("NFKD", str(texto).casefold())
    return set(re.findall(r"[a-z0-9]+", "".join(c for c in normal if not unicodedata.combining(c))))


def url_publicitaria(url):
    """Ruta con carpetas típicas de anuncios (/preroll/, /vast/…)."""
    ruta = urlsplit(url or "").path
    directorios = unquote(ruta).casefold().split("/")[:-1]
    return any(d in RUTAS_ANUNCIO for d in directorios)


def sitio(url_o_host):
    """Dominio registrable aproximado: 'a.b.ejemplo.com' -> 'ejemplo.com', 'x.ejemplo.co.uk' -> 'ejemplo.co.uk'."""
    host = (urlsplit(url_o_host).hostname if "://" in url_o_host else url_o_host) or ""
    host = host.casefold().rstrip(".")
    partes = host.split(".")
    if re.fullmatch(r"[\d.]+|\[.*\]|localhost", host) or len(partes) <= 2:
        return host
    if partes[-2] in {"co", "com", "org", "net", "gov", "gob", "edu", "ac", "nom"} and len(partes[-1]) == 2:
        return ".".join(partes[-3:])
    return ".".join(partes[-2:])


def red_privada(url):
    """True si la URL apunta a este equipo o a la red local (o no es http/https)."""
    partes = urlsplit(url or "")
    if partes.scheme not in ("http", "https"):
        return True
    host = (partes.hostname or "").strip("[]")
    if not host or host == "localhost" or host.endswith((".local", ".localhost", ".internal", ".lan")):
        return True
    try:
        ips = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            ips = [ipaddress.ip_address(i[4][0].split("%")[0]) for i in socket.getaddrinfo(host, None)]
        except (OSError, ValueError):
            return False  # no se resuelve: la descarga fallará sola
    return any(i.is_private or i.is_loopback or i.is_link_local or i.is_reserved or i.is_multicast
               or i.is_unspecified for i in ips)


def comprobar_destinos(urls, origen):
    """Un manifiesto de internet no puede mandar a descargar de este equipo ni de la red local."""
    if red_privada(origen):
        return  # el propio manifiesto es local (pruebas, servidor casero): se permite
    for url in urls:
        if red_privada(url):
            raise RuntimeError(f"El manifiesto apunta a una dirección local o no permitida ({url[:80]}); "
                               "se ha detenido la descarga por seguridad.")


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
                 automatico=False, perfil=None, limite=180, error_cancelado=KeyboardInterrupt,
                 proteger=True):
        self.enlace = enlace
        self.carpeta = Path(carpeta)
        self.log, self.estado, self.avisar = log, estado, avisar
        self.ordenes, self.cancelado = ordenes, cancelado
        self.automatico = automatico
        self.perfil = perfil
        self.limite = limite
        self.error_cancelado = error_cancelado
        self.proteger = proteger        # bloquear publicidad, ventanas emergentes, descargas y avisos
        self.contexto = None
        self.bloqueados = {}            # servidor publicitario -> peticiones cortadas
        self.paginas_nuevas = []        # (página, hora) abiertas por la web, pendientes de revisar
        self.propias = set()
        self.avisos_formulario = set()
        self.aviso_seguridad = ""
        self.sitio_ref = sitio(enlace)   # web del vídeo (tras las redirecciones del servidor)
        self.url_buena = enlace          # última dirección de esa web en la pestaña principal
        self.navegaciones = []           # (pestaña, url) de la pestaña principal, por revisar
        self.desvios = []                # horas de los desvíos revertidos
        self.redirecciones = {}          # sitio -> redirecciones forzadas bloqueadas
        self.cargando = True             # durante la carga inicial se aceptan sus redirecciones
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
        if not self._valido(tipo, datos):
            if not getattr(self, "_falso_avisado", False):
                self._falso_avisado = True
                self.log("⚠ La página envió datos falsos al programa; se ignoran.")
            return
        try:
            with self.bloqueo:
                getattr(self, "_ev_" + tipo, lambda *_: None)(origen, datos)
        except Exception as e:  # noqa: BLE001 - un evento raro no debe parar la captura
            self.log(f"Detalle técnico (sonda): {e!r}")

    @staticmethod
    def _valido(tipo, d):
        """Comprueba la forma de lo que llega por el canal de la sonda (la página puede imitarlo)."""
        if not isinstance(d, dict) or tipo not in ("mediasource", "buffer", "datos", "drm", "eme", "estado"):
            return False
        ids = lambda *v: all(x is None or (isinstance(x, str) and ID_SONDA.match(x)) for x in v)
        if tipo in ("mediasource", "buffer", "datos", "drm"):
            if not ids(d.get("ms"), d.get("sb"), d.get("el")):
                return False
        if tipo == "buffer":
            return isinstance(d.get("sb"), str) and isinstance(d.get("mime"), str) and len(d["mime"]) < 200
        if tipo == "datos":
            n = d.get("n")
            return (isinstance(d.get("sb"), str) and isinstance(n, int) and not isinstance(n, bool)
                    and 0 < n < 10 ** 9 and isinstance(d.get("b64"), str))
        if tipo == "eme":
            return isinstance(d.get("sistema"), str) and len(d["sistema"]) < 200
        if tipo == "estado":
            elementos, buffers = d.get("elementos"), d.get("buffers")
            if not (isinstance(elementos, list) and isinstance(buffers, list) and isinstance(d.get("meta"), dict)
                    and len(elementos) <= MAX_ELEMENTOS and len(buffers) <= MAX_ELEMENTOS):
                return False
            if not all(isinstance(e, dict) and ids(e.get("el"), e.get("ms")) and isinstance(e.get("el"), str)
                       for e in elementos):
                return False
            if not all(isinstance(b, dict) and ids(b.get("sb"), b.get("ms")) and isinstance(b.get("sb"), str)
                       and isinstance(b.get("cargado"), list) and len(b["cargado"]) <= 1000 for b in buffers):
                return False
        return True

    def _ms(self, ms):
        return self.mediasources.setdefault(ms, {"buffers": {}, "drm": False, "bytes": 0,
                                                 "duracion": None, "elemento": None})

    def _ev_mediasource(self, origen, d):
        self._ms(d["ms"])

    def _ev_buffer(self, origen, d):
        info = self._ms(d["ms"])
        base = (self.carpeta / "memoria").resolve()
        carpeta = (base / d["sb"]).resolve()
        if carpeta.parent != base:  # defensa extra: nunca fuera de la carpeta de la captura
            return
        carpeta.mkdir(parents=True, exist_ok=True)
        info["buffers"][d["sb"]] = {"mime": d["mime"], "carpeta": carpeta, "cargado": [], "trozos": 0}

    def _ev_datos(self, origen, d):
        info = self._ms(d["ms"])
        buf = info["buffers"].get(d["sb"])
        total = sum(m["bytes"] for m in self.mediasources.values())
        if info["drm"] or not buf or total > LIMITE_MEMORIA:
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
        if d.get("sensibles"):
            self._formulario_sensible(d["url"], d["sensibles"])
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

    # ---------------------------------------------------------------- protección
    def _formulario_sensible(self, url, tipos):
        host = urlsplit(url).hostname or url
        clave = (host, tuple(tipos))
        if clave in self.avisos_formulario:
            return
        self.avisos_formulario.add(clave)
        texto = (f"⚠ La página {host} pide {' y '.join(tipos)}. El programa nunca necesita esos datos: "
                 "escríbelos solo si es la web auténtica y quieres iniciar sesión en ella.")
        if sitio(host) != self.sitio_ref:
            texto += f" ¡Ojo! No es la web que abriste ({self.sitio_ref})."
        self.aviso_seguridad = texto
        self.log(texto)

    def _filtrar(self, route):
        """Todas las peticiones del navegador de captura pasan por aquí (con la protección activa):
        se cortan las de publicidad conocida y se impide que la pestaña del vídeo sea llevada a
        otro sitio (redirecciones forzadas de publicidad o phishing)."""
        if not self.proteger:
            route.continue_()
            return
        peticion = route.request
        if PATRON_BLOQUEO.match(peticion.url):
            self._bloquear(route)
            return
        if not self.cargando and peticion.is_navigation_request() and peticion.redirected_from is None \
                and peticion.url.startswith("http") and sitio(peticion.url) != self.sitio_ref:
            try:
                marco = peticion.frame
                principal = marco.parent_frame is None and marco.page in self.propias
            except Exception:  # noqa: BLE001 - petición sin marco (service worker)
                principal = False
            if principal:
                destino = sitio(peticion.url)
                self.redirecciones[destino] = self.redirecciones.get(destino, 0) + 1
                if self.redirecciones[destino] == 1:
                    self.log(f"⚠ La web intentó llevarte a otro sitio ({destino}): bloqueado. Si era un "
                             "enlace tuyo, desactiva el bloqueo para seguirlo.")
                # 204: el navegador cancela la navegación y la página del vídeo sigue intacta.
                route.fulfill(status=204, body="")
                return
        route.continue_()

    def _bloquear(self, route):
        host = sitio(route.request.url)
        self.bloqueados[host] = self.bloqueados.get(host, 0) + 1
        if self.bloqueados[host] == 1:
            self.log(f"Publicidad bloqueada: {host}")
        route.abort("blockedbyclient")

    def _dialogo(self, dialogo):
        if dialogo.type != "beforeunload":
            self.log(f"Aviso de la página descartado: «{dialogo.message[:100]}»")
        try:
            dialogo.dismiss()
        except Exception:  # noqa: BLE001 - la página ya se cerró
            pass

    def _descarga(self, descarga):
        self.log(f"La página intentó descargar «{descarga.suggested_filename}»: bloqueado. "
                 "Para guardar vídeos usa siempre este programa, no los botones de la web.")
        try:
            descarga.cancel()
        except Exception:  # noqa: BLE001
            pass

    def _pagina(self, pagina):
        pagina.on("dialog", self._dialogo)
        pagina.on("download", self._descarga)
        pagina.on("framenavigated",
                  lambda marco: marco.parent_frame is None and self.navegaciones.append((marco.page, marco.url)))
        if pagina not in self.propias:
            self.paginas_nuevas.append((pagina, time.time()))

    def revisar_ventanas(self):
        """Cierra las ventanas emergentes que abre la web hacia otros sitios o hacia publicidad."""
        pendientes, self.paginas_nuevas = self.paginas_nuevas, []
        for pagina, hora in pendientes:
            if pagina.is_closed() or not self.proteger or pagina in self.propias \
                    or re.match(r"(edge|chrome)://", pagina.url):
                continue
            url = pagina.url
            if not url.startswith("http"):
                # En blanco o interna (p. ej. la de una descarga cancelada): es inofensiva y cerrarla
                # puede bloquear el navegador. Se sigue vigilando por si luego carga otra web.
                if time.time() - hora < 120:
                    self.paginas_nuevas.append((pagina, hora))
                continue
            destino = sitio(url)
            if destino == self.sitio_ref and not PATRON_BLOQUEO.match(url):
                continue  # misma web (p. ej. su propio inicio de sesión)
            self.log(f"Ventana emergente cerrada: {destino} "
                     "(si la necesitas para iniciar sesión, desactiva la protección).")
            try:
                pagina.close()
            except Exception:  # noqa: BLE001
                pass

    def revisar_navegaciones(self):
        """Si la web manda la pestaña del vídeo a otro sitio (redirección forzada de publicidad
        o de phishing), se devuelve al vídeo."""
        pendientes, self.navegaciones = self.navegaciones, []
        for pagina, url in pendientes:
            if pagina.is_closed() or pagina not in self.propias or not url.startswith("http"):
                continue
            destino = sitio(url)
            if destino == self.sitio_ref:
                self.url_buena = url
                continue
            if not self.proteger:
                continue
            ahora = time.time()
            self.desvios = [h for h in self.desvios if ahora - h < 60] + [ahora]
            if len(self.desvios) > 5:
                if len(self.desvios) == 6:
                    self.log(f"La web insiste en llevarte a {destino}. Si es su inicio de sesión, desactiva "
                             "el bloqueo un momento; si no, cierra el navegador.")
                continue
            self.log(f"⚠ La web intentó llevarte a otro sitio ({destino}): se ha vuelto al vídeo.")
            try:
                pagina.goto(self.url_buena, wait_until="commit", timeout=30000)
            except Exception:  # noqa: BLE001 - se reintenta en la siguiente vuelta si hace falta
                pass

    def pestana_principal(self, abiertas):
        """La pestaña del vídeo. Si la web la cerró, se sigue en otra de la misma web o se reabre."""
        vivas = [p for p in abiertas if p in self.propias]
        if vivas:
            return vivas[0]
        misma = next((p for p in abiertas if p.url.startswith("http") and sitio(p.url) == self.sitio_ref), None)
        if misma is None:
            self.log("La web cerró la pestaña del vídeo: se vuelve a abrir.")
            misma = self.contexto.new_page()
            self.propias.add(misma)
            try:
                misma.goto(self.url_buena, wait_until="commit", timeout=60000)
            except Exception:  # noqa: BLE001
                pass
        else:
            self.log("La web cerró la pestaña del vídeo y sigue en otra: se observa esa.")
        self.propias.add(misma)
        return misma

    def _revision_final(self, pagina):
        """Antes de cerrar la captura, espera un momento a las ventanas emergentes que aún están
        cargando (hasta 1 s) y cierra las que hayan ido a otro sitio."""
        limite = time.time() + 1.0
        while self.proteger and time.time() < limite and any(
                not p.is_closed() and p.url in ("", "about:blank") for p, _ in self.paginas_nuevas):
            pagina.wait_for_timeout(100)
        self.revisar_ventanas()

    def cambiar_proteccion(self, activa):
        self.proteger = activa
        self.log("Protección activada." if activa else
                 "Bloqueo de publicidad desactivado: la web puede abrir ventanas y mostrar anuncios. "
                 "Las descargas de archivos y los avisos se siguen bloqueando. Se recarga la página.")
        for pagina in list(self.contexto.pages):
            try:
                pagina.reload(wait_until="domcontentloaded", timeout=30000)
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- red
    def procesar_red(self, contexto):
        with self.bloqueo:
            pendientes, self.respuestas = self.respuestas, []
        for r in pendientes:
            try:
                self._respuesta(contexto, r)
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ == "TargetClosedError":
                    continue  # la página ya no existe: nada que analizar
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
        if self.automatico:
            argumentos, quitar = ["--autoplay-policy=no-user-gesture-required"], []
        else:
            # Sin avisos de permisos ni notificaciones, y con el bloqueo de ventanas emergentes y la
            # protección contra phishing del navegador activos (Playwright los desactiva por defecto).
            argumentos = ["--deny-permission-prompts", "--disable-notifications"]
            quitar = PROTECCIONES_DESACTIVADAS
        errores = []
        for canal in ("msedge", "chrome", None):
            try:
                if self.automatico or not self.perfil:
                    navegador = pw.chromium.launch(channel=canal, headless=self.automatico, args=argumentos,
                                                   ignore_default_args=quitar)
                    return navegador, navegador.new_context(no_viewport=not self.automatico, accept_downloads=True)
                Path(self.perfil).mkdir(parents=True, exist_ok=True)
                contexto = pw.chromium.launch_persistent_context(
                    str(self.perfil), channel=canal, headless=False, no_viewport=True, args=argumentos,
                    ignore_default_args=quitar, accept_downloads=True)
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
                self.contexto = contexto
                contexto.route("**/*", self._filtrar)
                for existente in contexto.pages:
                    self.propias.add(existente)
                    self._pagina(existente)
                contexto.on("page", self._pagina)
                pagina = contexto.pages[0] if contexto.pages else contexto.new_page()
                self.propias.add(pagina)
                self.estado("Abriendo la página en el navegador...")
                try:
                    # Solo se espera a que empiece a llegar la página: el resto lo cuenta la sonda
                    # (esperar a la carga completa se puede quedar colgado si la web fuerza desvíos).
                    respuesta = pagina.goto(self.enlace, wait_until="commit", timeout=60000)
                    if respuesta is not None:  # dirección final tras las redirecciones del servidor
                        self.url_buena, self.sitio_ref = respuesta.url, sitio(respuesta.url)
                        self.agente = respuesta.request.headers.get("user-agent", "")
                except Exception as e:  # noqa: BLE001 - la página puede seguir cargando
                    self.log(f"La página tardó en cargar ({type(e).__name__}); se sigue observando.")
                self.cargando = False
                if not self.automatico:
                    self.log("Reproduce el vídeo en la ventana del navegador; aquí verás lo que se detecta.")
                inicio = time.time()
                while True:
                    if self.cancelado.is_set():
                        raise self.error_cancelado
                    abiertas = [p for p in contexto.pages if not p.is_closed()] if not cerrado.is_set() else []
                    if not abiertas:
                        raise RuntimeError("Se cerró el navegador antes de elegir el vídeo.")
                    principal = self.pestana_principal(abiertas)
                    try:
                        principal.wait_for_timeout(200)
                    except Exception:  # noqa: BLE001 - la web cerró la pestaña: se mira en la vuelta siguiente
                        continue
                    self.revisar_navegaciones()
                    self.revisar_ventanas()
                    self.procesar_red(contexto)
                    opciones = self.opciones()
                    elegido = self.decidir(opciones, inicio)
                    if elegido:
                        self._revision_final(principal)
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
        clave = repr((vista, principal and principal["id"], nota, self.aviso_seguridad, sum(self.bloqueados.values())))
        if clave != self.notificado:
            self.notificado = clave
            self.avisar("flujos", {"opciones": vista, "principal": principal and principal["id"],
                                   "ambigua": ambigua, "nota": nota, "seguridad": self.aviso_seguridad,
                                   "bloqueados": sum(self.bloqueados.values())})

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
            elif orden == "proteccion":
                self.cambiar_proteccion(dato)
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
        cabeceras = {"Referer": self.url_buena}
        if self.agente:
            cabeceras["User-Agent"] = self.agente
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
            def do_GET(self):
                # Solo las listas que escribe el programa; nunca cookies.txt ni otros archivos.
                if not re.fullmatch(r"/[\w-]+\.(m3u8|mpd)", self.path):
                    self.send_error(404)
                    return
                super().do_GET()

            def do_HEAD(self):
                self.send_error(404)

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


def urls_de_manifiesto(m):
    """Todas las direcciones a las que mandaría descargar un manifiesto ya analizado."""
    urls = []
    if m.get("tipo") == "hls":
        for lista in (m.get("media"), m.get("media_audio")):
            for s in (lista or {}).get("segmentos", []):
                urls.append(s["uri"])
                for linea in (s["mapa"], s["clave"]):
                    urls += re.findall(r'URI="([^"]+)"', linea or "")
        maestra = m.get("maestra") or {}
        urls += [v["uri"] for v in maestra.get("variantes", [])] + [a["uri"] for a in maestra.get("audios", [])]
    elif m.get("tipo") == "dash":
        for p in m["dash"]["periodos"]:
            urls.append(p["base"])
            for e in p["nodo"].iter():
                if _local(e.tag) == "BaseURL" and e.text:
                    urls.append(urljoin(p["base"], e.text.strip()))
                for atributo in ("media", "initialization", "sourceURL"):
                    if e.get(atributo):
                        urls.append(urljoin(p["base"], re.sub(r"\$[^$]*\$", "0", e.get(atributo))))
    return urls


def descargar_hls_local(plan, carpeta, ffmpeg):
    """Descarga desde las listas que recibió la página, sin los segmentos de anuncio."""
    m = plan["opcion"]["manifiesto"]
    media, audio = m.get("media"), m.get("media_audio")
    if not media:
        raise RuntimeError("No se pudo leer la lista de segmentos del vídeo.")
    comprobar_destinos(urls_de_manifiesto(m), m["url"])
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
    comprobar_destinos(urls_de_manifiesto(m), m["url"])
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
