"""El enlace de la sala local no se da por bueno hasta que la sala contesta en su dirección.

Un equipo con cortafuegos activo deja la sala escuchando bien pero tira lo que entra: el enlace salía igual y al
invitado se le quedaba cargando. Aquí se fija que se comprueba antes de entregarlo, que el estado lo cuenta
(`reachable`, `firewall`) y que un enlace que no contesta no se copia ni se anuncia.
"""

from __future__ import annotations

import asyncio
import http.server
import socket
import threading
import time

from mpvd.share import service as service_mod
from mpvd.share.rooms import Room
from mpvd.share.service import RoomRuntime, ShareService
from test_share_service import FakeTunnel, make_runtime, make_service

FIREWALL = {"tool": "ufw", "port": 8791, "subnet": "192.168.1.0/24",
            "command": "sudo ufw allow from 192.168.1.0/24 to any port 8791 proto tcp comment 'mpv-uos compartir'"}


def abierta(tmp_path, monkeypatch, contesta: bool) -> tuple[ShareService, RoomRuntime, list[str]]:
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    rt.media = {"kind": "hls"}                      # hay algo que compartir: solo falta saber si el enlace llega
    svc.rt = rt
    svc.firewall = FIREWALL
    events: list[str] = []
    svc._host_push = lambda rt_, kind, text="", **extra: events.append(kind)
    monkeypatch.setattr(service_mod, "local_answers", lambda url, timeout=2.0: contesta)
    return svc, rt, events


