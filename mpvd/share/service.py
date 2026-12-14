"""``share.*``: «Compartir» (H25). A private room with a long invitation link: guests pick a name, get a cookie of
that room and watch in their browser in sync with the host's mpv (state over SSE: position, pause, speed, file;
the page corrects its own drift). Guests start as «solo ver»; one can ask for control, the host accepts or rejects
it in mpv (mu-share) and can take it back or expel them at any time. Joins, departures and guest actions show up
in mpv («Ana ha pausado») and in every page. Private rooms have a chat and reactions (``chat`` events over the same
SSE stream, shown briefly in mpv's overlay by mu-share). A public room («solo ver») lets anyone with the link watch,
anonymously, up to a maximum of viewers: no control, no chat, only a viewer count.

«Emitir en directo» (RTMP/RTMPS with ffmpeg) lives in ``mpvd/share/live.py`` (``live.*`` methods, registered here).

What the guests play: a web video's direct URL when a browser can play it (yt-dlp format), otherwise an HLS relay
made by ffmpeg in the cache (mpvd/share/hls.py); the active text subtitle goes along as WebVTT.

Network: its own HTTP server (port 8791, not the remote's): the remote's API must stay LAN-only, while this one is
the only thing a future tunnel will publish. ``ShareService.tunnel`` is where the Cloudflare quick tunnel
plugs in: started when a room opens, stopped when it closes (Ser's decision: internet only while a room is open)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import http.client
import logging
import mimetypes
import os
import re
import socket
import secrets
import ssl
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

from mpvd import __version__
from mpvd.brand import app_id, app_name
from mpvd.share import tunnel as tunnel_mod
from mpvd.control import pick_session
from mpvd.convert import hw as hw_mod
from mpvd.mpvipc import MpvIpcError
from mpvd.remote import qr
from mpvd.remote.http import HttpError, HttpServer, Request, Response, sse_event
from mpvd.remote.service import firewall_hint, lan_ip
from mpvd.i18n import forget_visitor, page_script, t, visitor_language
from mpvd.i18n import t
from mpvd.rpc import INVALID_PARAMS, NOT_FOUND, UNAVAILABLE, RpcError
from mpvd.share import guest as guest_mod
from mpvd.share import hls
from mpvd.share import uplink as uplink_mod
from mpvd.share.live import LiveService
from mpvd.share.live import register as register_live
from mpvd.share.rooms import (CHAT_BURST, MAX_VIEWERS, MIN_TTL, MODE_PRIVATE, MODES, PERM_CONTROL, PERM_VIEW,
                              PERMS, REACT_BURST, REACTIONS, ROOM_TTL, SESSION_TTL, AttemptLimiter, JoinError, Room,
                              clean_chat, rate_ok)
from mpvd.proc import spawn_kwargs

if TYPE_CHECKING:
    from mpvd.server import MpvdServer, RpcContext
    from mpvd.sessions import Session

log = logging.getLogger("mpvd.share")

DEFAULT_PORT = 8791
COOKIE = "mu_share"
TARGET = "mu_share"              # mpv script that gets the host notices
POLL_SECONDS = 0.25
HEARTBEAT = 2.0                  # a state message at least this often while playing (guests re-anchor their clock)
SEEK_JUMP = 1.5                  # a position this far from the prediction is a seek
GUEST_ECHO = 1.5                 # a change this soon after a guest's command is that guest's, not the host's
LEAVE_GRACE = 8.0                # a guest without open streams this long has left (reloads do not count)
PING = 5.0
MAX_STREAMS = 3                  # relays kept per room (current file + fallback + previous)
CHAT_KEEP = 50                   # chat lines kept per room (new guests see the last ones)
HOST_NAME = "Anfitrión"
STATIC = {"room.js": "text/javascript; charset=utf-8", "sync.js": "text/javascript; charset=utf-8",
          "mucrypt.js": "text/javascript; charset=utf-8",
          "room.css": "text/css; charset=utf-8", "hls.light.min.js": "text/javascript; charset=utf-8",
          "icon.svg": "image/svg+xml"}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "media-src 'self' blob: https: http:; connect-src 'self'; worker-src 'self' blob:; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'")
# H51 · cuánto se espera a que la dirección del túnel empiece a enrutar de verdad (medido: 60 s de más sobre los
# 6-8 s que tarda cloudflared en dárnosla). MPVD_SHARE_TUNNEL_PROBE=0 la da por buena sin preguntar (tests).
# H54 · la retransmisión empieza donde está el anfitrión (C5) y solo contiene DESDE ahí: si luego se salta a un
# minuto que no está dentro, el invitado no puede verlo por mucho que espere. Entonces se rehace en esa posición.
RELAY_SLACK = 2.0            # s de margen en los bordes de lo que la retransmisión ya tiene
RELAY_RESTART_GRACE = 3.0    # s: varios saltos seguidos son uno solo, para no rehacerla a cada tirón
PLAYLIST_WAIT = 15.0         # s como mucho esperando a que ffmpeg escriba la lista antes de anunciarla
INVITE_WAIT = 10.0           # s como mucho esperando a que haya algo que compartir antes de dar la invitación

TUNNEL_WARM_MAX = float(os.environ.get("MPVD_SHARE_TUNNEL_WARM") or 240.0)
TUNNEL_PROBE_EVERY = 2.0
TUNNEL_PROBE_TIMEOUT = 5.0
REACH_TIMEOUT = 2.0          # s: la comprobación de que la dirección de la red local contesta

# F3 · the tunneled room is served by the host's upload. Cloudflare's quick tunnel allows ~200 requests in flight;
# half of that leaves room for the HLS segments, so past this the request is dropped (429) and the page says so.
MAX_INFLIGHT = int(os.environ.get("MPVD_SHARE_MAX_INFLIGHT") or 100)

FILE_CHUNK = 256 * 1024          # H44/C1: bytes read per chunk when serving a file (measured: 2 MB of RSS)
# Exactly what the relay writes: the one-variant list and segments, or ``master.m3u8`` plus ``v0/``, ``v1/`` (the two
# qualities). No other directory, no ``..``: the pattern is the whole whitelist.
SEG_RE = re.compile(r"^(master\.m3u8|index\.m3u8|seg_\d{5}\.ts|v[01]/(index\.m3u8|seg_\d{5}\.ts))$")
SUB_RE = re.compile(r"^[a-f0-9]{8}\.vtt$")
STATE_PROPS = ("path", "time-pos", "pause", "speed", "duration", "media-title", "aid", "sid", "idle-active",
               "eof-reached")


class Tunnel(Protocol):
    """A way to reach the room from the internet (H25 point 3: Cloudflare quick tunnel).

    ``start`` gets the local port of the share server and returns the public base URL (``https://….trycloudflare.com``);
    ``stop`` tears it down. The service starts it when a room opens and stops it when the room closes or expires."""

    name: str

    async def start(self, local_port: int) -> str: ...

    async def stop(self) -> None: ...

    # optional: ``async def wait_exit(self) -> object`` returns when the tunnel process ends by itself; without it
    # the service cannot notice a tunnel that dies with the room open.


def clock(seconds: float | None) -> str:
    s = int(max(0.0, float(seconds or 0)))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


@dataclass(frozen=True)
class ProbeResult:
    """F2 · qué contestó la dirección pública y cuánto tardó cada etapa (DNS, primer HTTP)."""

    ok: bool
    dns_s: float | None = None
    http_s: float | None = None
    resolvers: tuple[str, ...] = ()


@dataclass
class RoomRuntime:
    room: Room
    session_id: str | None
    queues: dict[asyncio.Queue[bytes | None], str] = field(default_factory=dict)  # event queue → guest id
    state: dict[str, Any] = field(default_factory=dict)       # last host state sent
    raw: dict[str, Any] = field(default_factory=dict)         # last host properties read
    sent_at: float = 0.0                                        # monotonic time of the last state message
    media: dict[str, Any] = field(default_factory=lambda: {"kind": "none", "reason": t("nada en reproducción")})
    media_key: tuple[Any, ...] | None = None
    media_since: float = 0.0                                    # cuándo se empezó a preparar lo de ahora
    media_task: asyncio.Task[Any] | None = None                 # la preparación en curso (el reintento la corta)
    media_sent: float = 0.0
    subs_key: tuple[Any, ...] | None = None
    info: dict[str, Any] | None = None                          # yt-dlp -J of the current web video
    probe_info: dict[str, Any] | None = None                    # F6: ffprobe of the current media, warmed in advance
    probe_url: str = ""
    streams: dict[str, hls.HlsStream] = field(default_factory=dict)
    guest_action: dict[str, float] = field(default_factory=dict)
    notices: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=20))
    chat: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=CHAT_KEEP))
    chat_seq: int = 0
    task: asyncio.Task[None] | None = None
    jobs: set[asyncio.Task[Any]] = field(default_factory=set)
    relay_restart: float = 0.0                                  # monotonic time of the last relay restart (H54)
    player_guest: str = ""                                      # H54: the credential handed out for VLC/mpv
    invited: bool = False                                       # H55: the invitation text has been handed over
    born: float = 0.0                                           # monotonic time the room opened
    dir: Path = Path()


class ShareService:
    def __init__(self, server: MpvdServer):
        self.server = server
        self.www = Path(__file__).resolve().parent / "www"
        self.http = HttpServer(self.handle, name=f"mpvd/{__version__}", max_inflight=MAX_INFLIGHT)
        self.host = os.environ.get("MPVD_SHARE_HOST", "0.0.0.0")
        self.public_host = os.environ.get("MPVD_SHARE_PUBLIC_HOST", "")
        env_port = os.environ.get("MPVD_SHARE_PORT")
        self.port_pref = int(env_port) if env_port not in (None, "") else DEFAULT_PORT
        self.limiter = AttemptLimiter()
        self.min_ttl = float(os.environ.get("MPVD_SHARE_MIN_TTL") or MIN_TTL)  # tests: rooms that expire in seconds
        self.rt: RoomRuntime | None = None
        self.guest: guest_mod.GuestSession | None = None   # H44/C6: la sala en la que ESTE equipo ha entrado
        self.tunnel: Tunnel | None = None       # a Cloudflare quick tunnel while a room asked for the internet
        self.public_url: str | None = None      # base URL of the tunnel ONCE IT REALLY ANSWERS
        # H51 · cloudflared hands over the address long before it routes: measured three times on 2026-10-02, it
        # printed it at 5,6-7,7 s and the address did not answer until 65-69 s. Announcing it at the first moment
        # means handing out a dead link for a minute, which is what happened. While it warms up it lives here and
        # the room keeps using its local address, so nothing ever points at something that does not work yet.
        self.pending_url: str | None = None
        self.tunnel_state = "off"               # off | downloading | starting | warming | ready | failed
        self.tunnel_requested = 0.0             # monotonic time the tunnel was asked for (F2 counts from here)
        self.tunnel_ready_s: int | None = None  # F2 · seconds until the link really routed, for the menu row
        self.tunnel_task: asyncio.Task[None] | None = None
        self.tunnel_error = ""                  # why there is no tunnel, for the menu to say it
        self.tunnel_progress = ""               # F1: «12,4 de 40 MB» while cloudflared is being downloaded
        self._progress_sent = 0.0
        self.pid_file = server.settings.runtime_dir / tunnel_mod.PID_NAME
        self.root = server.settings.cache_dir / "share"
        self.firewall: dict[str, Any] | None = None
        # ¿contesta la dirección local de la sala? None = sin comprobar (o sala sin abrir). Es lo que decide si se
        # entrega el enlace: uno que no responde no se copia ni se anuncia (ver `check_reach`).
        self.reachable: bool | None = None
        self.reach_checking = False
        self.uplink: tuple[float | None, float] | None = None   # B · (measured Mb/s or None, monotonic time)
        self._seq = 0
        self._closing = False
        server.session_listeners.append(self._session_event)
        self.live = LiveService(server, self)

    # -- life of the room --------------------------------------------------------------------------------

    def _make_tunnel(self) -> Tunnel | None:
        """A Cloudflare quick tunnel with the binary already installed, or None (the room still works in the LAN)."""
        binary = tunnel_mod.find_cloudflared(self.server.root)
        return tunnel_mod.CloudflaredTunnel(binary, pid_file=self.pid_file) if binary is not None else None

    def lan_base(self) -> str:
        host = self.public_host or (lan_ip() if self.host in ("0.0.0.0", "") else self.host)
        return f"http://{host}:{self.http.port}"

    def base_url(self) -> str:
        if self.public_url:
            return self.public_url.rstrip("/")
        return self.lan_base()

    async def check_reach(self, rt: RoomRuntime) -> bool | None:
        """Pide la página de la sala a su dirección de la red local, como lo haría un invitado, y anota si contesta.

        Límite que hay que saber: desde el propio equipo la petición viaja por `lo` (comprobado con `ip route get`:
        «local … dev lo»), y los cortafuegos dejan pasar `lo`. Así que esto caza el servidor que no escucha donde
        dice o una IP que no es la del equipo, pero NO un cortafuegos que tire lo que entra desde fuera: de eso solo
        avisa `firewall`, y solo otro equipo puede confirmarlo."""
        self.reach_checking = True
        try:
            ok = await asyncio.to_thread(local_answers, f"{self.lan_base()}/s/{rt.room.id}")
        finally:
            self.reach_checking = False
        if self.rt is not rt or rt.room.closed:
            return None
        self.reachable = ok
        if not ok:
            log.warning("room %s: %s does not answer from this machine (firewall: %s)", rt.room.id, self.lan_base(),
                        (self.firewall or {}).get("tool"))
        return ok

    async def retry_reach(self) -> dict[str, Any]:
        """Menú · «Volver a comprobar»: tras abrir el puerto, o tras cambiar de red, sin cerrar la sala."""
        rt = self._room()
        if self.host in ("0.0.0.0", ""):
            self.firewall = None if self.tunnel_state == "ready" else await asyncio.to_thread(
                firewall_hint, self.http.port, lan_ip(), "compartir")
        if await self.check_reach(rt):
            self._maybe_invite(rt)
        self._host_push(rt, "reach")
        return self.status()

    # -- B · how many guests the host's upload carries --------------------------------------------------------

    async def _uplink(self) -> float | None:
        """The host's upload in Mb/s: measured at most once an hour (a failed try is retried after five minutes)."""
        now = time.monotonic()
        if self.uplink is not None and now - self.uplink[1] < (
                uplink_mod.UPLINK_TTL if self.uplink[0] else uplink_mod.UPLINK_FAIL_TTL):
            return self.uplink[0]
        value = await asyncio.to_thread(uplink_mod.measure)
        self.uplink = (value, now)
        return value

    def _relay_kbps(self, rt: RoomRuntime) -> int:
        """Bitrate of the best quality the newest relay serves. A copy (0) or no relay yet: the re-encoded 720 p one,
        which is what most of what a browser cannot play ends up as. shortcut: a copy of a big file is not measured,
        upgrade to the probe's own bit_rate if rooms of copied 4K rips turn out too big."""
        st = next(reversed(rt.streams.values()), None) if rt.streams else None
        return (getattr(st, "kbps", 0) or 0) or hls.VARIANTS[0][1] + hls.AUDIO_KBPS

    def _apply_capacity(self, rt: RoomRuntime) -> None:
        """Publish what the measured upload carries and, unless the host picked a number, make it the room's size.
        Guests already inside are never expelled by a smaller number: it only decides who gets in from now on."""
        mbps = self.uplink[0] if self.uplink else None
        room = rt.room
        room.usable_mbps = round(uplink_mod.usable_mbps(mbps), 1) if mbps else None
        room.suggested = uplink_mod.seats(mbps, self._relay_kbps(rt)) if mbps else None
        if room.auto_cap and room.suggested:
            room.max_guests = min(MAX_VIEWERS, room.suggested)
        self._broadcast("viewers", {"count": room.viewers(), "max": room.max_guests})

    async def _size_room(self, rt: RoomRuntime) -> None:
        await self._uplink()
        if self.rt is rt and not rt.room.closed:
            self._apply_capacity(rt)

    def _room(self) -> RoomRuntime:
        if self.rt is None or not self.rt.room.alive():
            raise RpcError(NOT_FOUND, t("no hay ninguna sala abierta"))
        return self.rt

    async def create(self, session_id: str | None, ttl: float = ROOM_TTL, mode: str = MODE_PRIVATE,
                     max_viewers: int | None = None, internet: bool = True,
                     control: bool = False) -> dict[str, Any]:
        """Open the room. The tunnel is requested by default: a link that only works in the host's LAN is the
        exception (``internet=False``, asked for explicitly), not what a guest on mobile data expects."""
        if mode not in MODES:
            raise RpcError(INVALID_PARAMS, f"mode debe ser {' o '.join(MODES)}")
        if self.rt is not None and self.rt.room.alive():
            if self.rt.room.mode != mode:
                kind = "pública" if self.rt.room.public_mode else "privada"
                raise RpcError(UNAVAILABLE, t("ya hay una sala %s abierta: ciérrala antes") % (kind,))
            return await self.link()
        if self.rt is not None:
            await self.close("expired")
        try:
            session = pick_session(self.server, session_id)
        except RpcError as exc:
            raise RpcError(UNAVAILABLE, "abre el reproductor antes de crear la sala") from exc
        if not self.http.running:
            try:
                await self.http.start(self.host, self.port_pref)
            except OSError as exc:
                if self.port_pref == 0:
                    raise RpcError(UNAVAILABLE, t("no se pudo abrir el puerto: %s") % (exc,)) from exc
                log.warning("port %d busy (%s): using a free one", self.port_pref, exc)
                await self.http.start(self.host, 0)
        room = Room.new(session.id, ttl, min_ttl=self.min_ttl, mode=mode, max_viewers=max_viewers)
        room.open_control = bool(control)
        rt = RoomRuntime(room=room, session_id=session.id, dir=self.root / room.id)
        self.rt = rt
        self.tunnel_error = ""
        self.tunnel_progress = ""
        self.public_url = None
        self.pending_url = None
        self.tunnel_ready_s = None
        self.tunnel = None
        self.firewall = None
        self.reachable = None
        if not internet:
            self.tunnel_state = "off"
        else:
            self.tunnel_requested = time.monotonic()
            binary = tunnel_mod.find_cloudflared(self.server.root)
            self.tunnel_state = "starting" if binary is not None else "downloading"
            if binary is not None:
                self.tunnel = tunnel_mod.CloudflaredTunnel(binary, pid_file=self.pid_file)
            # H51 · la sala se abre YA y el túnel se abre detrás. F1: si falta el binario, primero se descarga.
            self.tunnel_task = asyncio.create_task(self._open_tunnel(rt), name="share-tunnel-open")
        if self.host in ("0.0.0.0", "") and not internet:
            self.firewall = await asyncio.to_thread(firewall_hint, self.http.port, lan_ip(), "compartir")
        # el enlace no se da por bueno hasta que la sala contesta en su dirección: la comprobación va ANTES de
        # arrancar el sondeo (que es quien entrega la invitación) y de devolver el enlace
        await self.check_reach(rt)
        rt.born = time.monotonic()
        self._spawn(rt, self._size_room(rt))   # B · the upload is measured behind the room, which opens at once
        rt.task = asyncio.create_task(self._poll(rt), name=f"share-room-{room.id}")
        log.info("%s room %s open on %s (session %s)", mode, room.id, self.base_url(), session.id)
        return await self.link()

    async def _open_tunnel(self, rt: RoomRuntime) -> None:
        """Open the tunnel and do not call the public address good until it answers (H51).

        F1: the binary is downloaded here, never from ``status()``: opening a menu must not start a 40 MB download.
        The download resumes if it was cut and is verified before it is executed."""
        if self.rt is not rt or rt.room.closed:
            return
        if self.tunnel is None:
            self.tunnel_state = "downloading"
            self.tunnel_progress = ""
            self._host_push(rt, "tunnel")
            loop = asyncio.get_running_loop()

            def report(done: int, total: int) -> None:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(self._tunnel_progress, rt, tunnel_mod.progress_text(done, total))

            try:
                binary = await tunnel_mod.ensure_cloudflared(
                    self.server.root, self.server.settings.data_dir, progress=report,
                    cancelled=lambda: self.rt is not rt or rt.room.closed)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the room still works in the LAN
                self._tunnel_failed(rt, str(exc))
                return
            if self.rt is not rt or rt.room.closed:
                return
            self.tunnel_progress = ""
            self.tunnel = tunnel_mod.CloudflaredTunnel(binary, pid_file=self.pid_file)
        tun = self.tunnel
        requested = self.tunnel_requested or time.monotonic()
        self.tunnel_state = "starting"
        self._host_push(rt, "tunnel")
        try:
            url = await tun.start(self.http.port)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the room still works in the LAN
            self._tunnel_failed(rt, str(exc))
            return
        start_s = time.monotonic() - requested
        if self.rt is not rt or rt.room.closed:
            return
        self.pending_url = url
        self.tunnel_state = "warming"
        self._host_push(rt, "link", "Abriendo la puerta a internet… (suele tardar un minuto)")
        probe = await self._wait_public(url, rt)
        if self.rt is not rt or rt.room.closed:
            return
        total_s = time.monotonic() - requested
        timings = {"tunnel_host": urlsplit(url).hostname or "", "tunnel_total_s": round(total_s, 1),
                   "tunnel_start_s": round(start_s, 1),
                   "tunnel_dns_s": None if probe.dns_s is None else round(probe.dns_s, 1),
                   "tunnel_http_s": None if probe.http_s is None else round(probe.http_s, 1),
                   "tunnel_dns_resolvers": list(probe.resolvers)}
        if not probe.ok:
            self.tunnel_state = "failed"
            self.pending_url = None
            # sin ruta no hay nada que ofrecer, y cloudflared seguiría vivo con una puerta abierta hacia fuera
            with contextlib.suppress(Exception):
                await tun.stop()
            self.tunnel_error = ("la dirección de internet no ha llegado a contestar: "
                                 "el nombre no resuelve en ningún resolvedor"
                                 if not probe.resolvers else
                                 "la dirección de internet no ha llegado a contestar")
            log.warning("tunnel not routable after %.1fs: %s", total_s, self.tunnel_error, extra=timings)
            self._host_push(rt, "link", "La dirección de internet no contesta; la sala sigue en tu red")
            return
        self.public_url = url
        self.pending_url = None
        self.tunnel_state = "ready"
        self.tunnel_ready_s = int(round(total_s))
        log.info("tunnel ready in %.1fs (start %.1fs, dns %s, http %s)", total_s, start_s,
                 timings["tunnel_dns_s"], timings["tunnel_http_s"], extra=timings)
        self._maybe_invite(rt)
        await self._watch_tunnel(rt, tun)

    async def _watch_tunnel(self, rt: RoomRuntime, tun: Tunnel) -> None:
        """One truth: if the tunnel dies with the room open, the public address stops being offered at once (the
        status says «sin internet», the room keeps serving the LAN) and «retry» is available. A tunnel stopped by
        the room closing or by a retry is not a death: ``tunnel_task`` is cancelled / replaced first."""
        wait = getattr(tun, "wait_exit", None)
        if wait is None:
            return
        code = await wait()
        if self.rt is not rt or rt.room.closed or self.tunnel is not tun or self.tunnel_state != "ready":
            return
        self.public_url = None
        self.pending_url = None
        self.tunnel_ready_s = None
        with contextlib.suppress(Exception):
            await tun.stop()           # clears the pid file of a process that is already gone
        self._tunnel_failed(rt, f"el túnel de internet se ha cerrado (código {code})",
                            "Se ha perdido la conexión con internet; la sala sigue en tu red")

    def _tunnel_progress(self, rt: RoomRuntime, text: str) -> None:
        if self.rt is not rt or rt.room.closed:
            return
        self.tunnel_progress = text
        now = time.monotonic()
        if now - self._progress_sent >= 0.5:
            self._progress_sent = now
            self._host_push(rt, "tunnel")

    def _tunnel_failed(self, rt: RoomRuntime, error: str,
                       aviso: str = "No se pudo preparar el enlace; la sala sigue en tu red") -> None:
        self.tunnel_progress = ""
        self.tunnel_error = error or "no se pudo preparar el enlace"
        self.tunnel_state = "failed"
        log.warning("tunnel failed: %s", self.tunnel_error)
        self._host_push(rt, "tunnel", aviso)

    async def retry_tunnel(self) -> dict[str, Any]:
        """F1 · retry the download/start without closing and reopening the room."""
        rt = self._room()
        if self.tunnel_state in ("downloading", "starting", "warming"):
            return self.status()
        if self.tunnel_task is not None and not self.tunnel_task.done():
            return self.status()
        if self.tunnel is not None:
            with contextlib.suppress(Exception):
                await self.tunnel.stop()
            self.tunnel = None
        self.tunnel_error = ""
        self.tunnel_progress = ""
        self.tunnel_ready_s = None
        self.tunnel_requested = time.monotonic()
        binary = tunnel_mod.find_cloudflared(self.server.root)
        self.tunnel_state = "starting" if binary is not None else "downloading"
        if binary is not None:
            self.tunnel = tunnel_mod.CloudflaredTunnel(binary, pid_file=self.pid_file)
        self.tunnel_task = asyncio.create_task(self._open_tunnel(rt), name="share-tunnel-retry")
        return self.status()

    async def _wait_public(self, url: str, rt: RoomRuntime) -> ProbeResult:
        """Wait until the name resolves in two of three public resolvers AND the root of the tunnel answers (F2).

        DNS first, HTTP after: asking the local resolver would poison its negative cache, and an HTTP answer only
        proves the tunnel carries requests once the name exists. The probe connects to the address the DoH gave,
        with the tunnel's name as SNI and ``Host``. Any HTTP answer below 500 is ours; a 5xx is Cloudflare saying
        it still cannot reach the tunnel (``url_answers``)."""
        if os.environ.get("MPVD_SHARE_TUNNEL_PROBE") == "0":
            return ProbeResult(True)
        host = urlsplit(url).hostname or ""
        probe = url.rstrip("/") + "/"
        started = time.monotonic()
        dns_at = 0.0
        dns_s: float | None = None
        resolvers: tuple[str, ...] = ()
        address: str | None = None
        deadline = started + TUNNEL_WARM_MAX
        while time.monotonic() < deadline:
            if self.rt is not rt or rt.room.closed:
                return ProbeResult(False, dns_s, None, resolvers)
            if dns_s is None:
                dns = await tunnel_mod.resolve_public(host)
                if not dns.ready:
                    await asyncio.sleep(TUNNEL_PROBE_EVERY)
                    continue
                dns_at = time.monotonic()
                dns_s = dns_at - started
                resolvers = dns.answered
                address = dns.addresses[0] if dns.addresses else None
                log.info("tunnel DNS resolves %s with %s after %.1fs", host, ", ".join(resolvers), dns_s,
                         extra={"tunnel_host": host, "tunnel_dns_s": round(dns_s, 1),
                                "tunnel_dns_resolvers": list(resolvers), "tunnel_dns_at": round(dns.at, 3),
                                "tunnel_dns_addresses": list(dns.addresses)})
            # la IP viene del DoH: ni se pregunta al DNS del sistema ni se envenena su caché negativa
            if await asyncio.to_thread(url_answers, probe, address):
                return ProbeResult(True, dns_s, time.monotonic() - dns_at, resolvers)
            await asyncio.sleep(TUNNEL_PROBE_EVERY)
        return ProbeResult(False, dns_s, None, resolvers)

    def set_open_control(self, on: bool) -> dict[str, Any]:
        """H55 · «los invitados pueden controlar», para los que están y para los que vengan."""
        rt = self._room()
        if rt.room.public_mode:
            raise RpcError(INVALID_PARAMS, t("en una sala pública solo se puede ver"))
        rt.room.open_control = bool(on)
        for g in rt.room.active_guests():
            if g.id == rt.player_guest:
                continue
            nuevo = PERM_CONTROL if on else PERM_VIEW
            if g.perm != nuevo:
                g.perm, g.pending = nuevo, False
                self._send_to(rt, g.id, "perm", {"perm": g.perm, "pending": False})
        self._notice(rt, "Ya podéis controlar la reproducción" if on else "Solo el anfitrión controla",
                     kind="perm", host_osd=False)
        self._guests_changed(rt)
        return self.status()

    def player_link(self) -> dict[str, Any]:
        """H54 · un enlace que SÍ abre VLC o mpv.

        El enlace de la sala no puede servir para eso, y no es un fallo que se pueda arreglar: su token va en el
        fragmento (`#k=`), y un navegador NUNCA manda el fragmento al servidor; es justo lo que lo mantiene fuera
        de los registros. La página ya ofrece el enlace bueno a cada invitado; esto es lo mismo para el anfitrión,
        que es quien reparte. Se reutiliza mientras la sala viva, para no llenarla de invitados de pega."""
        rt = self._room()
        room = rt.room
        who = room.guests.get(rt.player_guest) if rt.player_guest else None
        if who is None:
            try:
                who = room.join(room.token, "Reproductor", "127.0.0.1", hidden=True)
            except JoinError as exc:
                raise RpcError(UNAVAILABLE, exc.message) from None
            rt.player_guest = who.id
        base = self.base_url()
        best = self._player_url(rt, who.id, base)
        if best is None:
            raise RpcError(NOT_FOUND, t("ahora mismo no hay nada que llevarse a otro reproductor"))
        return {**best, "m3u": f"{base}/s/{room.id}/file.m3u?k={room.cookie_value(who.id, exp=room.expires_at)}"}

    def invite_text(self) -> str:
        """H55 · los DOS enlaces en un solo pegado, con qué hace cada uno.

        No se puede copiar dos cosas a la vez, y pedirle a quien comparte que mande dos mensajes es pedirle que se
        acuerde de algo que no tiene por qué saber. Esto se pega de una vez en un mensaje y quien lo recibe elige."""
        rt = self.rt
        if rt is None or not rt.room.alive():
            return ""
        aviso = "" if self.public_url else " (solo funciona en mi red; espera a que salga el de internet)"
        if rt.room.mode == "public":
            linea = "Abre esto en el navegador para ver lo mismo que yo (solo se puede mirar)."
        else:
            linea = "Abre esto en el navegador para ver lo mismo que yo; también hay chat."
        return "\n".join([linea + aviso, "", self.base_url() + rt.room.link_path()])

    def _maybe_invite(self, rt: RoomRuntime) -> None:
        """Cuando la sala sirve de verdad —el túnel contesta y hay algo que compartir— se entrega la invitación.
        Una sola vez: copiar dos veces en el portapapeles sería peor que no copiar."""
        if rt.invited or self.rt is not rt or not rt.room.alive():
            return
        if self.tunnel_state in ("downloading", "starting", "warming"):
            return
        # sin túnel que funcione, el enlace es el de la red local: si no contesta, no se copia (la ventana lo explica)
        if self.public_url is None and self.reachable is not True:
            return
        listo = rt.media.get("kind") not in ("preparing", None)
        if not listo and time.monotonic() - rt.born < INVITE_WAIT:
            return
        rt.invited = True
        self._host_push(rt, "link-ready", "", url=self.base_url() + rt.room.link_path(),
                        invite=self.invite_text())

    async def link(self) -> dict[str, Any]:
        rt = self._room()
        url = self.base_url() + rt.room.link_path()
        code = qr.encode(url, level="M")
        return {"url": url, "token": rt.room.token, "room": rt.room.public(), "status": self.status(),
                "qr": {"version": code.version, "size": code.size, "runs": code.runs(), "rows": code.rows()}}

    async def rotate(self) -> dict[str, Any]:
        rt = self._room()
        rt.room.rotate()
        # el enlace para VLC/mpv lleva su propia credencial, que no depende del token: sin retirarla, la invitación
        # vieja seguiría abriendo la sala después de «Enlace nuevo». Se vuelve a acuñar al pedir el enlace otra vez.
        if rt.player_guest:
            with contextlib.suppress(KeyError):
                rt.room.kick(rt.player_guest)
            rt.player_guest = ""
        # la clave AES de la retransmisión sale del token: con el viejo, quien entre por el enlace nuevo no podría
        # descifrar nada. Se rehace con la nueva; los que ya estaban dentro necesitan entrar con el enlace nuevo.
        if rt.streams:
            self.retry_media()
            self._notice(rt, "El anfitrión ha cambiado el enlace: entra con el nuevo para seguir viendo")
        return await self.link()

    async def close(self, reason: str = "host") -> dict[str, Any]:
        rt = self.rt
        if rt is None or self._closing:
            return self.status()
        self._closing = True
        try:
            rt.room.closed = True
            text = {"host": "El anfitrión ha cerrado la sala", "expired": "La sala ha caducado",
                    "player": "El reproductor se ha cerrado"}.get(reason, "La sala se ha cerrado")
            self._broadcast("closed", {"reason": reason, "text": text})
            for q in list(rt.queues):
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(None)
            if rt.task is not None and rt.task is not asyncio.current_task():
                rt.task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await rt.task
            for t in list(rt.jobs):
                if t is not asyncio.current_task():
                    t.cancel()
            for st in list(rt.streams.values()):
                await st.stop()
            self.rt = None
            # let the event streams deliver «closed», and a guest that polls (the tunnel buffers SSE) start one more
            # api/me and get the 410: stopping the server sooner leaves it retrying a dead address for ever
            await asyncio.sleep(1.5)
            # H51 · se para SIEMPRE que haya túnel, no solo cuando ya contestaba: uno a medio abrir también es un
            # proceso de cloudflared con una puerta hacia fuera, y la promesa es que no vive más que la sala.
            if self.tunnel_task is not None:
                self.tunnel_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self.tunnel_task
                self.tunnel_task = None
            if self.tunnel is not None:
                with contextlib.suppress(Exception):
                    await self.tunnel.stop()
            self.tunnel = None
            self.public_url = None
            self.pending_url = None
            self.tunnel_state = "off"
            self.tunnel_progress = ""
            self.tunnel_error = ""
            self.tunnel_ready_s = None
            self.reachable = None
            await self.http.stop()
            # a guest asking for a relay right now is inside a handler of that server: only once it is down can no new
            # ffmpeg appear. Whatever started meanwhile is stopped here, and only then does the folder go.
            for st in list(rt.streams.values()):
                await st.stop()
            await asyncio.to_thread(self._remove_dir, rt.dir)
            # the host's mu-share learns it too (closed from its menu, from another client or by expiry), once the
            # server is down
            self._host_push(rt, "closed", text if reason != "host" else "Sala cerrada")
            log.info("room %s closed (%s)", rt.room.id, reason)
        finally:
            self._closing = False
        return self.status()

    @staticmethod
    def _remove_dir(path: Path) -> None:
        import shutil  # noqa: PLC0415

        if path.name and path.parent.name == "share":
            shutil.rmtree(path, ignore_errors=True)

    def status(self) -> dict[str, Any]:
        rt = self.rt
        open_ = rt is not None and rt.room.alive()
        out: dict[str, Any] = {
            "open": open_, "running": self.http.running, "port": self.http.port or self.port_pref,
            "url": None, "room": None, "guests": [], "pending": [], "media": None, "notices": [],
            "firewall": self.firewall if open_ else None,
            "reachable": self.reachable if open_ else None, "reach_checking": self.reach_checking,
            "tunnel": getattr(self.tunnel, "name", None),
            "public_url": self.public_url, "lan_only": self.public_url is None, "lan_url": None,
            "tunnel_error": self.tunnel_error, "tunnel_state": self.tunnel_state,
            "tunnel_progress": self.tunnel_progress, "tunnel_ready_s": self.tunnel_ready_s,
            "pending_url": self.pending_url,
            # installed here, and downloadable from the pinned vendor.lock asset (F1: the UI offers both)
            "tunnel_available": tunnel_mod.find_cloudflared(self.server.root) is not None,
            "tunnel_downloadable": tunnel_mod.platform_asset(self.server.root) is not None,
            "mode": None, "viewers": 0, "max_viewers": 0, "chat": [], "open_control": False,
            "subida": "sin dato", "subida_mbps": None, "aforo_sugerido": None, "aforo": 0,
            "guest_of": self.guest.state.public() if self.guest is not None else None,
        }
        if open_ and rt is not None:
            out.update({"url": self.base_url() + rt.room.link_path(), "room": rt.room.public(),
                        "lan_url": self.lan_base() + rt.room.link_path(),
                        # H44/C6 · qué reproductor abrió la sala: el menú solo la gestiona en ESE reproductor;
                        # otra ventana del mismo equipo la ve abierta pero no la confunde con la suya
                        "host_session": rt.session_id,
                        "guests": [g.public() for g in rt.room.active_guests()],
                        "pending": [g.public() for g in rt.room.pending()], "media": self._media_public(rt),
                        "notices": list(rt.notices)[-5:], "title": rt.raw.get("media-title") or "",
                        "mode": rt.room.mode, "viewers": rt.room.viewers(), "max_viewers": rt.room.max_guests,
                        "chat": list(rt.chat)[-10:], "open_control": rt.room.open_control,
                        **self._capacity_status(rt)})
        return out

    def _capacity_status(self, rt: RoomRuntime) -> dict[str, Any]:
        mbps = self.uplink[0] if self.uplink else None
        return {"subida": f"{mbps:g} Mb/s" if mbps else "sin dato", "subida_mbps": mbps,
                "aforo_sugerido": rt.room.suggested, "aforo": rt.room.max_guests}

    def _session(self, rt: RoomRuntime) -> Session | None:
        s = self.server.sessions.get(rt.session_id) if rt.session_id else None
        return s if s is not None and s.connected else None

    def _session_event(self, kind: str, session: Session) -> None:
        rt = self.rt
        if kind == "closed" and rt is not None and rt.session_id == session.id:
            self._spawn(rt, self.close("player"))
        g = self.guest
        if kind == "closed" and g is not None and g.session.id == session.id:
            self.guest = None
            g.stopped = True
            if g.task is not None:
                g.task.cancel()

    # -- H44/C6 · entrar en la sala de otro ----------------------------------------------------------------

    async def join_room(self, session: Session, url: str, name: str | None) -> dict[str, Any]:
        """Join the room the invitation points at and follow the host from this player."""
        link = guest_mod.parse_link(url)
        if link is None:
            raise RpcError(INVALID_PARAMS, t("eso no es un enlace de sala (…/s/<sala>#k=…)"))
        # el anfitrión no puede ser invitado de sí mismo (se seguiría a sí mismo); OTRO reproductor de este equipo
        # sí puede entrar, y es justo el caso de probarlo en casa con dos ventanas
        if (self.rt is not None and self.rt.room.alive() and self.rt.room.id == link.room
                and self.rt.session_id == session.id):
            raise RpcError(INVALID_PARAMS, t("esa sala es tuya: ya la estás viendo"))
        await self.leave_room()
        who = (name or "").strip() or socket.gethostname() or "Invitado"
        g = guest_mod.GuestSession(self, session, link, who[:24])
        try:
            out = await g.join()
        except guest_mod.GuestError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from None
        except (OSError, asyncio.TimeoutError) as exc:
            raise RpcError(INVALID_PARAMS, t("no se puede llegar a la sala: %s") % (exc,)) from None
        self.guest = g
        log.info("share guest joined %s as %s", link.room, who)
        return out

    async def leave_room(self) -> dict[str, Any]:
        g = self.guest
        self.guest = None
        if g is None:
            return {"joined": False}
        with contextlib.suppress(Exception):
            await g.leave()
        return {"joined": False, "left": g.link.room}

    def notify_guest(self, g: guest_mod.GuestSession, kind: str, text: str) -> None:
        """Tell the player's own mu-share what is happening in the room we are visiting."""
        if self.guest is not g and kind != "left":
            return
        s = g.session
        if s is None or not s.connected:
            return
        if kind == "left":
            self.guest = None
        self._seq += 1
        payload = {"event": "share-guest", "kind": kind, "text": text, "guest_of": g.state.public(),
                   "status": self.status()}
        s.push_event(TARGET, f"share-guest:{self._seq}", kind, payload, final=True)

    def _spawn(self, rt: RoomRuntime, coro: Any) -> asyncio.Task[Any]:
        t = asyncio.create_task(coro)
        rt.jobs.add(t)
        t.add_done_callback(rt.jobs.discard)
        return t

    # -- permissions (host side) ---------------------------------------------------------------------------

    def _guest(self, rt: RoomRuntime, guest_id: str) -> Any:
        g = rt.room.guests.get(guest_id)
        if g is None or g.kicked:
            raise RpcError(NOT_FOUND, t("ese invitado ya no está en la sala"))
        return g

    def set_permission(self, guest_id: str, perm: str) -> dict[str, Any]:
        rt = self._room()
        if perm not in PERMS:
            raise RpcError(INVALID_PARAMS, f"perm debe ser {' o '.join(PERMS)}")
        g = self._guest(rt, guest_id)
        before = g.perm
        try:
            rt.room.set_perm(guest_id, perm)
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from None
        if perm == PERM_CONTROL:
            text = f"{g.name} puede controlar la reproducción"
        else:
            text = f"{g.name} ya no controla la reproducción" if before == PERM_CONTROL else ""
        self._send_to(rt, g.id, "perm", {"perm": g.perm, "pending": False})
        if text:
            self._notice(rt, text, kind="perm", who=g.name, host_osd=False)
        self._guests_changed(rt)
        return self.status()

    def deny(self, guest_id: str) -> dict[str, Any]:
        rt = self._room()
        g = self._guest(rt, guest_id)
        rt.room.deny(guest_id)
        self._send_to(rt, g.id, "perm", {"perm": g.perm, "pending": False, "denied": True})
        self._guests_changed(rt)
        return self.status()

    def kick(self, guest_id: str) -> dict[str, Any]:
        rt = self._room()
        g = self._guest(rt, guest_id)
        rt.room.kick(guest_id)
        self._send_to(rt, g.id, "kicked", {"text": t("El anfitrión te ha sacado de la sala")})
        for q, gid in list(rt.queues.items()):
            if gid == g.id:
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(None)
        self._notice(rt, f"{g.name} ha salido de la sala", kind="kick", who=g.name, host_osd=False)
        self._guests_changed(rt)
        return self.status()

    # -- events to guests and host ---------------------------------------------------------------------------

    def _put(self, q: asyncio.Queue[bytes | None], data: bytes) -> None:
        try:
            q.put_nowait(data)
        except asyncio.QueueFull:  # a stuck client: drop its oldest message
            with contextlib.suppress(asyncio.QueueEmpty):
                q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(data)

    def _broadcast(self, event: str, data: Any) -> None:
        rt = self.rt
        if rt is None:
            return
        raw = sse_event(event, data)
        for q in list(rt.queues):
            self._put(q, raw)

    def _send_to(self, rt: RoomRuntime, guest_id: str, event: str, data: Any) -> None:
        raw = sse_event(event, data)
        for q, gid in list(rt.queues.items()):
            if gid == guest_id:
                self._put(q, raw)

    def _host_push(self, rt: RoomRuntime, kind: str, text: str = "", **extra: Any) -> None:
        s = self._session(rt)
        if s is None:
            return
        self._seq += 1
        payload = {"event": "share", "kind": kind, "text": text, **extra, "status": self.status()}
        s.push_event(TARGET, f"share:{self._seq}", kind, payload, final=True)

    def _notice(self, rt: RoomRuntime, text: str, kind: str = "info", who: str = "", host_osd: bool = True) -> None:
        row = {"text": text, "kind": kind, "who": who, "at": round(time.time(), 2)}
        rt.notices.append(row)
        self._broadcast("notice", row)
        if host_osd:
            self._host_push(rt, "notice", text, notice=row)

    def _guests_changed(self, rt: RoomRuntime) -> None:
        if rt.room.public_mode:  # anonymous viewers only learn how many are watching
            self._broadcast("viewers", {"count": rt.room.viewers(), "max": rt.room.max_guests})
        else:
            self._broadcast("guests", [g.public() for g in rt.room.active_guests()])
        self._host_push(rt, "guests")

    # -- chat and reactions (private rooms) ----------------------------------------------------------------

    def _chat_row(self, rt: RoomRuntime, who: str, guest_id: str, kind: str, text: str = "",
                  reaction: str = "") -> dict[str, Any]:
        rt.chat_seq += 1
        row: dict[str, Any] = {"id": rt.chat_seq, "kind": kind, "who": who, "guest": guest_id,
                               "host": guest_id == "", "text": text, "at": round(time.time(), 2)}
        if reaction:
            emoji, words = REACTIONS[reaction]
            row.update({"reaction": reaction, "emoji": emoji, "words": words})
        if kind == "chat":
            rt.chat.append(row)
        self._broadcast("chat", row)
        self._host_push(rt, "chat", "", chat=row)
        return row

    def guest_chat(self, rt: RoomRuntime, guest: Any, raw: Any) -> dict[str, Any]:
        if rt.room.public_mode:
            raise HttpError(403, t("en una sala pública no hay chat"))
        try:
            text = clean_chat(raw)
        except ValueError as exc:
            raise HttpError(400, str(exc)) from None
        if not rate_ok(guest.chat_times, CHAT_BURST):
            raise HttpError(429, t("vas muy rápido: espera unos segundos"))
        return self._chat_row(rt, guest.name, guest.id, "chat", text)

    def guest_react(self, rt: RoomRuntime, guest: Any, reaction: Any) -> dict[str, Any]:
        if rt.room.public_mode:
            raise HttpError(403, t("en una sala pública no hay reacciones"))
        if not isinstance(reaction, str) or reaction not in REACTIONS:
            raise HttpError(400, t("reacción desconocida"))
        if not rate_ok(guest.react_times, REACT_BURST):
            raise HttpError(429, "demasiadas reacciones: espera unos segundos")
        return self._chat_row(rt, guest.name, guest.id, "reaction", reaction=reaction)

    def host_chat(self, raw: Any) -> dict[str, Any]:
        rt = self._room()
        if rt.room.public_mode:
            raise RpcError(INVALID_PARAMS, t("en una sala pública no hay chat"))
        try:
            text = clean_chat(raw)
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from None
        return self._chat_row(rt, HOST_NAME, "", "chat", text)

    # -- host state ------------------------------------------------------------------------------------------

    async def _prop(self, s: Session, name: str) -> Any:
        try:
            return await s.client.get_property(name, timeout=5)
        except (MpvIpcError, ConnectionError, asyncio.TimeoutError):
            return None

    async def _read_host(self, s: Session) -> dict[str, Any]:
        values = await asyncio.gather(*(self._prop(s, p) for p in STATE_PROPS))
        return dict(zip(STATE_PROPS, values, strict=True))

    def _state_msg(self, raw: dict[str, Any], reason: str) -> dict[str, Any]:
        return {"title": raw.get("media-title") or "", "pos": round(float(raw.get("time-pos") or 0), 3),
                "paused": bool(raw.get("pause")) or bool(raw.get("idle-active")),
                "speed": float(raw.get("speed") or 1.0), "duration": raw.get("duration"),
                "idle": bool(raw.get("idle-active")), "eof": bool(raw.get("eof-reached")), "reason": reason,
                "at": round(time.time(), 3)}

    def _recent_guest(self, rt: RoomRuntime, what: str) -> bool:
        return time.monotonic() - rt.guest_action.get(what, -1e9) < GUEST_ECHO

    async def _poll(self, rt: RoomRuntime) -> None:
        last_mono = time.monotonic()
        muertos = 0        # vueltas seguidas en las que el reproductor no contesta a nada
        try:
            while True:
                room = rt.room
                if room.closed:
                    return
                if room.expired():
                    self._spawn(rt, self.close("expired"))
                    return
                self.limiter.prune()   # its per-IP tables only ever grew while the daemon lived
                s = self._session(rt)
                if s is None:
                    self._spawn(rt, self.close("player"))
                    return
                raw = await self._read_host(s)
                # un mpv que se cierra de golpe (o se cuelga) deja el socket muerto y las propiedades todas a None:
                # sin esto la sala seguía abierta diciendo «nada en reproducción» para siempre
                if all(v is None for v in raw.values()):
                    muertos += 1
                    if muertos >= 3:
                        log.info("share: la sala se cierra porque el reproductor no contesta")
                        self._spawn(rt, self.close("player"))
                        return
                else:
                    muertos = 0
                now = time.monotonic()
                old = rt.raw
                reason = ""
                if raw.get("path") != old.get("path") or raw.get("aid") != old.get("aid"):
                    reason = "file" if raw.get("path") != old.get("path") else "track"
                    if raw.get("path") and reason == "file" and old:
                        self._notice(rt, f"Ahora: {raw.get('media-title') or ''}", kind="file", host_osd=False)
                    self._schedule_media(rt, raw)
                if raw.get("sid") != old.get("sid") or reason:
                    self._schedule_subs(rt, raw)
                if not reason and bool(raw.get("pause")) != bool(old.get("pause")):
                    reason = "pause"
                    if not self._recent_guest(rt, "pause") and not raw.get("idle-active") and old:
                        self._notice(rt, "El anfitrión ha pausado" if raw.get("pause") else "El anfitrión ha reanudado",
                                     kind="pause", who="", host_osd=False)
                if not reason and raw.get("speed") != old.get("speed"):
                    reason = "speed"
                if not reason and old and isinstance(raw.get("time-pos"), (int, float)):
                    predicted = float(old.get("time-pos") or 0)
                    if not old.get("pause"):
                        predicted += (now - last_mono) * float(old.get("speed") or 1.0)
                    if abs(float(raw["time-pos"]) - predicted) > SEEK_JUMP:
                        reason = "seek"
                        if not self._recent_guest(rt, "seek"):
                            self._notice(rt, f"El anfitrión ha saltado a {clock(raw['time-pos'])}", kind="seek",
                                         host_osd=False)
                        # H54 · si el salto cae fuera de lo que la retransmisión tiene, se rehace ahí
                        if (now - rt.relay_restart > RELAY_RESTART_GRACE
                                and self._relay_misses(rt, float(raw["time-pos"]))):
                            rt.relay_restart = now
                            log.info("share: relay rehecho en %.1fs (el salto cae fuera)", raw["time-pos"])
                            self._schedule_media(rt, raw)
                if not reason and (not rt.state or (not raw.get("pause") and now - rt.sent_at >= HEARTBEAT)):
                    reason = "tick"
                rt.raw = raw
                last_mono = now
                if not rt.invited:
                    self._maybe_invite(rt)
                if reason:
                    rt.state = self._state_msg(raw, reason)
                    rt.sent_at = now
                    self._broadcast("state", rt.state)
                self._media_progress(rt)
                await asyncio.sleep(POLL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("share poller failed")

    # -- media -----------------------------------------------------------------------------------------------

    def _media_public(self, rt: RoomRuntime) -> dict[str, Any]:
        m = dict(rt.media)
        m.pop("path", None)
        m.pop("local", None)   # H44/C2: la ruta real del fichero no se publica; se sirve por /s/<sala>/file
        # El menú necesita saber cuánto lleva preparándose (para no enseñar «preparando…» mudo para siempre)
        # y si tiene sentido reintentar. Sin nada puesto no hay nada que reintentar: eso no es un fallo.
        if m.get("kind") == "preparing":
            m["elapsed"] = round(time.monotonic() - rt.media_since, 1)
        for prefix, key in (("", "stream"), ("relay_", "relay_stream")):
            st = rt.streams.get(m.get(key)) if isinstance(m.get(key), str) else None
            started = getattr(st, "started_at", None) if st is not None else None
            if started is not None:
                m[prefix + "elapsed"] = round(time.time() - started, 1)
        m["retry"] = bool(rt.raw.get("path")) and m.get("kind") in ("preparing", "none")
        return m

    def _relay_misses(self, rt: RoomRuntime, pos: float) -> bool:
        """¿La retransmisión que están viendo los invitados contiene este segundo?

        Lo que hay se extiende desde donde arrancó (`offset`) hasta lo que lleve producido; antes de su principio
        no hay NADA, y por eso un salto hacia atrás dejaba al invitado clavado en el minuto donde arrancó —la
        corrección de deriva lo empujaba una y otra vez al segundo 0 de la retransmisión, que se ve como un vídeo
        congelado y sin play—. Un directo no cuenta: ahí no se salta."""
        for prefix, key in (("", "stream"), ("relay_", "relay_stream")):
            sid = rt.media.get(key)
            st = rt.streams.get(sid) if sid else None
            if st is None or not isinstance(st.duration, (int, float)):
                continue
            start = float(rt.media.get(prefix + "offset") or st.offset or 0.0)
            if pos < start - RELAY_SLACK:
                return True
            if rt.media.get(prefix + "complete"):
                continue
            ready = float(rt.media.get(prefix + "ready") or 0.0)
            if pos > start + ready + RELAY_SLACK:
                return True
        return False

    def _media_progress(self, rt: RoomRuntime) -> None:
        changed = False
        for key in ("stream", "relay_stream"):
            sid = rt.media.get(key)
            st = rt.streams.get(sid) if sid else None
            if st is None:
                continue
            info = st.info()
            prefix = "" if key == "stream" else "relay_"
            new = {prefix + "status": info["status"], prefix + "mode": info["mode"], prefix + "ready": info["ready"],
                   prefix + "complete": info["complete"], prefix + "error": info["error"]}
            if any(rt.media.get(k) != v for k, v in new.items()):
                status_changed = rt.media.get(prefix + "status") != new[prefix + "status"] or \
                    rt.media.get(prefix + "complete") != new[prefix + "complete"] or \
                    (not rt.media.get(prefix + "ready") and new[prefix + "ready"])
                rt.media.update(new)
                if status_changed or time.monotonic() - rt.media_sent >= 1.0:
                    changed = True
        if changed:
            self._send_media(rt)

    def _send_media(self, rt: RoomRuntime) -> None:
        rt.media_sent = time.monotonic()
        self._broadcast("media", self._media_public(rt))
        self._maybe_invite(rt)

    def _schedule_media(self, rt: RoomRuntime, raw: dict[str, Any]) -> None:
        path = raw.get("path")
        key = (path, raw.get("aid"))
        rt.media_key = key
        rt.info = None
        rt.probe_info = None
        rt.probe_url = ""
        rt.media_since = time.monotonic()
        # Un reintento no puede dejar dos preparaciones a la vez (dos ffprobe y, peor, dos ffmpeg).
        if rt.media_task is not None and not rt.media_task.done():
            rt.media_task.cancel()
        if not path:
            rt.media = {"kind": "none", "reason": t("nada en reproducción")}
            self._send_media(rt)
            return
        rt.media = {"kind": "preparing", "title": raw.get("media-title") or ""}
        self._send_media(rt)
        rt.media_task = self._spawn(rt, self._prepare_media(rt, key, str(path)))

    async def _warm_probe(self, rt: RoomRuntime, key: tuple[Any, ...], url: str) -> None:
        """F6 · ffprobe a direct URL while the guest still plays it.

        When that browser cannot and asks for the relay, `_start_stream` would probe again: over a tunnel that is
        seconds of waiting before the first segment. If the probe fails the direct path may still work, so this is
        best-effort and the relay probes on demand as before."""
        try:
            data = await asyncio.to_thread(hls.probe, hls.Input(url))
        except Exception:  # noqa: BLE001
            return
        if rt.media_key == key and not rt.room.closed:
            rt.probe_info, rt.probe_url = data, url

    async def _audio_ff_index(self, s: Session) -> int | None:
        tracks = await self._prop(s, "track-list") or []
        for t in tracks:
            if t.get("type") == "audio" and t.get("selected") and not t.get("external"):
                idx = t.get("ff-index")
                return int(idx) if isinstance(idx, int) else None
        return None

    async def _local_path(self, s: Session | None, path: str) -> Path:
        """mpv's ``path`` of a local file, absolute (a relative one is relative to mpv's working directory)."""
        p = Path(path.removeprefix("file://"))
        if not p.is_absolute() and s is not None:
            cwd = await self._prop(s, "working-directory")
            if cwd:
                p = Path(str(cwd)) / p
        return p

    async def _prepare_media(self, rt: RoomRuntime, key: tuple[Any, ...], path: str) -> None:
        s = self._session(rt)
        media: dict[str, Any]
        try:
            if not hls.is_url(path):
                local = await self._local_path(s, path)
                if not local.is_file():
                    raise ValueError("solo se retransmiten archivos de este equipo o vídeos de internet")
                audio_index = await self._audio_ff_index(s) if s is not None else None
                # H44/C4 · el fichero original se ofrece SIEMPRE («abrir en tu reproductor»): cero CPU del
                # anfitrión, calidad original, todos los códecs y saltos instantáneos (0,36 s y 0,07 s medidos).
                # Si además lo lleva el navegador (H.264/AAC en MP4), esa es la vía de la página; si no, se hace el
                # relay de siempre para el navegador y se ofrecen las dos cosas a la vez.
                probe = await asyncio.to_thread(hls.probe, hls.Input(str(local)))
                if rt.media_key == key:
                    rt.probe_info, rt.probe_url = probe, str(local)
                # H51 · un testigo POR PELÍCULA en la URL. Sin él `/s/<sala>/file` es la misma cadena para
                # todas, y quien la está reproduciendo —el navegador, el modo invitado, VLC— no tiene forma de
                # saber que el anfitrión ha cambiado de película: se queda con la anterior. Se deriva del secreto
                # de la sala para no publicar nada de la ruta real.
                token = hmac.new(rt.room.secret, str(local).encode("utf-8", "replace"), hashlib.sha256) \
                    .hexdigest()[:12]
                media = {"kind": "file", "url": f"/s/{rt.room.id}/file?v={token}", "v": token, "source": "local",
                         "local": str(local), "name": local.name, "size": local.stat().st_size,
                         "duration": hls.duration_of(probe) or None}
                if hls.browser_playable(probe, local):
                    media["browser"] = "direct"
                else:
                    # El fichero original YA se puede servir; el relay es solo para el navegador y tarda. Se
                    # anuncia antes de arrancarlo, o «preparando…» dura hasta que ffmpeg escribe el primer
                    # segmento aunque el invitado de Atalaya/mpv pueda cargar el original al instante.
                    media["browser"] = "relay"
                    if rt.media_key == key and not rt.room.closed:
                        rt.media = {**media, "subs": rt.media.get("subs"), "relay_pending": True}
                        self._send_media(rt)
                    at = self._host_pos(rt)
                    try:
                        st = await self._start_stream(rt, [hls.Input(str(local), start=at)], audio_index)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - el original sigue disponible: no se pierde
                        log.warning("share relay for %s: %s", path, exc)
                        media.update({"relay_status": "failed", "relay_error": str(exc) or type(exc).__name__})
                    else:
                        media.update({"relay_url": self._stream_url(rt, st), "relay_stream": st.id,
                                      "relay_offset": at})
            elif hls.plain_direct(path):
                media = {"kind": "direct", "url": path, "source": "url", "can_relay": True, "path": path}
                self._spawn(rt, self._warm_probe(rt, key, path))
            else:
                seed = None
                if s is not None:
                    res = await self._prop(s, "user-data/mpv/ytdl/json-subprocess-result")
                    if isinstance(res, dict) and res.get("status") == 0 and isinstance(res.get("stdout"), str):
                        seed = res["stdout"]
                info: dict[str, Any] | None = None
                with contextlib.suppress(RpcError, Exception):
                    info = await self.server.ytdl.raw_info(path, seed=seed)
                rt.info = info
                direct = hls.pick_direct(info) if info else None
                if direct:
                    media = {"kind": "direct", "url": direct["url"], "source": "web", "can_relay": True,
                             "format": direct.get("format_id"), "path": path}
                else:
                    inputs = hls.pick_relay(info) if info else [hls.Input(path)]
                    at = 0.0 if info is None or info.get("is_live") else self._host_pos(rt)
                    inputs = [hls.Input(i.url, i.headers, start=at) for i in inputs]
                    st = await self._start_stream(rt, inputs, None)
                    media = {"kind": "hls", "url": self._stream_url(rt, st), "stream": st.id, "source": "web",
                             "offset": at}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("share media for %s: %s", path, exc)
            media = {"kind": "none", "reason": str(exc) or type(exc).__name__}
        if rt.media_key != key or rt.room.closed:
            return
        media["title"] = rt.raw.get("media-title") or ""
        subs = rt.media.get("subs")
        rt.media = {**media, "subs": subs}
        self._media_progress(rt)
        self._send_media(rt)

    def _stream_url(self, rt: RoomRuntime, st: hls.HlsStream) -> str:
        return f"/s/{rt.room.id}/media/{st.id}/{st.playlist_name}"

    def _must_be_open(self, rt: RoomRuntime) -> None:
        """Probing a URL takes seconds. If the room closed meanwhile, starting ffmpeg now would transcode the whole
        film at full CPU with nobody watching, and recreate the folder close() had just deleted."""
        if rt.room.closed or self.rt is not rt:
            raise RuntimeError("la sala se ha cerrado")

    def _host_pos(self, rt: RoomRuntime) -> float:
        """H44/C5 · dónde va el anfitrión ahora mismo, para que el relay empiece ahí y no en el segundo 0."""
        pos = rt.raw.get("time-pos")
        return max(0.0, float(pos)) if isinstance(pos, (int, float)) else 0.0

    async def _start_stream(self, rt: RoomRuntime, inputs: list[hls.Input], audio_index: int | None,
                            probes: list[dict[str, Any]] | None = None) -> hls.HlsStream:
        if not hls.ffmpeg_bin():
            raise RuntimeError("ffmpeg no está instalado")
        self._must_be_open(rt)
        if probes is None:
            probes = [await asyncio.to_thread(hls.probe, i) for i in inputs]
        needs_video = any(hls.video_stream(p) is not None and not hls.video_copyable(hls.video_stream(p))
                          for p in probes)
        hw_plan = None
        if needs_video:
            caps = await self.server.convert.hw_caps()
            hw_plan = hw_mod.plan_for(caps, "h264")
        sid = secrets.token_hex(4)
        out = rt.dir / sid
        # probing a URL takes seconds: the room may have been closed meanwhile, and starting now would transcode the
        # whole film at full CPU for ever AND recreate the folder that close() had just deleted
        self._must_be_open(rt)
        # F4 · cifrado de la retransmisión: la clave sale del token de la sala (la página deriva la misma) y el IV
        # es de este relay; los dos van en la lista, la clave NO viaja. `token_urlsafe(12)` son 16 caracteres.
        key_info = hls.write_key_info(out, rt.room.hls_key(), secrets.token_urlsafe(12))
        plans = hls.plans_for(inputs, probes, out, audio_index=audio_index, hw=hw_plan, key_info=key_info)
        st = hls.HlsStream(sid, out, plans, duration=hls.duration_of(probes[0]),
                           offset=max((i.start for i in inputs), default=0.0))
        st.start()
        rt.streams[sid] = st
        # H54 · no se anuncia una retransmisión que todavía no se puede pedir: ffmpeg tarda un momento en escribir
        # la lista, y quien la pidiera antes se llevaría un 404. Se nota al REHACERLA (el invitado ya está viendo
        # algo y reengancha al instante); en el primer arranque lo tapaba el «preparando».
        wait_until = time.monotonic() + PLAYLIST_WAIT
        try:
            while time.monotonic() < wait_until:
                if st.status == "failed":
                    break
                # H54/F6 · no se anuncia una lista vacía: hls.js se la queda y no vuelve a mirar hasta pasado un
                # `targetduration` entero, que es justo el arranque que se nota. Con un segmento dentro, arranca ya.
                if st.playlist.exists() and st.info()["segments"]:
                    break
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            # Un reintento (o el cierre de la sala) corta esta espera: que no quede un ffmpeg suelto.
            if rt.streams.pop(sid, None) is not None:
                await st.stop()
            raise
        while len(rt.streams) > MAX_STREAMS:
            old_id = next(iter(rt.streams))
            old = rt.streams.pop(old_id)
            await old.stop()
            await asyncio.to_thread(old.remove_files)
        log.info("share relay %s: %s (%s)", sid, plans[0].mode, inputs[0].url[:80])
        self._apply_capacity(rt)   # B · the bitrate of THIS relay is what the seats are counted with
        return st

    def _relay_alive(self, rt: RoomRuntime, sid: Any) -> bool:
        st = rt.streams.get(sid) if isinstance(sid, str) else None
        return st is not None and st.status in ("preparing", "running", "done") and st.playlist.exists()

    async def relay(self) -> dict[str, Any]:
        """A guest cannot play what it was given (or its relay died): make —or remake— the HLS relay.

        F6 · before this only a web video's direct URL had a relay, and a relay that had been evicted or had
        failed was never rebuilt: the guest kept asking for a playlist that returned 404. Now a local file the
        browser claimed to open, a web video that only had a relay, and a dead relay all come back the same way."""
        rt = self._room()
        m = rt.media
        kind = m.get("kind")
        if kind not in ("direct", "file", "hls"):
            return self._media_public(rt)
        if m.get("relay_pending"):
            return self._media_public(rt)
        sid = m.get("stream") if kind == "hls" else m.get("relay_stream")
        if self._relay_alive(rt, sid):
            return self._media_public(rt)
        key = rt.media_key
        m["relay_pending"] = True
        try:
            probes: list[dict[str, Any]] | None = None
            if kind == "file":
                local = m.get("local")
                if not local:
                    raise RuntimeError("no hay archivo que retransmitir")
                at = self._host_pos(rt)
                inputs = [hls.Input(str(local), start=at)]
                if rt.probe_info and rt.probe_url == str(local):
                    probes = [rt.probe_info]
            else:
                info = rt.info
                origin = str(m.get("path") or rt.media_key[0] or m.get("url") or "")
                if info:
                    inputs = hls.pick_relay(info)
                elif origin:
                    inputs = [hls.Input(origin)]
                else:
                    raise RuntimeError("no hay nada que retransmitir")
                at = 0.0 if info is not None and info.get("is_live") else self._host_pos(rt)
                inputs = [hls.Input(i.url, i.headers, start=at) for i in inputs]
                if kind == "direct" and len(inputs) == 1 and rt.probe_info and rt.probe_url == origin:
                    probes = [rt.probe_info]
            st = await self._start_stream(rt, inputs, None, probes=probes)
        except Exception as exc:  # noqa: BLE001
            m.pop("relay_pending", None)
            raise HttpError(503, t("no se pudo retransmitir: %s") % (exc,)) from exc
        if rt.media_key == key:
            m.pop("relay_pending", None)
            m.update({"relay_url": self._stream_url(rt, st), "relay_stream": st.id, "relay_offset": at})
            if kind == "hls":
                # the page plays m["url"] for a web video: a rebuilt relay has to replace it too
                m.update({"url": m["relay_url"], "stream": st.id, "offset": at, "status": "running",
                          "complete": False, "ready": 0.0, "error": ""})
            self._media_progress(rt)
            self._send_media(rt)
        return self._media_public(rt)

    def retry_media(self) -> dict[str, Any]:
        """Menú · «Reintentar»: vuelve a preparar lo que el anfitrión está viendo, sin cerrar la sala."""
        rt = self._room()
        if not rt.raw.get("path"):
            return self.status()   # nada puesto: «nada todavía» no es un fallo que reintentar
        for st in list(rt.streams.values()):
            self._spawn(rt, st.stop())
        rt.streams.clear()
        self._schedule_media(rt, rt.raw)
        return self.status()

    def _schedule_subs(self, rt: RoomRuntime, raw: dict[str, Any]) -> None:
        key = (raw.get("path"), raw.get("sid"))
        if key == rt.subs_key:
            return
        rt.subs_key = key
        if not raw.get("sid") or raw.get("sid") == "no" or not raw.get("path"):
            if rt.media.get("subs"):
                rt.media["subs"] = None
                self._send_media(rt)
            return
        self._spawn(rt, self._prepare_subs(rt, key, str(raw["path"])))

    async def _prepare_subs(self, rt: RoomRuntime, key: tuple[Any, ...], path: str) -> None:
        s = self._session(rt)
        if s is None:
            return
        tracks = await self._prop(s, "track-list") or []
        track = next((t for t in tracks if t.get("type") == "sub" and t.get("selected")), None)
        subs: dict[str, Any] | None = None
        if track is not None and str(track.get("codec") or "") in hls.TEXT_SUB_CODECS:
            if track.get("external") and track.get("external-filename"):
                ext = str(track["external-filename"])
                source = ext if hls.is_url(ext) else str(await self._local_path(s, ext))
                index = None
            elif not track.get("external") and isinstance(track.get("ff-index"), int):
                source = path if hls.is_url(path) else str(await self._local_path(s, path))
                index = int(track["ff-index"])
            else:
                source, index = "", None
            if source and not source.startswith(("memory://", "edl://")):
                name = secrets.token_hex(4) + ".vtt"
                out = rt.dir / "subs" / name
                out.parent.mkdir(parents=True, exist_ok=True)
                tmp = out.with_suffix(".tmp.vtt")
                cmd = hls.vtt_command(source, tmp, index)
                proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL,
                                                            stdout=asyncio.subprocess.DEVNULL,
                                                            stderr=asyncio.subprocess.PIPE, **spawn_kwargs())
                try:
                    _, err = await asyncio.wait_for(proc.communicate(), 180)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    err = b"timeout"
                except asyncio.CancelledError:
                    # closing the room cancels this task: without killing it, ffmpeg kept going on its own
                    proc.kill()
                    with contextlib.suppress(Exception):
                        await proc.wait()
                    raise
                if proc.returncode == 0 and tmp.is_file():
                    os.replace(tmp, out)
                    subs = {"url": f"/s/{rt.room.id}/subs/{name}", "lang": track.get("lang") or "",
                            "label": track.get("title") or track.get("lang") or "Subtítulos"}
                else:
                    log.warning("share subs: %s", err.decode("utf-8", "replace").strip()[-300:])
        if rt.subs_key != key or rt.room.closed:
            return
        rt.media["subs"] = subs
        self._send_media(rt)

    # -- HTTP -------------------------------------------------------------------------------------------------

    def _page(self, req: Request | None = None) -> Response:
        resp = Response.file(self.www / "room.html", cache="no-cache")
        if app_name() != "MPV-UOS":
            resp.body = resp.body.replace(b"MPV-UOS", app_name().encode("utf-8"))
        resp.headers.update({"Content-Security-Policy": CSP, "Referrer-Policy": "no-referrer",
                             "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"})
        return resp

    @staticmethod
    def _file(path: Path, ctype: str, cache: str, req: Request) -> Response:
        """A file with byte ranges, read in chunks as it is written out.

        H44/C1: this used to be ``data = path.read_bytes()`` and then slice the range out of that buffer, so a 4 GB
        film would have been **4 GB of RSS per request**. It did not show because only 4 s HLS segments came through
        here, but serving the original file (``/s/<room>/file``, C2) made it a real problem. Measured with a 428 MB
        MKV served to mpv: **2.052 kB of RSS**, first frame in 0,36 s and a seek to minute 98 in 0,07 s.
        The Range behaviour is exactly the one that was here before (206 + ``Content-Range``, ``Accept-Ranges``,
        416 with ``bytes * /size`` when it cannot be satisfied); only where the bytes come from changed."""
        try:
            size = path.stat().st_size
            if not path.is_file():
                raise HttpError(404)
        except OSError:
            raise HttpError(404) from None
        headers = {"Content-Type": ctype, "Cache-Control": cache, "Accept-Ranges": "bytes",
                   "X-Content-Type-Options": "nosniff"}
        status, start, end = 200, 0, size - 1
        rng = req.headers.get("range", "")
        m = re.match(r"^bytes=(\d*)-(\d*)$", rng.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)) if m.group(2) else size - 1, size - 1)
            else:
                start, end = max(0, size - int(m.group(2))), size - 1
            if start > end or start >= size:
                return Response(416, {"Content-Range": f"bytes */{size}"}, b"")
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            status = 206
        length = max(0, end - start + 1)
        # con `stream` el servidor no pone Content-Length solo: hay que decirlo, o el navegador no sabe cuánto viene
        headers["Content-Length"] = str(length)

        async def chunks() -> AsyncIterator[bytes]:
            left = length
            fh = None
            for attempt in range(4):
                try:
                    fh = await asyncio.to_thread(path.open, "rb")
                    break
                except PermissionError:
                    # Windows: `-hls_flags temp_file` renames segments/playlists while a request is opening them
                    if attempt == 3:
                        raise
                    await asyncio.sleep(0.05)
            assert fh is not None
            with fh:
                await asyncio.to_thread(fh.seek, start)
                while left > 0:
                    data = await asyncio.to_thread(fh.read, min(FILE_CHUNK, left))
                    if not data:
                        break
                    left -= len(data)
                    yield data

        if length == 0:
            return Response(status, headers, b"")
        return Response(status, headers, b"", stream=chunks())

    @staticmethod
    async def _read_retry(path: Path, binary: bool = True) -> Any:
        """Read a small file even while ffmpeg's ``temp_file`` renames it (Windows gives PermissionError for a
        moment). A playlist is small and must be served whole: stat-then-stream could also mix two versions."""
        for attempt in range(5):
            try:
                if binary:
                    return await asyncio.to_thread(path.read_bytes)
                return await asyncio.to_thread(path.read_text, encoding="utf-8")
            except PermissionError:
                if attempt == 4:
                    raise
                await asyncio.sleep(0.05)
        raise AssertionError("unreachable")

    def _cookie_header(self, room: Room, guest: Any, exp: float | None = None) -> str:
        """A short-lived, room-scoped credential. The page renews it with every authenticated request."""
        now = time.time()
        exp = now + SESSION_TTL if exp is None else exp
        max_age = max(1, int(min(max(0.0, exp - now), room.expires_at - now)))
        return (f"{COOKIE}={room.cookie_value(guest.id, exp=exp, now=now)}; Path=/s/{room.id}; HttpOnly; "
                f"SameSite=Strict; Max-Age={max_age}")

    def _renew(self, rt: RoomRuntime, req: Request, guest: Any) -> Any:
        # F4 · sliding session: any authenticated request pushes the credential another SESSION_TTL ahead.
        req.renew = (rt.room, guest)
        return guest

    def _guest_from(self, rt: RoomRuntime, req: Request) -> Any:
        guest = rt.room.guest_from_cookie(req.cookies.get(COOKIE))
        if guest is None:
            raise HttpError(401, t("no estás en la sala: abre el enlace de invitación"))
        return self._renew(rt, req, guest)

    def _file_link(self, rt: RoomRuntime, guest_id: str) -> str:
        """The original file for ONE guest: their signed credential plus the per-film token, so a real player
        that is handed this link sees a different URL when the host changes film. The credential lives as long as
        the room (a player cannot renew it mid-film); the browser's own session is the short-lived one."""
        v = rt.media.get("v")
        exp = rt.room.expires_at
        return (f"/s/{rt.room.id}/file?k={rt.room.cookie_value(guest_id, exp=exp)}"
                + (f"&v={v}" if v else ""))

    def _player_url(self, rt: RoomRuntime, guest_id: str, base: str) -> dict[str, Any] | None:
        """H51 · lo que se le da a un reproductor de verdad (mpv, VLC, otro Atalaya), sea lo que sea que haya puesto
        el anfitrión. Antes esto solo existía para un archivo suyo, así que con la TV o con un vídeo de internet el
        invitado se quedaba encerrado en el navegador, que es justo lo que no queremos: en su reproductor lo ve a
        calidad original y los saltos son instantáneos."""
        kind = rt.media.get("kind")
        if kind == "file" and rt.media.get("local"):
            return {"url": base + self._file_link(rt, guest_id), "kind": "file",
                    "quality": "El archivo original del anfitrión, tal cual: calidad original y saltos al instante."}
        if kind == "direct":
            url = str(rt.media.get("url") or "")
            return {"url": url, "kind": "direct",
                    "quality": "El vídeo original de la web, directo: ni pasa por este equipo."} if url else None
        # F4 · a relay is AES-128 encrypted and its key is derived in the page from the invitation fragment; a
        # real player cannot do that, and serving the key by URL would hand it to Cloudflare, which is the whole
        # point of encrypting. An original file (above) still opens in mpv/VLC as always.
        return None

    def _guest_or_key(self, rt: RoomRuntime, req: Request) -> Any:
        """Guest of a GET for media: the cookie or the SAME signed value in the query (``?k=``). A real player —mpv,
        VLC, Atalaya Player as a guest (H44/C6)— does not send our cookie, and the credential is per guest, does not
        open the room and dies with it."""
        cookie = req.cookies.get(COOKIE)
        guest = rt.room.guest_from_cookie(cookie or req.query.get("k"))
        if guest is None:
            raise HttpError(401, t("no estás en la sala: abre el enlace de invitación"))
        # only a browser's cookie is renewed; a player's ?k= link is renewed by asking the page for another one
        return self._renew(rt, req, guest) if cookie else guest

    async def handle(self, req: Request) -> Response:
        # H49/G8 · todo lo que se diga dentro de esta petición va en el idioma de QUIEN la hace (su navegador),
        # no en el de este equipo: los errores de la sala y del mando los lee el invitado, no el anfitrión.
        token = visitor_language(req.headers.get("accept-language"))
        try:
            resp = await self._handle(req)
        finally:
            forget_visitor(token)
        renew = getattr(req, "renew", None)
        if renew is not None and "Set-Cookie" not in resp.headers:
            room, guest = renew
            resp.headers["Set-Cookie"] = self._cookie_header(room, guest)
        return resp

    async def _handle(self, req: Request) -> Response:
        path = req.path
        if req.method in ("GET", "HEAD") and path == "/static/i18n.js":
            # H49/G6 · la sala la abre un invitado en SU navegador: las cadenas van en el idioma que pide él.
            # Fichero aparte y no en línea: la sala se sirve con `script-src 'self'` (ADR-107).
            return Response(200, {"Content-Type": "text/javascript; charset=utf-8", "Cache-Control": "no-cache"},
                            page_script(self.www, req.headers.get("accept-language")))
        if req.method in ("GET", "HEAD") and path.startswith("/static/"):
            name = path[len("/static/"):]
            if name not in STATIC:
                raise HttpError(404)
            return self._file(self.www / name, STATIC[name], "no-cache", req)
        if req.method in ("GET", "HEAD") and path in ("/", "/favicon.ico"):
            if path == "/favicon.ico":
                return self._file(self.www / "icon.svg", STATIC["icon.svg"], "max-age=86400", req)
            return Response.text("Pide el enlace de la sala a quien la ha creado.", 404)
        parts = path.split("/")
        if len(parts) < 3 or parts[1] != "s" or not re.fullmatch(r"[A-Za-z0-9_-]{4,32}", parts[2]):
            raise HttpError(404)
        room_id, rest = parts[2], "/".join(parts[3:])
        if rest == "" and req.method in ("GET", "HEAD"):
            return self._page(req)
        if req.method == "POST":
            origin = req.headers.get("origin")
            host = req.headers.get("host", "")
            if origin and origin.split("://", 1)[-1] != host:
                raise HttpError(403, t("origen no permitido"))
        rt = self.rt
        if rt is None or rt.room.id != room_id or not rt.room.alive():
            raise HttpError(410, t("la sala está cerrada o ha caducado"))
        room = rt.room
        if rest == "api/challenge" and req.method == "POST":
            # F4 · the page asks for a nonce and answers with HMAC(token, nonces): the token never travels.
            body = req.json() or {}
            if not isinstance(body, dict):
                raise HttpError(400, t("cuerpo inválido"))
            ip = req.peer.rsplit(":", 1)[0]
            try:
                server_nonce = room.challenge(body.get("nonce"), ip)
            except JoinError as exc:
                raise HttpError(exc.status, exc.message) from None
            return Response.json({"nonce": server_nonce})
        if rest == "api/join" and req.method == "POST":
            body = req.json() or {}
            if not isinstance(body, dict):
                raise HttpError(400, t("cuerpo inválido"))
            ip = req.peer.rsplit(":", 1)[0]
            try:
                if body.get("proof") is not None:
                    guest = room.join_proof(body.get("nonce"), body.get("proof"), body.get("name"), ip,
                                            self.limiter)
                else:
                    # Atalaya's guest (mpvd/share/guest.py) joins by posting the token in the body; the browser
                    # page never does (F4). The token is not in a URL or a header either way.
                    guest = room.join(body.get("token"), body.get("name"), ip, self.limiter)
            except JoinError as exc:
                raise HttpError(exc.status, exc.message) from None
            if not room.public_mode:  # a public room does not announce each viewer
                self._notice(rt, f"{guest.name} se ha unido", kind="join", who=guest.name)
            self._guests_changed(rt)
            # F5 · `now` and the client's send/receive times give the round trip that maps its clock to ours
            return Response.json({"ok": True, "guest": guest.public(), "room": room.public(),
                                  "now": round(time.time(), 3)},
                                 **{"Set-Cookie": self._cookie_header(room, guest)})
        if rest == "file.m3u" and req.method in ("GET", "HEAD"):
            # un .m3u de una línea: doble clic lo abre en VLC o en mpv en Windows, macOS y Linux. Vale para
            # cualquier cosa que esté puesta, no solo para un archivo del anfitrión (H51).
            who = self._guest_or_key(rt, req)
            base = self.public_url or f"http://{req.headers.get('host', '')}"
            best = self._player_url(rt, who.id, base)
            if best is None:
                raise HttpError(404, t("ahora mismo no hay nada que llevarse a otro reproductor"))
            titulo = str(rt.media.get("title") or rt.media.get("name") or "")
            body = f"#EXTM3U\n#EXTINF:-1,{titulo}\n{best['url']}\n"
            return Response(200, {"Content-Type": "audio/x-mpegurl; charset=utf-8", "Cache-Control": "no-store",
                                  "Content-Disposition": 'attachment; filename="sala.m3u"'},
                            body.encode("utf-8"))
        if rest == "file" and req.method in ("GET", "HEAD"):
            # H44/C2-C3 · el fichero original, para el reproductor del invitado. mpv o VLC no mandan nuestra cookie,
            # así que el enlace lleva el MISMO valor firmado en la query (`?k=`): es de ese invitado, no sirve para
            # entrar en la sala y caduca con ella. La ruta real del fichero no se publica en ningún sitio.
            who = self._guest_or_key(rt, req)
            local = rt.media.get("local")
            if not local or rt.media.get("kind") != "file":
                raise HttpError(404, t("lo que se está viendo no es un archivo de este equipo"))
            name = str(rt.media.get("name") or "video")
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            return self._file(Path(str(local)), ctype, "private, max-age=3600", req)
        if (rest.startswith("media/") or rest.startswith("subs/")) and req.method in ("GET", "HEAD"):
            self._guest_or_key(rt, req)
            if rest.startswith("subs/"):
                name = rest[len("subs/"):]
                if not SUB_RE.match(name):
                    raise HttpError(404)
                return self._file(rt.dir / "subs" / name, "text/vtt; charset=utf-8", "no-cache", req)
            _, sid, name = (rest.split("/", 2) + ["", ""])[:3]
            st = rt.streams.get(sid)
            if st is None or not SEG_RE.match(name):
                raise HttpError(404)
            if name.endswith(".m3u8"):
                key = req.query.get("k")
                try:
                    # la lista pequeña se lee entera, con reintento: en Windows ffmpeg la renombra mientras se
                    # serviría y `stat` + apertura perezosa podían mezclar dos versiones o fallar al abrir
                    if not key:
                        data = await self._read_retry(st.dir / name)
                        return Response(200, {"Content-Type": "application/vnd.apple.mpegurl",
                                              "Cache-Control": "no-cache"}, data)
                    # H51 · con credencial en la query (mpv, VLC) hay que ponérsela también a cada trozo: la lista
                    # los nombra en relativo, el reproductor los pediría a pelo y se llevaría un 401 en el primero.
                    text = await self._read_retry(st.dir / name, binary=False)
                except OSError:
                    raise HttpError(404) from None
                lines = [ln if (not ln or ln.startswith("#")) else f"{ln}?k={key}" for ln in text.split("\n")]
                return Response(200, {"Content-Type": "application/vnd.apple.mpegurl; charset=utf-8",
                                      "Cache-Control": "no-cache"}, "\n".join(lines).encode("utf-8"))
            return self._file(st.dir / name, "video/mp2t", "private, max-age=3600", req)
        guest = self._guest_from(rt, req)
        if rest == "api/filelink":
            # H44/C3 + H51 · lo que este invitado puede abrir en SU reproductor, sea un archivo del anfitrión, un
            # vídeo de internet o una retransmisión. La credencial firmada va en la query porque mpv y VLC no
            # mandan nuestra cookie.
            base = self.public_url or f"http://{req.headers.get('host', '')}"
            best = self._player_url(rt, guest.id, base)
            if best is None:
                raise HttpError(404, t("ahora mismo no hay nada que llevarse a otro reproductor"))
            return Response.json({**best, "m3u": f"{base}/s/{room.id}/file.m3u"})
        if rest == "api/me":
            return Response.json({"guest": guest.public(), "room": room.public(), "state": rt.state or None,
                                  "media": self._media_public(rt), "notices": list(rt.notices)[-5:],
                                  "chat": [] if room.public_mode else list(rt.chat)[-30:],
                                  "reactions": {k: v[0] for k, v in REACTIONS.items()},
                                  "tunnel": self.public_url is not None, "now": round(time.time(), 3)})
        if rest == "events" and req.method in ("GET", "HEAD"):
            return Response.sse(self._events(rt, guest))
        if rest == "api/cmd" and req.method == "POST":
            body = req.json()
            if not isinstance(body, dict) or not body.get("cmd"):
                raise HttpError(400, t("falta cmd"))
            return Response.json(await self._guest_command(rt, guest, str(body["cmd"]), body))
        if rest in ("api/chat", "api/react") and req.method == "POST":
            body = req.json()
            if not isinstance(body, dict):
                raise HttpError(400, t("cuerpo inválido"))
            row = self.guest_chat(rt, guest, body.get("text")) if rest == "api/chat" else \
                self.guest_react(rt, guest, body.get("reaction"))
            return Response.json({"ok": True, "chat": row})
        if rest == "api/request" and req.method == "POST":
            if room.public_mode:
                raise HttpError(403, t("en una sala pública solo se puede ver"))
            if room.request_control(guest.id):
                self._host_push(rt, "request", f"{guest.name} pide el control", guest=guest.public())
                self._guests_changed(rt)
            return Response.json({"perm": guest.perm, "pending": guest.pending,
                                 "open_control": room.open_control})
        if rest == "api/leave" and req.method == "POST":
            room.guests.pop(guest.id, None)
            if not room.public_mode:
                self._notice(rt, f"{guest.name} se ha ido", kind="leave", who=guest.name)
            self._guests_changed(rt)
            return Response.json({"ok": True}, **{"Set-Cookie": f"{COOKIE}=; Path=/s/{room.id}; Max-Age=0"})
        if rest == "api/relay" and req.method == "POST":
            return Response.json(await self.relay())
        raise HttpError(404 if req.method == "GET" else 405)

    async def _events(self, rt: RoomRuntime, guest: Any) -> AsyncIterator[bytes]:
        q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=200)
        rt.queues[q] = guest.id
        guest.streams += 1
        if guest.streams == 1:
            self._guests_changed(rt)
        try:
            yield sse_event("hello", {"guest": guest.public(), "room": rt.room.public(), "version": __version__})
            if rt.state:
                yield sse_event("state", {**rt.state, "reason": "hello"})
            yield sse_event("media", self._media_public(rt))
            while not rt.room.closed and not guest.kicked:
                try:
                    item = await asyncio.wait_for(q.get(), PING)
                except asyncio.TimeoutError:
                    yield b": ping\n\n"
                    continue
                if item is None:
                    break
                yield item
                if item.startswith((b"event: closed", b"event: kicked")):
                    break
        finally:
            rt.queues.pop(q, None)
            guest.streams = max(0, guest.streams - 1)
            if guest.streams == 0 and not rt.room.closed:
                self._spawn(rt, self._maybe_left(rt, guest))

    async def _maybe_left(self, rt: RoomRuntime, guest: Any) -> None:
        await asyncio.sleep(LEAVE_GRACE)
        # F3 · `connected` también cuenta al invitado que sondea: cerrar el SSE para pasarse al sondeo no es irse.
        if not guest.connected and not guest.kicked and guest.id in rt.room.guests and not rt.room.closed:
            if not rt.room.public_mode:
                self._notice(rt, f"{guest.name} se ha desconectado", kind="leave", who=guest.name)
            self._guests_changed(rt)

    async def _guest_command(self, rt: RoomRuntime, guest: Any, cmd: str, args: dict[str, Any]) -> dict[str, Any]:
        if rt.room.public_mode:
            raise HttpError(403, t("en una sala pública solo se puede ver"))
        if not guest.can_control:
            raise HttpError(403, t("solo puedes ver: pide el control al anfitrión"))
        s = self._session(rt)
        if s is None:
            raise HttpError(503, t("el reproductor no está disponible"))
        c = s.client
        try:
            if cmd in ("pause", "resume", "toggle"):
                paused = bool(await self._prop(s, "pause"))
                want = {"pause": True, "resume": False}.get(cmd, not paused)
                rt.guest_action["pause"] = time.monotonic()
                await c.set_property("pause", want, timeout=10)
                if want != paused:
                    self._notice(rt, f"{guest.name} ha {'pausado' if want else 'reanudado'}", kind="pause",
                                 who=guest.name)
            elif cmd in ("seek", "seek_rel"):
                try:
                    value = float(args.get("seconds", 0))
                except (TypeError, ValueError):
                    raise HttpError(400, t("seconds debe ser numérico")) from None
                rt.guest_action["seek"] = time.monotonic()
                # F5 · ±10 s are ten seconds, not "the next keyframe": mpv's relative seek is not exact by default
                await c.command("seek", value, "absolute+exact" if cmd == "seek" else "relative+exact", timeout=10)
                # an absolute seek says where it goes (time-pos may not have moved yet when read right away)
                pos = value if cmd == "seek" else await self._prop(s, "time-pos")
                self._notice(rt, f"{guest.name} ha saltado a {clock(pos if pos is not None else value)}",
                             kind="seek", who=guest.name)
            else:
                raise HttpError(400, f"orden desconocida: {cmd}")
        except MpvIpcError as exc:
            raise HttpError(400, str(exc)) from exc
        return {"ok": True, "cmd": cmd}


