"""Prueba local del selector con vídeos distinguibles por color y duración."""
import functools
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import imageio_ffmpeg


def probar():
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    programa = pathlib.Path(__file__).with_name("descargador_gui.py")
    with tempfile.TemporaryDirectory() as temporal:
        raiz = pathlib.Path(temporal)
        for nombre, color, duracion in [("trailer", "red", 1), ("obra", "blue", 3)]:
            subprocess.run([ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i",
                            f"color={color}:s=64x64:d={duracion}", "-f", "lavfi", "-i",
                            "anullsrc", "-shortest", "-c:v", "libx264", "-c:a", "aac",
                            str(raiz / (nombre + ".mp4"))], check=True)

        carpeta_anuncios = raiz / "preroll"
        carpeta_anuncios.mkdir()
        (carpeta_anuncios / "obra.mp4").write_bytes((raiz / "trailer.mp4").read_bytes())
        peticiones_anuncio = []

        class Servidor(SimpleHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/preroll/"):
                    peticiones_anuncio.append(self.path)
                super().do_GET()

            def log_message(self, *args):
                pass

        servidor = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Servidor, directory=temporal))
        threading.Thread(target=servidor.serve_forever, daemon=True).start()

        def caso(i):
            objetivo = "obra trailer" if i % 2 else "obra"
            negativo = i >= 20
            fuentes = ["trailer"] if negativo else ["obra", "trailer"]
            if i % 4 < 2:
                fuentes.reverse()
            etiquetas = ['<video src="preroll/obra.mp4"></video>']
            for nombre in fuentes:
                ruta = f"{nombre}.mp4"
                etiquetas.append(f'<video><source src="{ruta}" type="video/mp4"></video>'
                                 if i % 3 else f'<video src="{ruta}"></video>')
            pagina = raiz / f"caso{i}.html"
            pagina.write_text("<title>Obra</title><a href='cebo.mp4'>Descargar HD</a>" + "".join(etiquetas))
            destino = raiz / f"salida{i}"
            subprocess.run([sys.executable, str(programa), "--autoprueba", str(destino),
                            f"http://127.0.0.1:{servidor.server_port}/{pagina.name}",
                            "--objetivo", "obra" if negativo else objetivo],
                           env=dict(os.environ, LOCALAPPDATA=temporal), check=True, timeout=90)
            informe = (destino / "resultado.txt").read_text(encoding="utf-8")
            archivos = list(destino.glob("*.mp4"))
            if negativo:
                assert not archivos and "[fin] (False" in informe, informe
                return
            assert len(archivos) == 1 and "[fin] (True" in informe, informe
            pixel = subprocess.check_output([ffmpeg, "-loglevel", "error", "-i", str(archivos[0]),
                                            "-frames:v", "1", "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                                            "-f", "rawvideo", "-"])
            assert (pixel[0] > pixel[2]) == ("trailer" in objetivo), informe

        try:
            with ThreadPoolExecutor(max_workers=4) as grupo:
                list(grupo.map(caso, range(25)))
        finally:
            servidor.shutdown()
            servidor.server_close()
        assert not peticiones_anuncio, peticiones_anuncio
        print("20 selecciones comprobadas por color, 5 ausencias y ninguna descarga del anuncio.")


if __name__ == "__main__":
    probar()
