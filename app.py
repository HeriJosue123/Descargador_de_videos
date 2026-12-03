import logging
import mimetypes
import os
import re
import shutil
import tempfile
from urllib.parse import quote, urlparse

from flask import Flask, Response, jsonify, render_template, request
import yt_dlp
from yt_dlp.utils import DownloadError, match_filter_func

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("descargador")

app = Flask(__name__)

# En Vercel la única carpeta con permisos de escritura es /tmp.
# En local (Windows, etc.) se usa la carpeta temporal del sistema.
DOWNLOAD_FOLDER = os.environ.get("DOWNLOAD_FOLDER", tempfile.gettempdir())

# Límites configurables por variable de entorno
MAX_FILESIZE_MB = int(os.environ.get("MAX_FILESIZE_MB", "200"))
MAX_DURATION_SEC = int(os.environ.get("MAX_DURATION_SEC", "1800"))  # 30 min
CHUNK_SIZE = 1024 * 1024


def _ejecutable(path):
    """Devuelve una ruta que se pueda ejecutar. Si el archivo perdió el permiso de
    ejecución al desplegar, se copia a la carpeta temporal y se le da."""
    if not path or not os.path.isfile(path):
        return None
    if os.access(path, os.X_OK):
        return path
    destino = os.path.join(tempfile.gettempdir(), "bin", os.path.basename(path))
    try:
        os.makedirs(os.path.dirname(destino), exist_ok=True)
        if not os.path.exists(destino):
            shutil.copy2(path, destino)
        os.chmod(destino, 0o755)
        return destino
    except OSError:
        return None


def buscar_ffmpeg():
    # 1) el del sistema (en local); 2) el que trae el paquete imageio-ffmpeg (en Vercel)
    ruta = shutil.which("ffmpeg")
    if ruta:
        return ruta
    try:
        import imageio_ffmpeg
        return _ejecutable(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        return None


def buscar_deno():
    # Solo el del sistema (en local). En Vercel se usa Node, ver buscar_node().
    return shutil.which("deno")


def buscar_node():
    # 1) el del sistema; 2) el que trae el paquete nodejs-wheel-binaries (en Vercel).
    # Ese paquete guarda node dentro de la carpeta de paquetes, que Vercel sí incluye.
    ruta = shutil.which("node")
    if ruta:
        return ruta
    try:
        import nodejs_wheel
        base = os.path.dirname(nodejs_wheel.__file__)
        return _ejecutable(os.path.join(base, "bin", "node"))
    except Exception:
        return None


# Deno necesita una carpeta con permiso de escritura para su caché (en Vercel solo /tmp)
os.environ.setdefault("DENO_DIR", os.path.join(tempfile.gettempdir(), "deno"))

FFMPEG = buscar_ffmpeg()
DENO = buscar_deno()
NODE = buscar_node()
HAS_FFMPEG = FFMPEG is not None

# YouTube exige resolver un desafío en JavaScript para entregar los formatos buenos
JS_RUNTIMES = {}
if DENO:
    JS_RUNTIMES["deno"] = {"path": DENO}
if NODE:
    JS_RUNTIMES["node"] = {"path": NODE}
if not JS_RUNTIMES:
    JS_RUNTIMES = {"deno": {}}

log.info(
    "yt-dlp %s | ffmpeg: %s | deno: %s | node: %s",
    yt_dlp.version.__version__, FFMPEG or "no", DENO or "no", NODE or "no",
)

# Solo se aceptan enlaces de estas plataformas (evita que el servidor
# descargue cualquier URL, incluidas direcciones internas).
ALLOWED_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "instagram.com",
    "facebook.com",
    "fb.watch",
    "fb.com",
)


def url_permitida(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)


def nombre_seguro(titulo: str, ext: str) -> str:
    limpio = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", titulo or "").strip(" .")
    return f"{(limpio or 'video')[:120]}.{ext}"


