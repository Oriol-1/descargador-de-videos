"""Publica una nueva versión en GitHub (Release con el instalador y la versión portable).

Uso:
    1. Sube VERSION en empaquetado/construir.py
    2. python empaquetado/construir.py
    3. python empaquetado/publicar.py

Necesita la herramienta `gh` (GitHub CLI) con la sesión iniciada.
La página web enlaza a .../releases/latest/download/..., así que siempre
ofrece la última versión publicada sin tener que tocarla.
"""

import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from construir import AQUI, NOMBRE, VERSION  # noqa: E402

# Nombres sin espacios: son los que usa el enlace de descarga de la web.
ARCHIVOS = {
    AQUI / f"Instalar {NOMBRE}.exe": "Instalar-Descargador-de-videos.exe",
    AQUI / f"{NOMBRE} (Windows).zip": "Descargador-de-videos-portable.zip",
}
# Código fuente de componentes GPL (exigido por su licencia). Se adjunta si está descargado.
for fuente in sorted((AQUI / "fuentes-terceros").glob("ffmpeg-*.tar.xz")):
    version_ff = fuente.name.removeprefix("ffmpeg-").removesuffix(".tar.xz")
    ARCHIVOS[fuente] = f"FFmpeg-{version_ff}-codigo-fuente.tar.xz"

NOTAS = f"""## Descargador de vídeos {VERSION}

**[⬇ Descargar el instalador](https://github.com/Oriol-1/descargador-de-videos/releases/download/v{VERSION}/Instalar-Descargador-de-videos.exe)** (Windows 10/11)

- **Instalar-Descargador-de-videos.exe**: instalador (menú Inicio, escritorio y desinstalación desde Configuración → Aplicaciones). No pide permisos de administrador.
- **Descargador-de-videos-portable.zip**: versión sin instalar; descomprime y abre `Descargador de videos.exe`.

### Novedades
- **Protección en el navegador de captura:** bloquea las descargas automáticas de archivos y los avisos falsos de la página, y por defecto las ventanas emergentes y la publicidad de servidores publicitarios conocidos (se puede desactivar).
- **La web no puede secuestrar la pestaña del vídeo:** si intenta llevarte a otro sitio (publicidad, páginas falsas), se bloquea y te avisa.
- **Aviso de phishing:** si una página pide una contraseña o datos de tarjeta, el programa avisa, y más aún si no es la web que abriste.
- Se mantienen activas las protecciones del navegador contra phishing y ventanas emergentes.
- **Seguridad frente a webs maliciosas:** el archivo final se reconstruye siempre (solo vídeo y audio, sin datos añadidos), los nombres no pueden disfrazar la extensión, la web no puede escribir archivos fuera de la carpeta del programa ni hacer que se descargue desde tu red local.
- Términos de uso actualizados: se piden aceptar de nuevo.

Si Windows muestra «Windows protegió su PC», pulsa **Más información → Ejecutar de todas formas** (el programa no está firmado digitalmente).
"""


def main():
    faltan = [str(p) for p in ARCHIVOS if not p.exists()]
    if faltan:
        sys.exit("Faltan archivos, ejecuta antes construir.py:\n  " + "\n  ".join(faltan))
    huellas = "\n".join(f"| `{nombre}` | `{hashlib.sha256(origen.read_bytes()).hexdigest()}` |"
                         for origen, nombre in ARCHIVOS.items())
    notas = NOTAS + f"""
### Comprueba que tu descarga es auténtica
Solo descarga el programa desde esta página. Para comprobar que el archivo no ha sido manipulado,
abre una terminal en la carpeta de la descarga y ejecuta `certutil -hashfile NOMBRE_DEL_ARCHIVO SHA256`:
el resultado debe coincidir con esta tabla.

| Archivo | SHA-256 |
|---|---|
{huellas}
"""
    with tempfile.TemporaryDirectory() as tmp:
        subidas = []
        for origen, nombre in ARCHIVOS.items():
            destino = Path(tmp) / nombre
            shutil.copy2(origen, destino)
            subidas.append(str(destino))
        subprocess.run(
            ["gh", "release", "create", f"v{VERSION}", *subidas,
             "--title", f"Descargador de vídeos {VERSION}", "--notes", notas, "--latest"],
            check=True, cwd=AQUI.parent,
        )
    print(f"Publicada la versión {VERSION}.")


if __name__ == "__main__":
    main()
