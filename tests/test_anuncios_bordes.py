"""Cortes de publicidad, casos borde: clips sin silencios, de 20 s y con un solo negro al principio. Los clips se
generan en ``tmp`` con ffmpeg (sin red); lo que no debe pasar es que se invente un corte o que se coma el arranque."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from mpvd.iptv import adcut

pytestmark = pytest.mark.skipif(subprocess.run(["which", "ffmpeg"], capture_output=True).returncode != 0,
                                reason="ffmpeg no está en el PATH")


def ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True, timeout=120)


def trozos(tmp: Path, spec: list[tuple[str, str, str, int]], nombre: str = "grab.mkv") -> Path:
    """Une trozos (nombre, vídeo lavfi, audio lavfi, segundos) en un mkv con ``-c copy``."""
    partes = []
    for name, v, a, d in spec:
        out = tmp / f"{name}.mkv"
        ff("-f", "lavfi", "-i", f"{v}size=160x90:rate=10", "-f", "lavfi", "-i", f"{a}r=44100:d={d}", "-t", str(d),
           "-c:v", "libx264", "-g", "5", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(out))
        partes.append(out)
    lst = tmp / "l.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in partes), encoding="utf-8")
    final = tmp / nombre
    ff("-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(final))
    return final


PROG = "testsrc2="
NEGRO = "color=c=black:"
ANUN = "mandelbrot="
TONO = "sine=f=440:"
MUDO = "anullsrc="


def test_clip_sin_silencios_no_inventa_cortes(tmp_path: Path):
    """Imagen que cambia de escena a menudo y un tono continuo: ni silencios ni negros, así que cero cortes."""
    clip = trozos(tmp_path, [("a", PROG, TONO, 10), ("b", ANUN, TONO, 10), ("c", PROG, TONO, 10)])
    rep = asyncio.run(adcut.analyse(str(clip), min_block=3.0))
    assert rep["cuts"] == 0 and rep["blocks"] == [] and rep["removed_seconds"] == 0
    assert [c["title"] for c in rep["chapters"]] == ["Programa"]
    (a, b), = rep["keep"]
    assert a == 0 and abs(b - rep["duration"]) < 0.01
    assert Path(rep["edl"]).read_text(encoding="utf-8").count(",") == 2        # un solo tramo: todo el vídeo


def test_negro_sin_silencio_ni_silencio_sin_cambio_no_son_cortes(tmp_path: Path):
    """Una escena oscura con sonido (película) y un silencio con la misma imagen no cortan nada."""
    oscuro = trozos(tmp_path, [("a", PROG, TONO, 8), ("n", NEGRO, TONO, 4), ("c", PROG, TONO, 8)], "oscuro.mkv")
    assert asyncio.run(adcut.analyse(str(oscuro), min_block=1.0, write=False))["cuts"] == 0
    mudo = trozos(tmp_path, [("a", PROG, TONO, 8), ("m", PROG, MUDO, 4), ("c", PROG, TONO, 8)], "mudo.mkv")
    assert asyncio.run(adcut.analyse(str(mudo), min_block=1.0, write=False))["blocks"] == []


def test_clip_de_20_segundos_con_los_umbrales_de_siempre_no_corta_y_con_uno_bajo_si(tmp_path: Path):
    clip = trozos(tmp_path, [("p1", PROG, TONO, 6), ("n1", NEGRO, MUDO, 1), ("an", ANUN, "sine=f=1000:", 5),
                             ("n2", NEGRO, MUDO, 1), ("p2", PROG, TONO, 7)])
    por_defecto = asyncio.run(adcut.analyse(str(clip), write=False))         # MIN_BLOCK = 45 s: 5 s no es una tanda
    assert abs(por_defecto["duration"] - 20) < 0.6 and por_defecto["blocks"] == []
    assert por_defecto["keep"] == [[0.0, por_defecto["duration"]]]
    bajo = asyncio.run(adcut.analyse(str(clip), min_block=3.0, write=False))
    (a, b), = bajo["blocks"]
    assert 6 <= a <= 7.6 and 12 <= b <= 13.6 and bajo["removed_seconds"] == round(b - a, 3)


def test_un_solo_negro_al_principio_no_corta_el_arranque(tmp_path: Path):
    clip = trozos(tmp_path, [("n", NEGRO, MUDO, 2), ("p", PROG, TONO, 18)])
    rep = asyncio.run(adcut.analyse(str(clip), min_block=1.0))
    assert rep["blocks"] == [] and rep["removed_seconds"] == 0       # un corte solo no hace una tanda
    (a, b), = rep["keep"]
    assert a == 0 and abs(b - rep["duration"]) < 0.01                # se conserva el arranque entero
    edl = Path(rep["edl"]).read_text(encoding="utf-8").splitlines()
    assert len(edl) == 2 and edl[1].endswith(",0.000," + f"{rep['duration']:.3f}")


def test_negro_al_principio_y_otro_al_final_no_se_toman_por_una_tanda_si_no_dura_lo_bastante():
    # sobre las señales ya medidas: dos cortes muy separados (más de CHAIN_GAP) no forman cadena
    assert adcut.ad_blocks([1.0, 1190.0], min_block=1.0) == []
    assert adcut.keep_segments([], 20.0) == [(0.0, 20.0)]
    assert adcut.keep_segments([(0.0, 5.0)], 20.0) == [(5.0, 20.0)]
    assert adcut.keep_segments([(0.0, 20.0)], 20.0) == []


def test_archivo_inexistente_o_vacio_da_un_error_limpio(tmp_path: Path):
    from mpvd.rpc import RpcError

    with pytest.raises(RpcError):
        asyncio.run(adcut.analyse(str(tmp_path / "no-existe.mkv")))
    vacio = tmp_path / "vacio.mkv"
    vacio.write_bytes(b"")
    with pytest.raises(RpcError):
        asyncio.run(adcut.analyse(str(vacio)))
