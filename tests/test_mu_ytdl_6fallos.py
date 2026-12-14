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


def test_canal_entero_con_seleccion_baja_de_su_pestana_de_videos(ytdl_mpv):
    """(5) un canal pegado por su raíz sale como lista con casillas; lo marcado se baja de la pestaña /videos, que es
    la lista que se ha enseñado (antes «1,3» se pedía a la raíz y yt-dlp bajaba pestañas enteras)."""
    h, _d, arglog, _tmp = ytdl_mpv
    h.wait_property("user-data/mu/core", lambda v: bool(v) and v.get("mpvd") == "connected", timeout=40)
    canal = "https://www.youtube.com/@tabs"
    open_gate(h)
    pregunta(h, canal, "Seguir con esa lista o canal", lambda v: (v.get("gate") or {}).get("count", 1) > 1)
    send_event(h, {"type": "activate", "index": 3, "value": {"gate_download": True}})
    v = ytdl_state(h, lambda v: v.get("view") == "picklist" and (v.get("pick") or {}).get("total", 0) > 2, timeout=40)
    total = v["pick"]["total"]
    send_event(h, {"type": "activate", "index": 6, "value": {"pick_toggle": 2}})
    ytdl_state(h, lambda v: (v.get("pick") or {}).get("marked") == total - 1)
    send_event(h, {"type": "activate", "index": 4, "value": {"pick_download": True}})
    a = argv_for(arglog, canal + "/videos", timeout=40)
    esperado = ",".join(str(i) for i in range(1, total + 1) if i != 2)
    assert a[a.index("--playlist-items") + 1] == esperado, a
    assert h.script_errors() == [], h.script_errors()
