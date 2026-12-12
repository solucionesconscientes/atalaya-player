"""Grabar desde la guía de programación: programa entero o desde ahora, tope de grabaciones a la vez, cola de las
franjas de «ponerlo», aviso al terminar, y qué se guarda (subtítulos de la TV incluidos)."""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path

import pytest

from mpvd.client import MpvdClient
from mpvd.iptv.schedule import (  # noqa: E501
    DIRECT_MAPS, _SUBTITLE_FAILURE, ffmpeg_args, probe_subs, subtitle_plan, wants_probe)
from tests.test_iptv_schedule import (  # noqa: F401 - fixtures
    live, make_server, probe, serve_list, wait_status)
from tests.test_schedule_play import prog  # noqa: F401 - fixture


@pytest.fixture(autouse=True)
def _carpeta_de_grabaciones(monkeypatch, tmp_path):
    """La carpeta de grabaciones por defecto cuelga de ~/Vídeos; aquí no se toca el HOME de nadie."""
    monkeypatch.setenv("MPV_UOS_RECORD_DIR", str(tmp_path / "Grabaciones"))


# -- qué se guarda: subtítulos, códec y envase --------------------------------------------------------------------


def stream(index, kind, codec, **extra):
    return {"index": index, "codec_type": kind, "codec_name": codec, **extra}


def test_el_plan_de_subtitulos_elige_la_mejor_variante_y_deja_fuera_lo_que_no_cabe():
    """Una lista maestra trae cada variante: gana la de más resolución (no la primera). El mov_text no cabe en MKV."""
    info = {"streams": [stream(0, "video", "h264", height=90), stream(1, "audio", "aac", channels=2),
                        stream(2, "video", "h264", height=720), stream(3, "audio", "aac", channels=2),
                        stream(4, "subtitle", "subrip"), stream(5, "subtitle", "mov_text"),
                        stream(6, "subtitle", "dvb_teletext")],
            "programs": [{"streams": [{"index": 0}, {"index": 1}]},
                         {"streams": [{"index": 2}, {"index": 3}, {"index": 4}]}]}
    maps, dropped = subtitle_plan(info)
    assert maps == ["-map", "0:2", "-map", "0:3", "-map", "0:4"]
    assert dropped == ["dvb_teletext", "mov_text"]
    assert subtitle_plan({"streams": [stream(0, "video", "h264"), stream(1, "audio", "aac")]}) == (None, [])
    assert subtitle_plan({"streams": [stream(0, "video", "h264"), stream(1, "subtitle", "mov_text")]}) \
        == (None, ["mov_text"])


def ffmpeg_ok(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True, timeout=60)


def tipos(path: Path) -> list[str]:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of",
                          "csv=p=0", str(path)], capture_output=True, text=True, check=True).stdout
    return sorted(out.split())


def test_la_grabacion_conserva_los_subtitulos_del_flujo(tmp_path):
    """Un flujo de prueba con una pista de subtítulos produce un MKV con esa pista (y sigue siendo -c copy)."""
    srt = tmp_path / "s.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nhola\n", encoding="utf-8")
    src = tmp_path / "emision.mkv"
    ffmpeg_ok("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:d=3", "-f", "lavfi", "-i", "sine=d=3", "-i", str(srt),
              "-c:v", "libx264", "-c:a", "aac", "-c:s", "srt", str(src))
    ch = {"url": str(src), "kind": "tv", "headers": {}}

    async def go():
        return await probe_subs(ch)

    maps, dropped = asyncio.run(go())
    assert maps and dropped == []
    out = tmp_path / "grabacion.mkv"
    cmd = ffmpeg_args(ch, out, 10, maps)
    assert "-sn" not in cmd and cmd[cmd.index("-c") + 1] == "copy"
    subprocess.run(cmd, check=True, capture_output=True, timeout=60)
    assert tipos(out) == ["aac,audio", "h264,video", "subrip,subtitle"]


