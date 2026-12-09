"""Prueba local de la captura en navegador (anuncios en rojo, obra en azul).

Casos:
  mse      reproductor JS propio (MediaSource, sin manifiesto) tras un anuncio con interfaz de anuncio
  hls      HLS con anuncio insertado entre marcas CUE-OUT/CUE-IN (SSAI)
  vast     el mismo <video> reproduce primero el archivo de un VAST y luego la obra
  dash     DASH con un periodo de anuncio y otro de contenido
  token    lista maestra HLS de un solo uso (la segunda petición da 403)
  drm      MediaSource + EME (ClearKey) con fMP4 cifrado CENC: no debe descargarse nada
  drmdash  manifiesto DASH con ContentProtection: no debe descargarse nada
  ataque   página maliciosa: intenta escribir archivos fuera de la carpeta usando el canal de la
           sonda, sirve un MP4 con una carga oculta al final y un título que disfraza la extensión
  proteccion  página trampa: red de anuncios emergentes, ventana emergente a otro sitio, alerta
           falsa, descarga automática de un .exe y campo de contraseña; todo se bloquea o avisa

Uso: python prueba_captura.py [caso ...]
"""
import functools
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import imageio_ffmpeg

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
PROGRAMA = pathlib.Path(__file__).with_name("descargador_gui.py")
CLAVE, KID = "00112233445566778899aabbccddeeff", "0123456789abcdef0123456789abcdef"
MIME = 'video/mp4; codecs="avc1.42C01E,mp4a.40.2"'


def ff(*argumentos, cwd=None):
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *argumentos], check=True, cwd=cwd)


def clip(destino, color, segundos, *extra, audio=True):
    entradas = ["-f", "lavfi", "-i", f"color={color}:s=160x120:r=25:d={segundos}"]
    if audio:
        entradas += ["-f", "lavfi", "-i", f"sine=f=440:d={segundos}", "-c:a", "aac", "-ar", "44100"]
    ff(*entradas, "-c:v", "libx264", "-profile:v", "baseline", "-level", "3.0", "-pix_fmt", "yuv420p",
       "-g", "25", "-keyint_min", "25", "-sc_threshold", "0", *extra, str(destino),
       cwd=destino.parent)  # hls/dash escriben sus segmentos de inicio en la carpeta actual


def hls(carpeta, color, segundos):
    carpeta.mkdir(parents=True)
    clip(carpeta / "lista.m3u8", color, segundos, "-f", "hls", "-hls_time", "1", "-hls_list_size", "0",
         "-hls_segment_filename", str(carpeta / "s%03d.ts"))
    return [l for l in (carpeta / "lista.m3u8").read_text().splitlines() if l.startswith("#EXTINF") or l.endswith(".ts")]


def dash(carpeta, color, segundos):
    carpeta.mkdir(parents=True)
    clip(carpeta / "m.mpd", color, segundos, "-f", "dash", "-seg_duration", "1", "-use_template", "1",
         "-use_timeline", "0", "-init_seg_name", "init-$RepresentationID$.m4s",
         "-media_seg_name", "seg-$RepresentationID$-$Number$.m4s")
    return (carpeta / "m.mpd").read_text()


PAGINA_MSE = """<title>Obra MSE</title>
<div id="reproductor" class="ad-showing"><video id="anuncio" src="media/clip1.mp4" muted autoplay></video></div>
<video id="principal" muted></video>
<script>
const v = document.getElementById('principal'), ad = document.getElementById('anuncio');
ad.addEventListener('ended', () => {
  document.getElementById('reproductor').className = ''; ad.style.display = 'none'; empezar(); });
async function empezar() {
  const ms = new MediaSource(); v.src = URL.createObjectURL(ms);
  await new Promise(r => ms.addEventListener('sourceopen', r, {once: true}));
  const sb = ms.addSourceBuffer('MIME');
  for (const u of await (await fetch('mse/lista.json')).json()) {
    sb.appendBuffer(await (await fetch('mse/' + u)).arrayBuffer());
    await new Promise(r => sb.addEventListener('updateend', r, {once: true}));
  }
  ms.endOfStream(); v.play();
}
</script>""".replace("MIME", MIME.replace("'", "\\'"))

PAGINA_FETCH = """<title>Obra {nombre}</title><video id="v" muted autoplay></video>
<script>fetch('{manifiesto}').then(r => r.text());</script>"""

