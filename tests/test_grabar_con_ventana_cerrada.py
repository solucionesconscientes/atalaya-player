"""¿Hace falta tener Atalaya abierto para que grabe? No: la grabación programada vive en mpvd, que (1) se lanza en
su propia sesión, sin terminal ni proceso padre del que depender, y (2) no se apaga por inactividad mientras haya una
grabación pendiente o una regla de «grabar siempre»."""

from __future__ import annotations

import asyncio
import os
import sys
import time

import pytest

from mpvd.__main__ import _ping, spawn_daemon
from mpvd.client import rpc_call
from mpvd.config import Settings
from mpvd.iptv.series import Rule
from mpvd.iptv.sources import Source
from mpvd.server import MpvdServer


@pytest.mark.skipif(sys.platform == "win32", reason="las sesiones son de POSIX; en Windows va DETACHED_PROCESS")
def test_el_demonio_se_lanza_en_su_propia_sesion(tmp_path):
    s = Settings(runtime_dir=tmp_path / "rt", cache_dir=tmp_path / "cache", data_dir=tmp_path / "data",
                 idle_timeout=0, workers=1)
    proc = spawn_daemon(s)
    try:
        deadline = time.monotonic() + 30
        while not _ping(s, timeout=1.0):
            assert time.monotonic() < deadline, "mpvd no arrancó"
            time.sleep(0.2)
        # líder de su propia sesión y de su propio grupo: cerrar la ventana (o la terminal) de quien lo lanzó no le
        # envía ninguna señal, y no hay ningún proceso del reproductor del que cuelgue
        assert os.getsid(proc.pid) == proc.pid != os.getsid(0)
        assert os.getpgid(proc.pid) == proc.pid
    finally:
        if _ping(s):
            rpc_call(s.endpoint, "shutdown")
        proc.wait(timeout=15)


def _server(tmp_path) -> MpvdServer:
    return MpvdServer(Settings(runtime_dir=tmp_path / "rt", cache_dir=tmp_path / "cache", data_dir=tmp_path / "data",
                               idle_timeout=1, workers=1),
                      iptv_sources=[Source("tdt_tv", "TV", "file:///nonexistent.m3u", "tv", "es", country="es")])


def test_no_se_apaga_por_inactividad_con_una_regla_o_una_grabacion_pendiente(tmp_path):
    async def go():
        server = _server(tmp_path)
        await server.start()
        try:
            server.series.rules["r1"] = Rule(id="r1", channel_id="c", channel_name="C", title="Telediario",
                                             key="telediario")
            server.last_activity = 0.0                       # sin sesiones ni clientes desde hace mucho
            await asyncio.sleep(7)                           # el vigilante mira cada 5 s
            con_regla = not server._stop.is_set()
            server.series.rules.clear()
            await asyncio.sleep(7)
            sin_nada = server._stop.is_set()
            return con_regla, sin_nada
        finally:
            await server.stop()

    con_regla, sin_nada = asyncio.run(go())
    assert con_regla is True      # una regla de «grabar siempre» mantiene vivo a mpvd
    assert sin_nada is True       # y sin nada pendiente sí se apaga a los 10 min (aquí 1 s): el control del test