def mensaje_amigable(error: str) -> str:
    e = error.lower()
    if "sign in to confirm" in e or "not a bot" in e:
        return "YouTube bloqueó la descarga desde este servidor. Probá de nuevo más tarde."
    if "private" in e or "login" in e or "log in" in e:
        return "El video es privado o requiere iniciar sesión."
    if "unavailable" in e or "removed" in e or "404" in e:
        return "El video no está disponible o fue eliminado."
    if "unsupported url" in e or "not a valid url" in e:
        return "Ese enlace no contiene un video compatible."
    if "timed out" in e or "timeout" in e:
        return "La plataforma tardó demasiado en responder. Intentá de nuevo."
    return "No se pudo descargar el video. Verificá el enlace e intentá de nuevo."


def error_json(mensaje: str, status: int):
    # jsonify responde como application/json: el navegador nunca lo interpreta
    # como HTML, así que no hay riesgo de XSS aunque el mensaje tenga texto del usuario.
    return jsonify({"error": mensaje}), status


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/estado")
def estado():
    # Para revisar rápido qué herramientas encontró el servidor
    return jsonify({
        "yt_dlp": yt_dlp.version.__version__,
        "ffmpeg": HAS_FFMPEG,
        "deno": DENO is not None,
        "node": NODE is not None,
    })


@app.route("/descargar", methods=["POST"])
def descargar():
    url = (request.form.get("url") or "").strip()
    if not url:
        return error_json("No enviaste ningún enlace.", 400)
    if not url_permitida(url):
        return error_json("Solo se aceptan enlaces de YouTube, TikTok, Instagram o Facebook.", 400)

    # Carpeta única por descarga: evita choques entre usuarios y permite borrar todo al final
    work_dir = tempfile.mkdtemp(prefix="dl_", dir=DOWNLOAD_FOLDER)

    ydl_opts = {
        "outtmpl": os.path.join(work_dir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "js_runtimes": JS_RUNTIMES,
        "max_filesize": MAX_FILESIZE_MB * 1024 * 1024,
        "match_filter": match_filter_func(f"duration <=? {MAX_DURATION_SEC}"),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 30,
        "retries": 3,
    }
    if HAS_FFMPEG:
        # Con ffmpeg se combinan video y audio por separado: calidad real hasta 1080p
        ydl_opts["format"] = "bv*[height<=1080]+ba/b[height<=1080]/b"
        ydl_opts["merge_output_format"] = "mp4"
        ydl_opts["ffmpeg_location"] = FFMPEG
    else:
        # Sin ffmpeg solo sirven los formatos que ya traen audio + video juntos
        ydl_opts["format"] = "b[ext=mp4]/b"

    try:
        log.info("Descargando: %s", url)
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)

        archivos = [f for f in os.listdir(work_dir) if not f.endswith((".part", ".ytdl"))]
        if not info or not archivos:
            shutil.rmtree(work_dir, ignore_errors=True)
            return error_json(
                f"El video supera el límite permitido: máximo {MAX_FILESIZE_MB} MB "
                f"y {max(1, MAX_DURATION_SEC // 60)} minutos.",
                413,
            )

        ruta = os.path.join(work_dir, archivos[0])
        ext = os.path.splitext(ruta)[1].lstrip(".") or "mp4"
        nombre = nombre_seguro(info.get("title"), ext)
        tamano = os.path.getsize(ruta)
    except DownloadError as e:
        shutil.rmtree(work_dir, ignore_errors=True)
        log.warning("Fallo de yt-dlp con %s: %s", url, e)
        return error_json(mensaje_amigable(str(e)), 422)
    except Exception:
        shutil.rmtree(work_dir, ignore_errors=True)
        log.exception("Error inesperado con %s", url)
        return error_json("Error interno del servidor. Intentá de nuevo.", 500)

    def enviar_y_borrar():
        # Se envía por partes y al terminar (o si el usuario cancela) se borra la carpeta
        try:
            with open(ruta, "rb") as f:
                while chunk := f.read(CHUNK_SIZE):
                    yield chunk
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    ascii_name = nombre.encode("ascii", "ignore").decode() or f"video.{ext}"
    ascii_name = ascii_name.replace('"', "")
    headers = {
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(nombre)}",
        "Content-Length": str(tamano),
    }
    mimetype = mimetypes.guess_type(nombre)[0] or "application/octet-stream"
    return Response(enviar_y_borrar(), mimetype=mimetype, headers=headers)


if __name__ == "__main__":
    app.run(
        port=int(os.environ.get("PORT", "5000")),
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )
