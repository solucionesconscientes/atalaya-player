"""H25 · mu-share headless: the «Compartir» menu with breadcrumbs, creating a room (QR over the video), the guests
list with give/take control, ⌫ back, the QR toggle, closing the room from the menu, and the room expiring by itself
(QR hidden, «La sala ha caducado»)."""

from __future__ import annotations

import json
import time
import urllib.error

import pytest

from tests.conftest import APP, start_mpv
from tests.test_nav import press, wait_nav, aviso
from tests.test_share_http import MU_OPTS, Guest


@pytest.fixture
def mu_share(daemon_env, media_dir):
    daemon_env.extra_env.update({"MPVD_SHARE_HOST": "127.0.0.1", "MPVD_SHARE_PUBLIC_HOST": "127.0.0.1",
                                 "MPVD_SHARE_PORT": "0", "MPVD_SHARE_MIN_TTL": "1", "MPV_UOS_VAAPI": "0",
                                 "MPV_UOS_YTDLP_AUTO_UPDATE": "0", "MPV_UOS_CLOUDFLARED": "0"})
    h = start_mpv(daemon_env.runtime_dir, [MU_OPTS, "--keep-open=yes", "--pause=yes", str(media_dir / "video30.mkv")],
                  env=daemon_env.env)
    try:
        h.wait_property("user-data/mu/core", lambda v: bool(v) and v.get("mpvd") == "connected" and v.get("uosc"),
                        timeout=40)
        h.wait_property("duration", lambda v: isinstance(v, (int, float)) and v > 1, timeout=20)
        yield h, daemon_env
    finally:
        h.stop()


def ev(h, event: dict, message: str = "mu-share-event") -> None:
    base = {"menu_id": "{root}", "is_pointer": False, "alt": False, "ctrl": False, "shift": False}
    h.command("script-message-to", "mu_share", message, json.dumps({**base, **event}))


def share(h, pred, timeout: float = 20.0) -> dict:
    return h.wait_property("user-data/mu/share", lambda v: bool(v) and pred(v), timeout=timeout)


def titles(v: dict) -> list[str]:
    return [i["title"] for i in v.get("items") or []]


