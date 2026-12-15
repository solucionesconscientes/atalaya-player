"""Download queue on top of the job queue: one yt-dlp subprocess per item, JSON progress lines, cancel/retry,
persistent history and target folders (XDG user dirs by default).

Progress protocol (docs/YTDLP.md §6): stdout lines prefixed ``MU_PROGRESS`` (download hook), ``MU_PP`` (postprocessor
hook) and ``MU_DONE`` (``--print after_move``), everything else on stdout is ignored; stderr keeps the last lines for
error reporting.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mpvd.brand import folder_name
from mpvd.i18n import t
from mpvd.jobs import Job, JobQueue, Priority, Status
from mpvd.ytdl import policy
from mpvd.ytdl.binary import YtdlpBinary
from mpvd.ytdl.index import Index, default_path as indice_default_path, id_de_ruta
from mpvd.ytdl.presets import (
    DEFAULT_SUB_LANGS,
    DEFAULT_TEMPLATE,
    DONE_PREFIX,
    POSTPROCESS_PREFIX,
    SUBS_PREFIX,
    PROGRESS_PREFIX,
    DownloadSpec,
    build_args,
)
from mpvd.proc import spawn_kwargs

log = logging.getLogger("mpvd.ytdl.downloads")

FINAL = ("done", "failed", "cancelled")
MAX_HISTORY = 200
STDERR_TAIL = 12
MARGEN_ESPACIO = 1.2                       # el estimado se queda corto: 20 % de aire
MARGEN_LIBRE = 2 * 1024 ** 3               # y 2 GB para que el sistema siga respirando
VERIFY_SECONDS = 10.0                      # trozo que tiene que decodificar, como mínimo
MEDIA_EXT = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".mp3", ".m4a", ".opus", ".ogg", ".oga", ".flac",
             ".wav", ".aac", ".m4b"}


# -- guardas: espacio en disco y comprobación del fichero ------------------------------------------


RESERVA_MIN = 128 * 1024 ** 2             # el respiro nunca baja de aquí
RESERVA_FRACCION = 0.2                     # ni de una quinta parte de lo que queda libre


def necesario(bytes_estimados: float, libre: int | None = None) -> int:
    """Lo que hay que tener libre para bajar eso: el estimado con un 20 % de aire más un respiro.

    El respiro es de 2 GB, pero no puede ser mayor que lo que hay: con un disco de 1,3 GB libres, exigir 2 GB
    bloqueaba cualquier descarga, incluso la de un fichero de 1 KB. Se queda en la quinta parte de lo libre,
    con un mínimo de 128 MB.
    """
    estimado = max(0.0, float(bytes_estimados)) * MARGEN_ESPACIO
    if libre is None:
        return int(estimado + MARGEN_LIBRE)
    respiro = int(min(MARGEN_LIBRE, max(RESERVA_MIN, libre * RESERVA_FRACCION)))
    return int(estimado + respiro)


def espacio_libre(destino: str | os.PathLike[str]) -> int | None:
    """Bytes libres en el sistema de ficheros de ``destino`` (se sube hasta la primera carpeta que exista)."""
    p = Path(os.path.expanduser(str(destino)))
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return int(shutil.disk_usage(p).free)
    except OSError:
        return None


def comprobar_espacio(destino: str | os.PathLike[str], bytes_estimados: float) -> dict[str, Any]:
    """``{ok, libre, necesario, motivo}``. Sin dato del disco (raro) no se bloquea: se avisa."""
    libre = espacio_libre(destino)
    nec = necesario(bytes_estimados, libre)
    if libre is None:
        return {"ok": True, "libre": None, "necesario": nec, "motivo": t("no se pudo mirar el espacio libre")}
    if libre < nec:
        return {"ok": False, "libre": libre, "necesario": nec,
                "motivo": t("no cabe: hacen falta %.1f GB y quedan %.1f GB en %s")
                          % (nec / 1e9, libre / 1e9, destino)}
    return {"ok": True, "libre": libre, "necesario": nec, "motivo": ""}


def _ffprobe(ruta: str, timeout: float = 90.0) -> dict[str, Any] | None:
    exe = shutil.which("ffprobe")
    if exe is None:
        return None
    try:
        proc = subprocess.run([exe, "-v", "error", "-show_format", "-show_streams", "-of", "json", ruta],
                              capture_output=True, text=True, timeout=timeout, check=False, **spawn_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        cola = (proc.stderr or "").strip().splitlines()
        return {"error": cola[-1] if cola else f"ffprobe salió con {proc.returncode}"}
    try:
        return json.loads(proc.stdout or "{}")
    except ValueError:
        return {"error": "ffprobe no devolvió JSON"}


def _decodifica(ruta: str, segundos: float = VERIFY_SECONDS, timeout: float = 180.0) -> tuple[bool, str]:
    """Los primeros ``segundos`` del fichero se decodifican de verdad (ffmpeg a ``-f null``), no solo se abren."""
    exe = shutil.which("ffmpeg")
    if exe is None:
        return True, ""      # sin ffmpeg no se puede comprobar; no se tumba una descarga por eso
    try:
        proc = subprocess.run([exe, "-v", "error", "-xerror", "-t", f"{segundos:g}", "-i", ruta, "-f", "null", "-"],
                              capture_output=True, text=True, timeout=timeout, check=False, **spawn_kwargs())
    except (OSError, subprocess.SubprocessError) as exc:
        return False, t("no se pudo comprobar el fichero: %s") % exc
    if proc.returncode != 0:
        cola = (proc.stderr or "").strip().splitlines()[-1:] or [f"ffmpeg salió con {proc.returncode}"]
        return False, t("el fichero no decodifica: %s") % cola[0]
    return True, ""


def verificar_salida(ruta: str | os.PathLike[str], esperado: dict[str, Any] | None = None,
                     segundos: float = VERIFY_SECONDS) -> dict[str, Any]:
    """¿Este fichero es lo que se pidió? ``{ok, motivo, duracion, pistas}``.

    Tres cosas, en este orden: que exista y no esté vacío, que ffprobe lea duración y las pistas esperadas (audio,
    y vídeo si se pedía vídeo), y que los primeros ``segundos`` **decodifiquen**. «Terminó sin error» no basta: un
    fichero truncado por un corte de red también termina sin error.
    """
    p = Path(str(ruta))
    esperado = esperado or {}
    if not p.is_file():
        return {"ok": False, "motivo": t("no se creó el fichero"), "duracion": None, "pistas": {}}
    try:
        tam = p.stat().st_size
    except OSError as exc:
        return {"ok": False, "motivo": str(exc), "duracion": None, "pistas": {}}
    if tam < 1024:
        return {"ok": False, "motivo": t("el fichero salió vacío (%d bytes)") % tam, "duracion": None, "pistas": {}}
    datos = _ffprobe(str(p))
    if datos is None:
        return {"ok": True, "motivo": t("sin ffprobe no se puede comprobar (se da por bueno)"), "duracion": None,
                "pistas": {}}
    if datos.get("error"):
        return {"ok": False, "motivo": t("el fichero no se puede abrir: %s") % datos["error"], "duracion": None,
                "pistas": {}}
    tipos = {str(s.get("codec_type") or "") for s in datos.get("streams") or []}
    duracion = None
    with contextlib.suppress(TypeError, ValueError):
        duracion = float((datos.get("format") or {}).get("duration"))
    pistas = {"audio": "audio" in tipos, "video": "video" in tipos}
    if esperado.get("audio") and not pistas["audio"]:
        return {"ok": False, "motivo": t("el fichero no tiene sonido"), "duracion": duracion, "pistas": pistas}
    if esperado.get("video") and not pistas["video"]:
        return {"ok": False, "motivo": t("el fichero no tiene imagen"), "duracion": duracion, "pistas": pistas}
    if not duracion or duracion <= 0:
        return {"ok": False, "motivo": t("el fichero no dice cuánto dura (está a medias)"), "duracion": duracion,
                "pistas": pistas}
    prevista = float(esperado["duracion"]) if esperado.get("duracion") else 0.0
    if prevista and duracion < prevista * 0.9:
        return {"ok": False, "motivo": t("se bajó %d s de %d s") % (int(duracion), int(prevista)),
                "duracion": duracion, "pistas": pistas}
    bien, motivo = _decodifica(str(p), segundos)
    return {"ok": bien, "motivo": motivo, "duracion": duracion, "pistas": pistas}


def borrar_restos(rutas: list[str]) -> None:
    """Antes de reintentar por un fichero malo: fuera el trozo y el ``.part``, o ``--no-overwrites`` no baja nada."""
    for r in rutas:
        for sufijo in ("", ".part", ".ytdl"):
            with contextlib.suppress(OSError):
                Path(str(r) + sufijo).unlink()


def extension_compatible(rutas: list[str]) -> list[str]:
    """``.opus`` → ``.ogg`` con el interruptor «extensión compatible» puesto: se RENOMBRA, no se convierte.

    El contenido es el mismo (Ogg con Opus dentro) y el fichero no se vuelve a escribir: solo cambia el nombre,
    porque hay programas que no reconocen la extensión ``.opus`` y sí la ``.ogg``. Si el ``.ogg`` ya existe se deja
    el ``.opus`` como está: perder el fichero de alguien para cambiarle la extensión no es un arreglo.
    """
    salida: list[str] = []
    for r in rutas:
        p = Path(str(r))
        nueva = policy.EXT_COMPATIBLE.get(p.suffix.lower().lstrip("."))
        destino = p.with_suffix("." + nueva) if nueva else None
        if destino is not None and p.is_file() and not destino.exists():
            try:
                p.rename(destino)
            except OSError as exc:                 # el fichero está bien: la extensión no es motivo para fallar
                log.warning("ytdl: no se pudo renombrar %s a %s (%s)", p, destino, exc)
            else:
                salida.append(str(destino))
                continue
        salida.append(str(r))
    return salida


def _fecha_de(upload_date: Any) -> float | None:
    """``20261031`` (lo que da yt-dlp) → epoch; ``None`` si no hay fecha o no se entiende."""
    texto = str(upload_date or "").strip()
    if len(texto) != 8 or not texto.isdigit():
        return None
    try:
        return time.mktime(time.strptime(texto, "%Y%m%d"))
    except ValueError:
        return None


# -- target folders --------------------------------------------------------------------------------


def _xdg_user_dir(name: str) -> Path | None:
    """Read ``XDG_<NAME>_DIR`` from ``~/.config/user-dirs.dirs`` (Linux); None elsewhere or when unset."""
    if sys.platform in ("win32", "darwin"):
        return None
    from mpvd.config import home_config_dir, home_dir
    cfg = home_config_dir() / "user-dirs.dirs"
    try:
        text = cfg.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(rf'^XDG_{name}_DIR="?([^"\n]+)"?', text, re.MULTILINE)
    if not m:
        return None
    raw = m.group(1).replace("$HOME", str(home_dir()))
    return Path(os.path.expandvars(raw))


def default_media_dir(kind: str) -> Path:
    """``<Vídeos>/<marca>`` para todo: Ser quiere todas las descargas en Atalaya dentro de Vídeos, también el audio.

    ``kind`` ("video"/"audio") se conserva por compatibilidad con quien llama; antes el audio iba a ``<Música>``.
    """
    base = _xdg_user_dir("VIDEOS")
    if base is None or not base.is_dir():
        from mpvd.config import home_dir
        base = home_dir() / "Videos"
        if not base.is_dir():
            base = home_dir() / "Downloads"
    return base / folder_name()


# yt-dlp --cookies-from-browser BROWSER[+KEYRING][:PROFILE][::CONTAINER] (browsers from its --help, 2026.08.19)
BROWSERS = ("firefox", "chrome", "chromium", "brave", "edge", "opera", "vivaldi", "safari", "whale")
_BROWSER_RE = re.compile(r"^(%s)([+:][^\x00-\x1f]*)?$" % "|".join(BROWSERS))  # argv, no shell: spaces are fine


# failures that another yt-dlp version cannot fix: the video itself is not available to this user
PERMANENT_ERRORS = re.compile(
    r"private video|sign in|log ?in|members.only|not available in your country|geo.?restrict|drm|"
    r"video unavailable|has been removed|copyright|age.?restricted|premieres in|live event will begin|"
    r"no space left|permission denied|already been recorded in the archive|http error 404|cookies|"
    r"requested format is not available", re.IGNORECASE)


def worth_nightly(stderr_tail: list[str]) -> bool:
    """A yt-dlp failure the nightly build may fix: an ERROR that is not about the video's availability or the disk."""
    errors = [ln for ln in stderr_tail if ln.startswith("ERROR")]
    return bool(errors) and not any(PERMANENT_ERRORS.search(ln) for ln in errors)


