# Descargador de vídeos

**🌐 Página web: [oriol-1.github.io/descargador-de-videos](https://oriol-1.github.io/descargador-de-videos/)**

Programa para Windows con interfaz sencilla:

- **Un enlace** → descarga el vídeo en MP4 (H.264 + AAC, hasta 1080p).
- **Dos enlaces** → descarga ambos y los une en un único MP4: primero el del enlace 1 y después el del 2.

Al terminar avisa con una ventana para reproducir el vídeo o abrir la carpeta.

### Webs que el motor no reconoce: detección en el navegador

Si la web no es compatible con el motor de descarga (o marcas **«Detectar el vídeo en el navegador»**), el programa abre Edge (o Chrome) y observa el vídeo que **tú reproduces**:

- Detecta por dónde entra el vídeo: enlace directo, manifiestos **HLS/DASH** o lo que el reproductor carga en memoria (**MediaSource**).
- **Distingue los anuncios** (VAST, servidores y rutas publicitarias, interfaz de anuncio en pantalla, marcas CUE/SCTE-35 en el manifiesto, periodos de anuncio en DASH) para guardar solo el vídeo elegido.
- Si nada más sirve, une lo que el reproductor cargó en memoria: deja que el vídeo se reproduzca entero (hay un botón para acelerarlo).
- El contenido protegido con **DRM** se detecta y **no se descarga**: el programa no elude protecciones anticopia, sistemas de pago, inicios de sesión ni restricciones de acceso.
- **Seguridad frente a webs maliciosas:** el vídeo final se reconstruye siempre con ffmpeg (solo una pista de vídeo y otra de audio, sin metadatos, adjuntos ni datos añadidos), los nombres de archivo no pueden disfrazar la extensión, la página no puede escribir fuera de la carpeta del programa y un manifiesto de internet no puede hacer que se descargue desde tu equipo o tu red local.
- **Protección en el navegador de captura:** bloquea siempre las descargas automáticas de archivos y los avisos falsos de la página, y por defecto también las ventanas emergentes y la publicidad de servidores publicitarios conocidos (se puede desactivar). Avisa si una página pide contraseña o datos de tarjeta, y mantiene activas las protecciones contra phishing del navegador.

El navegador usa su propio perfil (en `%LOCALAPPDATA%\DescargadorVideos\navegador`), así que puedes iniciar sesión donde haga falta; las cookies solo se usan durante la descarga y no se guardan junto al vídeo.

![Ventana del programa](docs/captura.png)

## Descargar

**[⬇ Descargar el instalador para Windows](https://github.com/Oriol-1/descargador-de-videos/releases/latest/download/Instalar-Descargador-de-videos.exe)**
· [Versión portable (.zip)](https://github.com/Oriol-1/descargador-de-videos/releases/latest/download/Descargador-de-videos-portable.zip)
· [Página web](https://oriol-1.github.io/descargador-de-videos/)

Descárgalo **solo desde aquí**. Cada versión publica la huella SHA-256 de sus archivos: para comprobar que no han sido manipulados, ejecuta `certutil -hashfile Instalar-Descargador-de-videos.exe SHA256` y compara el resultado con la tabla de la versión.

### ⚠️ Importante al instalar: la pantalla azul de Windows es normal

Windows mostrará **«Windows protegió su PC»** porque el programa no tiene la firma digital de Microsoft, que es una **licencia de pago**. No significa que tenga virus (el código está aquí, a la vista). Para instalarlo:

1. Pulsa **Más información**
2. Pulsa **Ejecutar de todas formas**

| 1. Pulsa «Más información» | 2. Pulsa «Ejecutar de todas formas» |
|---|---|
| ![Paso 1: enlace Más información remarcado](docs/aviso-windows-1.png) | ![Paso 2: botón Ejecutar de todas formas remarcado](docs/aviso-windows-2.png) |

### Compartir

- Enlace de descarga directa: **https://oriol-1.github.io/descargador-de-videos/descargar**
- Página web: **https://oriol-1.github.io/descargador-de-videos**

<img src="docs/qr.png" width="140" alt="Código QR de la página web">

## Para desarrolladores

Requisitos: Python 3.12+, y para compilar, [Inno Setup 6](https://jrsoftware.org/isinfo.php).

```bash
python -m pip install --upgrade "yt-dlp[default]" imageio-ffmpeg playwright pyinstaller pillow
python descargador_gui.py          # ejecutar desde el código
python prueba_selector.py          # pruebas del selector de vídeo
python prueba_captura.py           # pruebas de la captura en navegador (necesita Edge o Chrome)
```

| Archivo | Para qué sirve |
|---|---|
| `descargador_gui.py` | El programa (interfaz + descarga + unión con ffmpeg) |
| `captura_navegador.py` | Detección en navegador: red, manifiestos, anuncios, DRM y copia de memoria |
| `sonda.js` | Script que se inyecta en la página para observar `<video>`, MediaSource y EME |
| `Descargador de videos.bat` | Abre el programa desde el código con doble clic |
| `empaquetado/construir.py` | Genera el `.exe`, la versión portable y el instalador |
| `empaquetado/instalador.iss` | Script de Inno Setup del instalador |
| `empaquetado/publicar.py` | Publica una versión nueva en GitHub Releases |
| `docs/` | Página web (GitHub Pages) |
| `descargar.py` | Versión antigua de consola |

### Publicar una versión nueva

1. Opcional: deja `deno.exe` ([descarga oficial](https://github.com/denoland/deno/releases)) en `empaquetado/bin/` para incluirlo; así el programa funciona en PCs sin Node ni Deno.
2. Sube `VERSION` en `empaquetado/construir.py`.
3. `python empaquetado/construir.py`
4. `python empaquetado/publicar.py` (necesita [GitHub CLI](https://cli.github.com) con sesión iniciada).

La web y el README enlazan a `releases/latest`, así que siempre ofrecen la última versión.

## Uso responsable

Este programa es una **herramienta técnica**. Quien lo usa es el **único responsable** de respetar los derechos de autor y las condiciones de cada web.

- ✅ **Puedes usarlo con:** tus propios vídeos, contenido de dominio público o con licencia que permita descargarlo (p. ej. Creative Commons) y contenido para el que tengas permiso del titular.
- ❌ **No lo uses para:** descargar contenido protegido sin permiso, eludir medidas técnicas de protección o restricciones de acceso, ni redistribuir o explotar contenido ajeno.

Al instalar y al abrir el programa por primera vez hay que **aceptar los [términos de uso](TERMINOS.txt)**.

## Aviso legal

- **Proyecto personal y educativo, sin ánimo de lucro:** gratuito, sin anuncios, sin donaciones y sin recogida de datos.
- **Independiente:** no está afiliado, patrocinado ni respaldado por ninguna plataforma de vídeo. Las marcas citadas pertenecen a sus titulares.
- El autor **no aloja ni distribuye ningún vídeo**: las descargas se realizan directamente entre el equipo de la persona usuaria y la web que ella elige.
- Si crees que algo de este repositorio vulnera tus derechos, [abre una incidencia](https://github.com/Oriol-1/descargador-de-videos/issues/new) y se revisará y, si procede, se retirará de inmediato.

Texto completo: [aviso legal, términos, privacidad y licencias](https://oriol-1.github.io/descargador-de-videos/legal/).

## Licencia

El código de este proyecto se publica bajo la [licencia MIT](LICENSE): se ofrece **«tal cual», sin garantías** de ningún tipo. Los componentes incluidos en el programa tienen sus propias licencias ([LICENCIAS-TERCEROS.txt](LICENCIAS-TERCEROS.txt)):

[yt-dlp](https://github.com/yt-dlp/yt-dlp) (Unlicense) · [FFmpeg](https://ffmpeg.org) (GPL v3) · [Deno](https://deno.com) (MIT) · Python (PSF) · Tcl/Tk · PyInstaller (GPL con excepción) · fuentes de la web (SIL OFL 1.1)
