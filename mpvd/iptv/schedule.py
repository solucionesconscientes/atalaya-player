"""Scheduled recordings of TV/radio channels (H21), made by mpvd with ffmpeg whatever mpv is playing.

Each recording keeps what it needs to run without the lists being loaded (channel id, name, URL and the HTTP
headers mu-iptv would send) plus start/stop and optional margins, in ``<data>/iptv-schedule.json`` (atomic
writes). States: ``scheduled`` → ``recording`` → ``done`` | ``failed``; ``missed`` when its time went by while
mpvd was not running (computer off, player closed and mpvd gone), ``cancelled`` by the user.

The recorder is ``ffmpeg -c copy`` (no re-encoding: a few % of one core) with ffmpeg's default stream choice (the
best video and one audio track), subtitles and data dropped, into ``.mkv`` (``.mka`` for radio) under
``<Vídeos>/MPV-UOS/Grabaciones``. When the stream drops before the end ffmpeg is started again into a new part
(``… (2).mkv``). Stopping sends ``q`` on ffmpeg's stdin (it closes the file properly on every platform).

mpvd pushes ``mu-event {"event":"schedule","item":{…}}`` to mu-iptv in every session when a recording starts and
ends, and shows a desktop notification at the end (``notify-send``/``osascript``; never with MPV_UOS_NO_NOTIFY).
While a recording is pending or running mpvd does not exit for inactivity (server._idle_watch → ``busy``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import datetime as dt
import json
import logging
import os
import re
import shutil
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mpvd.asr.audio import ffmpeg_path
from mpvd.power import WAKE_MARGIN, inhibit_prefix
from mpvd.iptv.model import HLS_LAVF_DEFAULTS, Channel
from mpvd.i18n import t
from mpvd.rpc import INVALID_PARAMS, NOT_FOUND, UNAVAILABLE, RpcError
from mpvd.proc import spawn_kwargs

if TYPE_CHECKING:
    from mpvd.iptv.service import IptvService
    from mpvd.server import MpvdServer, RpcContext

log = logging.getLogger("mpvd.iptv.schedule")

NOTIFY = "mu_iptv"
ACTIVE = ("scheduled", "recording", "playing")
FINAL = ("done", "failed", "missed", "cancelled")
LABELS = {"scheduled": "programada", "recording": "grabando", "playing": "sonando", "done": "hecha",
          "failed": "fallida", "missed": "perdida", "cancelled": "cancelada"}
MAX_DURATION = 12 * 3600.0
MAX_WAKE = 30.0  # the scheduler re-checks the clock at least this often (suspend, clock changes)
RETRY_DELAY = 5.0
# H66 · la franja abre su propia ventana y la maximiza: no le quita la suya a quien esté viendo algo
WINDOW_ARGS = ("--window-maximized=yes", "--force-window=yes", "--idle=yes")
PLAYER_WAIT = 60.0           # s esperando a que el reproductor recién abierto se registre (H57)
MAX_PARTS = 30
PROBE_AHEAD = 60.0           # s before the start: look into the stream for subtitles (never at the cost of the recording)
PROBE_WAIT = 8.0             # s a recording that is already due waits for that look, at most (a third of what is left)
DEFAULT_MAX_RECORDINGS = 2   # ffmpeg -c copy costs a few % of CPU each; the real limit is disk and the channel's CDN
RW_TIMEOUT_US = 15_000_000


@dataclass
class Recording:
    id: str
    channel: dict[str, Any]  # {id, name, kind, url, headers, hls}
    title: str
    start: float
    stop: float
    margin_before: float = 0.0
    margin_after: float = 0.0
    status: str = "scheduled"
    dir: str = ""
    files: list[str] = field(default_factory=list)
    message: str = ""
    origin: str = "manual"  # "manual" | "epg"
    wake: bool = False      # H40/F1: poner el despertador del equipo 5 min antes
    after: str = "nothing"  # H40/F1: al terminar → nothing | suspend | shutdown
    # H57 · qué se hace en esa franja: grabar (lo de siempre), reproducir —que el equipo se encienda y ponga el
    # canal, la emisora o la lista— o las dos cosas a la vez.
    mode: str = "record"    # record | play | both
    # H67 · la repetición vive EN la franja, y de cada serie solo hay una pendiente: la siguiente se crea cuando
    # esta termina (o se pierde, o se cancela), así que la serie sigue de forma indefinida hasta que se quite.
    repeat: str = ""        # "" (una vez) | daily | weekdays | weekly
    days: list[int] = field(default_factory=list)   # para weekly: 0 = lunes … 6 = domingo
    series: str = ""        # id de la primera franja de la serie (las demás lo heredan)
    programme: dict[str, Any] | None = None
    rule: str = ""          # id de la regla de «grabar siempre este programa» (iptv/series.py) que la creó
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    ended_at: float | None = None

    @property
    def begin(self) -> float:
        return self.start - self.margin_before

    @property
    def end(self) -> float:
        return self.stop + self.margin_after

    def public(self) -> dict[str, Any]:
        d = asdict(self)
        ch = d.pop("channel")
        d["channel"] = {k: ch.get(k) for k in ("id", "name", "kind")}
        d["begin"], d["end"] = self.begin, self.end
        d["status_label"] = LABELS.get(self.status, self.status)
        d["file"] = self.files[-1] if self.files else ""
        d["repeat_label"] = repeat_label(self.repeat, self.days)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Recording:
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


def default_dir() -> Path:
    from mpvd.record import default_dir as record_dir  # noqa: PLC0415 - avoid importing ytdl at module load

    env = os.environ.get("MPV_UOS_RECORD_DIR")
    return Path(env) if env else record_dir()


def safe_name(text: str, limit: int = 80) -> str:
    """A file name part valid on Windows/macOS/Linux."""
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", text or "")
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:limit].rstrip(" .") or "grabacion"


def source_args(ch: dict[str, Any]) -> list[str]:
    """The input options of a channel (timeouts, headers as mpv sends them, HLS tuning): shared by ffmpeg and ffprobe."""
    cmd = ["-rw_timeout", str(RW_TIMEOUT_US)]
    headers = dict(ch.get("headers") or {})
    ua = headers.pop("User-Agent", None)
    ref = headers.pop("Referer", None)
    if ua:
        cmd += ["-user_agent", ua]
    if ref:
        cmd += ["-referer", ref]
    if headers:
        cmd += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
    if ch.get("hls"):
        for k, v in HLS_LAVF_DEFAULTS.items():
            cmd += ["-" + k, v]
    return cmd


def ffmpeg_args(ch: dict[str, Any], out: Path, seconds: float, maps: list[str] | None = None) -> list[str]:
    """``ffmpeg … -i URL -c copy -t S OUT`` with the channel's headers (as mpv sends them, see Channel.mpv_options).

    ``-t`` is only a ceiling (the scheduler stops ffmpeg with ``q`` at the end time); callers pass the time left
    plus a minute. Nothing is re-encoded: the file carries the codecs the channel broadcasts, in Matroska.
    ``maps`` (from ``subtitle_plan``) keeps the stream's subtitles; without it the streams ffmpeg picks by itself
    (best video, best audio) are copied and subtitles are dropped (``-sn``)."""
    cmd = [ffmpeg_path(), "-hide_banner", "-nostats", "-loglevel", "error", *source_args(ch), "-i", ch["url"]]
    if ch.get("kind") == "radio":
        cmd += ["-vn"]
    cmd += [*maps, "-dn"] if maps else ["-sn", "-dn"]
    cmd += ["-c", "copy", "-t", f"{max(1.0, seconds):.3f}", "-f", "matroska", str(out)]
    return cmd


# Subtitle codecs the Matroska muxer can copy. mov_text (MP4 tx3g), dvb_teletext and eia_608 cannot be stored as they
# are: ffmpeg refuses to write the header and the whole recording would be lost, so they are left out and said.
MKV_SUBS = frozenset({"subrip", "srt", "ass", "ssa", "webvtt", "text", "dvd_subtitle", "hdmv_pgs_subtitle",
                      "dvb_subtitle"})


# A direct stream (one program, no variants) needs no look beforehand: its first video, its first audio and every
# subtitle track. A look costs one more connection, and many IPTV servers allow only one per client.
DIRECT_MAPS = ["-map", "0:v:0?", "-map", "0:a:0?", "-map", "0:s?"]
_SUBTITLE_FAILURE = re.compile(r"subtitle|not currently supported in container|Could not write header|"
                               r"Could not find tag for codec", re.I)


def wants_probe(ch: dict[str, Any]) -> bool:
    """Only HLS may be a master playlist with several variants, where ffmpeg's own choice has to be kept by hand."""
    return bool(ch.get("hls")) and ch.get("kind") != "radio"