def merge_failed(stderr_tail: list[str]) -> bool:
    """yt-dlp's merger (ffmpeg) refused the streams: codecs that the forced mp4 container does not take."""
    text = "\n".join(stderr_tail)
    return "Conversion failed" in text or "not currently supported in container" in text \
        or "Could not find tag for codec" in text


def valid_browser(value: str) -> bool:
    return bool(value) and _BROWSER_RE.match(value) is not None


@dataclass
class DownloadSettings:
    video_dir: str = ""
    audio_dir: str = ""
    template: str = DEFAULT_TEMPLATE
    auto_update: bool = True  # daily yt-dlp update (verified against the official checksums)
    container: str = "mp4"
    sub_langs: str = DEFAULT_SUB_LANGS
    subtitles: bool = False     # compatibilidad: ajustes viejos; lo nuevo son las dos filas de abajo
    subs_embed: bool = False    # subtítulos dentro del vídeo (por defecto, no)
    subs_file: bool = False     # .srt al lado del vídeo (por defecto, no)
    chapters: bool = True
    thumbnail: bool = False
    metadata: bool = True
    sponsorblock: str = "none"
    concurrent: int = 2
    rate_limit: str = ""        # yt-dlp -r for every download ("" = no limit; "2M", "500K")
    archive: bool = True        # lists, channels and batches skip what was already downloaded
    list_folders: bool = True   # a list or channel goes to its own folder, numbered
    cookies_browser: str = ""   # «usar mi sesión del navegador» (off): yt-dlp --cookies-from-browser <this>
    nightly_fallback: bool = True  # retry a failed download once with the nightly yt-dlp
    max_items: int = 50         # a list bigger than this asks first («los primeros N»)
    verify: bool = True         # ffprobe + 10 s de decodificación al terminar, con un reintento
    guard_space: bool = True    # estimado × 1,2 + 2 GB contra el disco de destino antes de empezar
    index_enabled: bool = True  # índice SQLite de lo descargado (<carpeta>/.atalaya/index.db)
    index_dir: str = ""         # "" = la carpeta de vídeo

    def session_args(self) -> list[str]:
        """``--cookies-from-browser`` when the user chose a browser (never by default; DRM stays out of reach)."""
        return ["--cookies-from-browser", self.cookies_browser] if valid_browser(self.cookies_browser) else []

    def resolved_dir(self, kind: str) -> Path:
        raw = self.video_dir if kind == "video" else self.audio_dir
        return Path(os.path.expanduser(raw)) if raw else default_media_dir(kind)

    def indice_path(self) -> Path:
        """Dónde vive ``index.db``: ``index_dir`` si se eligió, si no la carpeta de vídeo (``<carpeta>/.atalaya``)."""
        base = Path(os.path.expanduser(self.index_dir)) if self.index_dir else self.resolved_dir("video")
        return indice_default_path(base)

    def to_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "video_dir_resolved": str(self.resolved_dir("video")),
                "audio_dir_resolved": str(self.resolved_dir("audio"))}

    @classmethod
    def load(cls, path: Path) -> DownloadSettings:
        s = cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        s.update(data if isinstance(data, dict) else {})
        return s

    def update(self, data: dict[str, Any]) -> None:
        for k, v in data.items():
            if k in self.__dataclass_fields__ and not k.endswith("_resolved"):
                cur = getattr(self, k)
                if isinstance(cur, bool):
                    setattr(self, k, bool(v))
                elif isinstance(cur, int):
                    setattr(self, k, int(v))
                else:
                    setattr(self, k, "" if v is None else str(v))
        env_dir = os.environ.get("MPV_UOS_DOWNLOAD_DIR")  # tests / portable installs: overrides empty dirs
        if env_dir:
            self.video_dir = self.video_dir or env_dir
            self.audio_dir = self.audio_dir or env_dir

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({k: v for k, v in self.__dict__.items()}, ensure_ascii=False, indent=1),
                        encoding="utf-8")


