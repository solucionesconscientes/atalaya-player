"""F2 · el enlace no se da por bueno hasta que enruta de verdad (H25).

cloudflared entrega la dirección a los 6-8 s, pero la dirección no enruta hasta pasados ~60 s. F2 añade la
comprobación por DNS-over-HTTPS (dos de tres resolvedores públicos) y, solo después, una petición HTTP a la raíz
del túnel. Estas pruebas fijan el orden y el contrato: con DNS pero sin HTTP no se entrega nada; sin DNS tampoco,
y la sala lo dice.
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from mpvd.config import Settings
from mpvd.server import MpvdServer
from mpvd.share import service as service_mod
from mpvd.share import tunnel as tunnel_mod
from mpvd.share.rooms import Room
from mpvd.share.service import RoomRuntime, ShareService

URL = "https://sala-de-prueba.trycloudflare.com"


def make_service(tmp_path) -> ShareService:  # type: ignore[no-untyped-def]
    server = MpvdServer(Settings(runtime_dir=tmp_path / "rt", cache_dir=tmp_path / "cache",
                                 data_dir=tmp_path / "data", idle_timeout=0, workers=1))
    return server.share


def make_runtime(tmp_path) -> RoomRuntime:  # type: ignore[no-untyped-def]
    return RoomRuntime(room=Room.new("sesion", 600), session_id=None, dir=tmp_path / "sala")


class FakeTunnel:
    name = "cloudflared"

    def __init__(self, url: str = URL):
        self.url = url
        self.started = False

    async def start(self, local_port: int) -> str:
        self.started = True
        return self.url

    async def stop(self) -> None:
        pass


def dns_result(answered: tuple[str, ...], addresses: tuple[str, ...] = ()) -> tunnel_mod.DnsResult:
    return tunnel_mod.DnsResult(host="sala-de-prueba.trycloudflare.com", answered=answered, at=time.time(),
                                addresses=addresses)


def fast(monkeypatch, seconds: float = 0.6) -> None:
    monkeypatch.setattr(service_mod, "TUNNEL_WARM_MAX", seconds)
    monkeypatch.setattr(service_mod, "TUNNEL_PROBE_EVERY", 0.05)
    monkeypatch.delenv("MPVD_SHARE_TUNNEL_PROBE", raising=False)


def test_dns_dice_que_si_pero_el_http_todavia_no_y_el_enlace_no_se_entrega(tmp_path, monkeypatch):
    """El caso que importa: el nombre ya resuelve (Cloudflare lo publica al crear el túnel) pero la raíz todavía
    no contesta porque el túnel aún no enruta. No se copia ni se anuncia el enlace."""
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    svc.tunnel = FakeTunnel()
    svc.tunnel_requested = time.monotonic()
    fast(monkeypatch)
    events = []

    async def dns_ok(host, *args, **kwargs):
        return dns_result(("1.1.1.1", "8.8.8.8", "9.9.9.9"))

    monkeypatch.setattr(tunnel_mod, "resolve_public", dns_ok)
    monkeypatch.setattr(service_mod, "url_answers", lambda url, address=None: False)
    svc._host_push = lambda rt_, kind, text="", **extra: events.append(kind)

    asyncio.run(svc._open_tunnel(rt))

    assert svc.tunnel_state == "failed"
    assert svc.public_url is None and svc.pending_url is None
    assert svc.base_url().startswith("http://"), "mientras no enruta no se reparte la dirección pública"
    assert "link-ready" not in events and rt.invited is False
    assert "contestar" in svc.tunnel_error


def test_los_tres_resolvedores_dicen_que_no_y_se_dice(tmp_path, monkeypatch):
    """Sin DNS no hay ni una petición HTTP: se espera al corte y la sala lo cuenta, en vez de entregar un enlace
    que nadie va a poder abrir."""
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    svc.tunnel = FakeTunnel()
    svc.tunnel_requested = time.monotonic()
    fast(monkeypatch)
    events = []
    probed = []

    async def dns_no(host, *args, **kwargs):
        return dns_result(())

    monkeypatch.setattr(tunnel_mod, "resolve_public", dns_no)
    monkeypatch.setattr(service_mod, "url_answers", lambda url, address=None: probed.append(url) or True)
    svc._host_push = lambda rt_, kind, text="", **extra: events.append(kind)

    asyncio.run(svc._open_tunnel(rt))

    assert svc.tunnel_state == "failed"
    assert svc.public_url is None and rt.invited is False
    assert "link-ready" not in events
    assert "resolvedor" in svc.tunnel_error
    assert probed == [], "sin resolver no se prueba el HTTP: sería una petición a ciegas"


def test_con_dns_y_http_el_enlace_queda_listo_y_se_mide(tmp_path, monkeypatch, caplog):
    """Camino bueno: dos de tres resolvedores contestan, la raíz contesta y solo entonces se anuncia el enlace,
    con el tiempo total y el de cada etapa en el log (campos, no una línea suelta)."""
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    svc.tunnel = FakeTunnel()
    svc.tunnel_requested = time.monotonic()
    fast(monkeypatch)
    events = []

    async def dns_ok(host, *args, **kwargs):
        return dns_result(("1.1.1.1", "8.8.8.8"), ("104.16.0.1",))

    seen: list[str | None] = []

    def http(url, address=None):
        seen.append(address)
        return True

    monkeypatch.setattr(tunnel_mod, "resolve_public", dns_ok)
    monkeypatch.setattr(service_mod, "url_answers", http)
    svc._host_push = lambda rt_, kind, text="", **extra: events.append(kind)

    with caplog.at_level(logging.INFO, logger="mpvd.share"):
        asyncio.run(svc._open_tunnel(rt))

    assert svc.tunnel_state == "ready"
    assert svc.public_url == URL and svc.pending_url is None
    assert isinstance(svc.tunnel_ready_s, int) and svc.tunnel_ready_s >= 0
    assert "link-ready" in events and rt.invited is True
    record = next(r for r in caplog.records if getattr(r, "tunnel_total_s", None) is not None)
    assert record.tunnel_start_s >= 0 and record.tunnel_dns_s >= 0 and record.tunnel_http_s >= 0
    assert record.tunnel_dns_resolvers == ["1.1.1.1", "8.8.8.8"]
    assert seen == ["104.16.0.1"], "el HTTP va a la IP que dio el DoH, no al DNS del sistema"


def test_el_tope_de_peticiones_en_vuelo_descarta_con_429_y_libera_la_plaza():
    """F3 · con el invitado sondeando por el túnel, el servidor no deja crecer las peticiones en vuelo sin límite:
    la que llega con el tope lleno se descarta (429, lo que la página convierte en aviso) y la plaza vuelve al
    terminar la respuesta que la ocupaba."""
    from mpvd.remote.http import HttpServer, Response

    gate = asyncio.Event()

    async def handler(req):  # type: ignore[no-untyped-def]
        if req.path == "/stream":
            async def chunks():
                await gate.wait()
                yield b"ok"
            return Response(200, {}, b"", stream=chunks())
        return Response.text("ok")

    async def run() -> None:
        server = HttpServer(handler, name="test", max_inflight=1)
        await server.start("127.0.0.1", 0)
        try:
            first, w1 = await asyncio.open_connection("127.0.0.1", server.port)
            w1.write(b"GET /stream HTTP/1.1\r\nHost: x\r\n\r\n")
            await w1.drain()
            assert b"200" in await first.readuntil(b"\r\n\r\n")

            second, w2 = await asyncio.open_connection("127.0.0.1", server.port)
            w2.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            await w2.drain()
            assert b"429" in await second.readuntil(b"\r\n\r\n")
            assert b'"busy": true' in await second.read()
            w2.close()

            gate.set()
            assert await first.read() == b"ok"
            w1.close()
            await w1.wait_closed()

            third, w3 = await asyncio.open_connection("127.0.0.1", server.port)
            w3.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            await w3.drain()
            assert b"200" in await third.readuntil(b"\r\n\r\n")
            w3.close()
            await w3.wait_closed()
        finally:
            await server.stop()

    asyncio.run(run())


class _FakeStream:
    """Lo mínimo de un relay para `_relay_alive`: id, estado y una lista que existe en disco."""

    def __init__(self, sid: str, folder):  # type: ignore[no-untyped-def]
        self.id = sid
        self.dir = folder
        self.status = "running"

    playlist_name = "index.m3u8"

    @property
    def playlist(self):  # type: ignore[no-untyped-def]
        return self.dir / self.playlist_name


def _fake_relay(monkeypatch, svc, rt):  # type: ignore[no-untyped-def]
    started: list[list] = []

    async def fake_start(rt_, inputs, audio_index, probes=None):
        sid = f"s{len(started) + 1}"
        d = rt_.dir / sid
        d.mkdir(parents=True, exist_ok=True)
        (d / "index.m3u8").write_text("#EXTM3U\n#EXT-X-ENDLIST\n", encoding="utf-8")
        st = _FakeStream(sid, d)
        rt_.streams[sid] = st
        started.append(inputs)
        return st

    monkeypatch.setattr(svc, "_start_stream", fake_start)
    svc._send_media = lambda rt_: None       # type: ignore[method-assign]
    svc._media_progress = lambda rt_: None   # type: ignore[method-assign]
    return started


def test_el_relay_se_rehace_si_el_que_habia_ya_no_existe(tmp_path, monkeypatch):
    """F6 · el invitado pidió el relay cuando el directo falló, pero para entonces su lista ya no estaba (se
    evictó o el proceso murió). `api/relay` devolvía la misma URL muerta y el invitado seguía en negro: ahora se
    detecta y se rehace en el sitio, sin recargar la sala."""
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    rt.raw = {"time-pos": 42.0}
    rt.media_key = ("/cine/peli.mkv", None)
    rt.media = {"kind": "file", "local": "/cine/peli.mkv", "url": "/s/sala/file?v=x", "browser": "direct",
                "relay_url": "/s/sala/media/viejo/index.m3u8", "relay_stream": "viejo"}
    started = _fake_relay(monkeypatch, svc, rt)

    first = asyncio.run(svc.relay())

    assert len(started) == 1 and started[0][0].start == 42.0
    assert first["relay_stream"] == "s1" and first["relay_url"].endswith("/s1/index.m3u8")
    # vivo: otra petición no arranca otro ffmpeg
    again = asyncio.run(svc.relay())
    assert len(started) == 1 and again["relay_url"] == first["relay_url"]


def test_el_relay_de_un_video_web_se_rehace_y_cambia_la_url_que_reproduce_la_pagina(tmp_path, monkeypatch):
    """F6 · un vídeo que solo se ve por relay (`kind: hls`) también puede quedarse sin lista. La página reproduce
    `media.url`, así que al rehacerlo hay que cambiar las dos: la URL y el id del stream."""
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    rt.raw = {"time-pos": 10.0}
    rt.media_key = ("https://sitio.example/video.mp4", None)
    rt.info = None
    rt.media = {"kind": "hls", "url": "/s/sala/media/viejo/index.m3u8", "stream": "viejo",
                "source": "web", "offset": 0.0}
    started = _fake_relay(monkeypatch, svc, rt)

    rebuilt = asyncio.run(svc.relay())

    assert len(started) == 1 and started[0][0].url == "https://sitio.example/video.mp4"
    assert rebuilt["stream"] == "s1" and rebuilt["url"].endswith("/s1/index.m3u8")
    assert rebuilt["offset"] == 10.0


def test_el_relay_de_una_url_directa_muerta_no_se_confunde_con_uno_vivo(tmp_path, monkeypatch):
    """F6 · si el stream anterior existe pero ffmpeg falló, no vale: se rehace. Si está vivo, se reutiliza."""
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    rt.raw = {}
    rt.media_key = ("https://sitio.example/v.mp4", None)
    rt.info = None
    rt.media = {"kind": "direct", "url": "https://sitio.example/v.mp4", "path": "https://sitio.example/v.mp4",
                "relay_url": "/s/sala/media/viejo/index.m3u8", "relay_stream": "viejo"}
    started = _fake_relay(monkeypatch, svc, rt)
    dead = _FakeStream("viejo", rt.dir / "viejo")
    dead.status = "failed"
    rt.streams["viejo"] = dead

    rebuilt = asyncio.run(svc.relay())

    assert len(started) == 1 and rebuilt["relay_stream"] == "s1"


def test_el_menu_sabe_cuanto_lleva_preparando_y_si_puede_reintentar(tmp_path):
    """El menú no puede enseñar «preparando…» mudo: publica los segundos que lleva y si hay algo que reintentar.
    Sin nada puesto, «nada todavía» no es un fallo y no se ofrece reintentar."""
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    rt.raw = {"path": "/tmp/peli.mkv"}
    rt.media = {"kind": "preparing", "title": "Peli"}
    rt.media_since = time.monotonic() - 12
    m = svc._media_public(rt)
    assert m["elapsed"] >= 12 and m["retry"] is True

    rt.media = {"kind": "none", "reason": "solo se retransmiten archivos de este equipo o vídeos de internet"}
    assert svc._media_public(rt)["retry"] is True

    rt.raw = {}
    assert svc._media_public(rt)["retry"] is False
    assert svc.retry_media()["media"]["retry"] is False


# -- B · el aforo sale de la subida medida (la medida va simulada: aquí no hay red) ----------------------------


def _con_subida(monkeypatch, tmp_path, mbps, kbps=None):  # type: ignore[no-untyped-def]
    from mpvd.share import uplink as uplink_mod
    calls: list[int] = []
    monkeypatch.setattr(uplink_mod, "measure", lambda *a, **k: calls.append(1) or mbps)
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    if kbps:
        svc._relay_kbps = lambda rt_: kbps       # type: ignore[method-assign]
    asyncio.run(svc._size_room(rt))
    return svc, rt, calls


def test_con_167_mbps_y_720p_caben_doce_o_mas_y_el_estado_lo_publica(tmp_path, monkeypatch):
    svc, rt, _ = _con_subida(monkeypatch, tmp_path, 167.0)      # sin relay: el 720 p recodificado (2660 kb/s)
    assert rt.room.suggested >= 12 and rt.room.max_guests == rt.room.suggested
    st = svc._capacity_status(rt)
    assert st == {"subida": "167 Mb/s", "subida_mbps": 167.0, "aforo_sugerido": rt.room.suggested,
                  "aforo": rt.room.max_guests}


def test_con_10_mbps_caben_dos_o_tres(tmp_path, monkeypatch):
    svc, rt, _ = _con_subida(monkeypatch, tmp_path, 10.0)
    assert rt.room.suggested in (2, 3) and rt.room.max_guests == rt.room.suggested
    assert rt.room.usable_mbps == 7.0     # el 70 % de lo medido


def test_el_aforo_nunca_baja_de_uno_y_se_recalcula_con_el_bitrate_del_relay(tmp_path, monkeypatch):
    svc, rt, _ = _con_subida(monkeypatch, tmp_path, 1.0)
    assert rt.room.max_guests == 1
    svc.uplink = (20.0, time.monotonic())
    svc._relay_kbps = lambda rt_: 1360       # type: ignore[method-assign]   (la variante de 480 p, con audio)
    svc._apply_capacity(rt)
    assert rt.room.max_guests == int(20 * 0.7 * 1000 // 1360)


def test_si_la_medida_falla_no_se_inventa_nada(tmp_path, monkeypatch):
    svc, rt, calls = _con_subida(monkeypatch, tmp_path, None)
    default = rt.room.max_guests
    assert default == Room.new("s", 600).max_guests            # el valor por defecto de siempre
    assert svc._capacity_status(rt) == {"subida": "sin dato", "subida_mbps": None, "aforo_sugerido": None,
                                        "aforo": default}
    asyncio.run(svc._size_room(rt))                            # un fallo no se reintenta a cada sala
    assert len(calls) == 1


def test_la_medida_se_guarda_una_hora(tmp_path, monkeypatch):
    svc, rt, calls = _con_subida(monkeypatch, tmp_path, 50.0)
    asyncio.run(svc._size_room(make_runtime(tmp_path)))
    assert len(calls) == 1
    svc.uplink = (50.0, time.monotonic() - 3601)
    asyncio.run(svc._uplink())
    assert len(calls) == 2


def test_una_sala_publica_con_numero_elegido_lo_conserva_y_dice_lo_que_cabria(tmp_path, monkeypatch):
    from mpvd.share import uplink as uplink_mod
    monkeypatch.setattr(uplink_mod, "measure", lambda *a, **k: 100.0)
    svc = make_service(tmp_path)
    rt = RoomRuntime(room=Room.new("s", 600, mode="public", max_viewers=5), session_id=None, dir=tmp_path / "p")
    svc.rt = rt
    asyncio.run(svc._size_room(rt))
    assert rt.room.max_guests == 5 and rt.room.suggested > 5


def test_quien_no_cabe_recibe_429_con_el_motivo(tmp_path, monkeypatch):
    from mpvd.share.rooms import JoinError
    svc, rt, _ = _con_subida(monkeypatch, tmp_path, 10.0)
    room = rt.room
    for n in range(room.max_guests):
        room.join(room.token, f"g{n}", "10.0.0.1", now=1.0)
    with pytest.raises(JoinError) as e:
        room.join(room.token, "otro", "10.0.0.2", now=1.0)
    assert e.value.status == 429
    assert e.value.message == f"la sala está llena: {room.max_guests} de {room.max_guests} (tu conexión aguanta ~7 Mb/s)"


def test_la_medida_real_cronometra_la_subida_contra_un_servidor_local():
    """`uplink.measure` sin simular, contra un servidor del propio test (nada sale a internet)."""
    import http.server
    import threading

    from mpvd.share import uplink as uplink_mod

    class Up(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200 if self.path == "/__up" else 500)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):  # type: ignore[no-untyped-def]
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Up)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        assert uplink_mod.measure(base + "/__up") > 1
        assert uplink_mod.measure(base + "/otro") is None            # un 5xx no es una medida
        assert uplink_mod.measure("http://127.0.0.1:1/__up", timeout=2) is None
    finally:
        srv.shutdown()
        srv.server_close()