def test_un_subtitulo_que_no_cabe_en_mkv_se_descarta_sin_romper_la_grabacion(tmp_path):
    srt = tmp_path / "s.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nhola\n", encoding="utf-8")
    src = tmp_path / "emision.mp4"
    ffmpeg_ok("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:d=3", "-f", "lavfi", "-i", "sine=d=3", "-i", str(srt),
              "-c:v", "libx264", "-c:a", "aac", "-c:s", "mov_text", str(src))
    ch = {"url": str(src), "kind": "tv", "headers": {}}
    maps, dropped = asyncio.run(probe_subs(ch))
    assert maps is None and dropped == ["mov_text"]
    out = tmp_path / "grabacion.mkv"
    subprocess.run(ffmpeg_args(ch, out, 10, maps), check=True, capture_output=True, timeout=60)
    assert tipos(out) == ["aac,audio", "h264,video"], "se graba lo demás, sin subtítulos y sin error"


def test_un_flujo_directo_no_se_sondea_y_conserva_sus_subtitulos(tmp_path):
    """Sin lista maestra no hay variantes que elegir: mapa fijo, sin una segunda conexión al servidor. Si el envase
    rechaza un códec de subtítulos, el error de ffmpeg es de los que disparan el reintento sin ellos."""
    assert not wants_probe({"url": "http://x/live.ts", "kind": "tv"})
    assert not wants_probe({"url": "http://x/radio.mp3", "kind": "radio", "hls": True})
    assert wants_probe({"url": "http://x/live.m3u8", "kind": "tv", "hls": True})
    srt = tmp_path / "s.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nhola\n", encoding="utf-8")
    bueno, malo = tmp_path / "bueno.mkv", tmp_path / "malo.mp4"
    for src, codec in ((bueno, "srt"), (malo, "mov_text")):
        ffmpeg_ok("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:d=3", "-f", "lavfi", "-i", "sine=d=3", "-i",
                  str(srt), "-c:v", "libx264", "-c:a", "aac", "-c:s", codec, str(src))
    out = tmp_path / "grabacion.mkv"
    subprocess.run(ffmpeg_args({"url": str(bueno), "kind": "tv", "headers": {}}, out, 10, DIRECT_MAPS), check=True,
                   capture_output=True, timeout=60)
    assert tipos(out) == ["aac,audio", "h264,video", "subrip,subtitle"]
    fallo = subprocess.run(ffmpeg_args({"url": str(malo), "kind": "tv", "headers": {}}, tmp_path / "x.mkv", 10,
                                       DIRECT_MAPS), capture_output=True, text=True, timeout=60)
    assert fallo.returncode != 0 and _SUBTITLE_FAILURE.search(fallo.stderr), fallo.stderr
    assert not _SUBTITLE_FAILURE.search("Error opening input files: Connection refused")


def test_lo_que_se_guarda_es_el_codec_de_emision_en_matroska(tmp_path):
    """-c copy: ni vídeo ni audio se recodifican, solo cambia el envase (MKV, MKA en radio)."""
    cmd = ffmpeg_args({"url": "http://x/live.m3u8", "kind": "tv", "headers": {}}, tmp_path / "a.mkv", 5)
    assert cmd[cmd.index("-c") + 1] == "copy" and cmd[cmd.index("-f") + 1] == "matroska"
    assert not any(a.startswith(("-c:v", "-c:a", "-vf", "-b:v")) for a in cmd)


# -- grabar desde la guía ------------------------------------------------------------------------------------------


def tres_canales(live, tmp_path):
    cuerpo = "#EXTM3U\n" + "".join(
        f'#EXTINF:-1 tvg-id="C{n}.TV" group-title="Pruebas",Directo {n}\n'
        f"#EXTVLCOPT:http-referrer=https://web.example/\n{live.url}?c{n}\n" for n in (1, 2, 3))
    lst = serve_list(cuerpo.encode())
    return lst, f"http://127.0.0.1:{lst.server_port}/tv.m3u8"


