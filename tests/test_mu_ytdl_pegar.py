"""H42 · reproducción del «pegar enlaces para descargar»: tres enlaces con saltos de línea, un canal y el
portapapeles, por la misma puerta (headless mpv + mpvd + el yt-dlp falso)."""

from __future__ import annotations

import pytest

from tests.test_mu_iptv import serve
from tests.conftest import start_mpv
from tests.test_mu_ytdl import FAKE, send_event
from tests.test_mu_ytdl_palettes import BASE_OPTS, fake_env, media_server
from tests.test_mu_ytdl_puerta import gate_event, hint, open_gate, pregunta, titles, ytdl_state

TRES = "https://fake.test/uno\nhttps://fake.test/dos\r\nhttps://fake.test/tres\n"


@pytest.fixture
def pegar_mpv(daemon_env, media_dir, tmp_path):
    """mpv con el portapapeles fijo (`clipboard_text`); el contenido llega por el entorno para que lleve saltos de línea."""
    arglog = tmp_path / "argv.log"
    httpd = media_server(media_dir)
    env = {**daemon_env.env, **fake_env(media_dir, arglog, httpd), "FAKE_YTDLP_DELAY": "0.02",
           "FAKE_YTDLP_STEPS": "4", "MPV_UOS_DOWNLOAD_DIR": str(tmp_path / "dl")}
    started = []

    def arrancar(clip: str):
        h = start_mpv(daemon_env.runtime_dir, [
            f"--script-opts={BASE_OPTS},mu-ytdl-ytdl_path={FAKE},mu-ytdl-clipboard_text={clip}",
            "--clipboard-backends-clr", "--keep-open=no", "--pause=yes",
        ], env=env)
        started.append(h)
        h.wait_property("user-data/mu/core", lambda v: bool(v) and v.get("mpvd") == "connected", timeout=40)
        return h

    yield arrancar
    for h in started:
        h.stop()
    httpd.shutdown()


def test_tres_enlaces_en_lineas_desde_la_caja(pegar_mpv):
    """Lo pegado con saltos de línea en la caja de texto de uosc."""
    h = pegar_mpv("")
    open_gate(h)
    v = pregunta(h, TRES, "Seguir con 3 enlaces")
    assert hint(v, "Descargar") == "3 elementos"
    assert v["gate"]["kind"] == "links"
    send_event(h, {"type": "activate", "index": 3, "value": {"gate_download": True}})
    v = ytdl_state(h, lambda v: v.get("view") == "picklist" and "Descargar 3" in titles(v), timeout=40)
    assert v["pick"]["source"] == "links" and v["pick"]["total"] == 3
    assert h.script_errors() == [], h.script_errors()


def test_portapapeles_con_tres_enlaces(pegar_mpv):
    """Caja vacía: ofrece lo que haya en el portapapeles, entero (no solo la primera línea)."""
    h = pegar_mpv("https://fake.test/uno https://fake.test/dos https://fake.test/tres")
    open_gate(h)
    v = ytdl_state(h, lambda v: "Seguir con 3 enlaces" in titles(v))
    send_event(h, {"type": "activate", "index": 1, "value": next(i for i in v["items"]
                                                                  if i["title"] == "Seguir con 3 enlaces")["value"]})
    v = ytdl_state(h, lambda v: v.get("view") == "what" and "Descargar" in titles(v), timeout=40)
    assert hint(v, "Descargar") == "3 elementos"


def test_portapapeles_con_un_enlace(pegar_mpv):
    h = pegar_mpv("https://fake.test/pasted")
    open_gate(h)
    v = ytdl_state(h, lambda v: "Seguir con ese enlace" in titles(v))
    assert v["items"][0]["hint"].startswith("del portapapeles")


def test_canal_entero(pegar_mpv):
    """Un enlace de canal pasa por la misma pregunta con los elementos que dice mpvd."""
    h = pegar_mpv("")
    open_gate(h)
    v = pregunta(h, "https://www.youtube.com/@canal", "Seguir con esa lista o canal",
                 lambda v: (v.get("gate") or {}).get("count") == 5)
    assert titles(v)[0] == "Una lista o un canal"
    send_event(h, {"type": "activate", "index": 3, "value": {"gate_download": True}})
    v = ytdl_state(h, lambda v: v.get("view") == "picklist" and "Descargar 5" in titles(v), timeout=40)
    assert v["pick"]["total"] == 5