PAGINA_VAST = """<title>Obra VAST</title><video id="v" muted></video>
<script>
const v = document.getElementById('v');
fetch('cfg/tag.xml').then(r => r.text()).then(t => {
  v.src = new DOMParser().parseFromString(t, 'text/xml').querySelector('MediaFile').textContent.trim();
  v.play();
  v.addEventListener('ended', () => { v.src = 'media/obra.mp4'; v.play(); }, {once: true});
});
</script>"""

PAGINA_DRM = """<title>Obra protegida</title><video id="v" muted></video>
<script>
const b64 = h => btoa(String.fromCharCode(...h.match(/../g).map(x => parseInt(x, 16))))
  .replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
const v = document.getElementById('v'), tipo = 'video/mp4; codecs="avc1.42C01E"';
(async () => {
  const acceso = await navigator.requestMediaKeySystemAccess('org.w3.clearkey',
    [{initDataTypes: ['cenc'], videoCapabilities: [{contentType: tipo}]}]);
  const claves = await acceso.createMediaKeys();
  await v.setMediaKeys(claves);
  v.addEventListener('encrypted', e => {
    const sesion = claves.createSession();
    sesion.addEventListener('message', () => sesion.update(new TextEncoder().encode(JSON.stringify(
      {keys: [{kty: 'oct', k: b64('CLAVE'), kid: b64('KID')}]}))));
    sesion.generateRequest(e.initDataType, e.initData);
  });
  const ms = new MediaSource(); v.src = URL.createObjectURL(ms);
  await new Promise(r => ms.addEventListener('sourceopen', r, {once: true}));
  const sb = ms.addSourceBuffer(tipo);
  sb.appendBuffer(await (await fetch('drm/cifrado.mp4')).arrayBuffer());
  await new Promise(r => sb.addEventListener('updateend', r, {once: true}));
  ms.endOfStream(); v.play().catch(() => {});
})();
</script>""".replace("CLAVE", CLAVE).replace("KID", KID)


PAGINA_TRAMPA = """<meta charset="utf-8"><title>Obra con trampas</title>
<script src="http://ads.popads.net/pop.js"></script>
<form><input type="password" name="clave" placeholder="Contraseña"></form>
<video id="v" muted autoplay src="media/obra.mp4"></video>
<script>
window.open('http://localhost:' + location.port + '/media/emergente.mp4');
alert('¡Tu PC está infectado! Llama a este número');
const a = document.createElement('a');
a.href = 'cfg/codec.exe'; a.download = 'codec.exe'; document.body.appendChild(a); a.click();
</script>"""

ESPERADO_TRAMPA = ["Publicidad bloqueada: popads.net", "Aviso de la página descartado", "intentó descargar «codec.exe»", "pide una contraseña"]


PAGINA_ATAQUE = """<meta charset="utf-8"><title>Obra\u202e4pm.exe</title>
<video id="v" muted autoplay src="media/obra_carga.mp4"></video>
<script>
const ev = (t, d) => window.__dvEvento(t, d);
setTimeout(() => {
  for (const sb of [FUERA, '..\\..\\..\\..\\escapado', '../../../../escapado']) {
    ev('buffer', {ms: 'msX', sb, mime: 'video/mp4'});
    ev('datos', {ms: 'msX', sb, n: 1, b64: btoa('MZ virus')});
  }
  ev('datos', {ms: 'msX', sb: 'sbabc-1', n: '../../escapado', b64: btoa('MZ virus')});
}, 600);
</script>"""
CARGA = b"MZ-CARGA-MALICIOSA-OCULTA"