def test_menu_create_guests_permissions_close(mu_share):
    h, d = mu_share
    h.command("script-binding", "mu_share/share-menu")
    wait_nav(h, "mu-share", f"{APP} › Compartir")
    v = share(h, lambda v: "Crear una sala para ver juntos" in titles(v))
    assert v["open"] is False and v["view"] == "root"

    ev(h, {"type": "activate", "index": 1, "value": {"action": "create"}})
    # H51 · al crear la sala ya NO sale el QR por su cuenta: lo que hace falta es el enlace, y se copia solo
    v = share(h, lambda v: v["open"] and v["url"] != "")
    assert v["url"].startswith("http://127.0.0.1:") and "#k=" in v["url"]
    assert v["qr_visible"] is False      # el QR ya no se planta en la pantalla sin pedirlo
    assert v["lan_only"] is True
    h.wait_property("user-data/uosc/menu/type", lambda t: not t, timeout=10)
    # el QR sigue estando, pero hay que pedirlo: alt+Q lo pone y lo quita
    h.command("script-binding", "mu_share/share-qr")
    v = share(h, lambda v: v["qr_visible"] is True)
    assert v["qr_size"] >= 21
    url = v["url"]

    h.command("script-binding", "mu_share/share-menu")
    v = share(h, lambda v: "Cerrar la sala" in titles(v) and "Copiar los enlaces" in titles(v))
    # H35 · la fila del QR es un interruptor de verdad: con el QR puesto ofrece quitarlo (antes solo ofrecía mostrarlo,
    # y no había ninguna forma de sacarlo de la pantalla)
    assert "Ocultar el código QR" in titles(v) and "Invitados" in titles(v)
    fila = next(i for i, t in enumerate(titles(v), start=1) if t == "Ocultar el código QR")
    ev(h, {"type": "activate", "index": fila, "value": {"action": "qr"}})
    share(h, lambda v: v["qr_visible"] is False)
    h.command("script-binding", "mu_share/share-menu")
    v = share(h, lambda v: "Mostrar el código QR" in titles(v))

    # a guest joins from «the browser»: notice on the OSD, the guests list
    base, rest = url.split("/s/", 1)
    room, token = rest.split("#k=")
    ana = Guest(base, room)
    assert ana.req("api/join", {"token": token, "name": "Ana"})[0] == 200
    unido = aviso("Ana se ha unido")
    v = share(h, lambda v: unido(v) and len(v["guests"]) == 1)
    gid = v["guests"][0]["id"]
    ev(h, {"type": "activate", "index": 4, "value": {"view": "guests"}})
    wait_nav(h, "mu-share", f"{APP} › Compartir › Invitados")
    v = share(h, lambda v: v["view"] == "guests" and "Ana" in titles(v))
    # 0.1.17 · el invitado entra SOLO MIRANDO; el anfitrión le da el control cuando quiere, y se lo puede quitar.
    assert v["items"][0]["hint"].startswith("solo ver")
    ev(h, {"type": "activate", "index": 2, "value": {"view": "guest", "id": gid}})
    wait_nav(h, "mu-share", f"{APP} › Compartir › Invitados › Ana")
    share(h, lambda v: v["view"] == "guest" and "Dar el control" in titles(v))
    assert d.call("share.status")["guests"][0]["perm"] == "view"
    ev(h, {"type": "activate", "index": 1, "value": {"perm": "control", "id": gid}})
    share(h, lambda v: v["view"] == "guest" and "Quitar el control" in titles(v))
    assert d.call("share.status")["guests"][0]["perm"] == "control"
    ev(h, {"type": "activate", "index": 1, "value": {"perm": "view", "id": gid}})
    share(h, lambda v: v["view"] == "guest" and "Dar el control" in titles(v))
    assert d.call("share.status")["guests"][0]["perm"] == "view"
    # ⌫ goes back one level at a time
    press(h, "BS")
    share(h, lambda v: v["view"] == "guests" and v["depth"] == 2)
    press(h, "BS")
    share(h, lambda v: v["view"] == "root" and v["depth"] == 1)
    # H55 · el camino de pedir el control solo existe cuando el anfitrión se los ha quedado: se los quita con el
    # interruptor nuevo y a partir de ahí es el flujo de siempre
    v = share(h, lambda v: "Los invitados pueden controlar" in titles(v))
    fila = next(i for i, t in enumerate(titles(v), start=1) if t == "Los invitados pueden controlar")
    ev(h, {"type": "activate", "index": fila, "value": {"action": "open-control"}})
    # El interruptor sí alcanza a los que ya están: encendido, todos controlan…
    d.wait(lambda: all(g["perm"] == "control" for g in d.call("share.status")["guests"]), timeout=10)
    ev(h, {"type": "activate", "index": fila, "value": {"action": "open-control"}})
    # …y apagado, todos vuelven a mirar (que es el defecto que pide el dueño).
    d.wait(lambda: all(g["perm"] == "view" for g in d.call("share.status")["guests"]), timeout=10)
    # a request while the menu is open: the yes/no menu, dismissed → still pending in the list
    assert ana.req("api/request", {})[0] == 200
    v = share(h, lambda v: v["asking"] == gid and v["pending"] == 1)
    h.wait_property("user-data/uosc/menu/type", lambda t: t == "mu-share-request", timeout=10)
    ev(h, {"type": "close"}, "mu-share-request-event")
    share(h, lambda v: v["asking"] == "")
    assert d.call("share.status")["pending"][0]["id"] == gid
    ev(h, {"type": "activate", "index": 1, "value": {"yes": True, "id": gid}}, "mu-share-request-event")
    d.wait(lambda: d.call("share.status")["guests"][0]["perm"] == "control", timeout=10)
    # close from the menu
    h.command("script-binding", "mu_share/share-menu")
    share(h, lambda v: "Cerrar la sala" in titles(v))
    fila = next(i for i, t in enumerate(titles(share(h, lambda v: "Cerrar la sala" in titles(v))), start=1)
                if t == "Cerrar la sala")
    ev(h, {"type": "activate", "index": fila, "value": {"action": "close"}})
    v = share(h, lambda v: v["open"] is False and v["qr_visible"] is False)
    share(h, lambda v: "Crear una sala para ver juntos" in titles(v))
    with pytest.raises(urllib.error.URLError):  # the share server stops with the room
        ana.req("api/me")
    h.command("script-message-to", "uosc", "close-menu", "mu-share")
    assert not h.script_errors(), h.script_errors()