def subtitle_plan(info: dict[str, Any]) -> tuple[list[str] | None, list[str]]:
    """``ffprobe -show_streams -show_programs`` → (``-map`` arguments, codecs that do not fit in MKV).

    None as the maps means «no subtitle worth keeping»: the caller records exactly as before. Explicit maps switch
    ffmpeg's own stream choice off, so the best video (highest resolution, then bitrate: a master playlist lists
    every variant) and one audio of the same program are chosen here, plus every compatible subtitle track."""
    streams = [s for s in info.get("streams") or [] if isinstance(s, dict)]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    keep = [s for s in subs if s.get("codec_name") in MKV_SUBS]
    dropped = sorted({str(s.get("codec_name") or "?") for s in subs if s.get("codec_name") not in MKV_SUBS})
    if not keep:
        return None, dropped
    video = [s for s in streams if s.get("codec_type") == "video"
             and not (s.get("disposition") or {}).get("attached_pic")]
    best = max(video, key=lambda s: (int(s.get("height") or 0), int(s.get("bit_rate") or 0)), default=None)
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if best is not None:
        for prog in info.get("programs") or []:
            ids = {x.get("index") for x in prog.get("streams") or []}
            if best.get("index") in ids:
                audio = [a for a in audio if a.get("index") in ids] or audio
                break
    audio = sorted(audio, key=lambda a: -int(a.get("channels") or 0))[:1]
    picked = ([best] if best is not None else []) + audio + keep
    maps: list[str] = []
    for st in picked:
        maps += ["-map", f"0:{st['index']}"]
    return maps, dropped


async def probe_subs(ch: dict[str, Any], timeout: float = 25.0) -> tuple[list[str] | None, list[str]]:
    """Look into the stream once before recording. Any failure (no ffprobe, a slow channel) means «no subtitles»."""
    fp = shutil.which("ffprobe")
    if not fp or ch.get("kind") == "radio":
        return None, []
    cmd = [fp, "-v", "error", "-show_streams", "-show_programs", "-of", "json", *source_args(ch), "-i", ch["url"]]
    try:
        proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                                                    **spawn_kwargs())
        try:
            raw, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            return None, []
        return subtitle_plan(json.loads(raw.decode("utf-8", "replace") or "{}"))
    except (OSError, ValueError):
        return None, []


LIST_SUFFIXES = {".m3u", ".m3u8", ".pls", ".xspf"}


def is_playlist_file(url: str) -> bool:
    """Una lista de este equipo (M3U/PLS/XSPF): se carga con ``loadlist``, no con ``loadfile``.

    Solo ficheros locales: un ``.m3u8`` remoto es HLS —un canal—, no una lista de canciones."""
    if re.match(r"^[a-zA-Z][\w+.-]*://", url):
        return False
    return Path(url).suffix.lower() in LIST_SUFFIXES


def media_channel(path: str, title: str | None = None) -> Channel:
    """H57 · una canción, una carpeta, una lista o una dirección, envuelta como canal para poder programarla.

    Así el despertador, la franja horaria, el «suspender al terminar» y la lista de programaciones funcionan igual
    para la radio de las 7:00 que para la lista que quieres oír mientras cenas, sin duplicar nada."""
    raw = os.path.expanduser(str(path).strip())
    if not raw:
        raise RpcError(INVALID_PARAMS, t("no hay nada que reproducir"))
    local = Path(raw)
    if not re.match(r"^[a-zA-Z][\w+.-]*://", raw) and not local.exists():
        raise RpcError(INVALID_PARAMS, t("no existe: %s") % (raw,))
    nombre = (title or (local.name if local.exists() else raw)).strip() or "Programado"
    return Channel(id="media:" + hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:12],
                   name=nombre[:120], url=raw, kind="media", source="manual")


def channel_snapshot(ch: Channel) -> dict[str, Any]:
    return {"id": ch.id, "name": ch.name, "kind": ch.kind, "url": ch.url, "headers": ch.request_headers(),
            "hls": ch.is_hls()}


# -- manual entry ("21:30 22:15", "21:30 90", "mañana 9:00 1h30", "ahora 30") ------------------------------------

_TIME_TOKEN = re.compile(r"^(\d{1,2})(?:[:.h](\d{2})?)$")
_DURATION = re.compile(r"^\+?(?:(\d+)\s*h\s*(\d+)?\s*(?:m|min)?|(\d+)\s*(?:m|min)?)$")
# H49/G7 · quien escribe la hora está en el idioma del reproductor, así que las palabras de día valen en
# los tres; las castellanas siguen valiendo siempre (una lista guardada en otro idioma no se rompe)
_DAYS = {"hoy": 0, "mañana": 1, "manana": 1, "pasado": 2,
         "today": 0, "tomorrow": 1,
         "aujourd’hui": 0, "aujourd'hui": 0, "aujourdhui": 0, "demain": 1}
_AHORA = ("ahora", "ya", "now", "maintenant")
# «pasado mañana» y «après-demain» son dos palabras después de partir por el guion
_PASADO = {"pasado": ("mañana", "manana"), "après": ("demain",), "apres": ("demain",)}


# H67 · la repetición: «cada día», «de lunes a viernes», días sueltos. Se mira ANTES de partir el texto en
# palabras, porque el separador se come los conectores y «de lunes a viernes» quedaría igual que «lunes viernes»,
# que es otra cosa (lunes Y viernes). 0 = lunes … 6 = domingo, como datetime.weekday().
_WEEKDAYS = {"lunes": 0, "martes": 1, "miércoles": 2, "miercoles": 2, "jueves": 3, "viernes": 4, "sábado": 5,
             "sabado": 5, "domingo": 6,
             "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6,
             "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
             "lundi": 0, "mardi": 1, "mercredi": 2, "jeudi": 3, "vendredi": 4, "samedi": 5, "dimanche": 6}
_RE_CADA_DIA = re.compile(r"^(?:cada\s+d[ií]a|todos\s+los\s+d[ií]as|a\s+diario|diario|daily|every\s+day|"
                          r"chaque\s+jour|tous\s+les\s+jours)\b")
_RE_LABORABLES = re.compile(r"^(?:de\s+)?(?:lunes\s+a\s+viernes|l\s*[-–]\s*v|d[ií]as\s+laborables|laborables|"
                            r"en\s+semana|weekdays?|mon(?:day)?\s*[-–]\s*fri(?:day)?|"
                            r"du\s+lundi\s+au\s+vendredi|en\s+semaine|jours\s+ouvr[ée]s?)\b")
_RE_FIN_DE_SEMANA = re.compile(r"^(?:los\s+)?(?:fines?\s+de\s+semana|s\s*[-–]\s*d|weekends?|"
                               r"sat(?:urday)?\s*[-–]\s*sun(?:day)?|week-?ends?|le\s+week-?end)\b")
# palabras que acompañan a los días y no dicen nada por sí mismas
_RELLENO = ("cada", "todos", "todas", "los", "las", "el", "la", "every", "all", "on", "the",
            "chaque", "tous", "toutes", "les", "le", "la")
_UNE = (",", "y", "e", "and", "et", "a", "al", "to", "au", "-", "–")
_RANGO = ("a", "al", "to", "au", "-", "–")
REPEATS = ("", "daily", "weekdays", "weekly")


