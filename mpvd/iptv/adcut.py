"""Quitar anuncios de una grabación, sin IA y sin recodificar (después de grabar; en directo no se puede).

En directo no hay de dónde sacar la marca: los flujos de TDTChannels son HLS/TS sin SCTE-35 (nadie avisa de dónde
empieza un bloque de publicidad), así que cortar «en vivo» sería adivinar sin poder volver atrás. Con la grabación
ya hecha sí se puede mirar el archivo entero:

* ``blackdetect`` (fotogramas negros), ``silencedetect`` (silencios) y los cambios de escena de ``select`` salen de
  UNA pasada de ffmpeg, con prioridad baja.
* Un **corte** es un instante donde hay negro Y silencio a la vez, o un silencio pegado a un cambio de escena:
  entre un programa y los anuncios, y entre anuncio y anuncio, la emisión suele cerrar a negro con el audio mudo.
* Un **bloque de anuncios** es una cadena de cortes seguidos (entre dos y 150 s) que dura lo bastante para ser
  publicidad y no una escena oscura de la película: ``MIN_BLOCK`` a ``MAX_BLOCK``.

Es una heurística: acierta mucho con emisoras que cierran a negro y falla con las que no (falsos negativos) o con
una película de escenas oscuras y mudas (falsos positivos). Por eso lo predeterminado NO destruye nada: escribe junto
al vídeo la lista de cortes y capítulos (``<nombre>.anuncios.json``) y un EDL de mpv (``<nombre>.sin-anuncios.edl``)
que reproduce solo el programa. La copia sin anuncios es opcional y es un remux por tramos con ``-c copy``: no
recodifica, pero cada tramo empieza en el fotograma clave anterior, así que se pierde la precisión al fotograma.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mpvd.asr.audio import ffmpeg_path, probe_duration
from mpvd.i18n import t
from mpvd.priority import background
from mpvd.proc import spawn_kwargs
from mpvd.rpc import INVALID_PARAMS, NOT_FOUND, UNAVAILABLE, RpcError

if TYPE_CHECKING:
    from mpvd.server import MpvdServer, RpcContext

log = logging.getLogger("mpvd.iptv.adcut")

BLACK_MIN = 0.12        # s de negro para contar
BLACK_PIX = 0.10        # umbral de «negro» de blackdetect (0 = negro puro)
SILENCE_DB = -45        # dB por debajo de los cuales es silencio
SILENCE_MIN = 0.12      # s de silencio para contar
SCENE = 0.45            # puntuación de cambio de escena de select()
NEAR = 0.6              # s: dos señales a esta distancia son la misma
CHAIN_GAP = 150.0       # s máximos entre dos cortes de una misma tanda
MIN_BLOCK = 45.0        # s: menos que esto no es una tanda de anuncios
MAX_BLOCK = 900.0       # s: más que esto es otra cosa (15 min)
MIN_KEEP = 1.0          # s: un trozo de programa más corto se funde con el anuncio

_BLACK = re.compile(r"black_start:(?P<s>[\d.]+)\s+black_end:(?P<e>[\d.]+)")
_SIL_START = re.compile(r"silence_start:\s*(?P<s>-?[\d.]+)")
_SIL_END = re.compile(r"silence_end:\s*(?P<e>-?[\d.]+)")


def parse_signals(stderr: str) -> dict[str, list[Any]]:
    """Lo que ffmpeg cuenta en la salida de error: negros, silencios y cambios de escena (en segundos)."""
    black = [(float(m["s"]), float(m["e"])) for m in _BLACK.finditer(stderr)]
    silence: list[tuple[float, float]] = []
    start: float | None = None
    for line in stderr.splitlines():
        if (m := _SIL_START.search(line)):
            start = max(0.0, float(m["s"]))
        elif (m := _SIL_END.search(line)) and start is not None:
            silence.append((start, float(m["e"])))
            start = None
    # metadata=print escribe «frame:N pts:P pts_time:T» y, en la línea siguiente, lavfi.scene_score=S
    scenes = [float(m["t"]) for m in
              re.finditer(r"frame:\d+\s+pts:\S+\s+pts_time:(?P<t>[\d.]+)\s*\n[^\n]*lavfi\.scene_score", stderr)]
    return {"black": black, "silence": silence, "scenes": scenes}


def _overlap(a: tuple[float, float], b: tuple[float, float], slack: float = NEAR) -> bool:
    return a[0] - slack <= b[1] and b[0] - slack <= a[1]


def cut_points(sig: dict[str, list[Any]]) -> list[float]:
    """Los instantes de corte: negro con silencio, o silencio junto a un cambio de escena."""
    points: list[float] = []
    for blk in sig["black"]:
        for sil in sig["silence"]:
            if _overlap(blk, sil):
                lo, hi = max(blk[0], sil[0]), min(blk[1], sil[1])
                points.append((lo + hi) / 2 if hi >= lo else (blk[0] + blk[1]) / 2)
                break
    for sil in sig["silence"]:
        for sc in sig["scenes"]:
            if sil[0] - NEAR <= sc <= sil[1] + NEAR:
                points.append(max(sil[0], min(sc, sil[1])))
                break
    points.sort()
    out: list[float] = []
    for p in points:                       # dos señales casi en el mismo sitio son un solo corte
        if not out or p - out[-1] > NEAR:
            out.append(p)
    return out


def ad_blocks(points: list[float], min_block: float = MIN_BLOCK, max_block: float = MAX_BLOCK,
              gap: float = CHAIN_GAP) -> list[tuple[float, float]]:
    """Las tandas: cadenas de cortes a menos de ``gap`` segundos cuyo tramo total parece publicidad."""
    blocks: list[tuple[float, float]] = []
    chain: list[float] = []

    def close() -> None:
        if len(chain) >= 2 and min_block <= chain[-1] - chain[0] <= max_block:
            blocks.append((chain[0], chain[-1]))

    for p in points:
        if chain and p - chain[-1] > gap:
            close()
            chain = []
        chain.append(p)
    close()
    return blocks


def keep_segments(blocks: list[tuple[float, float]], duration: float) -> list[tuple[float, float]]:
    """El programa: todo menos las tandas, sin migas de menos de ``MIN_KEEP`` segundos."""
    out: list[tuple[float, float]] = []
    pos = 0.0
    for a, b in blocks:
        if a - pos >= MIN_KEEP:
            out.append((pos, a))
        pos = max(pos, b)
    if duration - pos >= MIN_KEEP:
        out.append((pos, duration))
    return out


def chapters(blocks: list[tuple[float, float]], duration: float) -> list[dict[str, Any]]:
    """Capítulos de la grabación entera: «Programa» y «Anuncios» alternados."""
    out: list[dict[str, Any]] = []
    pos = 0.0
    for a, b in blocks:
        if a - pos >= MIN_KEEP:
            out.append({"time": round(pos, 3), "title": t("Programa")})
        out.append({"time": round(a, 3), "title": t("Anuncios")})
        pos = b
    if duration - pos >= MIN_KEEP:
        out.append({"time": round(pos, 3), "title": t("Programa")})
    return out


def edl_text(path: str, keep: list[tuple[float, float]]) -> str:
    """EDL de mpv: reproduce solo los tramos que se quedan, como un único archivo (ver edl-mpv.rst)."""
    quoted = f"%{len(path.encode('utf-8'))}%{path}"       # la ruta puede llevar comas, «;» o «!»
    return "# mpv EDL v0\n" + "".join(f"{quoted},{a:.3f},{b - a:.3f}\n" for a, b in keep)


def _cmd(path: str) -> list[str]:
    vf = (f"blackdetect=d={BLACK_MIN}:pix_th={BLACK_PIX},select='gt(scene,{SCENE})',"
          "metadata=mode=print")
    return [ffmpeg_path(), "-hide_banner", "-nostats", "-nostdin", "-i", path, "-vf", vf,
            "-af", f"silencedetect=noise={SILENCE_DB}dB:d={SILENCE_MIN}", "-f", "null", "-"]


async def analyse(path: str, min_block: float = MIN_BLOCK, max_block: float = MAX_BLOCK,
                  write: bool = True) -> dict[str, Any]:
    """Una pasada de ffmpeg por el archivo y el informe: cortes, tandas, capítulos y minutos que se quitarían."""
    src = Path(path)
    if not src.is_file():
        raise RpcError(NOT_FOUND, t("no existe el archivo %s") % (path,))
    duration = await asyncio.to_thread(probe_duration, str(src))
    if not duration:
        raise RpcError(UNAVAILABLE, t("no se pudo leer la duración del archivo"))
    proc = await asyncio.create_subprocess_exec(*_cmd(str(src)), stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.PIPE,
                                                **background(), **spawn_kwargs())
    try:
        _, err = await proc.communicate()
    except asyncio.CancelledError:
        proc.kill()
        await proc.wait()
        raise
    text = err.decode("utf-8", "replace")
    if proc.returncode != 0:
        raise RpcError(UNAVAILABLE, t("ffmpeg no pudo analizar el archivo: %s") % (text.strip().splitlines() or [""])[-1],)
    sig = parse_signals(text)
    points = cut_points(sig)
    blocks = ad_blocks(points, min_block, max_block)
    keep = keep_segments(blocks, duration)
    removed = sum(b - a for a, b in blocks)
    report = {"file": str(src), "duration": duration, "cuts": len(points), "blocks": [list(b) for b in blocks],
              "keep": [list(k) for k in keep], "chapters": chapters(blocks, duration),
              "removed_seconds": round(removed, 3), "removed_minutes": round(removed / 60, 1),
              "summary": t("%d tandas de anuncios · %.1f min que se quitarían") % (len(blocks), removed / 60),
              "signals": {k: len(v) for k, v in sig.items()}}
    if write:
        base = src.with_suffix("")
        sidecar = base.with_name(base.name + ".anuncios.json")
        sidecar.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        edl = base.with_name(base.name + ".sin-anuncios.edl")
        edl.write_text(edl_text(str(src.resolve()), keep) if keep else "# mpv EDL v0\n", encoding="utf-8")
        report["sidecar"], report["edl"] = str(sidecar), str(edl)
    return report


async def remux(path: str, keep: list[tuple[float, float]], out: str | None = None) -> dict[str, Any]:
    """Copia sin anuncios: un tramo por cada trozo de programa y todos pegados, ``-c copy`` (nada se recodifica).

    ``-ss`` va antes de ``-i``: cada tramo arranca en el fotograma clave anterior, así que se pierde la precisión
    al fotograma (y la copia puede salir algo más larga que la suma de los tramos)."""
    src = Path(path)
    if not src.is_file():
        raise RpcError(NOT_FOUND, t("no existe el archivo %s") % (path,))
    if not keep:
        raise RpcError(INVALID_PARAMS, t("no hay nada que conservar"))
    dest = Path(out) if out else src.with_name(src.stem + " (sin anuncios)" + src.suffix)
    if dest.resolve() == src.resolve():
        raise RpcError(INVALID_PARAMS, t("la copia no puede ser el propio archivo"))
    ffmpeg = ffmpeg_path()
    with tempfile.TemporaryDirectory(prefix="adcut-", dir=str(dest.parent)) as tmp:
        parts: list[Path] = []
        for i, (a, b) in enumerate(keep):
            part = Path(tmp) / f"p{i:03d}{src.suffix}"
            await _run([ffmpeg, "-hide_banner", "-nostdin", "-y", "-ss", f"{a:.3f}", "-i", str(src), "-t",
                        f"{b - a:.3f}", "-map", "0", "-c", "copy", "-avoid_negative_ts", "make_zero", str(part)])
            parts.append(part)
        lst = Path(tmp) / "lista.txt"
        lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
        tmp_out = dest.with_name(dest.stem + ".parte" + dest.suffix)
        await _run([ffmpeg, "-hide_banner", "-nostdin", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                    "-map", "0", "-c", "copy", str(tmp_out)])
        os.replace(tmp_out, dest)
    dur = await asyncio.to_thread(probe_duration, str(dest))
    return {"file": str(dest), "duration": dur, "parts": len(keep),
            "note": t("sin recodificar: los cortes caen en el fotograma clave anterior, no al fotograma")}


async def _run(cmd: list[str]) -> None:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.PIPE, **background(), **spawn_kwargs())
    _, err = await proc.communicate()
    if proc.returncode != 0:
        tail = err.decode("utf-8", "replace").strip().splitlines()
        raise RpcError(UNAVAILABLE, t("ffmpeg falló: %s") % (tail[-1] if tail else proc.returncode,))


def register(server: MpvdServer) -> None:
    d = server.dispatcher

    @d.method("iptv.adcut.detect")
    async def detect(ctx: RpcContext, file: str, min_block: float = MIN_BLOCK, max_block: float = MAX_BLOCK,
                     write: bool = True) -> dict[str, Any]:
        """Busca las tandas de anuncios de una grabación (negro + silencio + cambio de escena) y escribe junto al
        archivo la lista de cortes y un EDL «sin anuncios». No toca el vídeo."""
        if float(min_block) <= 0 or float(max_block) < float(min_block):
            raise RpcError(INVALID_PARAMS, "min_block > 0 y max_block >= min_block")
        return await analyse(file, float(min_block), float(max_block), bool(write))

    @d.method("iptv.adcut.save")
    async def save(ctx: RpcContext, file: str, keep: list[list[float]] | None = None,
                   out: str | None = None) -> dict[str, Any]:
        """«Guardar copia sin anuncios»: remux por tramos con ``-c copy``. Sin ``keep``, analiza primero."""
        segs = [(float(a), float(b)) for a, b in keep] if keep else [tuple(k) for k in (await analyse(file))["keep"]]
        return await remux(file, segs, out)  # type: ignore[arg-type]