def test_room_expires_by_itself(mu_share):
    h, d = mu_share
    res = d.call("share.create", {"ttl_hours": 3 / 3600})  # three seconds (MPVD_SHARE_MIN_TTL=1 in this test)
    assert res["room"]["expires_in"] <= 3
    h.command("script-binding", "mu_share/share-qr")
    share(h, lambda v: v["qr_visible"] and v["open"])
    caducada = aviso("La sala ha caducado")
    v = share(h, lambda v: caducada(v) and not v["qr_visible"], timeout=20)
    assert v["open"] is False and d.call("share.status")["open"] is False
    assert not h.script_errors(), h.script_errors()


@pytest.fixture
def mu_share_chat(daemon_env, media_dir):
    daemon_env.extra_env.update({"MPVD_SHARE_HOST": "127.0.0.1", "MPVD_SHARE_PUBLIC_HOST": "127.0.0.1",
                                 "MPVD_SHARE_PORT": "0", "MPV_UOS_VAAPI": "0", "MPV_UOS_YTDLP_AUTO_UPDATE": "0",
                                 "MPV_UOS_CLOUDFLARED": "0"})
    h = start_mpv(daemon_env.runtime_dir, [MU_OPTS, "--script-opts-append=mu-share-chat_seconds=2",
                                           "--script-opts-append=mu-share-max_viewers=7",
                                           "--keep-open=yes", "--pause=yes", str(media_dir / "video30.mkv")],
                  env=daemon_env.env)
    try:
        h.wait_property("user-data/mu/core", lambda v: bool(v) and v.get("mpvd") == "connected" and v.get("uosc"),
                        timeout=40)
        h.wait_property("duration", lambda v: isinstance(v, (int, float)) and v > 1, timeout=20)
        yield h, daemon_env
    finally:
        h.stop()


def test_menu_public_room_and_chat(mu_share_chat):
    h, d = mu_share_chat
    h.command("script-binding", "mu_share/share-menu")
    # El menú raíz son las cuatro cosas de todos los días; la sala pública vive en «Más opciones…».
    v = share(h, lambda v: "Más opciones…" in titles(v))
    assert titles(v) == ["Crear una sala para ver juntos", "Entrar en una sala de otro…",
                         "Emitir en directo…", "Más opciones…"]
    ev(h, {"type": "activate", "index": 4, "value": {"view": "more"}})
    v = share(h, lambda v: "Crear una sala pública (solo ver)" in titles(v))
    hint = next(i["hint"] for i in v["items"] if i["title"] == "Crear una sala pública (solo ver)")
    assert "hasta 7" in hint
    ev(h, {"type": "activate", "index": 1, "value": {"action": "create", "mode": "public"}})
    v = share(h, lambda v: v["open"] and v["mode"] == "public" and v["url"] != "")
    assert v["qr_visible"] is False
    assert v["url"].endswith("&v=1") and d.call("share.status")["max_viewers"] == 7
    h.command("script-binding", "mu_share/share-menu")
    v = share(h, lambda v: "Sala pública (solo ver)" in titles(v))
    assert "Invitados" not in titles(v) and "Chat" not in titles(v)
    d.call("share.close")
    share(h, lambda v: not v["open"])

    # a private room: guests' messages over the video for chat_seconds, the host writes from «Chat»
    h.command("script-binding", "mu_share/share-menu")
    share(h, lambda v: "Crear una sala para ver juntos" in titles(v))
    ev(h, {"type": "activate", "index": 1, "value": {"action": "create"}})
    v = share(h, lambda v: v["open"] and v["mode"] == "private")
    base, rest = v["url"].split("/s/", 1)
    room, token = rest.split("#k=")
    ana = Guest(base, room)
    assert ana.req("api/join", {"token": token, "name": "Ana"})[0] == 200
    ana.listen()
    ana.wait(lambda e, x: e == "hello")
    assert ana.req("api/chat", {"text": "¡Qué {\\an8}escena!"})[0] == 200
    share(h, lambda v: v["last_chat"]["text"] == "¡Qué {\\an8}escena!" and v["chat_visible"] == 1)
    share(h, lambda v: v["chat_visible"] == 0, timeout=10)          # gone after chat_seconds
    assert ana.req("api/react", {"reaction": "love"})[0] == 200
    share(h, lambda v: v["last_chat"]["kind"] == "reaction" and v["chat_visible"] == 1)

    h.command("script-binding", "mu_share/share-menu")
    v = share(h, lambda v: "Chat" in titles(v))
    ev(h, {"type": "activate", "index": 4, "value": {"view": "chat"}})
    wait_nav(h, "mu-share", f"{APP} › Compartir › Chat")
    v = share(h, lambda v: v["view"] == "chat" and "Escribir un mensaje" in titles(v))
    assert "Ana: ¡Qué {\\an8}escena!" in titles(v)
    ev(h, {"type": "activate", "index": 1, "value": {"action": "chat-write"}})
    share(h, lambda v: v["input"] == "chat")
    h.wait_property("user-data/uosc/menu/type", lambda t: t == "mu-share-input", timeout=10)
    ev(h, {"type": "search", "query": "Hola desde mpv"}, "mu-share-input-event")
    ev(h, {"type": "activate", "index": 1, "value": {"save": "Hola desde mpv"}}, "mu-share-input-event")
    row = ana.wait(lambda e, x: e == "chat" and x.get("host"))
    assert row["text"] == "Hola desde mpv" and row["who"] == "Anfitrión"
    v = share(h, lambda v: v["view"] == "chat" and "Anfitrión: Hola desde mpv" in titles(v) and v["input"] == "")
    assert v["depth"] == 2
    # the chat can be kept off the screen
    ev(h, {"type": "activate", "index": 2, "value": {"action": "chat-osd"}})
    share(h, lambda v: v["chat_osd"] is False and v["chat_visible"] == 0)
    assert ana.req("api/chat", {"text": "¿me ves?"})[0] == 200
    v = share(h, lambda v: v["last_chat"]["text"] == "¿me ves?")
    assert v["chat_visible"] == 0
    h.command("script-message-to", "uosc", "close-menu", "mu-share")
    d.call("share.close")
    ana.close()
    assert not h.script_errors(), h.script_errors()