def test_tope_de_grabaciones_a_la_vez_espera_hueco_y_si_no_lo_hay_se_pierde(tmp_path, live):
    """Con tope 1: la 2ª espera a que termine la 1ª y graba lo que quede; la 3ª, que acaba antes, queda perdida con
    el motivo. Con el tope por defecto (2) las dos primeras van a la vez (ya lo comprueba H67)."""
    lst, url = tres_canales(live, tmp_path)
    rec_dir = tmp_path / "Grabaciones"

    async def go():
        server = make_server(tmp_path, url)
        await server.start()
        try:
            async with MpvdClient(str(server.settings.socket_path)) as c:
                assert (await c.call("iptv.schedule.defaults"))["max_recordings"] == 2
                assert (await c.call("iptv.schedule.defaults", {"max_recordings": 1}))["max_recordings"] == 1
                with pytest.raises(Exception, match="1 a 16"):
                    await c.call("iptv.schedule.defaults", {"max_recordings": 0})
                chans = (await c.call("iptv.channels", {"source": "tdt_tv", "compact": True}))["items"]
                now = time.time()
                a = await c.call("iptv.schedule.add", {"channel": chans[0]["id"], "start": now + 1, "stop": now + 4,
                                                       "dir": str(rec_dir)})
                b = await c.call("iptv.schedule.add", {"channel": chans[1]["id"], "start": now + 1, "stop": now + 12,
                                                       "dir": str(rec_dir)})
                cc = await c.call("iptv.schedule.add", {"channel": chans[2]["id"], "start": now + 1,
                                                        "stop": now + 3, "dir": str(rec_dir)})
                assert "(tope 1)" in b["warning"], b          # se avisa al programar, sin impedirlo
                hasta = time.monotonic() + 15
                while True:
                    espera = next(i for i in (await c.call("iptv.schedule.list"))["items"] if i["id"] == b["id"])
                    if "esperando hueco" in espera["message"] or time.monotonic() > hasta:
                        break
                    await asyncio.sleep(0.2)
                assert espera["status"] == "scheduled" and "esperando hueco" in espera["message"], espera
                fin_a = await wait_status(c, a["id"], ("done", "failed"), 40)
                fin_c = await wait_status(c, cc["id"], ("missed",), 40)
                fin_b = await wait_status(c, b["id"], ("done", "failed"), 60)
                return fin_a, fin_b, fin_c
        finally:
            await server.stop()

    try:
        fin_a, fin_b, fin_c = asyncio.run(go())
    finally:
        lst.shutdown()
    assert fin_a["status"] == "done" and fin_b["status"] == "done", (fin_a, fin_b)
    assert "tope de 1" in fin_c["message"] and not fin_c["files"], fin_c
    assert float(probe(Path(fin_b["file"]))["format"]["duration"]) > 2.0, "la 2ª grabó lo que quedaba"


