"""Un bucle de mpvd parado hace caducar todas las llamadas de mpv («timeout waiting for mpvd»): el vigía lo escribe en el
log con la pila de lo que lo bloquea, para que un log de Ser baste para encontrarlo."""

from __future__ import annotations

import asyncio
import logging
import time

from mpvd.server import watch_loop_lag


def bloquea_el_bucle(segundos: float) -> None:
    time.sleep(segundos)


def test_bucle_parado_deja_la_pila_en_el_log(caplog):
    async def main() -> None:
        stop = watch_loop_lag(asyncio.get_running_loop(), limit=0.3)
        await asyncio.sleep(0.2)
        bloquea_el_bucle(0.9)
        await asyncio.sleep(0.2)
        stop.set()

    with caplog.at_level(logging.WARNING, logger="mpvd.server"):
        asyncio.run(main())
    textos = [r.getMessage() for r in caplog.records]
    assert any("parado" in t and "bloquea_el_bucle" in t for t in textos), textos


def test_bucle_sano_no_avisa(caplog):
    async def main() -> None:
        stop = watch_loop_lag(asyncio.get_running_loop(), limit=0.3)
        await asyncio.sleep(0.8)
        stop.set()

    with caplog.at_level(logging.WARNING, logger="mpvd.server"):
        asyncio.run(main())
    assert not [r for r in caplog.records if "parado" in r.getMessage()]