def test_copiar_el_enlace_escribe_en_el_portapapeles(mu_share):
    """H42/A4 · «Copiar el enlace» pasa por mu.clip y acaba en el `clipboard/text` de mpv, que es de donde lo toma el
    sistema. Antes cada script llevaba su propia copia de este código (mu-iptv, mu-remote y mu-share); ahora la sala
    hereda además el respaldo de wl-copy/xclip que solo tenía mu-iptv.
    En una sesión sin pantalla mpv no tiene backend de portapapeles y no hay nada que comprobar."""
    h, _d = mu_share
    try:
        h.command("set_property", "clipboard/text", "sonda")
        assert h.get("clipboard/text") == "sonda"
    except Exception:  # noqa: BLE001 - mpv sin backend de portapapeles
        pytest.skip("este mpv no tiene backend de portapapeles (sesión sin pantalla)")

    h.command("script-binding", "mu_share/share-menu")
    share(h, lambda v: "Crear una sala para ver juntos" in titles(v))
    ev(h, {"type": "activate", "index": 1, "value": {"action": "create"}})
    v = share(h, lambda v: v["open"] and v["url"] != "")
    url = v["url"]

    h.command("set_property", "clipboard/text", "sonda")   # H56: al abrir la sala ya se copió la invitación
    h.command("script-binding", "mu_share/share-menu")
    # sin cloudflared (MPV_UOS_CLOUDFLARED=0) no hay enlace público: queda el de la red, que es el que se copia aquí
    v = share(h, lambda v: "Copiar el enlace de tu red" in titles(v))
    fila = next(i for i, t in enumerate(titles(v), start=1) if t == "Copiar el enlace de tu red")
    ev(h, {"type": "activate", "index": fila, "value": {"action": "copy-lan"}})
    share(h, lambda v: v.get("copied") == url)
    assert h.get("clipboard/text") == url
    assert h.script_errors() == [], h.script_errors()