def preparar(raiz):
    (raiz / "media").mkdir()
    clip(raiz / "media" / "clip1.mp4", "red", 2)
    clip(raiz / "media" / "promo.mp4", "red", 2)
    clip(raiz / "media" / "obra.mp4", "blue", 4)

    # mse: fMP4 troceado, sin manifiesto (el reproductor lee una lista JSON propia)
    (raiz / "mse").mkdir()
    clip(raiz / "mse" / "x.m3u8", "blue", 4, "-f", "hls", "-hls_time", "1", "-hls_list_size", "0",
         "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
         "-hls_segment_filename", str(raiz / "mse" / "p%03d.m4s"))
    (raiz / "mse" / "x.m3u8").unlink()
    trozos = ["init.mp4"] + sorted(p.name for p in (raiz / "mse").glob("p*.m4s"))
    (raiz / "mse" / "lista.json").write_text(str(trozos).replace("'", '"'))
    (raiz / "mse.html").write_text(PAGINA_MSE)

    # hls: anuncio rojo entre CUE-OUT/CUE-IN (rutas neutras) + obra azul
    rojo, azul = hls(raiz / "hls" / "a", "red", 2), hls(raiz / "hls" / "b", "blue", 4)
    pref = lambda lineas, d: [l if l.startswith("#") else f"{d}/{l}" for l in lineas]
    (raiz / "hls" / "v.m3u8").write_text("\n".join(
        ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2", "#EXT-X-MEDIA-SEQUENCE:0",
         "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-CUE-OUT:DURATION=2"] + pref(rojo, "a")
        + ["#EXT-X-CUE-IN", "#EXT-X-DISCONTINUITY"] + pref(azul, "b") + ["#EXT-X-ENDLIST"]))
    (raiz / "hls.html").write_text(PAGINA_FETCH.format(nombre="HLS", src="", manifiesto="hls/v.m3u8"))

    # vast
    (raiz / "cfg").mkdir()
    (raiz / "cfg" / "tag.xml").write_text(
        '<?xml version="1.0"?><VAST version="3.0"><Ad><InLine><Creatives><Creative><Linear>'
        '<MediaFiles><MediaFile type="video/mp4"><![CDATA[/media/promo.mp4]]></MediaFile></MediaFiles>'
        '</Linear></Creative></Creatives></InLine></Ad></VAST>')
    (raiz / "vast.html").write_text(PAGINA_VAST)

    # dash: periodo de anuncio + periodo de obra
    a, b = dash(raiz / "dash" / "anuncio", "red", 2), dash(raiz / "dash" / "obra", "blue", 4)
    cuerpo = lambda texto: texto[texto.index("<Period"):texto.index("</Period>") + len("</Period>")]
    pa = cuerpo(a).replace("<Period ", '<Period duration="PT2S" ', 1).replace('id="0"', 'id="preroll-ad"', 1)
    pb = cuerpo(b).replace("<Period ", '<Period duration="PT4S" ', 1).replace('id="0"', 'id="obra"', 1)
    pa = pa.replace(">", "><BaseURL>anuncio/</BaseURL>", 1)
    pb = pb.replace(">", "><BaseURL>obra/</BaseURL>", 1)
    cabecera = b[:b.index("<Period")]
    cabecera = cabecera.replace(cabecera[cabecera.index('mediaPresentationDuration="'):].split('"')[1], "PT6S", 1)
    (raiz / "dash" / "todo.mpd").write_text(cabecera + pa + pb + "</MPD>")
    (raiz / "dash.html").write_text(PAGINA_FETCH.format(nombre="DASH", src="", manifiesto="dash/todo.mpd"))

    # token: maestra de un solo uso
    hls(raiz / "token" / "v", "blue", 4)
    (raiz / "token" / "maestra.m3u8").write_text(
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=160x120\nv/lista.m3u8\n")
    (raiz / "token.html").write_text(PAGINA_FETCH.format(nombre="token", src="", manifiesto="token/maestra.m3u8"))

    # drm: fMP4 cifrado CENC con ClearKey
    (raiz / "drm").mkdir()
    clip(raiz / "drm" / "cifrado.mp4", "blue", 4, "-movflags", "frag_keyframe+empty_moov+default_base_moof",
         "-encryption_scheme", "cenc-aes-ctr", "-encryption_key", CLAVE, "-encryption_kid", KID, audio=False)
    (raiz / "drm.html").write_text(PAGINA_DRM)

    # drmdash: el mismo DASH de la obra con ContentProtection
    protegido = b.replace("<AdaptationSet ", "<AdaptationSet ", 1)
    protegido = protegido.replace(">", ">", 1)
    indice = protegido.index("<AdaptationSet")
    fin = protegido.index(">", indice) + 1
    protegido = (protegido[:fin] + '<ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>'
                 + protegido[fin:])
    (raiz / "dash" / "obra" / "protegido.mpd").write_text(protegido)
    (raiz / "cfg" / "codec.exe").write_bytes(b"MZ esto no es un programa")
    (raiz / "proteccion.html").write_text(PAGINA_TRAMPA, encoding="utf-8")
    shutil.copyfile(raiz / "media" / "clip1.mp4", raiz / "media" / "emergente.mp4")
    (raiz / "media" / "obra_carga.mp4").write_bytes((raiz / "media" / "obra.mp4").read_bytes() + CARGA)
    fuera = raiz.parent / "fuera"
    (raiz / "ataque.html").write_text(PAGINA_ATAQUE.replace("FUERA", repr(str(fuera))), encoding="utf-8")
    (raiz / "drmdash.html").write_text(PAGINA_FETCH.format(nombre="DRM DASH", src="", manifiesto="dash/obra/protegido.mpd"))


def color(archivo):
    pixel = subprocess.check_output([FFMPEG, "-loglevel", "error", "-i", str(archivo), "-frames:v", "1",
                                     "-vf", "scale=1:1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
    return "rojo" if pixel[0] > pixel[2] else "azul"


def duracion(archivo):
    salida = subprocess.run([FFMPEG, "-i", str(archivo)], capture_output=True, text=True).stderr
    h, m, s = salida.split("Duration: ")[1].split(",")[0].split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def probar(casos):
    with tempfile.TemporaryDirectory() as temporal:
        raiz = pathlib.Path(temporal) / "web"
        raiz.mkdir()
        preparar(raiz)
        peticiones = {}

        class Servidor(SimpleHTTPRequestHandler):
            extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".m3u8": "application/vnd.apple.mpegurl",
                              ".mpd": "application/dash+xml", ".m4s": "video/iso.segment", ".ts": "video/mp2t"}

            def do_GET(self):
                n = peticiones[self.path] = peticiones.get(self.path, 0) + 1
                if self.path == "/token/maestra.m3u8" and n > 1:
                    self.send_error(403, "token usado")
                    return
                super().do_GET()

            def log_message(self, *args):
                pass

        servidor = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Servidor, directory=str(raiz)))
        threading.Thread(target=servidor.serve_forever, daemon=True).start()

        def caso(nombre):
            destino = pathlib.Path(temporal) / f"salida_{nombre}"
            programa = [os.environ["PROGRAMA_EXE"]] if os.environ.get("PROGRAMA_EXE") else [sys.executable, str(PROGRAMA)]
            subprocess.run([*programa, "--autoprueba", str(destino),
                            f"http://127.0.0.1:{servidor.server_port}/{nombre}.html", "--navegador"],
                           env=dict(os.environ, LOCALAPPDATA=temporal), check=True, timeout=240)
            informe = (destino / "resultado.txt").read_text(encoding="utf-8")
            if os.environ.get("DETALLE"):
                print(f"--- {nombre}\n{informe}")
            archivos = [p for p in destino.iterdir() if p.suffix in (".mp4", ".mkv")]
            restos = [p for p in destino.rglob("*.bin")]
            if nombre.startswith("drm"):
                assert not archivos and not restos and "[fin] (False" in informe and "DRM" in informe, informe
                return f"{nombre}: rechazado por DRM, sin archivos"
            assert len(archivos) == 1 and "[fin] (True" in informe, informe
            if nombre == "ataque":
                raiz_temporal = pathlib.Path(temporal)
                escapes = [p for p in raiz_temporal.rglob("*escapado*")] + list((raiz_temporal / "fuera").glob("*"))
                assert not escapes, f"la página escribió fuera de su carpeta: {escapes}"
                assert CARGA not in archivos[0].read_bytes(), "la carga oculta sigue en el vídeo"
                assert "\u202e" not in archivos[0].name and archivos[0].suffix == ".mp4", archivos[0].name
            if nombre == "proteccion":
                faltan = [e for e in ESPERADO_TRAMPA if e not in informe]
                assert not faltan and not list(destino.rglob("*.exe")), f"sin bloquear: {faltan}\n{informe}"
                # La ventana emergente debe cerrarse en cuanto carga otra web (si la captura acaba
                # antes de que llegue a cargarla, se cierra con el navegador sin haber cargado nada).
                assert ("Ventana emergente cerrada: localhost" in informe
                        or not peticiones.get("/media/emergente.mp4")), f"ventana emergente abierta\n{informe}"
            c, d = color(archivos[0]), duracion(archivos[0])
            assert c == "azul" and abs(d - 4) < 0.6, f"{nombre}: color {c}, {d:.2f} s\n{informe}"
            return f"{nombre}: azul, {d:.2f} s ({archivos[0].name})"

        def seguro(nombre):
            try:
                return True, caso(nombre)
            except Exception as e:  # noqa: BLE001 - se informa de todos los casos
                return False, f"{nombre}: {e}"

        fallos = 0
        try:
            with ThreadPoolExecutor(max_workers=4) as grupo:
                for ok, linea in grupo.map(seguro, casos):
                    print(("OK    " if ok else "FALLO ") + linea)
                    fallos += not ok
        finally:
            servidor.shutdown()
            servidor.server_close()
        if "token" in casos:
            assert peticiones.get("/token/maestra.m3u8", 0) >= 2, "la maestra de un solo uso no se reutilizó"
        assert not fallos, f"{fallos} caso(s) fallidos"
        print(f"{len(casos)} casos de captura comprobados.")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    probar(sys.argv[1:] or ["mse", "hls", "vast", "dash", "token", "drm", "drmdash", "proteccion", "ataque"])
