"""0.1.20 · los fallos que reportó Ser el 14-XII-2026 (headless mpv + mpvd + el yt-dlp falso)."""

from __future__ import annotations

from tests.test_mu_ytdl import send_event, ytdl_mpv  # noqa: F401 - fixture
from tests.test_mu_ytdl_batch import argv_for
from tests.test_mu_ytdl_puerta import open_gate, pregunta, titles, ytdl_state


def test_pegar_un_enlace_y_descargar_lo_baja_sin_srt(ytdl_mpv):
    """(2) «deja poner el enlace, pero no se descarga» y (3) «subs srt por defecto no»."""
    h, d, arglog, _tmp = ytdl_mpv
    h.wait_property("user-data/mu/core", lambda v: bool(v) and v.get("mpvd") == "connected", timeout=40)
    url = "https://fake.test/uno"
    open_gate(h)
    pregunta(h, url, "Seguir con ese enlace")
    send_event(h, {"type": "activate", "index": 3, "value": {"gate_download": True}})
    v = ytdl_state(h, lambda v: v.get("view") == "picklist" and "Descargar 1" in titles(v), timeout=40)
    srt = next(i for i in v["items"] if i["title"] == "Subtítulos (SRT) aparte")
    assert srt["hint"] == "no", srt
    send_event(h, {"type": "activate", "index": 3, "value": {"pick_download": True}})
    a = argv_for(arglog, url, timeout=40)
    assert "--write-subs" not in a and "--write-auto-subs" not in a, a
    assert h.script_errors() == [], h.script_errors()