def test_copiar_el_enlace_para_vlc_desde_el_menu(mu_share):
    """H55 · Ser: «el enlace para mpv y vlc no me lo deja copiar, no sé si se crea o no». Aquí se pulsa la fila de
    verdad y se mira qué acaba en el portapapeles."""
    h, d = mu_share
    try:
        h.command("set_property", "clipboard/text", "sonda")
        assert h.get("clipboard/text") == "sonda"
    except Exception:  # noqa: BLE001
        pytest.skip("este mpv no tiene backend de portapapeles (sesión sin pantalla)")

    h.command("script-binding", "mu_share/share-menu")
    share(h, lambda v: "Crear una sala para ver juntos" in titles(v))
    ev(h, {"type": "activate", "index": 1, "value": {"action": "create"}})
    share(h, lambda v: v["open"] and v["url"] != "")

    # H55 · al crear la sala se copian LOS DOS enlaces, explicados, en cuanto hay algo que compartir
    texto = h.wait_property("clipboard/text", lambda t: isinstance(t, str) and "/file?" in t, timeout=90)
    assert "En el navegador" in texto and "En VLC, mpv" in texto
    assert texto.count("http") == 2 and "#k=" in texto
    share(h, lambda v: any(t.startswith("Enlaces copiados") for t in (v.get("notices") or [])))

    # y la fila suelta sigue estando, para cuando solo quieras ese
    h.command("set_property", "clipboard/text", "sonda")
    h.command("script-binding", "mu_share/share-menu")
    v = share(h, lambda v: "Copiar el enlace para VLC o mpv" in titles(v))
    fila = next(i for i, t in enumerate(titles(v), start=1) if t == "Copiar el enlace para VLC o mpv")
    ev(h, {"type": "activate", "index": fila, "value": {"action": "copy-player"}})
    enlace = h.wait_property("clipboard/text", lambda t: isinstance(t, str) and "/file?" in t, timeout=20)
    assert "k=" in enlace and enlace.startswith("http") and "\n" not in enlace
    assert h.script_errors() == [], h.script_errors()


def test_el_boton_de_compartir_esta_en_la_barra():
    """Un clic y estás en Compartir: declarado en la barra y registrado por el script (si no, no se ve)."""
    from tests.conftest import ROOT
    conf = (ROOT / "mpv-config" / "script-opts" / "uosc.conf").read_text(encoding="utf-8")
    controls = next(ln for ln in conf.splitlines() if ln.startswith("controls="))
    assert "button:mu-share" in controls
    lua = (ROOT / "mpv-config" / "scripts" / "mu-share" / "main.lua").read_text(encoding="utf-8")
    assert "set_button('mu-share'" in lua and "'share-menu'" in lua


def test_el_boton_se_registra_una_vez_con_uosc_y_aguanta_el_aviso_repetido(mu_share):
    """Regresión del «Uninitialized button 'mu-share'»: si el script arranca antes que uosc, el botón se
    registra cuando uosc avisa; y un segundo aviso no lo vuelve a mandar (mismo botón, misma firma)."""
    h, _ = mu_share
    v = share(h, lambda x: (x.get("button_set") or 0) >= 1, timeout=20)
    assert v["button_set"] == 1
    for _ in range(3):                      # uosc avisa otra vez, y hay un publish más
        h.command("script-message", "uosc-version", "5.13.0")
        h.command("script-message-to", "mu_share", "mu-share-hide")
    time.sleep(1.0)
    assert (h.get("user-data/mu/share") or {}).get("button_set") == 1
    assert h.script_errors() == [], h.script_errors()


def test_la_sala_pide_internet_sola_y_si_el_tunel_falla_se_dice_sin_cerrar_la_sala(mu_share):
    """Internet por defecto (sin tocar ningún interruptor). Aquí cloudflared está desactivado: el túnel falla, la sala
    local sigue abierta, el enlace público no se ofrece y queda el de la red, etiquetado, y el reintento."""
    h, d = mu_share
    h.command("script-binding", "mu_share/share-menu")
    share(h, lambda v: "Crear una sala para ver juntos" in titles(v))
    ev(h, {"type": "activate", "index": 1, "value": {"action": "create"}})
    share(h, lambda v: v["open"] and v["url"] != "")
    st = d.call("share.status")
    assert st["tunnel_state"] != "off"                             # se pidió el túnel sin preguntar
    for _ in range(100):
        st = d.call("share.status")
        if st["tunnel_state"] == "failed":
            break
        time.sleep(0.1)
    assert st["tunnel_state"] == "failed" and st["open"] and st["lan_only"] and st["tunnel_error"]
    assert st["lan_url"] == st["url"]                              # una sola verdad: no se enseña un enlace público

    h.command("script-binding", "mu_share/share-menu")
    v = share(h, lambda v: "Sin internet · reintentar" in titles(v))
    assert "Copiar el enlace de tu red" in titles(v)
    publico = next(i for i in v["items"] if i["title"] == "Copiar el enlace público")
    assert not publico.get("value")                                  # apagada: no hay nada que copiar
    assert h.script_errors() == [], h.script_errors()
    d.call("share.close")
