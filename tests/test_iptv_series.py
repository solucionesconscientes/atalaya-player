"""«Grabar siempre este programa» y guía de varios días: la regla casa por título normalizado y canal, programa cada
emisión de la guía sin duplicar (dos refrescos seguidos), quitarla no toca lo programado, y la guía de +3 días
programa con la hora correcta en UTC."""

from __future__ import annotations

import asyncio
import gzip
import time

from mpvd.client import MpvdClient
from mpvd.config import Settings
from mpvd.iptv.series import title_key
from mpvd.iptv.sources import Source
from mpvd.server import MpvdServer
from tests.test_iptv_epg import serve

DAY = 86400


def xmltv_utc(ts: float) -> str:
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(ts))


def epg_xml(programmes: list[tuple[str, float, float, str]]) -> bytes:
    body = ["<?xml version='1.0' encoding='utf-8'?>\n<tv>\n"]
    for cid in sorted({p[0] for p in programmes}):
        body.append(f'<channel id="{cid}"><display-name>{cid}</display-name></channel>\n')
    for cid, a, b, title in programmes:
        body.append(f'<programme channel="{cid}" start="{xmltv_utc(a)}" stop="{xmltv_utc(b)}">'
                    f"<title>{title}</title></programme>\n")
    body.append("</tv>\n")
    return gzip.compress("".join(body).encode("utf-8"))


def boot(tmp_path, files):
    httpd, _hits = serve(files)
    base = f"http://127.0.0.1:{httpd.server_port}"
    files["/tv.m3u8"] = (f'#EXTM3U url-tvg="{base}/epg.xml.gz"\n'
                         '#EXTINF:-1 tvg-id="Uno.TV" group-title="P",Canal Uno\nhttps://tv.example/uno.m3u8\n'
                         '#EXTINF:-1 tvg-id="Dos.TV" group-title="P",Canal Dos\nhttps://tv.example/dos.m3u8\n').encode()
    server = MpvdServer(Settings(runtime_dir=tmp_path / "rt", cache_dir=tmp_path / "cache", data_dir=tmp_path / "data",
                                 idle_timeout=0, workers=2),
                        iptv_sources=[Source("tdt_tv", "España TV", f"{base}/tv.m3u8", "tv", "es", country="es")])
    return server, httpd


def test_el_titulo_se_normaliza_sin_tildes_signos_ni_espacios_dobles():
    assert title_key("Telediario: 2ª  Edición") == title_key("TELEDIARIO - 2ª edición") == "telediario 2a edicion"
    assert title_key("Cine · Estreno") == title_key("cine  estreno")
    assert title_key("Informativos") != title_key("Informativo")
    assert title_key(" : - ") == ""


def test_regla_tres_dias_tres_trabajos_sin_duplicar_y_borrarla_no_anade_mas(tmp_path):
    t0 = float(int(time.time()) // 3600 * 3600) + 3600       # la próxima hora en punto
    base = [("Uno.TV", t0 + n * DAY, t0 + n * DAY + 1800, title)
            for n, title in enumerate(["Telediario: Edición", "TELEDIÁRIO - edición",
                                       "Telediario  Edición"])]
    # otro programa del mismo canal y el mismo título en otro canal: no casan con la regla
    base += [("Uno.TV", t0 + 3600, t0 + 5400, "Cine"), ("Dos.TV", t0 + 100, t0 + 1900, "Telediario: Edición")]
    files = {"/epg.xml.gz": epg_xml(base)}
    server, httpd = boot(tmp_path, files)

    async def go():
        await server.start()
        try:
            async with MpvdClient(str(server.settings.socket_path)) as c:
                uno = next(x["id"] for x in (await c.call("iptv.channels", {"source": "tdt_tv", "compact": True}))["items"]
                           if x["name"] == "Canal Uno")
                # la regla se pone antes de que la guía esté descargada: no hay nada que programar todavía
                added = await c.call("iptv.series.add", {"channel": uno, "title": "Telediario - Edición"})
                assert added["created"] == 0
                await c.call("iptv.epg.refresh", {"force": True, "wait": True})

                def jobs(listing):
                    return sorted(i["start"] for i in listing["items"] if i["status"] == "scheduled")

                first = jobs(await c.call("iptv.schedule.list"))
                await c.call("iptv.epg.refresh", {"force": True, "wait": True})      # segundo refresco
                second = jobs(await c.call("iptv.schedule.list"))
                again = (await c.call("iptv.series.add", {"channel": uno, "title": "telediario edicion"}))["created"]
                rules = (await c.call("iptv.series.list"))["items"]
                await c.call("iptv.series.remove", {"id": rules[0]["id"]})
                # la guía trae una emisión nueva (cuarto día) pero la regla ya no existe
                server.epg.store.db.execute("DELETE FROM programmes WHERE title='Cine'")
                await c.call("iptv.epg.refresh", {"force": True, "wait": True})
                after = jobs(await c.call("iptv.schedule.list"))
                return first, second, again, rules, after
        finally:
            await server.stop()
            httpd.shutdown()

    first, second, again, rules, after = asyncio.run(go())
    assert [round(s) for s in first] == [round(t0 + n * DAY) for n in range(3)]
    assert second == first and again == 0        # idempotente: dos refrescos y la misma regla otra vez
    assert len(rules) == 1                        # la misma regla dicha dos veces es una
    assert after == first                         # borrar la regla: lo programado sigue, y no se añade nada


def test_guia_de_cuatro_dias_programa_el_dia_mas_3_con_la_hora_utc(tmp_path):
    t0 = float(int(time.time()) // 3600 * 3600) + 3600
    dia3 = t0 + 3 * DAY
    files = {"/epg.xml.gz": epg_xml([("Uno.TV", t0 + n * DAY, t0 + n * DAY + 3600, f"Programa {n}") for n in range(4)])}
    server, httpd = boot(tmp_path, files)

    async def go():
        await server.start()
        try:
            async with MpvdClient(str(server.settings.socket_path)) as c:
                uno = next(x["id"] for x in (await c.call("iptv.channels", {"source": "tdt_tv", "compact": True}))["items"]
                           if x["name"] == "Canal Uno")
                await c.call("iptv.epg.refresh", {"force": True, "wait": True})
                ahora = await c.call("iptv.epg.channel", {"id": uno, "hours": 96})
                mas3 = await c.call("iptv.epg.channel", {"id": uno, "start": dia3 - 1800, "hours": 24})
                prog = mas3["programmes"][0]
                rec = await c.call("iptv.schedule.add", {"channel": uno, "start": prog["start"], "stop": prog["stop"],
                                                        "title": prog["title"], "programme": prog})
                return ahora, mas3, rec
        finally:
            await server.stop()
            httpd.shutdown()

    ahora, mas3, rec = asyncio.run(go())
    assert [p["title"] for p in ahora["programmes"]] == [f"Programa {n}" for n in range(4)]
    assert [p["title"] for p in mas3["programmes"]] == ["Programa 3"]
    assert rec["status"] == "scheduled" and rec["start"] == dia3 and rec["stop"] == dia3 + 3600
    