"""0.1.20 · «timeout waiting for mpvd (ytdl.presets)»: la detección de la tarjeta gráfica (vainfo + ffmpeg) se hace
una vez y fuera del bucle, y la pantalla no la espera más del plazo que se le dé."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

from mpvd.ytdl import service as svc


def test_hw_caps_lento_no_bloquea_y_se_mira_una_vez(monkeypatch):
    llamadas = []
    suelta = threading.Event()

    def lenta():
        llamadas.append(1)
        suelta.wait(5)
        return {"available": True, "codecs": ["h264"]}

    monkeypatch.setattr(svc.hwencode, "detect", lenta)
    s = SimpleNamespace(_hw_task=None)

    async def main():
        t0 = time.monotonic()
        rapido = await svc.YtdlService.hw_caps(s, wait=0.2)
        assert time.monotonic() - t0 < 1.5 and rapido["available"] is False
        suelta.set()
        caps = await svc.YtdlService.hw_caps(s)
        assert caps["available"] is True
        assert (await svc.YtdlService.hw_caps(s, wait=0.2))["available"] is True

    asyncio.run(main())
    assert len(llamadas) == 1
