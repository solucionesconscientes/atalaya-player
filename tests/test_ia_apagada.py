"""ADR-149 · nada de IA ni de análisis se activa solo.

Un vídeo recién abierto no analiza nada —ni una huella, ni una petición de red, ni un trabajo en mpvd— ni con las
preferencias vacías ni con las `enabled=true` que dejó una versión anterior. Esas se apagan UNA vez (y se avisa), y lo
que la persona encienda después a mano se lanza de verdad y se recuerda entre sesiones.
"""

from __future__ import annotations

import json
import shutil
import time
import uuid
from pathlib import Path

import pytest

from tests.conftest import TMP, start_mpv
from tests.test_mu_intro_sponsorblock import URL, fake_sponsorblock
from tests.test_mu_menu import send_event, wait_menu
from tests.test_mu_ytdl import FAKE, serve

# lo que una versión anterior pudo dejar guardado y que gasta CPU, red o disco
HEREDADAS = {
    "mu-intro": {"enabled": True, "sponsorblock": True, "auto_skip_intro": True},
    "mu-subs": {"auto_start": True, "precompute_next": True},
    "mu-study": {"smart": True},
    "mu-music": {"replaygain": "track"},
}
OPTS = ("mu-core-watchdog_seconds=2,mu-core-retry_seconds=1,mu-core-rpc_timeout=5,mu-intro-poll_seconds=0.2,"
        f"mu-ytdl-ytdl_path={FAKE}")
TRABAJOS = ("intro.", "asr.", "study.")


def prefs_file(data: Path) -> dict:
    p = data / "prefs.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def trabajos(d) -> list[str]:
    return [j["name"] for j in d.call("jobs.list", {"include_finished": True}) if j["name"].startswith(TRABAJOS)]


@pytest.fixture(params=["vacias", "heredadas"])
def sesion(request, daemon_env, media_dir, tmp_path):
    """mpv + mpvd + un SponsorBlock y un yt-dlp falsos; sin ninguna opción que encienda nada."""
    d = daemon_env
    data = tmp_path / "data"
    data.mkdir()
    if request.param == "heredadas":
        (data / "prefs.json").write_text(json.dumps(HEREDADAS), encoding="utf-8")
    serie = tmp_path / "serie"
    shutil.copytree(media_dir / "serie", serie, ignore=shutil.ignore_patterns(".mpv-uos", "segments.json"))
    media = serve({"/" + p.name: p.read_bytes() for p in media_dir.iterdir() if p.suffix in (".mkv", ".flac")})
    sb, pedidos = fake_sponsorblock()
    env = {**d.env, "MPV_UOS_DATA_DIR": str(data), "MPV_UOS_YTDLP": str(FAKE), "FAKE_YTDLP_MEDIA": str(media_dir),
           "FAKE_YTDLP_MEDIA_URL": f"http://127.0.0.1:{media.server_address[1]}", "FAKE_YTDLP_FAKE_YOUTUBE": "1",
           "MPV_UOS_YTDLP_AUTO_UPDATE": "0",
           "MPV_UOS_SPONSORBLOCK_URL": f"http://127.0.0.1:{sb.server_port}/api/skipSegments"}
    h = start_mpv(d.runtime_dir, [f"--script-opts={OPTS}", "--keep-open=yes", "--pause=yes"], env=env)
    try:
        h.wait_property("user-data/mu/core", lambda v: bool(v) and v.get("mpvd") == "connected", timeout=40)
        yield h, d, data, serie, pedidos, request.param
    finally:
        h.stop()
        media.shutdown()
        sb.shutdown()


def test_un_video_recien_abierto_no_analiza_nada(sesion):
    h, d, data, serie, pedidos, caso = sesion
    # vídeo local con hermanos (el caso que dispara la huella de Chromaprint) y luego uno de «YouTube»
    h.command("loadfile", str(serie / "ep01.mkv"))
    h.command("loadfile", str(serie / "ep02.mkv"), "append")
    h.wait_property("duration", lambda v: isinstance(v, (int, float)) and v > 30, timeout=20)
    h.command("loadfile", URL)
    h.wait_property("path", lambda v: v == URL, timeout=30)
    h.wait_property("user-data/mu/intro", lambda v: bool(v) and v.get("web_url") == URL, timeout=20)
    time.sleep(3)   # lo que se vigila es que NO pase nada: se le da tiempo de sobra a que pase

    intro = h.get("user-data/mu/intro")
    assert intro["enabled"] is False and intro["sponsorblock"] is False
    assert intro["status"] == "" and intro["sponsor_status"] == "off" and intro["segments"] == []
    assert pedidos == [], f"SponsorBlock recibió peticiones sin que nadie lo pidiera: {pedidos}"
    assert trabajos(d) == [], trabajos(d)
    subs = h.get("user-data/mu/subs")
    assert subs["auto_start"] is False and subs["precompute_next"] is False and subs["active"] is False
    study = h.get("user-data/mu/study")
    assert study["smart"] is False and study["smart_wanted"] is False and study["silences"] == 0
    assert h.get("user-data/mu/music")["replaygain"] == "no"
    assert h.script_errors() == [], h.script_errors()

    if caso == "heredadas":
        # se avisa por el OSD, una vez, y lo apagado queda guardado con su marca
        h.wait_property("user-data/mu/menu-osd", lambda v: isinstance(v, str) and v.startswith("ia-apagadas:"), timeout=15)
        avisadas = set(h.get("user-data/mu/menu-osd").split(":")[1].strip().split(","))
        assert avisadas == {"intro", "sponsorblock", "auto_start", "precompute_next", "smart", "replaygain"}
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and prefs_file(data).get("mu-intro", {}).get("enabled") is not False:
            time.sleep(0.3)
        guardado = prefs_file(data)
        assert guardado["mu-intro"]["enabled"] is False and guardado["mu-intro"]["sponsorblock"] is False
        assert guardado["mu-subs"]["auto_start"] is False and guardado["mu-study"]["smart"] is False
        assert guardado["mu-music"]["replaygain"] == "no"
        assert guardado["mu-intro"]["auto_skip_intro"] is True   # lo que no gasta recursos no se toca
    else:
        with pytest.raises(Exception, match="property not found"):   # sin nada que migrar no se avisa de nada
            h.get("user-data/mu/menu-osd")