def _weekday(token: str) -> int | None:
    palabra = token.strip(".,")
    if palabra in _WEEKDAYS:
        return _WEEKDAYS[palabra]
    if palabra.endswith("s") and palabra[:-1] in _WEEKDAYS:      # sábados, domingos, mardis
        return _WEEKDAYS[palabra[:-1]]
    return None


def repeat_days(repeat: str, days: list[int] | None = None) -> list[int]:
    """Los días de la semana que toca, ya resueltos: lo que se guarda es la regla, no una lista de fechas."""
    if repeat == "daily":
        return [0, 1, 2, 3, 4, 5, 6]
    if repeat == "weekdays":
        return [0, 1, 2, 3, 4]
    if repeat == "weekly":
        return sorted({int(d) % 7 for d in (days or [])})
    return []


def _repeat_prefix(text: str) -> tuple[str, list[int], str]:
    """Separa la repetición de lo demás: («weekdays», [0..4], «21:30 90») para «de lunes a viernes 21:30 90»."""
    s = text.strip()
    for rx, repeat, days in ((_RE_CADA_DIA, "daily", []), (_RE_LABORABLES, "weekdays", [0, 1, 2, 3, 4]),
                             (_RE_FIN_DE_SEMANA, "weekly", [5, 6])):
        m = rx.match(s)
        if m:
            return repeat, days, s[m.end():].strip()
    palabras = re.sub(r"\s*([,–-])\s*", r" \1 ", s).split()
    i = 0
    while i < len(palabras) and palabras[i].lower() in _RELLENO:
        i += 1
    dias: list[int] = []
    rango = False
    while i < len(palabras):
        d = _weekday(palabras[i].lower())
        if d is None:
            break
        if rango and dias:
            desde = dias[-1]
            dias += [(desde + k) % 7 for k in range(1, (d - desde) % 7 + 1)]
        else:
            dias.append(d)
        rango = False
        i += 1
        if i < len(palabras) and palabras[i].lower() in _UNE:
            rango = palabras[i].lower() in _RANGO
            i += 1
            while i < len(palabras) and palabras[i].lower() in _RELLENO:
                i += 1
    if not dias:
        return "", [], s
    return "weekly", sorted(set(dias)), " ".join(palabras[i:])


def day_name(day: int) -> str:
    """En plural, que es como se dice una repetición: «los jueves». En castellano cinco son invariables."""
    return (t("lunes"), t("martes"), t("miércoles"), t("jueves"), t("viernes"), t("sábados"),
            t("domingos"))[int(day) % 7]


def repeat_label(repeat: str, days: list[int] | None = None) -> str:
    """Cómo se le dice a una persona: «cada día», «de lunes a viernes», «los lunes, martes y jueves»."""
    if repeat == "daily":
        return t("cada día")
    if repeat == "weekdays":
        return t("de lunes a viernes")
    dias = repeat_days(repeat, days)
    if not dias:
        return ""
    if dias == [5, 6]:
        return t("fines de semana")
    nombres = [day_name(d) for d in dias]
    if len(nombres) == 1:
        return t("los %s") % (nombres[0],)
    return t("los %s y %s") % (", ".join(nombres[:-1]), nombres[-1])


def next_occurrence(start: float, stop: float, repeat: str, days: list[int] | None = None,
                    after: float | None = None) -> tuple[float, float]:
    """La siguiente franja de la regla que empiece después de `after`, con la MISMA hora de reloj.

    La cuenta se hace sobre el calendario (fechas sin zona) y no sumando segundos: así «cada día a las 21:30»
    sigue siendo a las 21:30 el día que cambia la hora, que es lo que espera cualquiera."""
    dias = repeat_days(repeat, days)
    if not dias:
        return start, stop
    after = time.time() if after is None else after
    a, b = dt.datetime.fromtimestamp(start), dt.datetime.fromtimestamp(stop)
    cruza = (b.date() - a.date()).days
    dur = stop - start
    # Salto de golpe los días ya pasados: antes se daba 56 vueltas y, con una serie creada
    # hace más de ocho semanas, el bucle se agotaba y devolvía la fecha vieja — la serie
    # «moría» sin decir nada al terminar la siguiente grabación.
    if a.timestamp() <= after:
        salto = int((after - a.timestamp()) // 86400)
        if salto > 0:
            a += dt.timedelta(days=salto)
    for _ in range(8 * 7):
        if a.weekday() in dias and a.timestamp() > after:
            fin = a.replace(hour=b.hour, minute=b.minute, second=0, microsecond=0) + dt.timedelta(days=cruza)
            # la hora de fin se reconstruye al minuto, así que una franja de segundos (los tests) se quedaría
            # con el fin antes del inicio: en ese caso manda la duración
            return a.timestamp(), max(fin.timestamp(), a.timestamp() + dur)
        a += dt.timedelta(days=1)
    return start, stop


def _clock(token: str) -> tuple[int, int] | None:
    m = _TIME_TOKEN.match(token)
    if not m or (":" not in token and "." not in token and "h" not in token):
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    return (h, mi) if h < 24 and mi < 60 else None


def _minutes(token: str) -> int | None:
    m = _DURATION.match(token.replace(" ", ""))
    if not m:
        return None
    if m.group(3) is not None:
        return int(m.group(3))
    return int(m.group(1)) * 60 + int(m.group(2) or 0)


def _day_label(when: dt.datetime, now: dt.datetime) -> str:
    delta = (when.date() - now.date()).days
    if delta == 0:
        return t("hoy")
    if delta == 1:
        return t("mañana")
    return when.strftime("%d/%m")


def describe(start: float, stop: float, now: float | None = None) -> str:
    """ "hoy 21:30–22:15 (45 min)" """
    now_dt = dt.datetime.fromtimestamp(time.time() if now is None else now)
    a, b = dt.datetime.fromtimestamp(start), dt.datetime.fromtimestamp(stop)
    mins = round((stop - start) / 60)
    dur = f"{mins} min" if mins < 60 else f"{mins // 60} h" + (f" {mins % 60:02d}" if mins % 60 else "")
    return f"{_day_label(a, now_dt)} {a:%H:%M}–{b:%H:%M} ({dur})"


def parse_when(text: str, now: float | None = None, default_minutes: int = 60) -> dict[str, Any]:
    """Start/stop from what the user types. Unknown words make an error (shown as the palette's hint).

    ``<inicio> [<fin>|<duración>]`` with inicio = ``21:30``/``21.30``/``21h``/``ahora`` optionally after
    ``hoy``/``mañana``/``pasado``; fin = another hour (``22:15``, ``-22:15``, ``a 22:15``); duración = ``90``,
    ``90m``, ``1h``, ``1h30``. An hour already gone today means tomorrow unless its end is still ahead."""
    now = time.time() if now is None else now
    now_dt = dt.datetime.fromtimestamp(now)
    raw = (text or "").strip().lower()
    repeat, days, raw = _repeat_prefix(raw)      # H67 · «de lunes a viernes 21:30 90» → la regla y la hora
    tokens = [t for t in re.split(r"\s+|(?<=\d)-(?=\d)|\s*-\s*", raw)
              if t and t not in ("a", "à", "de", "du", "-", "hasta", "to", "until", "till", "jusqu’à", "jusqu'à")]
    if not tokens:
        if repeat:
            return {"error": t("Falta la hora: %s 21:30 90") % (repeat_label(repeat, days),)}
        return {"error": t("Escribe la hora de inicio y la duración o la hora de fin: 21:30 22:15 · 21:30 90")}
    day = None
    if tokens[0] in _PASADO and len(tokens) > 1 and tokens[1] in _PASADO[tokens[0]]:
        day = 2
        tokens = tokens[2:]
    elif tokens[0] in _DAYS:
        day = _DAYS[tokens.pop(0)]
    if not tokens:
        return {"error": t("Falta la hora de inicio")}
    first = tokens.pop(0)
    if first in _AHORA:
        start_dt = now_dt
        explicit_day = True
    else:
        hm = _clock(first)
        if hm is None:
            return {"error": t("No entiendo la hora «%s» (usa 21:30)") % (first,)}
        start_dt = now_dt.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0) + dt.timedelta(days=day or 0)
        explicit_day = day is not None
    stop_dt = None
    if tokens:
        second = tokens.pop(0)
        # an end hour needs ":" or "." ("22:15"); "1h30"/"90"/"45m" are durations
        hm = _clock(second) if (":" in second or "." in second) else None
        if hm is not None:
            stop_dt = start_dt.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
            if stop_dt <= start_dt:
                stop_dt += dt.timedelta(days=1)
        else:
            mins = _minutes(second + ("".join(tokens) if tokens else ""))
            tokens = []
            if mins is None or mins <= 0:
                return {"error": t("No entiendo «%s»: pon la hora de fin (22:15) o los minutos (90)") % (second,)}
            stop_dt = start_dt + dt.timedelta(minutes=mins)
    if tokens:
        return {"error": t("Sobra «%s»") % (" ".join(tokens),)}
    if stop_dt is None:
        stop_dt = start_dt + dt.timedelta(minutes=default_minutes)
    if not explicit_day and stop_dt.timestamp() <= now:
        start_dt += dt.timedelta(days=1)
        stop_dt += dt.timedelta(days=1)
    start, stop = start_dt.timestamp(), stop_dt.timestamp()
    if repeat:
        # la primera de la serie es la primera que toque: «de lunes a viernes 21:30» escrito un sábado empieza
        # el lunes, no hoy. Se cuenta desde el día de hoy a esa hora, no desde el que saliera arriba.
        desde = now_dt.replace(hour=start_dt.hour, minute=start_dt.minute, second=0, microsecond=0)
        start, stop = next_occurrence(desde.timestamp(), desde.timestamp() + (stop - start), repeat, days,
                                      after=now)
    if stop <= now:
        return {"error": t("Esa hora ya ha pasado")}
    if stop - start > MAX_DURATION:
        return {"error": t("Como mucho 12 horas seguidas")}
    etiqueta = describe(max(start, now) if start < now else start, stop, now)
    if repeat:
        etiqueta = f"{repeat_label(repeat, days)} {dt.datetime.fromtimestamp(start):%H:%M}" \
                   f"–{dt.datetime.fromtimestamp(stop):%H:%M}"
    return {"start": start, "stop": stop, "label": etiqueta, "now": start <= now,
            "repeat": repeat, "days": days}


