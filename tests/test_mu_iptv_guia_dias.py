"""Guía de varios días en mu-iptv: salen todos los que trae la EPG (aquí siete, 0.1.20); el selector de día cambia a +3 y se programa desde ahí, y
«Grabar siempre este programa» crea la regla que se ve (y se quita) en la sección Series."""

from __future__ import annotations

import gzip
import time

import pytest

import tests.test_mu_iptv_epg as base
from tests.test_mu_iptv import send_event, wait_view
from tests.test_mu_iptv_epg import rows, schedule, tv, wait_menu, xmltv_time  # noqa: F401 - fixture tv

DAY = 86400


def siete_dias(t0: float) -> bytes:
    """Un programa diario a mediodía local de cada uno de los siete días (más uno ahora, para tener «ahora»)."""
    local0 = time.localtime(t0)
    midnight = time.mktime((local0.tm_year, local0.tm_mon, local0.tm_mday, 0, 0, 0, 0, 0, -1))
    body = ["<?xml version='1.0' encoding='utf-8'?>\n<tv>\n",
            '\t<channel id="Uno.TV"><display-name>Uno.TV</display-name></channel>\n',
            f'\t<programme channel="Uno.TV" start="{xmltv_time(t0 - 600)}" stop="{xmltv_time(t0 + 3000)}">'
            "<title>Noticias Uno</title></programme>\n"]
    for n in range(7):
        a = time.mktime(time.localtime(midnight + n * DAY + 12 * 3600)) + 0  # mediodía local de cada día
        body.append(f'\t<programme channel="Uno.TV" start="{xmltv_time(a)}" stop="{xmltv_time(a + 3600)}">'
                    f"<title>Diario {n}</title></programme>\n")
    body.append("</tv>\n")
    return gzip.compress("".join(body).encode("utf-8"))


@pytest.fixture
def guia4(monkeypatch):
    monkeypatch.setattr(base, "guide_xml", siete_dias)


def test_la_guia_cambia_a_mas_3_y_programa_desde_ahi(guia4, tv):  # noqa: F811
    h, d, _rec_dir, t0, _fake = tv
    uno = next(c["id"] for c in d.call("iptv.channels", {"source": "tdt_tv", "compact": True})["items"]
               if c["name"] == "Canal Uno")
    h.command("script-binding", "mu_iptv/tv-menu")
    wait_view(h, "root")
    send_event(h, {"type": "activate", "index": 1, "action": "guide", "value": {"play": uno, "name": "Canal Uno"}})
    wait_view(h, "guide:" + uno)
    hoy = wait_menu(h, lambda v: v.get("title") == "Guía · Canal Uno"
                    and any(r["title"].startswith("Día: ") for r in v["items"]))
    selector = next(r for r in hoy["items"] if r["title"].startswith("Día: Hoy"))
    assert selector["hint"] == "7 días con guía"

    # la lista de días y el cambio a +3: la guía pide el día 3 de medianoche a medianoche
    send_event(h, {"type": "activate", "index": 1, "value": selector["value"]})
    dias = wait_menu(h, lambda v: [r["title"][:2] for r in v["items"]] == ["Ho", "Ma", "+2", "+3", "+4", "+5", "+6"])
    mas3 = dias["items"][3]
    assert mas3["value"]["day"] == 3
    send_event(h, {"type": "activate", "index": 4, "value": mas3["value"]})
    guia = wait_menu(h, lambda v: v.get("title") == "Guía · Canal Uno"
                     and any(r["title"].endswith("Diario 3") for r in v["items"]))
    assert not any(r["title"].endswith("Diario 0") for r in guia["items"])
    assert h.get("user-data/mu/iptv")["guide"]["day"] == 3
    prog = next(r for r in guia["items"] if r["title"].endswith("Diario 3"))
    grabar = next(r for r in prog["items"] if r["title"] == "Grabar")
    send_event(h, {"type": "activate", "index": 1, "value": grabar["value"]})
    d.wait(lambda: any(r["title"] == "Diario 3" for r in schedule(d)), timeout=15)
    rec = next(r for r in schedule(d) if r["title"] == "Diario 3")
    inicio = rec["start"]
    assert rec["status"] == "scheduled" and rec["origin"] == "epg" and rec["margin_before"] == 60
    local = time.localtime(inicio)
    assert (local.tm_hour, local.tm_min) == (12, 0)                       # mediodía local de ese día…
    assert abs((inicio - t0) / DAY - 3) < 1.01 and rec["stop"] - inicio == 3600   # …y 3 días después, en epoch UTC

    # «Grabar siempre este programa» → sección Series → quitar la regla (lo programado se queda)
    siempre = next(r for r in prog["items"] if r["title"] == "Grabar siempre este programa")
    send_event(h, {"type": "activate", "index": 1, "value": siempre["value"]})
    d.wait(lambda: d.call("iptv.series.list")["items"], timeout=15)
    send_event(h, {"type": "activate", "index": 1, "value": {"view": "series"}})
    wait_view(h, "series")
    sec = wait_menu(h, lambda v: v.get("title") == "Series" and any(r["title"] == "Diario 3" for r in v["items"]))
    quitar = next(r for r in sec["items"] if r["title"] == "Diario 3")["items"][0]
    send_event(h, {"type": "activate", "index": 1, "value": quitar["value"]})
    d.wait(lambda: not d.call("iptv.series.list")["items"], timeout=15)
    assert any(r["title"] == "Diario 3" and r["status"] == "scheduled" for r in schedule(d))
    assert not h.script_errors(), h.script_errors()