def local_answers(url: str, timeout: float = REACH_TIMEOUT) -> bool:
    """¿Contesta esta dirección de la red local? Cualquier respuesta por debajo de 500 vale: la petición llegó al
    servidor de la sala. Sin proxies del entorno (una dirección local no debe ir por ellos) y con tope corto."""
    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname or "", parts.port or 80, timeout=timeout)
    try:
        conn.request("GET", parts.path or "/", headers={"User-Agent": f"{app_id()}-probe"})
        return conn.getresponse().status < 500
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def url_answers(url: str, address: str | None = None) -> bool:
    """Does this address route yet? An HTTP answer below 500 counts, 4xx included: the request got to the room's
    server and it answered. A 5xx is Cloudflare (530, «error 1033») saying it still cannot reach the tunnel.

    ``address`` is an IP from DNS-over-HTTPS: the TLS connection goes there but SNI and ``Host`` are the tunnel's
    name, so the probe neither asks the system resolver nor leaves a negative answer in its cache."""
    parts = urlsplit(url)
    if address and parts.scheme == "https":
        try:
            context = ssl.create_default_context()
            with socket.create_connection((address, parts.port or 443), timeout=TUNNEL_PROBE_TIMEOUT) as sock:
                with context.wrap_socket(sock, server_hostname=parts.hostname or "") as tls:
                    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                    # HEAD: solo interesa que el túnel lleve la petición y qué contesta, no el cuerpo
                    tls.sendall(f"HEAD {path} HTTP/1.1\r\nHost: {parts.netloc}\r\n"
                                f"User-Agent: {app_id()}-probe\r\nConnection: close\r\n\r\n".encode())
                    status = tls.makefile("rb").readline(256)
            code = int(status.split()[1]) if status.startswith(b"HTTP/") else 0
            return 0 < code < 500
        except Exception:  # noqa: BLE001 - TLS, timeout, conexión rechazada…
            return False
    req = urllib.request.Request(url, method="GET",
                                 headers={"Host": parts.netloc, "User-Agent": f"{app_id()}-probe"})
    try:
        with urllib.request.urlopen(req, timeout=TUNNEL_PROBE_TIMEOUT):
            return True
    except urllib.error.HTTPError as exc:
        return exc.code < 500
    except Exception:  # noqa: BLE001 - DNS todavía sin propagar, timeout, conexión rechazada…
        return False