# -- progress parsing ------------------------------------------------------------------------------


@dataclass
class ProgressState:
    """Aggregates yt-dlp progress lines (several files for ``a+b``) into one 0..1 figure."""

    files: dict[str, tuple[float, float]] = field(default_factory=dict)  # filename -> (downloaded, total)
    stage: str = "queued"          # queued | download | postprocess | done
    postprocessor: str = ""
    speed: float | None = None
    eta: float | None = None
    filename: str = ""
    outputs: list[str] = field(default_factory=list)
    done_info: dict[str, Any] = field(default_factory=dict)

    def feed(self, line: str) -> bool:
        """Parse one stdout line; True when it was a protocol line."""
        if line.startswith(PROGRESS_PREFIX + " "):
            return self._feed_progress(line[len(PROGRESS_PREFIX) + 1:])
        if line.startswith(POSTPROCESS_PREFIX + " "):
            return self._feed_pp(line[len(POSTPROCESS_PREFIX) + 1:])
        if line.startswith(DONE_PREFIX + " "):
            return self._feed_done(line[len(DONE_PREFIX) + 1:])
        if line.startswith(SUBS_PREFIX + " "):
            return self._feed_subs(line[len(SUBS_PREFIX) + 1:])
        return False

    def _feed_subs(self, text: str) -> bool:
        try:
            paths = json.loads(text)
        except ValueError:
            return True   # "NA" when no subtitle was requested or found
        for fp in paths if isinstance(paths, list) else []:
            if isinstance(fp, str) and fp and fp not in self.outputs:
                self.outputs.append(fp)
        return True

    @staticmethod
    def _json(text: str) -> dict[str, Any] | None:
        try:
            d = json.loads(text)
        except ValueError:
            return None
        return d if isinstance(d, dict) else None

    def _feed_progress(self, text: str) -> bool:
        d = self._json(text)
        if d is None:
            return False
        status = d.get("status")
        name = str(d.get("filename") or d.get("tmpfilename") or "")
        downloaded = float(d.get("downloaded_bytes") or 0)
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        try:
            total_f = float(total)
        except (TypeError, ValueError):
            total_f = 0.0
        if status == "finished":
            total_f = max(total_f, downloaded)
            downloaded = total_f
            self.speed, self.eta = None, None
        elif status == "downloading":
            self.speed = float(d["speed"]) if d.get("speed") is not None else None
            self.eta = float(d["eta"]) if d.get("eta") is not None else None
        elif status != "error":
            return True  # unknown status: ignore (forward compatible)
        self.stage = "download"
        self.filename = name
        self.files[name] = (downloaded, total_f)
        return True

    def _feed_pp(self, text: str) -> bool:
        d = self._json(text)
        if d is None:
            return False
        self.stage = "postprocess"
        self.postprocessor = str(d.get("postprocessor") or "")
        self.speed, self.eta = None, None
        return True

    def _feed_done(self, text: str) -> bool:
        d = self._json(text)
        if d is None:
            return False
        self.done_info = d
        fp = d.get("filepath")
        if fp and fp not in self.outputs:
            self.outputs.append(str(fp))
        self.stage = "done"
        return True

    @property
    def downloaded(self) -> float:
        return sum(v[0] for v in self.files.values())

    @property
    def total(self) -> float:
        return sum(v[1] for v in self.files.values())

    @property
    def progress(self) -> float:
        if self.stage == "done":
            return 1.0
        if self.stage == "postprocess":
            return 0.98
        total = self.total
        if total <= 0:
            return 0.0
        return max(0.0, min(0.97, self.downloaded / total * 0.97))

    def message(self) -> str:
        if self.stage == "postprocess":
            return f"procesando ({self.postprocessor})" if self.postprocessor else "procesando"
        if self.stage == "download":
            parts = [f"{self.progress / 0.97 * 100:.0f}%"]
            if self.speed:
                parts.append(f"{self.speed / 1e6:.1f} MB/s" if self.speed >= 1e6 else f"{self.speed / 1e3:.0f} kB/s")
            if self.eta is not None:
                parts.append("ETA " + fmt_eta(self.eta))
            return " · ".join(parts)
        if self.stage == "done":
            return "completado"
        return "en cola"