def test_un_programa_que_ya_empezo_se_graba_desde_ahora_y_se_avisa(tmp_path, live):
    """Guía → «Grabar» con el programa en marcha: sale el aviso de que falta el principio y graba hasta su fin.
    Uno ya terminado no se programa aunque el margen de después lo dejara dentro."""
    lst, url = tres_canales(live, tmp_path)
    rec_dir = tmp_path / "Grabaciones"

    async def go():
        server = make_server(tmp_path, url)
        await server.start()
        try:
            async with MpvdClient(str(server.settings.socket_path)) as c:
                chans = (await c.call("iptv.channels", {"source": "tdt_tv", "compact": True}))["items"]
                now = time.time()
                prog_ = {"title": "Telediario", "start": now - 600, "stop": now + 5}
                en_curso = await c.call("iptv.schedule.add", {
                    "channel": chans[0]["id"], "title": "Telediario", "start": prog_["start"], "stop": prog_["stop"],
                    "programme": prog_, "margin_before": 60, "margin_after": 180, "dir": str(rec_dir)})
                entero = await c.call("iptv.schedule.add", {
                    "channel": chans[1]["id"], "title": "Cine", "start": now + 600, "stop": now + 1800,
                    "programme": {"title": "Cine"}, "margin_before": 60, "margin_after": 180, "dir": str(rec_dir)})
                with pytest.raises(Exception, match="ya ha pasado"):
                    await c.call("iptv.schedule.add", {
                        "channel": chans[2]["id"], "title": "Ayer", "start": now - 1800, "stop": now - 60,
                        "programme": {"title": "Ayer"}, "margin_after": 180, "dir": str(rec_dir)})
                await wait_status(c, en_curso["id"], ("recording",), 20)
                fin = await c.call("iptv.schedule.cancel", {"id": en_curso["id"]})
                return en_curso, entero, fin
        finally:
            await server.stop()

    try:
        en_curso, entero, fin = asyncio.run(go())
    finally:
        lst.shutdown()
    assert "falta el principio" in en_curso["warning"], en_curso
    assert en_curso["origin"] == "epg"
    assert "warning" not in entero and entero["status"] == "scheduled", entero   # entero: inicio y fin del EPG
    assert entero["start"] > time.time() and entero["stop"] - entero["start"] == 1200


def test_al_terminar_una_grabacion_programada_avisa_por_mu_event(prog, media_dir):  # noqa: F811
    """El aviso que ya existe para las demás: mpvd empuja `mu-event` {event:'schedule'} a mu_iptv y el reproductor
    lo publica con el estado final (y lo saca en pantalla)."""
    h, d = prog
    ahora = time.time()
    res = d.call("iptv.schedule.add", {"media": str(media_dir / "video30.mkv"), "title": "Aviso",
                                       "start": ahora + 1, "stop": ahora + 4, "after": "nothing"})
    h.wait_property("user-data/mu/iptv", lambda v: bool(v) and (v.get("schedule_event") or {}).get("id") == res["id"]
                    and v["schedule_event"].get("status") == "done", timeout=40)
    assert h.script_errors() == [], h.script_errors()


def test_dos_franjas_de_ponerlo_que_se_solapan_no_se_pisan(prog, media_dir):  # noqa: F811
    """La que llega después espera a que termine la que suena y empieza entonces; no cambia el medio a mitad."""
    h, d = prog
    ahora = time.time()
    a = d.call("iptv.schedule.add", {"media": str(media_dir / "video30.mkv"), "title": "Primera",
                                     "start": ahora + 2, "stop": ahora + 8, "after": "nothing"})
    b = d.call("iptv.schedule.add", {"media": str(media_dir / "video30.mkv"), "title": "Segunda",
                                     "start": ahora + 3, "stop": ahora + 16, "after": "nothing"})
    assert "esta empezará cuando termine" in b["warning"], b
    h.wait_property("path", lambda v: isinstance(v, str) and v.endswith("video30.mkv"), timeout=25)

    def estado(rid):
        return next(r for r in d.call("iptv.schedule.list")["items"] if r["id"] == rid)

    fin = time.monotonic() + 8
    while time.monotonic() < fin and estado(a["id"])["status"] != "playing":
        time.sleep(0.2)
    # mientras suena la primera, la segunda NO está sonando: espera, y dice por qué
    time.sleep(1.5)
    assert estado(a["id"])["status"] == "playing"
    seg = estado(b["id"])
    assert seg["status"] == "scheduled" and "Primera" in seg["message"], seg
    # al acabar la primera empieza la segunda
    fin = time.monotonic() + 30
    while time.monotonic() < fin and estado(b["id"])["status"] != "playing":
        time.sleep(0.3)
    assert estado(a["id"])["status"] == "done" and estado(b["id"])["status"] == "playing"
    assert estado(b["id"])["message"] == ""