def register(server: MpvdServer, service: ShareService) -> None:
    d = server.dispatcher
    server.services["share"] = True

    @d.method("share.status")
    async def status(ctx: RpcContext) -> dict[str, Any]:
        """The open room (link, guests with permissions, what the guests play), or open=false."""
        return service.status()

    @d.method("share.retry_media")
    async def retry_media(ctx: RpcContext) -> dict[str, Any]:
        """Menú · «Reintentar»: vuelve a preparar lo que el anfitrión está viendo (error o atasco)."""
        return service.retry_media()

    @d.method("share.reach_retry")
    async def reach_retry(ctx: RpcContext) -> dict[str, Any]:
        """Vuelve a comprobar que la dirección de la sala contesta (y a mirar el cortafuegos)."""
        return await service.retry_reach()

    @d.method("share.tunnel_retry")
    async def tunnel_retry(ctx: RpcContext) -> dict[str, Any]:
        """F1 · retry the cloudflared download/start without closing the room (the «No se pudo · reintentar» row)."""
        return await service.retry_tunnel()

    @d.method("share.create")
    async def create(ctx: RpcContext, ttl_hours: float = ROOM_TTL / 3600, session: str | None = None,
                     mode: str = MODE_PRIVATE, max_viewers: int | None = None,
                     internet: bool = True, control: bool = False) -> dict[str, Any]:
        """Open a room for the caller's player (or return the one already open): link + QR modules.
        mode=private (named guests, control on request, chat) or public («solo ver»: anyone with the link,
        anonymous, at most max_viewers, no control and no chat). Without max_viewers the size is what the host's
        measured upload carries (share.status: subida_mbps, aforo_sugerido, aforo).
        internet (default True) also opens a Cloudflare quick tunnel (no account), alive only while the room is;
        internet=False is the explicit «only my network»: the link then only works inside the house."""
        sid = session or (ctx.session.id if ctx.session is not None else None)
        try:
            viewers = None if max_viewers is None else int(max_viewers)
        except (TypeError, ValueError):
            raise RpcError(INVALID_PARAMS, t("max_viewers debe ser un número")) from None
        return await service.create(sid, float(ttl_hours) * 3600, str(mode), viewers, bool(internet),
                                    bool(control))

    @d.method("share.link")
    async def link(ctx: RpcContext) -> dict[str, Any]:
        """Link and QR of the open room."""
        return await service.link()

    @d.method("share.open_control")
    async def open_control(ctx: RpcContext, on: bool = True) -> dict[str, Any]:
        """H55 · que los invitados puedan pausar y saltar (o solo mirar), ahora y al entrar."""
        return service.set_open_control(bool(on))

    @d.method("share.invite")
    async def invite(ctx: RpcContext) -> dict[str, Any]:
        """H56 · los dos enlaces explicados, para copiarlos cuando quieras y no solo cuando la sala se abre."""
        texto = service.invite_text()
        if not texto:
            raise RpcError(NOT_FOUND, t("no hay ninguna sala abierta"))
        return {"text": texto, "url": service.base_url() + service._room().room.link_path()}

    @d.method("share.player_link")
    async def player_link(ctx: RpcContext) -> dict[str, Any]:
        """H54 · el enlace de lo que se está viendo para abrirlo en VLC, mpv u otro reproductor. El enlace de la
        sala no vale para eso: su token va en el fragmento y un navegador no lo manda nunca al servidor."""
        return service.player_link()

    @d.method("share.rotate")
    async def rotate(ctx: RpcContext) -> dict[str, Any]:
        """New invitation link (the old one stops working; guests inside stay)."""
        return await service.rotate()

    @d.method("share.close")
    async def close(ctx: RpcContext) -> dict[str, Any]:
        """Close the room: guests are told, relays stopped and removed, the server stops."""
        return await service.close("host")

    @d.method("share.permission")
    async def permission(ctx: RpcContext, guest: str, perm: str) -> dict[str, Any]:
        """Give (perm=control) or take back (perm=view) control of the playback; answers a pending request."""
        return service.set_permission(guest, perm)

    @d.method("share.deny")
    async def deny(ctx: RpcContext, guest: str) -> dict[str, Any]:
        """Reject a guest's request for control."""
        return service.deny(guest)

    @d.method("share.kick")
    async def kick(ctx: RpcContext, guest: str) -> dict[str, Any]:
        """Expel a guest (their cookie stops working; they would need the link again)."""
        return service.kick(guest)

    @d.method("share.join")
    async def join(ctx: RpcContext, url: str, name: str | None = None,
                   session: str | None = None) -> dict[str, Any]:
        """H44/C6 · enter somebody else's room from this player: the original file, in sync with the host.
        `url` is the invitation (…/s/<room>#k=<token>); `name` is how the others see you (the hostname by default)."""
        s = server.sessions.get(session) if session else ctx.session
        if s is None:
            raise RpcError(INVALID_PARAMS, t("hace falta un reproductor"))
        return await service.join_room(s, str(url), name)

    @d.method("share.leave")
    async def leave(ctx: RpcContext) -> dict[str, Any]:
        """Leave the room this player had joined (the others are told, the speed goes back to normal)."""
        return await service.leave_room()

    @d.method("share.chat")
    async def chat(ctx: RpcContext, text: str) -> dict[str, Any]:
        """The host writes in the chat of the private room (shown as «Anfitrión»)."""
        return service.host_chat(text)

    register_live(server, service.live)


__all__ = ["PERM_CONTROL", "PERM_VIEW", "ShareService", "Tunnel", "register"]