# -- desktop notification ----------------------------------------------------------------------------------------

async def desktop_notify(title: str, body: str) -> None:
    """Best effort, never raises; silent with MPV_UOS_NO_NOTIFY (tests) or without a helper."""
    if os.environ.get("MPV_UOS_NO_NOTIFY"):
        return
    if sys.platform == "darwin" and shutil.which("osascript"):
        script = f"display notification {json.dumps(body)} with title {json.dumps(title)}"
        cmd = ["osascript", "-e", script]
    elif shutil.which("notify-send"):
        cmd = ["notify-send", "-a", "MPV-UOS", "-i", "media-record", title, body]
    else:
        return
    with contextlib.suppress(OSError, asyncio.TimeoutError):
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.DEVNULL, **spawn_kwargs())
        await asyncio.wait_for(proc.wait(), 10)


# -- service ------------------------------------------------------------------------------------------------------


class ScheduleService:
    def __init__(self, server: MpvdServer, iptv: IptvService, path: Path | None = None):
        self.server = server
        self.iptv = iptv
        self.path = path or server.settings.data_dir / "iptv-schedule.json"
        self.log_dir = server.settings.cache_dir / "recordings"
        self.items: dict[str, Recording] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._stopping: set[str] = set()  # ids whose recording the user stopped
        self._blocked: set[str] = set()   # ids waiting for a recording slot (max_recordings)
        self._probes: dict[str, asyncio.Task[Any]] = {}  # subtitle look-ups started before the recording begins
        self._speakers: str | None = None  # id of the «play» slot that has the player now
        self._play_queue: dict[str, Recording] = {}  # «play» slots waiting for the speakers, oldest first
        self._loop_task: asyncio.Task[None] | None = None
        self._wake: asyncio.Event | None = None
        self._closing = False
        self._load()

    # -- persistence --------------------------------------------------------------------------

    # H40/F1 · lo que se aplica a las grabaciones nuevas cuando quien las programa no dice otra cosa. Va en un fichero
    # aparte para no cambiar la forma del de las grabaciones (y su recuperación al arrancar).
    def _defaults_path(self) -> Path:
        return self.path.with_name(self.path.stem + "-defaults.json")

    def load_defaults(self) -> dict[str, Any]:
        out = {"wake": False, "after": "nothing", "max_recordings": DEFAULT_MAX_RECORDINGS}
        try:
            data = json.loads(self._defaults_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return out
        if isinstance(data, dict):
            if isinstance(data.get("wake"), bool):
                out["wake"] = data["wake"]
            if data.get("after") in ("nothing", "suspend", "shutdown"):
                out["after"] = data["after"]
            if isinstance(data.get("max_recordings"), int) and 1 <= data["max_recordings"] <= 16:
                out["max_recordings"] = data["max_recordings"]
        return out

    def set_defaults(self, wake: bool | None = None, after: str | None = None,
                     max_recordings: int | None = None) -> dict[str, Any]:
        cur = self.load_defaults()
        if max_recordings is not None:
            if isinstance(max_recordings, bool) or not isinstance(max_recordings, int) or not 1 <= max_recordings <= 16:
                raise RpcError(INVALID_PARAMS, "grabaciones a la vez: un número de 1 a 16")
            cur["max_recordings"] = max_recordings
        if wake is not None:
            cur["wake"] = bool(wake)
        if after is not None:
            if after not in ("nothing", "suspend", "shutdown"):
                raise RpcError(INVALID_PARAMS, "al terminar: nothing, suspend o shutdown")
            cur["after"] = after
        path = self._defaults_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        return cur

    def _load(self) -> None:
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("schedule %s unreadable (%s): starting empty", self.path, exc)
            with contextlib.suppress(OSError):
                self.path.replace(self.path.with_suffix(f".bad-{int(time.time())}"))
            return
        for row in rows if isinstance(rows, list) else []:
            try:
                rec = Recording.from_dict(row)
            except TypeError:
                continue
            self.items[rec.id] = rec

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        rows = [asdict(r) for r in sorted(self.items.values(), key=lambda r: r.start)]
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    # -- lifecycle ----------------------------------------------------------------------------

    def recover(self, now: float | None = None) -> None:
        """At start-up: what was due while mpvd was not running is missed; an interrupted recording goes on."""
        now = time.time() if now is None else now
        changed = False
        for rec in self.items.values():
            if rec.status == "recording":
                if rec.end > now + 1:
                    rec.status = "scheduled"
                    rec.message = "se retoma tras un cierre de mpvd"
                else:
                    rec.status = "done" if self._has_output(rec) else "missed"
                    rec.message = "incompleta: mpvd se cerró durante la grabación"
                    rec.ended_at = rec.ended_at or now
                changed = True
            elif rec.status == "scheduled" and rec.end <= now:
                rec.status = "missed"
                rec.message = "el equipo o mpvd no estaban en marcha a esa hora"
                rec.ended_at = now
                changed = True
        if changed:
            self.save()
        # H67 · una serie no se pierde porque el equipo estuviera apagado: cada una que se perdió deja puesta la
        # siguiente. Se hace después de guardar y sobre una copia, porque `_spawn_next` añade a `self.items`.
        for rec in list(self.items.values()):
            if rec.repeat and rec.status in FINAL:
                self._spawn_next(rec)

    async def start(self) -> None:
        self.recover()
        self._wake = asyncio.Event()
        self._loop_task = asyncio.create_task(self._loop(), name="mpvd-schedule")
        # if it ever dies anyway, say so in the log instead of «Task exception was never retrieved» at collection time
        self._loop_task.add_done_callback(self._loop_died)

    async def close(self) -> None:
        """mpvd stops: running recordings are closed properly and stay «recording» (resumed at the next start)."""
        self._closing = True
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
        for probe in self._probes.values():
            probe.cancel()
        self._probes.clear()
        await asyncio.gather(*(self._stop_proc(rid) for rid in list(self._procs)), return_exceptions=True)
        tasks = list(self._tasks.values())
        if tasks:  # let them note the part just closed, then cancel what still waits (a retry delay)
            _, pending = await asyncio.wait(tasks, timeout=5)
            for t in pending:
                t.cancel()
            for t in pending:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
        self.save()

    def busy(self) -> bool:
        """Something is waiting or recording: mpvd must not exit for inactivity."""
        series = getattr(self.server, "series", None)   # una regla de «grabar siempre» también espera
        return any(r.status in ACTIVE for r in self.items.values()) or bool(series and series.rules)

    @staticmethod
    def _loop_died(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            log.error("schedule: el bucle del programador murió: %r", task.exception())

    def _poke(self) -> None:
        if self._wake is not None:
            self._wake.set()

    async def _loop(self) -> None:
        assert self._wake is not None
        while True:
            wait = MAX_WAKE
            # one bad recording (or a full disk while saving the list) must not kill the watcher: without this every
            # scheduled recording stopped for ever, none turned into "missed", and nobody was told
            try:
                now = time.time()
                cap = self.load_defaults()["max_recordings"]
                for rec in sorted(self.items.values(), key=lambda r: r.begin):
                    if rec.status != "scheduled" or rec.id in self._tasks:
                        continue
                    if rec.end <= now:
                        if rec.id in self._blocked:
                            self._finish(rec, "missed", t("tope de %d grabaciones a la vez: no hubo hueco") % cap)
                        else:
                            self._finish(rec, "missed", "no se pudo empezar a tiempo")
                    elif (rec.mode != "play" and wants_probe(rec.channel) and rec.begin - now <= PROBE_AHEAD
                          and rec.id not in self._probes):
                        self._probes[rec.id] = asyncio.create_task(probe_subs(rec.channel),
                                                                   name=f"mpvd-probe-{rec.id}")
                        wait = min(wait, max(0.05, rec.begin - now))
                    elif rec.begin <= now:
                        if rec.mode != "play" and self._recording_count() >= cap:
                            # the cap is reached: it waits for a slot (and is «missed» if none frees before its end)
                            if rec.id not in self._blocked:
                                self._blocked.add(rec.id)
                                rec.message = t("esperando hueco: ya hay %d grabaciones a la vez") % cap
                                self._push(rec)
                            wait = min(wait, max(0.05, rec.end - now))
                            continue
                        if rec.id in self._blocked:
                            self._blocked.discard(rec.id)
                            rec.message = ""
                        self._tasks[rec.id] = asyncio.create_task(self._run(rec), name=f"mpvd-rec-{rec.id}")
                    else:
                        wait = min(wait, rec.begin - now)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the watcher survives anything a single recording can throw
                log.exception("schedule: fallo en el bucle del programador")
                wait = min(wait, 5.0)
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), max(0.05, wait))

    # -- recording ----------------------------------------------------------------------------

    def _recording_count(self) -> int:
        """Recordings running now (a «both» slot records too; a «play» one does not)."""
        return sum(1 for rid in self._tasks if rid in self.items and self.items[rid].mode != "play")

    @staticmethod
    def _has_output(rec: Recording) -> bool:
        return any(Path(f).is_file() and Path(f).stat().st_size > 0 for f in rec.files)

    def _out_path(self, rec: Recording) -> Path:
        folder = Path(rec.dir).expanduser() if rec.dir else default_dir()
        folder.mkdir(parents=True, exist_ok=True)
        ext = ".mka" if rec.channel.get("kind") == "radio" else ".mkv"
        when = dt.datetime.fromtimestamp(rec.start).strftime("%Y-%m-%d %H.%M")
        name = safe_name(rec.channel.get("name") or "Canal", 40)
        if rec.title and rec.title != rec.channel.get("name"):
            name += " - " + safe_name(rec.title, 60)
        base = f"{name} - {when}"
        out = folder / (base + ext)
        n = 2
        while out.exists():
            out = folder / f"{base} ({n}){ext}"
            n += 1
        return out

    async def _run(self, rec: Recording) -> None:
        try:
            if rec.mode == "play":
                await self._play(rec)
            elif rec.mode == "both":
                # grabar y ver a la vez: la grabación manda (es la que puede fallar y la que deja un archivo)
                tocar = asyncio.create_task(self._play(rec), name=f"mpvd-play-{rec.id}")
                try:
                    await self._record(rec)
                finally:
                    tocar.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await tocar
            else:
                await self._record(rec)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never kill the scheduler
            log.exception("recording %s failed", rec.id)
            self._finish(rec, "done" if self._has_output(rec) else "failed", str(exc)[:300])
        finally:
            self._tasks.pop(rec.id, None)
            self._procs.pop(rec.id, None)
            self._poke()

    # -- H57 · reproducir en una franja ------------------------------------------------------------------

    async def _player(self, nuevo: bool = True) -> tuple[Any, bool]:
        """El reproductor donde poner esto, y si lo hemos abierto nosotros.

        Lo pidió Ser y es lo correcto: una franja programada **abre su propia ventana y la maximiza**, en vez de
        quedarse con la que estuvieras usando. Si a las 21:00 estás viendo una película, «música de 21:00 a 23:00»
        no te la quita; y cuando el equipo se despierta solo para la franja (H40), lo que aparece se ve de lejos.
        La ventana que abrimos se cierra al acabar la franja, para no ir dejando ventanas vacías por ahí.

        ``nuevo=False`` reutiliza la que haya: es lo que piden los tests, que no pueden abrir ventanas, y la
        salida para quien prefiera lo de antes (``MPVD_SCHEDULE_WINDOW=reuse``)."""
        antes = {x.id for x in self.server.sessions.all() if x.connected}
        if not nuevo and antes:
            return next(x for x in self.server.sessions.all() if x.connected), False
        launcher = Path(self.server.root) / "bin" / ("mpv-uos.ps1" if sys.platform == "win32" else "mpv-uos")
        if not launcher.is_file():
            abiertos = [x for x in self.server.sessions.all() if x.connected]
            if abiertos:
                return abiertos[0], False
            raise RpcError(UNAVAILABLE, t("no hay ningún reproductor abierto y no se encuentra bin/mpv-uos"))
        base = ["pwsh", "-NoProfile", "-File", str(launcher)] if sys.platform == "win32" else [str(launcher)]
        cmd = [*base, *WINDOW_ARGS]
        log.info("schedule: se abre una ventana para la franja (%s)", " ".join(cmd))
        await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL,
                                             stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                                             **spawn_kwargs())
        fin = time.monotonic() + PLAYER_WAIT
        while time.monotonic() < fin:
            await asyncio.sleep(0.5)
            nuevas = [x for x in self.server.sessions.all() if x.connected and x.id not in antes]
            if nuevas:
                return nuevas[0], True
        raise RpcError(UNAVAILABLE, t("el reproductor no ha llegado a abrirse"))

    async def _wait_speakers(self, rec: Recording) -> bool:
        """Solo hay un reproductor: dos franjas de «ponerlo» que se solapan NO se pisan. La que llega después espera
        a que termine la que suena (la más antigua va primero) y empieza entonces, con su hora de fin de siempre.
        False si no le llegó el turno: se acabó su franja, la cancelaron o mpvd se cierra."""
        self._play_queue[rec.id] = rec
        try:
            while True:
                first = min(self._play_queue.values(), key=lambda r: (r.begin, r.created_at))
                if self._speakers is None and first is rec:
                    self._speakers = rec.id
                    return True
                if self._closing or rec.id in self._stopping or rec.end <= time.time():
                    break
                holder = self.items.get(self._speakers or "")
                if holder is not None and rec.message == "":
                    rec.message = t("espera a que termine «%s»") % (holder.title or holder.channel.get("name") or "")
                    self._push(rec)
                await asyncio.sleep(0.5)
        finally:
            self._play_queue.pop(rec.id, None)
        if self._closing:
            return False
        stopped = rec.id in self._stopping
        if rec.mode == "play":      # «both»: la grabación sigue sola, solo se queda sin reproducir
            self._stopping.discard(rec.id)
            if stopped:
                self._finish(rec, "cancelled", "cancelada")
            else:
                self._finish(rec, "missed", t("seguía sonando otra franja hasta el final de esta"))
        return False

    async def _play(self, rec: Recording) -> None:
        if not await self._wait_speakers(rec):
            return
        rec.message = ""
        try:
            await self._play_now(rec)
        finally:
            if self._speakers == rec.id:
                self._speakers = None
            self._poke()

    async def _play_now(self, rec: Recording) -> None:
        """Pone lo programado y lo deja sonando hasta la hora de fin."""
        rec.status = "playing" if rec.mode == "play" else rec.status
        rec.started_at = rec.started_at or time.time()
        self.save()
        self._push(rec)
        # MPVD_SCHEDULE_WINDOW=reuse pone la franja en la ventana que ya esté abierta, como hasta H66
        s, propia = await self._player(nuevo=os.environ.get("MPVD_SCHEDULE_WINDOW", "new") != "reuse")
        url = str(rec.channel.get("url") or "")
        if not url:
            raise RpcError(INVALID_PARAMS, t("no hay nada que reproducir"))
        # J5 · una lista guardada se carga con `loadlist` (`loadfile` intentaría demuxear el .m3u8) y se repite
        # mientras dure la franja: «música de 21:00 a 23:00» con una lista de veinte minutos, si no, se acaba a y
        # veinte. Se guarda el valor que hubiera para devolverlo al terminar.
        lista = is_playlist_file(url)
        loop_before: Any = None
        if lista:
            with contextlib.suppress(Exception):
                loop_before = await s.client.get_property("loop-playlist", timeout=10)
            await s.client.command("loadlist", url, "replace", timeout=20)
            with contextlib.suppress(Exception):
                await s.client.set_property("loop-playlist", "inf", timeout=10)
        else:
            await s.client.command("loadfile", url, "replace", timeout=20)
        await s.client.set_property("pause", False, timeout=10)
        while not self._closing and rec.id not in self._stopping:
            queda = rec.end - time.time()
            if queda <= 0:
                break
            await asyncio.sleep(min(queda, 1.0))
        with contextlib.suppress(Exception):
            # al acabar la franja se para, que es lo que se ha pedido; si además había que suspender o apagar, de
            # eso se encarga `after` como en cualquier grabación
            if lista:
                await s.client.set_property("loop-playlist", loop_before if loop_before is not None else "no",
                                            timeout=10)
            await s.client.command("stop", timeout=10)
        if propia:
            # la ventana la abrimos para esto: se cierra al acabar, que si no se van acumulando vacías
            with contextlib.suppress(Exception):
                await s.client.command("quit", timeout=10)
        if rec.mode == "play":
            self._finish(rec, "done", "")

    async def _record(self, rec: Recording) -> None:
        rec.status = "recording"
        rec.started_at = rec.started_at or time.time()
        self.save()
        self._push(rec)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_dir / f"{rec.id}.log"
        parts = 0
        last_error = ""
        maps: list[str] | None = None
        dropped: list[str] = []
        if wants_probe(rec.channel):
            # The look into the stream normally finished before the start (see PROBE_AHEAD); a recording that is already
            # due waits for it a third of what is left at most: a few seconds of subtitles are not worth the show.
            probe = self._probes.pop(rec.id, None) or asyncio.create_task(probe_subs(rec.channel))
            try:
                maps, dropped = await asyncio.wait_for(probe, max(0.5, min(PROBE_WAIT, (rec.end - time.time()) / 3)))
            except asyncio.TimeoutError:
                pass
        elif rec.channel.get("kind") != "radio":
            maps = DIRECT_MAPS
        notes: list[str] = []
        if dropped:
            notes.append(t("subtítulos %s: no caben en MKV, se graba sin ellos") % ", ".join(dropped))
        while not self._closing and rec.id not in self._stopping:
            remaining = rec.end - time.time()
            if remaining < 1 or parts >= MAX_PARTS:
                break
            out = self._out_path(rec)
            cmd = [*inhibit_prefix(f"grabando «{rec.title}»"), *ffmpeg_args(rec.channel, out, remaining + 60, maps)]
            log.info("recording %s: %s", rec.id, " ".join(cmd[:-1]) + " " + out.name)
            with open(log_path, "ab") as err:
                proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.PIPE,
                                                            stdout=asyncio.subprocess.DEVNULL, stderr=err,
                                                            **spawn_kwargs())
            self._procs[rec.id] = proc
            parts += 1
            # stopped by the wall clock, not by -t: a live HLS starts a few segments back and reads them at once,
            # so the media time runs ahead of the clock (-t alone would end early and leave a tiny second part)
            try:
                await asyncio.wait_for(proc.wait(), max(0.5, rec.end - time.time()))
            except asyncio.TimeoutError:
                await self._stop_proc(rec.id)
            self._procs.pop(rec.id, None)
            if out.is_file() and out.stat().st_size > 0:
                rec.files.append(str(out))
                self.save()
            else:
                out.unlink(missing_ok=True)
                last_error = _tail(log_path) or f"ffmpeg terminó con código {proc.returncode}"
                if maps and _SUBTITLE_FAILURE.search(last_error):
                    # los subtítulos son lo único que puede haber roto el envase: se reintenta ya sin ellos
                    maps = None
                    notes.append(t("no se pudieron guardar los subtítulos: se graba sin ellos"))
                    continue
            if self._closing or rec.id in self._stopping or rec.end - time.time() < 2:
                break
            # the stream ended or dropped before the end: try again into a new part
            rec.message = "reconectando…"
            log.info("recording %s: stream ended early, retrying (%s)", rec.id, last_error[-200:])
            await asyncio.sleep(min(RETRY_DELAY, max(0.0, rec.end - time.time())))
        if self._closing:
            return  # stays «recording»: resumed at the next start (see recover)
        stopped = rec.id in self._stopping
        self._stopping.discard(rec.id)
        if self._has_output(rec):
            notes.insert(0, "detenida antes de tiempo" if stopped else
                         ("en varias partes" if len(rec.files) > 1 else ""))
            self._finish(rec, "done", "; ".join(n for n in notes if n))
        elif stopped:
            self._finish(rec, "cancelled", "cancelada")
        else:
            self._finish(rec, "failed", last_error[-300:] or "no se pudo grabar")

    async def _stop_proc(self, rid: str) -> None:
        proc = self._procs.get(rid)
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(Exception):
            if proc.stdin is not None:
                proc.stdin.write(b"q")
                await proc.stdin.drain()
                proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 8)
            return
        except asyncio.TimeoutError:
            pass
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()

    def _finish(self, rec: Recording, status: str, message: str = "") -> None:
        self._blocked.discard(rec.id)
        probe = self._probes.pop(rec.id, None)
        if probe is not None:
            probe.cancel()
        rec.status = status
        rec.message = message
        rec.ended_at = time.time()
        self.save()
        self._push(rec)
        self._spawn_next(rec)       # H67 · la serie sigue: se materializa la siguiente
        if status in ("done", "failed"):
            name = rec.channel.get("name") or ""
            what = rec.title if rec.title and rec.title != name else name
            body = f"{what} ({name})" if what != name else what
            title = "Grabación terminada" if status == "done" else "La grabación ha fallado"
            asyncio.get_running_loop().create_task(desktop_notify(title, body + (f": {message}" if status == "failed"
                                                                                   and message else "")))
            power = getattr(self.server, "power", None)
            if power is not None and rec.after != "nothing":
                power.arm(rec.after, rec.id)
                asyncio.get_running_loop().create_task(power.on_recording_finished(rec.id))
            self.sync_wake()

    def _push(self, rec: Recording) -> None:
        payload = {"event": "schedule", "item": rec.public()}
        for session in self.server.sessions.all():
            if session.connected:
                session.push_event(NOTIFY, "schedule:" + rec.id, rec.status, payload, final=rec.status in FINAL)

    # -- API ----------------------------------------------------------------------------------

    def add(self, ch: Channel, start: float, stop: float, title: str | None = None, margin_before: float = 0.0,
            margin_after: float = 0.0, programme: dict[str, Any] | None = None, folder: str | None = None,
            now: float | None = None, wake: bool | None = None, after: str | None = None,
            mode: str = "record", repeat: str = "", days: list[int] | None = None, rule: str = "") -> Recording:
        now = time.time() if now is None else now
        start, stop = float(start), float(stop)
        repeat = (repeat or "").strip()
        if repeat not in REPEATS:
            raise RpcError(INVALID_PARAMS, "repeat: daily, weekdays o weekly")
        dias = repeat_days(repeat, days)
        if repeat == "weekly" and not dias:
            raise RpcError(INVALID_PARAMS, "weekly: days 0 (Monday) to 6 (Sunday)")
        if repeat:
            # la primera de la serie es la primera que toque, aunque lo que llegue sea de otro día
            start, stop = next_occurrence(start, stop, repeat, dias, after=now)
        margin_before = max(0.0, min(float(margin_before or 0), 3600.0))
        margin_after = max(0.0, min(float(margin_after or 0), 3600.0))
        if stop <= start:
            raise RpcError(INVALID_PARAMS, "la hora de fin debe ser posterior a la de inicio")
        if stop + margin_after <= now or (programme and stop <= now):  # the margin must not record the next programme
            raise RpcError(INVALID_PARAMS, t("esa hora ya ha pasado"))
        if stop - start > MAX_DURATION:
            raise RpcError(INVALID_PARAMS, t("como mucho 12 horas seguidas"))
        if mode not in ("record", "play", "both"):
            raise RpcError(INVALID_PARAMS, "modo: record, play o both")
        if ch.drm and mode != "play":
            raise RpcError(INVALID_PARAMS, t("este canal está protegido (DRM) y no se puede grabar"))
        for other in self.items.values():  # the same programme twice
            if other.status in ACTIVE and other.channel.get("id") == ch.id and abs(other.start - start) < 1 \
                    and abs(other.stop - stop) < 1 and other.repeat == repeat and other.days == dias:
                return other
        defaults = self.load_defaults()
        wake = defaults["wake"] if wake is None else bool(wake)
        after = defaults["after"] if after is None else after
        if after not in ("nothing", "suspend", "shutdown"):
            raise RpcError(INVALID_PARAMS, "al terminar: nothing, suspend o shutdown")
        rec = Recording(id=uuid.uuid4().hex[:10], channel=channel_snapshot(ch), title=(title or ch.name).strip(),
                        start=start, stop=stop, margin_before=margin_before, margin_after=margin_after,
                        dir=folder or "", origin="epg" if programme else "manual", programme=programme,
                        wake=bool(wake), after=after, mode=mode, repeat=repeat,
                        days=dias if repeat == "weekly" else [], rule=rule)
        rec.series = rec.id
        self.items[rec.id] = rec
        self.save()
        self._poke()
        self.sync_wake()
        return rec

    # -- repetición (H67) ---------------------------------------------------------------------

    def overlapping(self, rec: Recording) -> list[Recording]:
        """Otras franjas que REPRODUCEN a la vez que esta. Grabar varios canales al mismo tiempo no estorba (cada
        grabación es su propio ffmpeg copiando), pero dos reproducciones sí: solo hay unos altavoces."""
        if rec.mode == "record":
            return []
        return [o for o in self.items.values()
                if o.id != rec.id and o.status in ACTIVE and o.mode in ("play", "both")
                and o.begin < rec.end and rec.begin < o.end]

    def notes(self, rec: Recording, now: float | None = None) -> list[str]:
        """Lo que hay que decirle a quien acaba de programar algo, sin impedírselo: que empieza tarde, que el tope de
        grabaciones a la vez la hará esperar, o que otra franja suena a la vez."""
        now = time.time() if now is None else now
        out: list[str] = []
        if rec.mode != "play" and rec.start < now - 5:
            out.append(t("el programa ya ha empezado: se graba desde ahora hasta su fin y falta el principio"))
        if rec.mode != "play":
            cap = self.load_defaults()["max_recordings"]
            juntas = [o for o in self.items.values() if o.id != rec.id and o.status in ACTIVE and o.mode != "play"
                      and o.begin < rec.end and rec.begin < o.end]
            if len(juntas) >= cap:
                out.append(t("a esa hora ya hay %d grabaciones (tope %d): esta esperará hueco o se perderá")
                           % (len(juntas), cap))
        otras = self.overlapping(rec)
        if otras:
            out.append(t("a esa hora ya suena «%s»: esta empezará cuando termine") % (
                otras[0].title or otras[0].channel.get("name") or "",))
        return out

    def set_repeat(self, rid: str, repeat: str | None = None, days: list[int] | None = None) -> Recording:
        """Cambia o quita la repetición de una franja pendiente. Quitarla la deja como una franja de una sola vez;
        la que ya estuviera materializada no se mueve, porque su hora ya está dicha."""
        rec = self.get(rid)
        if rec.status not in ACTIVE:
            raise RpcError(INVALID_PARAMS, t("esa franja ya ha terminado"))
        if repeat is not None:
            if repeat not in REPEATS:
                raise RpcError(INVALID_PARAMS, "repeat: daily, weekdays o weekly")
            rec.repeat = repeat
        dias = repeat_days(rec.repeat, days if days is not None else rec.days)
        if rec.repeat == "weekly" and not dias:
            raise RpcError(INVALID_PARAMS, "weekly: days 0 (Monday) to 6 (Sunday)")
        rec.days = dias if rec.repeat == "weekly" else []
        if rec.repeat and not rec.series:
            rec.series = rec.id
        self.save()
        self._push(rec)
        return rec

    def _spawn_next(self, rec: Recording) -> Recording | None:
        """La siguiente de la serie. Se llama cuando una termina, se pierde o se cancela: así la repetición sigue
        de forma indefinida —hasta que alguien la quite— y en la lista solo hay una pendiente por serie."""
        if not rec.repeat or self._closing:
            return None
        serie = rec.series or rec.id
        if any(o.series == serie and o.status in ACTIVE for o in self.items.values()):
            return None                       # ya hay una esperando: no se duplica
        start, stop = next_occurrence(rec.start, rec.stop, rec.repeat, rec.days, after=time.time())
        if stop <= time.time():
            return None
        nueva = Recording(id=uuid.uuid4().hex[:10], channel=dict(rec.channel), title=rec.title, start=start,
                          stop=stop, margin_before=rec.margin_before, margin_after=rec.margin_after,
                          dir=rec.dir, origin=rec.origin, programme=None, wake=rec.wake, after=rec.after,
                          mode=rec.mode, repeat=rec.repeat, days=list(rec.days), series=serie)
        self.items[nueva.id] = nueva
        self.save()
        self._poke()
        self.sync_wake()
        self._push(nueva)
        log.info("schedule: serie %s · siguiente %s %s", serie, nueva.id, describe(start, stop))
        return nueva

    def sync_wake(self) -> None:
        """H40/F1: el despertador se pone para la PRIMERA grabación pendiente que lo pida. Si el equipo no puede
        (hace falta una regla de sudo, ver mpvd/power.py), no se pierde la grabación: se anota el motivo y se sigue."""
        soonest: Recording | None = None
        for rec in self.items.values():
            if rec.wake and rec.status == "scheduled" and (soonest is None or rec.begin < soonest.begin):
                soonest = rec
        if soonest is None:
            return
        rec = soonest
        power = getattr(self.server, "power", None)
        if power is None:
            return
        at = rec.begin - WAKE_MARGIN

        async def body() -> None:
            try:
                await power.schedule_wake(at)
            except RpcError as exc:
                rec.message = f"sin despertador: {exc.message}"
                self.save()
                self._push(rec)

        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop().create_task(body())

    def get(self, rid: str) -> Recording:
        rec = self.items.get(rid)
        if rec is None:
            raise RpcError(NOT_FOUND, t("no existe la grabación %s") % (rid,))
        return rec

    async def cancel(self, rid: str) -> Recording:
        """Cancela ESTA franja. Si es de una serie, la serie sigue: `_finish` deja puesta la siguiente. Para
        acabar con la serie entera está `remove` (o quitarle la repetición con `set_repeat`)."""
        rec = self.get(rid)
        if rec.status == "scheduled":
            task = self._tasks.get(rid)
            if task is None:
                self._finish(rec, "cancelled", "cancelada")
                return rec
        if rec.status in ("scheduled", "recording"):
            self._stopping.add(rid)
            await self._stop_proc(rid)
            task = self._tasks.get(rid)
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(asyncio.shield(task), 20)
        return rec

    async def remove(self, rid: str) -> bool:
        """Quita la franja de la lista (los archivos se quedan). Si es de una serie, SE ACABA LA SERIE: esto es
        «ya no quiero esto más», al contrario que `cancel`, que es «hoy no»."""
        rec = self.get(rid)
        serie = rec.series or rec.id
        repetia = bool(rec.repeat)
        if repetia:
            rec.repeat = ""         # antes de cancelar, para que `_finish` no materialice la siguiente
            rec.days = []
        if rec.status in ACTIVE:
            await self.cancel(rid)
        self.items.pop(rid, None)
        if repetia:
            for other in list(self.items.values()):
                if other.series == serie:
                    if other.status in ACTIVE:
                        other.repeat, other.days = "", []
                        self._finish(other, "cancelled", "se quitó la repetición")
                    else:
                        other.repeat, other.days = "", []
        self.save()
        return True

    def covers(self, channel_id: str, start: float, stop: float) -> bool:
        """A pending/running recording of this channel spans (most of) this programme."""
        for rec in self.items.values():
            if rec.status in ACTIVE and rec.channel.get("id") == channel_id and rec.begin <= start + 120 \
                    and rec.end >= stop - 120:
                return True
        return False

    def listing(self) -> list[dict[str, Any]]:
        active = sorted((r for r in self.items.values() if r.status in ACTIVE),
                        key=lambda r: (r.status != "recording", r.begin))
        done = sorted((r for r in self.items.values() if r.status not in ACTIVE),
                      key=lambda r: -(r.ended_at or r.stop))
        return [r.public() | {"label": describe(r.start, r.stop)} for r in active + done]