def fmt_eta(seconds: float) -> str:
    s = int(max(0, seconds))
    if s >= 3600:
        return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"
    return f"{s // 60:02d}:{s % 60:02d}"


# -- items ---------------------------------------------------------------------------------------


@dataclass
class DownloadItem:
    spec: DownloadSpec
    out_dir: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    title: str = ""
    status: str = "queued"
    progress: float = 0.0
    message: str = "en cola"
    stage: str = "queued"
    speed: float | None = None
    eta: float | None = None
    downloaded: float = 0.0
    total: float = 0.0
    outputs: list[str] = field(default_factory=list)
    error: str = ""
    attempts: int = 0
    gen: int = 0                      # turno de ejecución: distingue una cancelación tardía del intento vigente
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    job_id: str | None = None
    notify: str | None = None
    resume: bool = False
    argv: list[str] = field(default_factory=list)
    stderr_tail: list[str] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)   # MU_DONE fields (id, title, upload_date, uploader…)
    verify: dict[str, Any] = field(default_factory=dict)  # ffprobe del fichero terminado: {ok, motivo, duracion, pistas}
    pause_requested: bool = False    # la pausa la pidió el usuario: al cancelar el trabajo se queda «en pausa», no «cancelada»
    post: dict[str, Any] = field(default_factory=dict)   # H23: steps after the download (mpvd.subscriptions.chain)
    _proc: asyncio.subprocess.Process | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "url": self.spec.url, "title": self.title or self.spec.title or self.spec.url,
            "description": self.spec.describe(), "kind": self.spec.kind, "preset": self.spec.extra.get("preset"),
            "status": self.status, "progress": round(self.progress, 4), "message": self.message, "stage": self.stage,
            "speed": self.speed, "eta": self.eta, "downloaded": self.downloaded, "total": self.total,
            "outputs": list(self.outputs), "out_dir": self.out_dir, "error": self.error, "attempts": self.attempts,
            "created_at": self.created_at, "started_at": self.started_at, "finished_at": self.finished_at,
            "job_id": self.job_id, "spec": self.spec.to_dict(), "info": dict(self.info), "post": dict(self.post),
            "verify": dict(self.verify),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> DownloadItem:
        spec = DownloadSpec.from_dict(d.get("spec") or {"url": d.get("url", "")})
        item = cls(spec=spec, out_dir=str(d.get("out_dir") or ""), id=str(d.get("id") or uuid.uuid4().hex[:10]))
        for k in ("title", "status", "progress", "message", "stage", "downloaded", "total", "outputs", "error",
                  "attempts", "created_at", "started_at", "finished_at", "info", "post", "verify"):
            if k in d and d[k] is not None:
                setattr(item, k, d[k])
        if item.status == "paused":
            item.resume = False       # una cola en pausa sigue en pausa al reiniciar mpvd: no se baja nada de madrugada
        elif item.status not in FINAL:  # interrupted by a daemon restart: the manager resumes it (yt-dlp --continue)
            item.status, item.message = "queued", "se reanudará"
            item.resume = True
        return item


