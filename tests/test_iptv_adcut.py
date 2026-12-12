"""Quitar anuncios sin IA y sin recodificar: un clip sintético (programa · negro+silencio · «anuncio» · negro+silencio ·
programa) → los dos límites, los capítulos, el EDL de mpv y una copia -c copy que conserva la duración esperada ±1 s."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from mpvd.asr.audio import probe_duration
from mpvd.iptv import adcut

pytestmark = pytest.mark.skipif(subprocess.run(["which", "ffmpeg"], capture_output=True).returncode != 0,
                                reason="ffmpeg no está en el PATH")


def ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True, timeout=120)


@pytest.fixture
def clip(tmp_path: Path) -> Path:
    """programa 8 s · negro mudo 1 s · «anuncio» 6 s (otra imagen, tono) · negro mudo 1 s · programa 8 s = 24 s."""
    parts = []
    spec = [("prog1", "testsrc2", "sine=f=330:", 8), ("neg1", "color=c=black:", "anullsrc=", 1),
            ("anun", "mandelbrot=", "sine=f=1000:", 6), ("neg2", "color=c=black:", "anullsrc=", 1),
            ("prog2", "testsrc2", "sine=f=440:", 8)]
    for name, v, a, d in spec:
        out = tmp_path / f"{name}.mkv"
        ff("-f", "lavfi", "-i", f"{v}{'=' if v == 'testsrc2' else ''}size=160x90:rate=10", "-f", "lavfi", "-i",
           f"{a}r=44100:d={d}", "-t", str(d),
           "-c:v", "libx264", "-g", "5", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(out))
        parts.append(out)
    lst = tmp_path / "l.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in parts), encoding="utf-8")
    final = tmp_path / "grabacion.mkv"
    ff("-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(final))
    return final


def test_detecta_los_dos_limites_y_genera_capitulos_y_edl(clip: Path):
    rep = asyncio.run(adcut.analyse(str(clip), min_block=3.0))
    assert rep["cuts"] == 2
    (a, b), = rep["blocks"]
    assert abs(a - 8.5) < 0.8 and abs(b - 15.5) < 0.8          # el centro de cada negro con silencio
    assert [c["title"] for c in rep["chapters"]] == ["Programa", "Anuncios", "Programa"]
    assert rep["removed_minutes"] == round((b - a) / 60, 1) and "1 tandas" in rep["summary"]
    edl = Path(rep["edl"]).read_text(encoding="utf-8")
    assert edl.startswith("# mpv EDL v0\n") and edl.count(",") == 4 and str(clip) in edl   # dos tramos, ruta entera
    assert Path(rep["sidecar"]).name == "grabacion.anuncios.json"


def test_sin_negros_no_hay_cortes_y_el_umbral_descarta_lo_corto(clip: Path):
    assert asyncio.run(adcut.analyse(str(clip), min_block=30.0, write=False))["blocks"] == []     # 7 s < 30 s
    assert adcut.ad_blocks([10.0], 1.0) == [] and adcut.ad_blocks([10.0, 400.0], 1.0, gap=150.0) == []


def test_copia_sin_anuncios_con_c_copy_conserva_la_duracion(clip: Path, tmp_path: Path):
    rep = asyncio.run(adcut.analyse(str(clip), min_block=3.0, write=False))
    out = asyncio.run(adcut.remux(str(clip), [tuple(k) for k in rep["keep"]], str(tmp_path / "sin.mkv")))
    esperada = rep["duration"] - rep["removed_seconds"]
    assert abs(out["duration"] - esperada) <= 1.5, (out, esperada)     # ±1 s del brief, más un GOP de 0,5 s
    assert (tmp_path / "sin.mkv").is_file() and not list(tmp_path.glob("*.parte*"))
    assert "fotograma clave" in out["note"]
