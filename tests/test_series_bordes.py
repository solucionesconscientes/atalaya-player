"""«Grabar siempre este programa»: los casos borde, con una EPG sintética en memoria (sin red, sin ffmpeg).

Se prueba ``SeriesService`` contra un ``ScheduleService`` real; solo la guía (``epg.locate`` y ``epg.store.grid``)
y la lista de canales son dobles. La EPG no tiene «programme id»: la identidad de una emisión es (canal, inicio)."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from types import SimpleNamespace

import pytest

from mpvd.config import Settings
from mpvd.iptv.epg import Programme
from mpvd.iptv.model import Channel
from mpvd.iptv.schedule import ScheduleService
from mpvd.iptv.series import SeriesService, title_key
from mpvd.rpc import RpcError

HORA = 3600.0
# viernes 2 de octubre de 2026, 12:00 locales: el sábado 3 y el domingo 4 están dentro del horizonte
NOW = dt.datetime(2026, 10, 2, 12, 0).timestamp()


class Mundo:
    """Dos canales, una guía por canal y un programador de verdad en ``tmp``."""

    def __init__(self, tmp: Path):
        self.canales = {"uno": Channel("uno", "Canal Uno", "https://tv.example/uno.m3u8", "tv", "t"),
                        "dos": Channel("dos", "Canal Dos", "https://tv.example/dos.m3u8", "tv", "t")}
        self.guia: dict[str, list[Programme]] = {"uno": [], "dos": []}
        settings = Settings(runtime_dir=tmp / "rt", cache_dir=tmp / "cache", data_dir=tmp / "data", idle_timeout=0,
                            workers=1)
        self.server = SimpleNamespace(settings=settings, sessions=SimpleNamespace(all=lambda: []))
        self.server.iptv = SimpleNamespace(ensure_loaded=self._loaded, get=self._get)
        self.server.epg = SimpleNamespace(locate=lambda ch: ("u", ch.id),
                                          store=SimpleNamespace(grid=self._grid))
        self.server.schedule = ScheduleService(self.server, self.server.iptv)
        self.series = SeriesService(self.server)
        self.server.series = self.series

    async def _loaded(self) -> None:
        return None

    def _get(self, cid: str) -> Channel:
        if cid not in self.canales:
            raise RpcError(-32004, "no existe el canal")
        return self.canales[cid]

    def _grid(self, _url: str, epg_id: str, a: float, b: float) -> list[Programme]:
        return [p for p in self.guia[epg_id] if p.stop > a and p.start < b]

    def pon(self, canal: str, start: float, titulo: str, dur: float = HORA) -> None:
        self.guia[canal].append(Programme(canal, start, start + dur, titulo))

    def regla(self, canal: str, titulo: str, **kw):
        return self.series.add(canal, self.canales[canal].name, titulo, **kw)

    def aplicar(self, now: float = NOW) -> int:
        return asyncio.run(self.series.apply(now))

    def franjas(self) -> list:
        return sorted(self.server.schedule.items.values(), key=lambda r: (r.channel["id"], r.start))


@pytest.fixture
def mundo(tmp_path: Path) -> Mundo:
    return Mundo(tmp_path)


def test_el_mismo_titulo_con_tilde_mayusculas_punto_medio_y_guion_casa(mundo: Mundo):
    variantes = ["Telediario: Edición", "TELEDIÁRIO - EDICIÓN", "telediario · edicion", "Telediario  Edición",
                 "Telediario – Edición", "Telediario — Edición", "Telediario | Edición"]
    assert len({title_key(v) for v in variantes}) == 1
    for n, v in enumerate(variantes):
        mundo.pon("uno", NOW + (n + 1) * 86400 - 6 * HORA, v)
    mundo.regla("uno", "TELEDIARIO · edición")
    assert mundo.aplicar() == len(variantes)
    assert len(mundo.franjas()) == len(variantes)


def test_titulo_parecido_pero_distinto_no_casa(mundo: Mundo):
    for n, titulo in enumerate(["Telediario 1", "Telediario 2", "Telediario", "Telediarios", "Telediario 2 Fin de semana",
                                "El Telediario 2"]):
        mundo.pon("uno", NOW + HORA * (n + 1), titulo)
    mundo.regla("uno", "Telediario 2")
    assert mundo.aplicar() == 1
    assert [f.programme["title"] for f in mundo.franjas()] == ["Telediario 2"]


def test_dos_canales_con_el_mismo_titulo_cada_regla_es_de_su_canal(mundo: Mundo):
    mundo.pon("uno", NOW + HORA, "Noticias")
    mundo.pon("dos", NOW + 2 * HORA, "Noticias")
    mundo.regla("uno", "Noticias")
    assert mundo.aplicar() == 1
    assert [f.channel["id"] for f in mundo.franjas()] == ["uno"]
    mundo.regla("dos", "noticias")                      # otra regla, otro canal: no es «la misma regla otra vez»
    assert len(mundo.series.rules) == 2 and mundo.aplicar() == 1
    assert [(f.channel["id"], f.rule) for f in mundo.franjas()] == [
        ("dos", next(r.id for r in mundo.series.rules.values() if r.channel_id == "dos")),
        ("uno", next(r.id for r in mundo.series.rules.values() if r.channel_id == "uno"))]


def test_refrescar_la_guia_con_la_misma_emision_no_duplica_aunque_cambie_el_texto(mundo: Mundo):
    mundo.pon("uno", NOW + HORA, "Cine: Estreno")
    mundo.regla("uno", "cine estreno")
    assert mundo.aplicar() == 1
    # refresco: la emisión llega otra vez (mismo inicio), con otra grafía y con el fin corrido unos segundos
    mundo.guia["uno"] = [Programme("uno", NOW + HORA, NOW + 2 * HORA + 30, "CINE · ESTRENO")]
    assert mundo.aplicar() == 0 and mundo.aplicar() == 0
    assert len(mundo.franjas()) == 1
    # una cancelada a mano no resucita con el refresco
    rec = mundo.franjas()[0]
    asyncio.run(mundo.server.schedule.cancel(rec.id))
    assert rec.status == "cancelled" and mundo.aplicar() == 0 and len(mundo.franjas()) == 1


def test_un_programa_que_empieza_dentro_de_tres_minutos_se_graba(mundo: Mundo):
    mundo.pon("uno", NOW + 180, "Última hora", 1800)
    mundo.pon("uno", NOW - 5, "Última hora", 1800)      # este ya ha empezado: no (se graba con «lo que queda»)
    mundo.regla("uno", "Última hora")
    assert mundo.aplicar() == 1
    (f,) = mundo.franjas()
    assert f.status == "scheduled" and f.start == NOW + 180


def test_borrar_la_serie_no_cancela_lo_grabado_ni_la_grabacion_en_curso(mundo: Mundo):
    for n in range(3):
        mundo.pon("uno", NOW + HORA * (n + 1), "Serie X")
    r = mundo.regla("uno", "Serie X")
    assert mundo.aplicar() == 3
    a, b, c = mundo.franjas()
    a.status, a.files = "done", ["/tmp/a.mkv"]
    b.status = "recording"
    mundo.series.remove(r.id)
    assert mundo.series.rules == {} and not mundo.series.path.read_text(encoding="utf-8").strip("[] \n")
    assert [f.status for f in mundo.franjas()] == ["done", "recording", "scheduled"]
    assert mundo.aplicar() == 0                          # sin regla no se programa nada más

    async def termina():                                  # la que estaba grabando termina con normalidad
        mundo.server.schedule._finish(b, "done", "")
        await asyncio.sleep(0)

    asyncio.run(termina())
    assert [f.status for f in mundo.franjas()] == ["done", "done", "scheduled"]
    with pytest.raises(RpcError):
        mundo.series.remove(r.id)                          # quitar dos veces no rompe nada: avisa


def test_serie_de_lunes_a_viernes_no_graba_el_sabado_ni_el_domingo(mundo: Mundo):
    def local(dia: int, h: int) -> float:
        return dt.datetime(2026, 10, dia, h, 0).timestamp()

    for dia in (3, 4, 5, 6):                             # sáb 3, dom 4, lun 5, mar 6
        mundo.pon("uno", local(dia, 20), "Informativo")
    mundo.regla("uno", "Informativo", repeat="weekdays")
    assert mundo.aplicar() == 2
    assert [dt.datetime.fromtimestamp(f.start).weekday() for f in mundo.franjas()] == [0, 1]


def test_serie_de_fin_de_semana_solo_graba_el_dia_que_toca(mundo: Mundo):
    for dia in (2, 3, 4, 5):                             # vie, sáb, dom, lun
        mundo.pon("uno", dt.datetime(2026, 10, dia, 20, 0).timestamp(), "Deporte")
    mundo.regla("uno", "Deporte", repeat="weekly", days=[5])
    assert mundo.aplicar() == 1
    assert dt.datetime.fromtimestamp(mundo.franjas()[0].start).weekday() == 5


def test_la_regla_sin_titulo_o_con_repeticion_mala_se_rechaza(mundo: Mundo):
    for kw in ({"titulo": " : - "}, {"titulo": "Algo", "repeat": "monthly"}, {"titulo": "Algo", "repeat": "weekly"}):
        titulo = kw.pop("titulo")
        with pytest.raises(RpcError):
            mundo.regla("uno", titulo, **kw)
    assert mundo.series.rules == {}


def test_canal_que_ya_no_esta_en_las_listas_deja_la_regla_esperando(mundo: Mundo):
    mundo.pon("uno", NOW + HORA, "Algo")
    mundo.regla("uno", "Algo")
    del mundo.canales["uno"]
    assert mundo.aplicar() == 0 and len(mundo.series.rules) == 1


# -- idempotencia del arranque -----------------------------------------------------------------------------------


def test_matar_mpvd_a_mitad_de_una_grabacion_y_arrancar_otra_vez_no_duplica_ni_pierde(tmp_path: Path):
    a = Mundo(tmp_path)
    for n in range(3):
        a.pon("uno", NOW + HORA * (n + 1), "Serie X")
    a.regla("uno", "Serie X")
    assert a.aplicar() == 3
    en_curso, pendiente, _ = a.franjas()
    en_curso.status, en_curso.started_at = "recording", NOW + HORA
    a.server.schedule.save()                  # lo que habría en disco al morir mpvd (sin cierre limpio: no hay close())
    ids = {f.id for f in a.franjas()}

    b = Mundo(tmp_path)                       # arranque nuevo: lee iptv-schedule.json e iptv-series.json
    b.guia = a.guia
    b.server.schedule.recover(NOW + HORA + 600)
    assert {f.id for f in b.franjas()} == ids
    assert [f.status for f in b.franjas()] == ["scheduled", "scheduled", "scheduled"]   # la interrumpida se retoma
    assert b.franjas()[0].message == "se retoma tras un cierre de mpvd"
    assert len(b.series.rules) == 1 and b.server.schedule.busy()
    assert b.aplicar(NOW + HORA + 600) == 0 and b.aplicar(NOW + HORA + 600) == 0    # el repaso no duplica
    assert {f.id for f in b.franjas()} == ids and pendiente.id in ids


def test_arrancar_dos_veces_seguidas_deja_lo_mismo(tmp_path: Path):
    a = Mundo(tmp_path)
    a.pon("uno", NOW + HORA, "Serie X")
    a.regla("uno", "Serie X")
    a.aplicar()
    antes = a.server.schedule.path.read_text(encoding="utf-8")
    for _ in range(2):
        b = Mundo(tmp_path)
        b.guia = a.guia
        b.server.schedule.recover(NOW)
        b.aplicar()
    assert [f.id for f in b.franjas()] == [f.id for f in a.franjas()]
    assert b.server.schedule.path.read_text(encoding="utf-8") == antes


# -- guía de varios días ---------------------------------------------------------------------------------------


def test_guia_dia_sin_datos_dia_vacio_y_ultimo_dia_del_horizonte(tmp_path: Path):
    import asyncio as aio
    import time

    from mpvd.client import MpvdClient
    from tests.test_iptv_series import DAY, boot, epg_xml

    t0 = float(int(time.time()) // 3600 * 3600) + 3600
    ultimo = t0 + 3 * DAY
    # el día +1 y el +2 no traen nada; el +3 trae un programa que acaba pasada la medianoche
    files = {"/epg.xml.gz": epg_xml([("Uno.TV", t0, t0 + 3600, "Hoy"),
                                     ("Uno.TV", ultimo, ultimo + 7200, "Madrugada final")])}
    server, httpd = boot(tmp_path, files)

    async def go():
        await server.start()
        try:
            async with MpvdClient(str(server.settings.socket_path)) as c:
                uno = next(x["id"] for x in (await c.call("iptv.channels", {"source": "tdt_tv", "compact": True}))["items"]
                           if x["name"] == "Canal Uno")
                await c.call("iptv.epg.refresh", {"force": True, "wait": True})
                vacio = await c.call("iptv.epg.channel", {"id": uno, "start": t0 + DAY, "hours": 24})
                lejos = await c.call("iptv.epg.channel", {"id": uno, "start": t0 + 30 * DAY, "hours": 24})
                pasado = await c.call("iptv.epg.channel", {"id": uno, "start": t0 - 40 * DAY, "hours": 1})
                cuatro = await c.call("iptv.epg.channel", {"id": uno, "start": t0 - 1800, "hours": 96})
                dia3 = await c.call("iptv.epg.channel", {"id": uno, "start": ultimo - 1800, "hours": 24})
                prog = dia3["programmes"][0]
                rec = await c.call("iptv.schedule.add", {"channel": uno, "start": prog["start"], "stop": prog["stop"],
                                                        "title": prog["title"], "programme": prog})
                tras = await c.call("iptv.epg.channel", {"id": uno, "start": ultimo - 1800, "hours": 24})
                return vacio, lejos, pasado, cuatro, dia3, rec, tras
        finally:
            await server.stop()
            httpd.shutdown()

    vacio, lejos, pasado, cuatro, dia3, rec, tras = aio.run(go())
    for r in (vacio, lejos, pasado):
        assert r["programmes"] == [] and r["has_guide"] is True and r["epg_id"] == "Uno.TV"
    assert [p["title"] for p in cuatro["programmes"]] == ["Hoy", "Madrugada final"]
    assert [p["title"] for p in dia3["programmes"]] == ["Madrugada final"]
    assert rec["status"] == "scheduled" and rec["start"] == ultimo and rec["stop"] == ultimo + 7200
    assert tras["programmes"][0]["scheduled"] is True


def test_cambiar_de_dia_con_la_lista_vacia_no_revienta_el_canal_sin_guia(tmp_path: Path):
    import asyncio as aio

    from mpvd.client import MpvdClient
    from tests.test_iptv_series import boot

    server, httpd = boot(tmp_path, {})          # la lista de canales sirve, pero la guía no existe (404)

    async def go():
        await server.start()
        try:
            async with MpvdClient(str(server.settings.socket_path)) as c:
                uno = next(x["id"] for x in (await c.call("iptv.channels", {"source": "tdt_tv", "compact": True}))["items"]
                           if x["name"] == "Canal Uno")
                await c.call("iptv.epg.refresh", {"force": True, "wait": True})
                return [await c.call("iptv.epg.channel", {"id": uno, "start": 1.8e9 + n * 86400, "hours": 24})
                        for n in range(4)]
        finally:
            await server.stop()
            httpd.shutdown()

    for r in aio.run(go()):
        assert r["programmes"] == []