class DownloadManager:
    def __init__(self, jobs: JobQueue, binary_provider: Callable[[], YtdlpBinary | None], data_dir: Path,
                 on_change: Callable[[DownloadItem], None] | None = None,
                 fallback: Callable[[], Awaitable[YtdlpBinary | None]] | None = None,
                 vcodec: Callable[[], str] | None = None):
        self.jobs = jobs
        self.vcodec = vcodec or (lambda: "h264")   # H31: -S vcodec limit = best codec decoded in hardware
        # 0.1.22 · the service turns a profile into the policy's exact tracks (music/voice, no Opus → Opus 64) here
        self.prepare: Callable[[DownloadSpec], Awaitable[None]] | None = None
        self.fallback = fallback
        self._binary = binary_provider
        self.data_dir = data_dir
        self.settings_path = data_dir / "ytdl.json"
        self.history_path = data_dir / "downloads.json"
        self.archive_path = data_dir / "ytdl-archive.txt"   # yt-dlp --download-archive (ids already downloaded)
        self.settings = DownloadSettings.load(self.settings_path)
        self.on_change = on_change
        # H23: called once per download that reaches a final state (done / failed / cancelled): subscriptions and the
        # post-download chain hang from here
        self.final_hooks: list[Callable[[DownloadItem], None]] = []
        self.items: dict[str, DownloadItem] = {}
        # no maxlen: submit() trims the finished ones, and a queued/running item falling out of here would keep
        # downloading while being invisible in the panel and absent from downloads.json (a 250-link batch)
        self._order: deque[str] = deque()
        self._closing = False
        self._paused = False
        self._index: Index | None = None
        self._pending: deque[str] = deque()   # ids waiting for a free slot (not inside a worker of the job pool)
        self._active: set[str] = set()
        self._load_history()

    # -- índice --------------------------------------------------------------------------------

    @property
    def index(self) -> Index | None:
        """El índice local (<carpeta>/.atalaya/index.db), abierto la primera vez que hace falta."""
        if self._index is None and self.settings.index_enabled:
            try:
                self._index = Index(ruta=self.settings.indice_path())
            except OSError as exc:
                log.warning("no se puede abrir el índice: %s", exc)
                return None
        return self._index

    def anotar_en_indice(self, item: DownloadItem, salidas: list[str] | None = None) -> int:
        """Apunta los ficheros de un trabajo terminado (id del sitio, canal, tamaño y fecha). Devuelve cuántos entró."""
        idx = self.index
        if idx is None:
            return 0
        info = item.info or {}
        vid = str(info.get("id") or "") or id_de_ruta((salidas or item.outputs or [""])[0])
        perfil = str(item.spec.perfil or item.spec.extra.get("preset") or item.spec.kind)
        canal = str(info.get("channel") or info.get("uploader") or item.spec.extra.get("canal") or "")
        fecha = _fecha_de(info.get("upload_date"))
        n = 0
        for ruta in salidas or item.outputs:
            try:
                if idx.anotar_salida(vid or id_de_ruta(ruta), ruta, perfil=perfil, canal=canal,
                                     titulo=str(info.get("title") or item.title or ""), bytes_=0, hash_=False):
                    n += 1
                elif fecha:
                    idx.actualizar(vid or id_de_ruta(ruta), perfil=perfil, fecha=fecha)
            except (OSError, ValueError) as exc:
                log.warning("no se pudo anotar %s en el índice: %s", ruta, exc)
        return n

    # -- persistence --------------------------------------------------------------------------

    def _load_history(self) -> None:
        try:
            rows = json.loads(self.history_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for row in rows if isinstance(rows, list) else []:
            try:
                item = DownloadItem.from_dict(row)
            except (ValueError, TypeError, KeyError):
                continue
            self.items[item.id] = item
            self._order.append(item.id)

    def _save_history(self) -> None:
        rows = [self.items[i].to_dict() for i in self._order if i in self.items]
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.history_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.history_path)
        except OSError as exc:
            log.warning("cannot save download history: %s", exc)

    def save_settings(self) -> None:
        self.settings.save(self.settings_path)

    # -- queue --------------------------------------------------------------------------------

    def _changed(self, item: DownloadItem, persist: bool = False) -> None:
        if self.on_change is not None:
            try:
                self.on_change(item)
            except Exception:  # noqa: BLE001
                log.exception("download on_change failed")
        if persist:
            self._save_history()

    def changed(self, item: DownloadItem, persist: bool = True) -> None:
        """Push (and save) an item changed from outside the manager (the post-download chain updates its message)."""
        self._changed(item, persist)

    def list(self, include_finished: bool = True) -> list[dict[str, Any]]:
        rows = [self.items[i] for i in reversed(self._order) if i in self.items]
        if not include_finished:
            rows = [r for r in rows if r.status not in FINAL]
        rows.sort(key=lambda r: (r.status in FINAL, -r.created_at))
        return [r.to_dict() for r in rows]

    def get(self, item_id: str) -> DownloadItem | None:
        return self.items.get(item_id)

    def active(self) -> int:
        return sum(1 for i in self.items.values() if i.status in ("queued", "running"))

    def submit(self, spec: DownloadSpec, title: str = "", notify: str | None = None,
               out_dir: str | None = None) -> DownloadItem:
        spec.validate()
        kind = "audio" if spec.is_audio else "video"
        target = Path(os.path.expanduser(out_dir)) if out_dir else self.settings.resolved_dir(kind)
        if self.settings.guard_space and spec.extra.get("bytes_estimados"):
            # guarda de disco: estimado × 1,2 + 2 GB. Se comprueba antes de crear el trabajo, no a mitad de descarga.
            espacio = comprobar_espacio(target, float(spec.extra["bytes_estimados"]))
            if not espacio["ok"]:
                raise ValueError(espacio["motivo"])
        item = DownloadItem(spec=spec, out_dir=str(target), title=title or spec.title or "", notify=notify)
        self.items[item.id] = item
        self._order.append(item.id)
        while len(self.items) > MAX_HISTORY and self._order:
            oldest = next((i for i in self._order if self.items.get(i) and self.items[i].status in FINAL), None)
            if oldest is None:
                break
            self.items.pop(oldest, None)
            with contextlib.suppress(ValueError):
                self._order.remove(oldest)
        self._start(item)
        return item

    def _start(self, item: DownloadItem) -> None:
        item.status, item.stage, item.message, item.error = "queued", "queued", "en cola", ""
        item.pause_requested = False
        item.progress, item.speed, item.eta, item.downloaded, item.total = 0.0, None, None, 0.0, 0.0
        item.outputs, item.stderr_tail, item.info, item.post = [], [], {}, {}
        item.started_at = item.finished_at = None
        item.job_id = None
        item.attempts += 1
        item.gen += 1
        self._pending.append(item.id)
        self._changed(item, persist=True)
        self._pump()

    def _pump(self) -> None:
        """Submit at most ``concurrent`` downloads to the job pool.

        A download's job lasts the whole download, so queueing them all inside the pool (which has one worker per core
        minus one) starved everything else: on this laptop three downloads left no worker for the urgent jobs of live
        subtitles, translation or clips, and the priorities stopped meaning anything. What waits, waits here.

        Con la cola en pausa no arranca nada nuevo; lo que está en marcha se para desde ``pause_all``.
        """
        if self._closing or self._paused:
            return
        limit = max(1, self.settings.concurrent)
        while len(self._active) < limit and self._pending:
            item = self.items.get(self._siguiente_pendiente())
            if item is None or item.status != "queued" or item.job_id is not None:
                continue
            # subscriptions queue in the background: whatever the user asks for goes first
            prioridad = str(item.spec.extra.get("priority") or "")
            priority = Priority.INDEX if prioridad == "low" else Priority.INTERACTIVE
            job = self.jobs.submit(f"download:{item.id}", lambda job, it=item: self._run(it, job), priority=priority,
                                   heavy=False, meta={"download": item.id})
            item.job_id = job.id
            self._active.add(item.id)
            self._changed(item, persist=False)

    def _siguiente_pendiente(self) -> str:
        """El siguiente de la cola por prioridad (alta → normal → baja) y, a igualdad, el más antiguo."""
        if not self._pending:
            return ""
        rango = {"high": 0, "normal": 1, "low": 2}

        def clave(i: str) -> tuple[int, int]:
            it = self.items.get(i)
            prio = str(it.spec.extra.get("priority") or "") if it is not None else ""
            return (rango.get(prio, 1), self._order.index(i) if i in self._order else 10 ** 9)

        mejor = min(self._pending, key=clave)
        self._pending.remove(mejor)
        return mejor

    def set_priority(self, item_id: str, prioridad: str) -> DownloadItem | None:
        """Prioridad de un trabajo en cola: ``high`` | ``normal`` | ``low``. Se aplica al siguiente arranque."""
        item = self.items.get(item_id)
        if item is None:
            return None
        valor = {"alta": "high", "high": "high", "normal": "normal", "": "normal",
                 "baja": "low", "low": "low"}.get(str(prioridad).strip().lower())
        if valor is None:
            raise ValueError(f"priority must be high, normal or low: {prioridad}")
        item.spec.extra["priority"] = valor
        self._changed(item)
        return item

    def pause_all(self) -> dict[str, int]:
        """Pausa la cola entera: no arranca nada nuevo y lo que está en marcha se detiene y se podrá reanudar."""
        self._paused = True
        parados = en_cola = 0
        for item in list(self.items.values()):
            if item.status == "running":
                self._pausar(item)
                parados += 1
            elif item.status == "queued":
                self._pausar(item)
                en_cola += 1
        self._save_history()
        return {"paused": parados + en_cola, "running": parados, "queued": en_cola}

    def resume_all(self) -> dict[str, int]:
        """Reanuda lo pausado (yt-dlp --continue recoge el ``.part`` donde se quedó)."""
        self._paused = False
        reanudados = 0
        for item in list(self.items.values()):
            if item.status == "paused":
                item.attempts = max(0, item.attempts - 1)   # una pausa no es un reintento
                item.resume = False
                self._start(item)
                reanudados += 1
        return {"resumed": reanudados}

    def _pausar(self, item: DownloadItem) -> None:
        self._active.discard(item.id)
        with contextlib.suppress(ValueError):
            self._pending.remove(item.id)
        item.pause_requested = True
        self._pause_for_restart(item)
        item.status, item.stage, item.message = "paused", "queued", "en pausa"

    def paused(self) -> bool:
        return self._paused

    def report(self) -> dict[str, Any]:
        """El informe del final: cuántos bien, cuántos mal y el motivo de cada fallido (no solo «terminó»)."""
        rows = [it for it in self.items.values()]
        hechos = [r for r in rows if r.status == "done"]
        fallidos = [r for r in rows if r.status == "failed"]
        return {
            "total": len(rows), "ok": len(hechos), "failed": len(fallidos),
            "cancelled": sum(1 for r in rows if r.status == "cancelled"),
            "running": sum(1 for r in rows if r.status in ("queued", "running")),
            "failed_items": [{"id": r.id, "title": r.title or r.spec.url, "url": r.spec.url,
                              "motivo": r.error or r.message} for r in fallidos],
        }

    def resume_pending(self) -> int:
        """Queue again what a previous mpvd left unfinished (yt-dlp --continue picks up the .part files)."""
        pending = [self.items[i] for i in self._order if i in self.items and self.items[i].resume]
        for item in pending:
            item.resume = False
            item.attempts = max(0, item.attempts - 1)   # a restart is not a retry
            self._start(item)
        return len(pending)

    def cancel(self, item_id: str) -> bool:
        item = self.items.get(item_id)
        if item is None or item.status in FINAL:
            return False
        with contextlib.suppress(ValueError):
            self._pending.remove(item_id)     # still waiting for a slot: it never reached the job pool
        if item.job_id and self.jobs.cancel(item.job_id):
            # a job still in the queue (or waiting for a free slot) never reaches the CancelledError handler in _run
            if item.status != "running":
                self._finish(item, "cancelled", "cancelada")
            return True
        self._finish(item, "cancelled", "cancelada")
        return True

    def retry(self, item_id: str) -> DownloadItem | None:
        item = self.items.get(item_id)
        if item is None or item.status not in FINAL:
            return None
        self._start(item)
        return item

    def remove(self, item_id: str) -> bool:
        item = self.items.get(item_id)
        if item is None or item.status not in FINAL:
            return False
        self.items.pop(item_id, None)
        with contextlib.suppress(ValueError):
            self._order.remove(item_id)
        self._save_history()
        return True

    def clear_finished(self) -> int:
        finished = [i for i, it in self.items.items() if it.status in FINAL]
        for i in finished:
            self.items.pop(i, None)
            with contextlib.suppress(ValueError):
                self._order.remove(i)
        self._save_history()
        return len(finished)

    async def cancel_all(self, closing: bool = False) -> None:
        """Stop everything in flight. With ``closing`` (mpvd shutting down) they are left to be resumed, not cancelled."""
        self._closing = closing
        for item in list(self.items.values()):
            if item.status in ("queued", "running"):
                if closing:
                    self._pause_for_restart(item)
                else:
                    self.cancel(item.id)
        if closing:
            self._save_history()

    def _pause_for_restart(self, item: DownloadItem) -> None:
        """Leave a download ready for the next mpvd (yt-dlp --continue picks its .part file up)."""
        self._active.discard(item.id)
        with contextlib.suppress(ValueError):
            self._pending.remove(item.id)
        if item.job_id:
            self.jobs.cancel(item.job_id)
        item.status, item.stage, item.message = "queued", "queued", "se reanudará"
        item.resume, item.speed, item.eta = True, None, None
        item.started_at = item.finished_at = None

    # -- running ------------------------------------------------------------------------------

    def _finish(self, item: DownloadItem, status: str, message: str, error: str = "") -> None:
        self._active.discard(item.id)
        item.status, item.message, item.error = status, message, error
        item.finished_at = time.time()
        item.speed = item.eta = None
        if status == "done":
            item.progress, item.stage = 1.0, "done"
        self._changed(item, persist=True)
        for hook in list(self.final_hooks):
            try:
                hook(item)
            except Exception:  # noqa: BLE001
                log.exception("download final hook failed")

    def _apply(self, item: DownloadItem, ps: ProgressState) -> None:
        item.progress, item.stage, item.message = ps.progress, ps.stage, ps.message()
        item.speed, item.eta, item.downloaded, item.total = ps.speed, ps.eta, ps.downloaded, ps.total
        if ps.outputs:
            item.outputs = list(ps.outputs)
        if ps.done_info:
            item.info = dict(ps.done_info)
        if ps.done_info.get("title") and not item.title:
            item.title = str(ps.done_info["title"])

    async def _exec(self, item: DownloadItem, job: Job, binary: YtdlpBinary) -> tuple[int, ProgressState, list[str]]:
        """Run one yt-dlp process for ``item`` (progress pushed as it goes); returns (rc, progress, stderr tail)."""
        # a subscription may name its files itself (podcasts: «2026-09-30 - Episode.%(ext)s», see mpvd.subscriptions)
        template = str(item.spec.extra.get("template") or self.settings.template)
        if self.prepare is not None:
            try:
                await self.prepare(item.spec)
            except Exception as exc:  # noqa: BLE001 - without it yt-dlp's own expression still downloads
                log.info("policy not applied to %s: %s", item.spec.url, exc)
        args = build_args(item.spec, item.out_dir, template, self.settings.rate_limit,
                          str(self.archive_path), vcodec=self.vcodec())
        item.argv = binary.command(*self.settings.session_args(), *args)
        ps = ProgressState()
        stderr_tail: deque[str] = deque(maxlen=STDERR_TAIL)
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        proc = await asyncio.create_subprocess_exec(
            *item.argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
            cwd=item.out_dir, limit=4 * 1024 * 1024, **spawn_kwargs(),
        )
        item._proc = proc
        last_push = 0.0

        async def read_stderr() -> None:
            assert proc.stderr is not None
            async for raw in proc.stderr:
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    stderr_tail.append(line)

        async def read_stdout() -> None:
            nonlocal last_push
            assert proc.stdout is not None
            async for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not ps.feed(line):
                    continue
                self._apply(item, ps)
                now = time.monotonic()
                if ps.stage != "download" or now - last_push >= 0.2:
                    last_push = now
                    self._changed(item)
                    job.report(item.progress, item.message)

        try:
            await asyncio.gather(read_stdout(), read_stderr())
            rc = await proc.wait()
        except asyncio.CancelledError:
            await self._kill(proc)
            raise
        finally:
            item._proc = None
            item.stderr_tail = list(stderr_tail)
        return rc, ps, list(stderr_tail)

    async def _run(self, item: DownloadItem, job: Job) -> dict[str, Any]:
        try:
            return await self._download(item, job)
        finally:
            self._active.discard(item.id)
            self._pump()          # the freed slot goes to whatever was waiting

    async def _download(self, item: DownloadItem, job: Job) -> dict[str, Any]:
        binary = self._binary()
        if binary is None:
            self._finish(item, "failed", "yt-dlp no disponible", "yt-dlp not found (vendor/bin, $MPV_UOS_YTDLP or PATH)")
            raise RuntimeError(item.error)
        mi_gen = item.gen               # una cancelación que llega tarde no puede tocar el turno siguiente
        Path(item.out_dir).mkdir(parents=True, exist_ok=True)
        item.status, item.stage, item.message, item.started_at = "running", "download", "iniciando…", time.time()
        self._changed(item)
        job.report(0.0, item.message)
        rc, ps, tail, usado_nightly = 1, None, [], False
        for intento in (1, 2):
            try:
                rc, ps, tail, usado_nightly = await self._ejecutar(item, job, binary)
            except asyncio.CancelledError:
                if item.gen != mi_gen:
                    raise          # ya hay otro intento en marcha: este trabajo es historia
                if item.pause_requested or self._closing:
                    # pausa o mpvd parando: queda listo para reanudar con --continue, no como cancelado
                    self._pause_for_restart(item)
                    if item.pause_requested and not self._closing:
                        item.status, item.message = "paused", "en pausa"
                    self._changed(item, persist=True)
                else:
                    self._finish(item, "cancelled", "cancelada")
                raise
            if ps is None or not (rc == 0 and (ps.outputs or ps.stage == "done")):
                break
            problema = await self._verificar(item, ps) if self.settings.verify else ""
            if not problema:
                break
            if intento == 1:
                # «terminó sin error» no es un fichero bueno: se borra el trozo y se baja otra vez, una sola vez
                item.message = "el fichero no se puede reproducir: se vuelve a bajar…"
                self._changed(item)
                borrar_restos(item.outputs)
                item.outputs = []
                continue
            self._finish(item, "failed", "el fichero salió mal", problema)
            raise RuntimeError(problema)
        if rc == 0 and ps is not None and (ps.outputs or ps.stage == "done"):
            if item.spec.ext_compatible:
                # la extensión se cambia ANTES de anotar en el índice: lo que se apunta es el fichero que queda
                item.outputs = extension_compatible(item.outputs)
            self.anotar_en_indice(item)
            self._finish(item, "done", "completado con yt-dlp nightly" if usado_nightly else "completado")
            return {"outputs": item.outputs}
        errors = [line for line in tail if line.startswith("ERROR")] or list(tail)
        err = errors[-1] if errors else f"yt-dlp exited with {rc}"
        if rc == 0:
            err = "yt-dlp terminó sin producir ningún archivo (¿ya existía?): " + err
        self._finish(item, "failed", "error", err)
        raise RuntimeError(err)

    async def _verificar(self, item: DownloadItem, ps: ProgressState) -> str:
        """Comprueba con ffprobe lo que se acaba de bajar. Devuelve el motivo del fallo, o ``""`` si está bien."""
        esperado = {"audio": True, "video": not item.spec.is_audio,
                    "duracion": ps.done_info.get("duration") or item.info.get("duration")}
        for ruta in item.outputs:
            if Path(str(ruta)).suffix.lower() not in MEDIA_EXT:
                continue      # un .srt o un .json no se comprueban con ffprobe (solo subtítulos, sidecars)
            res = await asyncio.to_thread(verificar_salida, ruta, esperado)
            item.verify = res if isinstance(res, dict) else {}
            if not res.get("ok"):
                return str(res.get("motivo") or t("el fichero no se puede reproducir"))
        return ""

    async def _ejecutar(self, item: DownloadItem, job: Job,
                        binary: YtdlpBinary) -> tuple[int, ProgressState, list[str], bool]:
        """Una descarga con sus reintentos de formato: MP4 que no cabe → MKV; estable que no conoce el sitio → nightly.

        Devuelve ``(rc, progreso, cola de stderr, si_hizo_falta_el_nightly)``.
        """
        usado_nightly = False
        rc, ps, tail = await self._exec(item, job, binary)
        if rc != 0 and merge_failed(tail) and item.spec.container == "mp4" and item.spec.kind in ("video", "exact"):
            # mp4 is forced for merges (H31): codecs ffmpeg cannot put in mp4 → the same download as .mkv, once
            item.message = "no cabe en MP4: se guarda en MKV…"
            self._changed(item)
            item.spec.container = "mkv"
            rc, ps, tail = await self._exec(item, job, binary)
        if not (rc == 0 and (ps.outputs or ps.stage == "done")) and self.settings.nightly_fallback \
                and binary.source not in ("nightly", "env-nightly") and self.fallback is not None \
                and worth_nightly(tail):
            # the site changed and the stable yt-dlp does not know yet (ok.ru, 2026-09): the nightly build usually
            # does; downloaded on demand (and refreshed daily with the stable one)
            item.message = "la versión estable falló: probando con yt-dlp nightly…"
            self._changed(item)
            nightly = await self.fallback()
            if nightly is not None:
                rc, ps, tail = await self._exec(item, job, nightly)
                usado_nightly = True
        return rc, ps, tail, usado_nightly

    @staticmethod
    async def _kill(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), 5)


__all__ = ["DownloadItem", "DownloadManager", "DownloadSettings", "ProgressState", "Status", "borrar_restos",
           "extension_compatible",
           "comprobar_espacio", "default_media_dir", "espacio_libre", "fmt_eta", "necesario", "verificar_salida"]