def test_encendidas_a_mano_si_se_lanzan_y_se_recuerdan(sesion):
    h, d, data, serie, pedidos, caso = sesion
    h.command("loadfile", str(serie / "ep01.mkv"))
    h.command("loadfile", str(serie / "ep02.mkv"), "append")
    h.wait_property("duration", lambda v: isinstance(v, (int, float)) and v > 30, timeout=20)

    h.command("script-message-to", "mu_intro", "mu-intro-set", "enabled", "yes")
    h.wait_property("user-data/mu/intro", lambda v: bool(v) and v.get("status") in ("analyzing", "done"), timeout=30)
    assert any(n.startswith("intro.") for n in trabajos(d)), trabajos(d)

    h.command("script-message-to", "mu_study", "mu-study-smart", "yes")
    h.wait_property("user-data/mu/study", lambda v: bool(v) and v.get("smart") is True, timeout=30)
    h.command("script-message-to", "mu_subs", "mu-subs-set", "auto_start", "yes")
    h.wait_property("user-data/mu/subs", lambda v: bool(v) and v.get("auto_start") is True, timeout=10)

    h.command("loadfile", URL)
    h.wait_property("path", lambda v: v == URL, timeout=30)
    h.command("script-message-to", "mu_intro", "mu-intro-set", "sponsorblock", "yes")
    h.wait_property("user-data/mu/intro", lambda v: bool(v) and v.get("sponsor_status") in ("done", "error"), timeout=30)
    assert pedidos, "con SponsorBlock encendido a mano debía consultarse"

    deadline = time.monotonic() + 15   # el escritor de preferencias agrupa los cambios (1,5 s)
    while time.monotonic() < deadline and not (prefs_file(data).get("mu-subs", {}).get("auto_start") is True):
        time.sleep(0.3)
    guardado = prefs_file(data)
    assert guardado["mu-intro"]["enabled"] is True and guardado["mu-intro"]["sponsorblock"] is True
    assert guardado["mu-subs"]["auto_start"] is True and guardado["mu-study"]["smart"] is True
    assert h.script_errors() == [], h.script_errors()


def test_lo_encendido_a_mano_sobrevive_al_reinicio_y_no_se_vuelve_a_migrar():
    base = TMP / "ia" / uuid.uuid4().hex[:6]
    data = base / "data"
    data.mkdir(parents=True)
    (data / "prefs.json").write_text(json.dumps(HEREDADAS), encoding="utf-8")
    env = {"MPV_UOS_DATA_DIR": str(data)}
    args = ["--script-opts=mu-core-autostart=no"]
    try:
        h = start_mpv(base / "run1", args, env=env)
        try:
            h.wait_property("user-data/mu/intro", lambda v: bool(v) and v.get("enabled") is False, timeout=20)
            h.wait_property("user-data/mu/prefs", lambda v: bool(v) and v.get("watching") is True, timeout=15)
            h.command("script-message-to", "mu_intro", "mu-intro-set", "enabled", "yes")
            h.wait_property("user-data/mu/intro", lambda v: bool(v) and v.get("enabled") is True, timeout=10)
        finally:
            h.stop()   # al cerrar, mu-prefs vuelca lo pendiente
        assert prefs_file(data)["mu-intro"]["enabled"] is True
        h = start_mpv(base / "run2", args, env=env)
        try:
            st = h.wait_property("user-data/mu/intro", bool, timeout=20)
            assert st["enabled"] is True            # ya migrada: la elección de ahora se respeta
            assert h.script_errors() == [], h.script_errors()
        finally:
            h.stop()
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_la_seccion_de_recursos_enumera_cada_funcion_con_su_estado():
    base = TMP / "ia" / uuid.uuid4().hex[:6]
    (base / "data").mkdir(parents=True)
    h = start_mpv(base / "run", ["--script-opts=mu-core-autostart=no"], env={"MPV_UOS_DATA_DIR": str(base / "data")})
    try:
        h.wait_property("user-data/mu/intro", bool, timeout=20)
        h.command("script-binding", "mu_menu/root")
        wait_menu(h, "root")
        send_event(h, {"type": "activate", "value": {"view": "prefs"}})
        wait_menu(h, "prefs")
        send_event(h, {"type": "activate", "value": {"view": "recursos"}})
        st = wait_menu(h, "recursos", lambda v: any(i.get("title") for i in v.get("items", [])), timeout=15)
        filas = {i["title"]: i for i in st["items"] if i.get("value")}
        assert len(filas) == 6, filas.keys()
        assert all(i["hint"].startswith("no") for i in filas.values())
        h.command("script-message-to", "mu_intro", "mu-intro-set", "enabled", "yes")
        st = wait_menu(h, "recursos", lambda v: any(i["hint"].startswith("sí") for i in v.get("items", []) if i.get("value")))
        assert [i["title"] for i in st["items"] if i["hint"].startswith("sí")] == ["Detectar intro y créditos"]
        assert h.script_errors() == [], h.script_errors()
    finally:
        h.stop()
        shutil.rmtree(base, ignore_errors=True)