def test_local_answers_distingue_una_sala_que_contesta_de_un_puerto_cerrado():
    class Ok(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(404 if self.path == "/s/nada" else 200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Ok)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        assert service_mod.local_answers(f"http://127.0.0.1:{port}/s/sala")
        assert service_mod.local_answers(f"http://127.0.0.1:{port}/s/nada"), "un 404 también es una respuesta"
    finally:
        server.shutdown()
        server.server_close()
    with socket.socket() as s:                      # un puerto libre que nadie escucha
        s.bind(("127.0.0.1", 0))
        libre = s.getsockname()[1]
    assert not service_mod.local_answers(f"http://127.0.0.1:{libre}/s/sala")


def test_local_answers_corta_a_los_dos_segundos_si_el_cortafuegos_tira_el_paquete():
    """Un DROP no devuelve rechazo: la conexión se queda esperando. Un servidor que acepta y no contesta lo imita."""
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        t0 = time.monotonic()
        assert not service_mod.local_answers(f"http://127.0.0.1:{srv.getsockname()[1]}/s/sala", timeout=0.5)
        assert time.monotonic() - t0 < 2


def test_si_la_sala_contesta_queda_alcanzable_y_se_entrega_la_invitacion(tmp_path, monkeypatch):
    svc, rt, events = abierta(tmp_path, monkeypatch, contesta=True)
    assert asyncio.run(svc.check_reach(rt)) is True
    svc._maybe_invite(rt)
    assert svc.reachable is True and rt.invited is True and "link-ready" in events
    assert svc.status()["reachable"] is True


def test_si_no_contesta_el_estado_lo_dice_con_el_cortafuegos_y_no_se_anuncia_el_enlace(tmp_path, monkeypatch):
    svc, rt, events = abierta(tmp_path, monkeypatch, contesta=False)
    assert asyncio.run(svc.check_reach(rt)) is False
    svc._maybe_invite(rt)
    st = svc.status()
    assert st["reachable"] is False and st["firewall"]["command"] == FIREWALL["command"]
    assert rt.invited is False and "link-ready" not in events


def test_antes_de_comprobar_tampoco_se_anuncia(tmp_path, monkeypatch):
    svc, rt, events = abierta(tmp_path, monkeypatch, contesta=True)
    svc._maybe_invite(rt)                           # reachable sigue en None: nadie ha preguntado todavía
    assert svc.status()["reachable"] is None and rt.invited is False and events == []


def test_volver_a_comprobar_entrega_la_invitacion_cuando_ya_contesta(tmp_path, monkeypatch):
    svc, rt, events = abierta(tmp_path, monkeypatch, contesta=False)
    asyncio.run(svc.check_reach(rt))
    monkeypatch.setattr(service_mod, "local_answers", lambda url, timeout=2.0: True)   # el usuario abrió el puerto
    monkeypatch.setattr(service_mod, "firewall_hint", lambda *a, **k: FIREWALL)
    st = asyncio.run(svc.retry_reach())
    assert st["reachable"] is True and rt.invited is True and "link-ready" in events and "reach" in events


def test_con_el_tunel_listo_el_enlace_publico_vale_aunque_la_red_local_no_conteste(tmp_path, monkeypatch):
    svc, rt, events = abierta(tmp_path, monkeypatch, contesta=False)
    svc.tunnel, svc.tunnel_state = FakeTunnel(), "ready"
    svc.public_url = "https://sala-de-prueba.trycloudflare.com"
    asyncio.run(svc.check_reach(rt))
    svc._maybe_invite(rt)
    assert svc.reachable is False and rt.invited is True


def test_cerrar_la_sala_borra_el_alcance(tmp_path, monkeypatch):
    svc, rt, _ = abierta(tmp_path, monkeypatch, contesta=False)
    asyncio.run(svc.check_reach(rt))
    asyncio.run(svc.close("host"))
    assert svc.reachable is None and svc.status()["reachable"] is None and svc.status()["firewall"] is None


def test_create_comprueba_antes_de_devolver_el_enlace_y_antes_de_arrancar_el_sondeo(tmp_path, monkeypatch):
    """El estado que devuelve `create` ya trae el veredicto: la ventana no pinta un enlace «listo» para corregirlo
    después."""
    svc = make_service(tmp_path)
    svc.port_pref = 0
    svc.host = "127.0.0.1"
    monkeypatch.setattr(service_mod, "pick_session", lambda server, sid: type("S", (), {"id": "s1"})())
    monkeypatch.setattr(service_mod, "local_answers", lambda url, timeout=2.0: False)
    visto: list[bool | None] = []
    original = svc.check_reach

    async def espiado(rt):
        res = await original(rt)
        visto.append(rt.task is None)               # el sondeo todavía no existe cuando se comprueba
        return res

    svc.check_reach = espiado

    async def run():
        res = await svc.create("s1")
        try:
            return res, svc.rt.invited
        finally:
            await svc.close("host")

    res, invited = asyncio.run(run())
    assert visto == [True]
    assert res["status"]["reachable"] is False and invited is False


# -- auditoría del reparto: rotación, túnel y cierre ----------------------------------------------------------

class TunelQueSeVigila(FakeTunnel):
    def __init__(self, fallo: Exception | None = None):
        super().__init__()
        self.stopped = 0
        self.fallo = fallo

    async def start(self, local_port: int) -> str:
        if self.fallo is not None:
            raise self.fallo
        return await super().start(local_port)

    async def stop(self) -> None:
        self.stopped += 1


def test_enlace_nuevo_retira_la_credencial_del_enlace_de_vlc(tmp_path):
    """El enlace de VLC/mpv va con una cookie propia: si sobrevive a «Enlace nuevo», la invitación vieja sigue
    abriendo la sala."""
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    who = rt.room.join(rt.room.token, "Reproductor", "127.0.0.1", hidden=True)
    rt.player_guest = who.id
    cookie = rt.room.cookie_value(who.id, exp=rt.room.expires_at)
    assert rt.room.guest_from_cookie(cookie) is not None
    viejo = rt.room.token

    asyncio.run(svc.rotate())

    assert rt.room.token != viejo and rt.room.guest_from_cookie(cookie) is None and rt.player_guest == ""


def test_enlace_nuevo_rehace_la_retransmision_con_la_clave_nueva(tmp_path, monkeypatch):
    """La clave AES sale del token: sin rehacerla, quien entra por el enlace nuevo no descifra el vídeo."""
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    rt.streams["a"] = object()          # type: ignore[assignment]
    rehechas: list[bool] = []
    monkeypatch.setattr(svc, "retry_media", lambda: rehechas.append(True) or svc.status())
    asyncio.run(svc.rotate())
    assert rehechas == [True]
    assert any("enlace" in n["text"] for n in rt.notices)


def test_si_la_direccion_de_internet_no_llega_a_contestar_el_proceso_del_tunel_se_para(tmp_path, monkeypatch):
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    svc.tunnel = tun = TunelQueSeVigila()
    svc.tunnel_requested = time.monotonic()
    monkeypatch.setattr(service_mod, "TUNNEL_WARM_MAX", 0.2)
    monkeypatch.setattr(service_mod, "TUNNEL_PROBE_EVERY", 0.05)
    monkeypatch.delenv("MPVD_SHARE_TUNNEL_PROBE", raising=False)

    async def dns_no(host, *args, **kwargs):
        from mpvd.share import tunnel as tunnel_mod
        return tunnel_mod.DnsResult(host=host, answered=(), at=time.time(), addresses=())

    monkeypatch.setattr(service_mod.tunnel_mod, "resolve_public", dns_no)
    svc._host_push = lambda *a, **k: None
    asyncio.run(svc._open_tunnel(rt))
    assert svc.tunnel_state == "failed" and tun.stopped == 1 and rt.room.alive()


def test_si_el_tunel_no_arranca_la_sala_sigue_viva_en_la_red_local(tmp_path):
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    svc.tunnel = TunelQueSeVigila(fallo=RuntimeError("cloudflared no arranca"))
    svc._host_push = lambda *a, **k: None
    asyncio.run(svc._open_tunnel(rt))
    assert svc.tunnel_state == "failed" and "cloudflared" in svc.tunnel_error and rt.room.alive()


def test_cerrar_la_sala_para_el_tunel_y_libera_el_puerto(tmp_path):
    svc = make_service(tmp_path)
    svc.port_pref = 0
    svc.host = "127.0.0.1"

    async def run():
        await svc.http.start(svc.host, 0)
        rt = make_runtime(tmp_path)
        svc.rt = rt
        svc.tunnel = tun = TunelQueSeVigila()
        svc.public_url = "https://sala-de-prueba.trycloudflare.com"
        puerto = svc.http.port
        await svc.close("host")
        return tun, puerto

    tun, puerto = asyncio.run(run())
    assert tun.stopped >= 1 and svc.tunnel is None and svc.public_url is None and svc.tunnel_state == "off"
    assert svc.http.running is False
    with socket.socket() as s:                      # el puerto vuelve a estar libre
        s.bind(("127.0.0.1", puerto))


# -- internet por defecto ---------------------------------------------------------------------------------------

def _crear_sala(svc, monkeypatch, **kw):
    """Crea una sala de verdad (puerto libre en 127.0.0.1) con el túnel falso; devuelve (estado, veces que se pidió)."""
    import types

    svc.host, svc.port_pref = "127.0.0.1", 0
    monkeypatch.setattr(service_mod, "pick_session", lambda server, sid: types.SimpleNamespace(id="s"))
    pedidos: list[str] = []

    async def abrir(rt):
        pedidos.append(svc.tunnel_state)

    monkeypatch.setattr(svc, "_open_tunnel", abrir)

    async def run():
        try:
            res = await svc.create(None, **kw)
            await asyncio.sleep(0)          # deja correr la tarea del túnel
            return res["status"]
        finally:
            await svc.close("host")

    return asyncio.run(run()), pedidos


def test_crear_una_sala_sin_argumentos_pide_internet(tmp_path, monkeypatch):
    status, pedidos = _crear_sala(make_service(tmp_path), monkeypatch)
    assert pedidos and status["tunnel_state"] in ("downloading", "starting") and status["open"]


def test_solo_mi_red_es_explicito_y_no_abre_ningun_tunel(tmp_path, monkeypatch):
    status, pedidos = _crear_sala(make_service(tmp_path), monkeypatch, internet=False)
    assert pedidos == [] and status["tunnel_state"] == "off" and status["lan_only"] is True


# -- el túnel se cae con la sala abierta ------------------------------------------------------------------------

class TunelQueMuere(TunelQueSeVigila):
    """Contesta y, cuando el test lo dice, el proceso se acaba por su cuenta."""

    def __init__(self):
        super().__init__()
        self.muerto = asyncio.Event()

    async def wait_exit(self) -> int:
        await self.muerto.wait()
        return 1


def _sala_con_tunel_listo(tmp_path, monkeypatch):
    svc = make_service(tmp_path)
    rt = make_runtime(tmp_path)
    svc.rt = rt
    svc.tunnel = TunelQueMuere()
    svc.tunnel_requested = time.monotonic()
    monkeypatch.setenv("MPVD_SHARE_TUNNEL_PROBE", "0")
    avisos: list[tuple] = []
    svc._host_push = lambda rt_, kind, text="", **k: avisos.append((kind, text, svc.status()))
    return svc, rt, avisos


def test_si_el_tunel_se_cae_con_la_sala_abierta_el_enlace_publico_deja_de_ofrecerse(tmp_path, monkeypatch):
    svc, rt, avisos = _sala_con_tunel_listo(tmp_path, monkeypatch)
    tun = svc.tunnel

    async def run():
        tarea = asyncio.create_task(svc._open_tunnel(rt))
        while svc.tunnel_state != "ready":
            await asyncio.sleep(0.01)
        antes = svc.status()
        tun.muerto.set()
        await tarea
        return antes, svc.status()

    antes, despues = asyncio.run(run())
    assert antes["public_url"] and antes["url"].startswith("https://")
    assert despues["public_url"] is None and despues["lan_only"] is True and despues["url"].startswith("http://")
    assert despues["tunnel_state"] == "failed" and "cerrado" in despues["tunnel_error"] and rt.room.alive()
    assert tun.stopped == 1
    kind, text, _ = avisos[-1]
    assert kind == "tunnel" and "perdido" in text


def test_un_tunel_parado_por_el_cierre_no_cuenta_como_caida(tmp_path, monkeypatch):
    svc, rt, avisos = _sala_con_tunel_listo(tmp_path, monkeypatch)

    async def run():
        svc.tunnel_task = asyncio.create_task(svc._open_tunnel(rt))
        while svc.tunnel_state != "ready":
            await asyncio.sleep(0.01)
        rt.room.closed = True
        svc.tunnel.muerto.set()
        await svc.tunnel_task

    asyncio.run(run())
    assert svc.tunnel_state == "ready" and not [a for a in avisos if "perdido" in a[1]]


def test_tras_la_caida_se_puede_reintentar_sin_cerrar_la_sala(tmp_path, monkeypatch):
    svc, rt, _ = _sala_con_tunel_listo(tmp_path, monkeypatch)
    tun = svc.tunnel

    async def run():
        svc.tunnel_task = asyncio.create_task(svc._open_tunnel(rt))
        while svc.tunnel_state != "ready":
            await asyncio.sleep(0.01)
        tun.muerto.set()
        await svc.tunnel_task
        reintentos: list[bool] = []

        async def abrir(rt_):
            reintentos.append(True)

        monkeypatch.setattr(svc, "_open_tunnel", abrir)
        st = await svc.retry_tunnel()
        await asyncio.sleep(0)
        return st, reintentos

    st, reintentos = asyncio.run(run())
    assert reintentos == [True] and st["tunnel_state"] in ("starting", "downloading") and st["tunnel_error"] == ""


def test_cerrar_o_caducar_con_el_tunel_vigilado_lo_para_y_no_deja_tareas(tmp_path, monkeypatch):
    """Cerrar (a mano o por caducidad) con el túnel ya contestando: se para, la vigilancia se cancela y no cuenta
    como caída."""
    for motivo in ("host", "expired"):
        svc, rt, avisos = _sala_con_tunel_listo(tmp_path, monkeypatch)
        svc.host, svc.port_pref = "127.0.0.1", 0
        tun = svc.tunnel

        async def run():
            await svc.http.start(svc.host, 0)
            svc.tunnel_task = asyncio.create_task(svc._open_tunnel(rt))
            while svc.tunnel_state != "ready":
                await asyncio.sleep(0.01)
            tarea = svc.tunnel_task
            await svc.close(motivo)
            return tarea

        tarea = asyncio.run(run())
        assert tarea.done() and tun.stopped >= 1 and svc.tunnel is None and svc.tunnel_state == "off"
        assert svc.public_url is None and not [a for a in avisos if "perdido" in a[1]]
