"""0.1.22 · la política del bot también sin ficha (pegar un enlace y descargar) y los topes por la fuente.

- «Solo audio» de un enlace sin ficha: la pista exacta que diría la ficha (música → mejor Opus, voz → el más bajo) y,
  sin Opus en el origen, Opus 64k (mono para voz) sin pasar de la fuente.
- Los perfiles «Audio · MP3 320» no piden más kbps que la mejor pista de audio del origen.
- ``transcode.args_conversion`` no pide nunca más kbps que la fuente (un MP3 320 desde un AAC de 64k sale a 64k).
"""

from __future__ import annotations

import asyncio
import subprocess
from types import SimpleNamespace

from mpvd.ytdl import transcode
from mpvd.ytdl.presets import spec_from_preset
from mpvd.ytdl.service import YtdlService
from tests.test_ytdl_policy import MUSICA, URL, VOZ


def resolver(info, preset, **options):
    spec = spec_from_preset(preset, URL, options or None)

    async def raw_info(url, flat=False, cached_only=False, **_):
        return {"_type": "video", "id": "x"} if flat else info

    asyncio.run(YtdlService.resolve_policy(SimpleNamespace(raw_info=raw_info), spec))
    return spec


def test_solo_audio_sin_ficha_baja_la_pista_de_la_politica():
    assert resolver(VOZ, "audio_opus_origen").audio_id == "250"            # voz: el Opus más bajo
    assert resolver(MUSICA, "audio_opus_origen").audio_id == "251"         # música: el mejor
    spec = resolver(MUSICA, "audio_opus_origen", playlist=True)            # un enlace suelto que llega como «lista»
    assert spec.audio_id == "251" and not spec.convertir


def test_solo_audio_sin_opus_se_convierte_a_opus_64_mono():
    sin_opus = {**VOZ, "formats": [f for f in VOZ["formats"] if f.get("acodec") != "opus"]}
    spec = resolver(sin_opus, "audio_opus_origen")
    assert (spec.audio_id, spec.acod_destino, spec.audio_bitrate, spec.audio_canales) == ("140", "opus", 64, "mono")


def test_archivar_lleva_el_audio_de_la_regla_musica_voz():
    spec = resolver(MUSICA, "video_720")
    assert (spec.video_id, spec.audio_id, spec.container) == ("247", "251", "mkv")


def test_mp3_320_no_pasa_del_mejor_audio_del_origen():
    assert resolver(VOZ, "audio_mp3_320").audio_bitrate == 129            # el mejor audio del origen: AAC 129k
    assert resolver(VOZ, "audio_mp3_128").audio_bitrate == 128


def test_una_lista_se_queda_con_la_expresion_de_yt_dlp():
    spec = spec_from_preset("audio_opus_origen", URL, {"playlist": True})

    async def raw_info(url, flat=False, cached_only=False, **_):
        return {"_type": "playlist", "entries": [{}, {}]} if flat else VOZ

    asyncio.run(YtdlService.resolve_policy(SimpleNamespace(raw_info=raw_info), spec))
    assert spec.audio_id is None


def test_args_conversion_no_pide_mas_kbps_que_la_fuente(tmp_path):
    src = tmp_path / "voz.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-c:a", "aac", "-b:a", "64k", str(src)], check=True)
    cmds, ext = transcode.args_conversion(src, tmp_path / "out", acodec="mp3", audio_kbps=320)
    kbps = int(cmds[0][cmds[0].index("-b:a") + 1].rstrip("k"))
    assert ext == "mp3" and 40 <= kbps <= 70, kbps
    cmds, _ = transcode.args_conversion(src, tmp_path / "out", acodec="opus", audio_kbps=32)
    assert cmds[0][cmds[0].index("-b:a") + 1] == "32k"                  # por debajo de la fuente, lo pedido


def test_la_ficha_de_convertir_dice_el_tope_de_la_fuente():
    """«Convertir al bajar» no ofrece más kbps que este número (mu-ytdl filtra la lista de bitrates con él)."""
    from mpvd.ytdl.policy import plan
    d = plan(VOZ, "convertir", destino={"acod": "mp3"})
    assert d.audio_id == "251" and d.tope_kbps == 128
    src = (__import__("pathlib").Path(__file__).parents[1] / "mpv-config/scripts/mu-ytdl/main.lua").read_text("utf-8")
    assert "cv.plan.tope_kbps" in src
