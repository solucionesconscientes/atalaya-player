"""Lista de países de la TV mundial: TODOS va primero y lleva la unión de todos los canales."""

from __future__ import annotations

import asyncio

from mpvd.client import MpvdClient
from mpvd.config import Settings
from mpvd.iptv.sources import Source
from mpvd.server import MpvdServer
from tests.test_iptv_epg import serve


def test_todos_primero_y_contiene_la_union(tmp_path, monkeypatch):
    monkeypatch.setenv("MPV_UOS_COUNTRY", "es")
    files = {"/world.m3u": (
        "#EXTM3U\n"
        '#EXTINF:-1 tvg-id="La1.es@SD",La 1\nhttps://w.example/la1.m3u8\n'
        '#EXTINF:-1 tvg-id="Canal.fr@SD",Canal FR\nhttps://w.example/fr.m3u8\n'
        '#EXTINF:-1 tvg-id="Tele.de@SD",Tele DE\nhttps://w.example/de.m3u8\n'
        '#EXTINF:-1 tvg-id="Otra.fr@SD",Otra FR\nhttps://w.example/fr2.m3u8\n'
        '#EXTINF:-1,Sin país\nhttps://w.example/x.m3u8\n').encode()}
    httpd, _ = serve(files)
    src = Source("iptv_org", "Mundo", f"http://127.0.0.1:{httpd.server_port}/world.m3u", "tv", "world",
                 country_from_tvg_id=True)

    async def go():
        server = MpvdServer(Settings(runtime_dir=tmp_path / "rt", cache_dir=tmp_path / "cache",
                                     data_dir=tmp_path / "data", idle_timeout=0, workers=2), iptv_sources=[src])
        await server.start()
        try:
            async with MpvdClient(str(server.settings.socket_path)) as c:
                plain = await c.call("iptv.countries", {"source": "iptv_org"})
                con = await c.call("iptv.countries", {"source": "iptv_org", "all": True})
                todos = (await c.call("iptv.channels", {"source": "iptv_org", "compact": True}))["items"]
                por_pais = [i for row in plain for i in
                            (await c.call("iptv.channels", {"source": "iptv_org", "country": row["code"],
                                                            "compact": True}))["items"]]
                return plain, con, todos, por_pais
        finally:
            await server.stop()
            httpd.shutdown()

    plain, con, todos, por_pais = asyncio.run(go())
    assert [r["name"] for r in plain][0] == "España"                   # sin `all`, la lista es la de siempre
    assert con[0]["name"] == "TODOS" and con[0]["all"] is True and con[0]["code"] == ""
    assert con[1:] == plain                                            # después, los países como estaban
    assert con[0]["count"] == len(todos) == 5                          # también el canal sin país
    assert {i["id"] for i in por_pais} < {i["id"] for i in todos}      # la unión de los países cabe en TODOS