def _tail(path: Path, limit: int = 400) -> str:
    try:
        text = path.read_bytes()[-4000:].decode("utf-8", "replace").strip()
    except OSError:
        return ""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return (lines[-1] if lines else "")[:limit]


def register(server: MpvdServer, service: ScheduleService) -> None:
    d = server.dispatcher

    async def resolve(channel: str) -> Channel:
        await service.iptv.ensure_loaded()
        return service.iptv.get(channel)

    @d.method("iptv.schedule.add")
    async def add(ctx: RpcContext, channel: str | None = None, start: float = 0.0, stop: float = 0.0,
                  title: str | None = None, margin_before: float = 0.0, margin_after: float = 0.0,
                  programme: dict[str, Any] | None = None, dir: str | None = None, wake: bool | None = None,
                  after: str | None = None, mode: str = "record", media: str | None = None,
                  repeat: str = "", days: list[int] | None = None) -> dict[str, Any]:  # noqa: A002
        """Schedule a recording of a channel (epoch seconds; optional margins in seconds and folder).

        Sin ``wake``/``after``, se usan los de `iptv.schedule.defaults`.
        ``wake``: poner el despertador del equipo 5 min antes (solo despierta de la suspensión; si hace falta una regla
        de sudo, la grabación se programa igual y se dice por qué no hay despertador). ``after``: nothing | suspend |
        shutdown al terminar, con los tres seguros y el aviso cancelable de mpvd/power.py."""
        # H57 · `media` es una canción, una carpeta o una lista de este equipo (o una dirección): se envuelve como
        # un canal de pega para reutilizar todo lo que ya sabe el programador (franja, despertador, apagado).
        if media:
            if mode == "record":
                mode = "play"
            ch = media_channel(str(media), title)
        elif channel:
            ch = await resolve(channel)
        else:
            raise RpcError(INVALID_PARAMS, t("hace falta un canal o algo que reproducir"))
        rec = service.add(ch, start, stop, title, margin_before, margin_after, programme, dir, wake=wake,
                          after=after, mode=mode, repeat=repeat, days=days)
        out = rec.public() | {"label": describe(rec.start, rec.stop)}
        # H67 · avisar, no impedir: lo que no cabe se dice (principio perdido, tope de grabaciones, otra franja sonando)
        notas = service.notes(rec)
        if notas:
            out["warning"] = " · ".join(notas)
        return out

    @d.method("iptv.schedule.defaults")
    async def defaults(ctx: RpcContext, wake: bool | None = None, after: str | None = None,
                       max_recordings: int | None = None) -> dict[str, Any]:
        """Lo que se aplica a las grabaciones nuevas: ``wake`` (despertar el equipo 5 min antes) y ``after``
        (nothing | suspend | shutdown). Sin argumentos, solo lo consulta; incluye lo que puede hacer el equipo.
        ``max_recordings``: grabaciones a la vez (1-16, 2 por defecto). Al llegar al tope la siguiente espera un hueco
        y, si no lo hay antes de su fin, queda «perdida» con el motivo."""
        cur = (service.set_defaults(wake, after, max_recordings)
               if (wake is not None or after is not None or max_recordings is not None) else service.load_defaults())
        power = getattr(service.server, "power", None)
        return {**cur, "power": power.capabilities() if power is not None else {}}

    @d.method("iptv.schedule.list")
    async def listing(ctx: RpcContext) -> dict[str, Any]:
        """Scheduled, running and finished recordings (pending first) and the default folder."""
        return {"items": service.listing(), "dir": str(default_dir())}

    @d.method("iptv.schedule.cancel")
    async def cancel(ctx: RpcContext, id: str) -> dict[str, Any]:  # noqa: A002
        """Cancel a pending recording or stop a running one (what was recorded is kept)."""
        return (await service.cancel(id)).public()

    @d.method("iptv.schedule.remove")
    async def remove(ctx: RpcContext, id: str) -> dict[str, Any]:  # noqa: A002
        """Forget a recording from the list (the files stay on disk); a running one is stopped first."""
        return {"removed": await service.remove(id)}

    @d.method("iptv.schedule.repeat")
    async def repeat_(ctx: RpcContext, id: str, repeat: str | None = None,  # noqa: A002
                      days: list[int] | None = None) -> dict[str, Any]:
        """Cambia o quita la repetición de una franja pendiente (``repeat``: "" | daily | weekdays | weekly;
        ``days`` para weekly, 0 = lunes … 6 = domingo). Con ``repeat`` vacío se queda en una sola vez."""
        return service.set_repeat(id, repeat, days).public()

    @d.method("iptv.schedule.parse")
    async def parse(ctx: RpcContext, text: str, now: float | None = None) -> dict[str, Any]:
        """Preview of a manual time entry («21:30 22:15», «21:30 90», «mañana 9:00 1h», «ahora 30»).

        H67 · delante puede ir la repetición, en los tres idiomas: «cada día 7:00 30», «de lunes a viernes 21:30
        90», «l-v 21:30 90», «martes y jueves 20:00 22:00», «los sábados 10:00 1h», «fines de semana 10:00 2h».
        Devuelve ``repeat`` y ``days`` para pasárselos a ``iptv.schedule.add``."""
        return parse_when(text, now)
