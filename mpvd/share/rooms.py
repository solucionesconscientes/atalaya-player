"""Room and guest logic of «Compartir» (no I/O): random room ids, long invitation tokens, expiry, failed-attempt
limits (per address and per room), guest names, per-room signed cookies and permissions (view / control with the
host's approval, revocable, kick).

Two kinds of room: ``private`` (named guests, control on request, chat and reactions) and ``public`` «solo ver»
(anyone with the link, anonymous viewers «Espectador N» up to a configurable maximum, no control and no chat).
Chat text is cleaned here (control characters out, spaces collapsed, length limit) and rate-limited per guest with
a sliding window; the page shows it as text (never as HTML) and mu-share escapes it for the ASS overlay.

A room link is ``/s/<room id>#k=<token>``: the token travels in the URL fragment (never in a request line or a
log). The browser proves it has that token without sending it (F4: HMAC challenge-response, ``challenge`` /
``join_proof``); the token itself only goes in the body from the Atalaya guest (``mpvd/share/guest.py``), which is
out of scope. A valid proof gets a short-lived credential (``SESSION_TTL``) signed with the room's own secret and
scoped to ``/s/<room id>``; the page renews it on every authenticated request. Closing the room (or its expiry)
invalidates every credential: the secret dies with it.

F4 · the browser's HLS relay is AES-128 encrypted. Both ends derive the stream key from the invitation token with
HKDF-SHA256 (``hls_key`` / ``http://.../static/mucrypt.js``): it never crosses the network, so a TLS-terminating
proxy (Cloudflare) only sees ciphertext. One key per room: all guests watch the same relay. Rotating the invitation
token while a relay is running changes the key for new guests (see docs/DECISIONS.md, ADR-142)."""

from __future__ import annotations

import base64
import hmac
import re
import secrets
import time
import unicodedata
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

MODE_PRIVATE = "private"
MODE_PUBLIC = "public"
MODES = (MODE_PRIVATE, MODE_PUBLIC)
PERM_VIEW = "view"
PERM_CONTROL = "control"
PERMS = (PERM_VIEW, PERM_CONTROL)

ROOM_TTL = 4 * 3600.0          # default life of a room
MAX_TTL = 24 * 3600.0
MIN_TTL = 60.0
MAX_GUESTS = 12
MAX_FAILS_ROOM = 20            # wrong tokens for one room before its link stops working (the host makes a new one)
MAX_FAILS_IP = 5               # wrong tokens from one address inside FAIL_WINDOW before it is blocked for BLOCK_SECONDS
FAIL_WINDOW = 600.0
BLOCK_SECONDS = 600.0
NAME_MAX = 24
TOKEN_BYTES = 24               # 192 bits → 32 URL-safe characters
ROOM_ID_BYTES = 6              # 48 bits → 8 characters (not a secret: the token is)
DEFAULT_VIEWERS = 4            # public room: what a home upload really carries (2-3 Mbps per viewer), not a
                               # number that sounds generous; the host can raise it up to MAX_VIEWERS
MAX_VIEWERS = 100
STALE_SECONDS = 30.0           # public room full: a viewer without open streams this long leaves its seat
POLL_ALIVE = 5.0               # F3: a polling guest has no open stream; recent requests still count as watching
SESSION_TTL = 3600.0           # F4: guest session credential; the page renews it on every authenticated request
CHALLENGE_TTL = 60.0           # F4: a challenge that is not answered in this long is useless (anti-replay)
MAX_CHALLENGES = 64            # pending challenges kept per room (bounds memory against a flood)
PROOF_PREFIX = "mu-share-v1"   # HMAC domain separator, shared with the page's mucrypt.js
HLS_KEY_INFO = b"mu-share-hls-v1"
CHAT_MAX = 200                 # characters of one chat message
CHAT_BURST = 5                 # chat messages per guest inside RATE_WINDOW
REACT_BURST = 8                # reactions per guest inside RATE_WINDOW
RATE_WINDOW = 10.0
# reaction id → (emoji for the page, words for the host's OSD: libass does not draw colour emoji)
REACTIONS = {"like": ("👍", "me gusta"), "love": ("❤️", "me encanta"), "laugh": ("😂", "se ríe"),
             "wow": ("😮", "se sorprende"), "clap": ("👏", "aplaude"), "sad": ("😢", "se entristece")}

_CTRL = re.compile(r"[\x00-\x1f\x7f<>\"'`\\]")


def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    """RFC 5869 HKDF-SHA256 (extract + expand). The project carries no crypto dependency and needs only this."""
    prk = hmac.new(salt, ikm, sha256).digest()
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), sha256).digest()
        out += block
        counter += 1
    return out[:length]


def hls_key(token: str, room_id: str) -> str:
    """The relay's AES-128 key: 16 ASCII characters (96 bits of HKDF), the key file ffmpeg reads for HLS.

    Token and room id are all the page needs (they arrive in the fragment); the derived key never travels."""
    raw = hkdf_sha256(token.encode("utf-8", "replace"), room_id.encode("utf-8", "replace"), HLS_KEY_INFO, 12)
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def proof_for(token: str, room_id: str, client_nonce: str, server_nonce: str) -> str:
    """The HMAC a browser sends to prove it holds the invitation token without putting it on the wire."""
    msg = f"{PROOF_PREFIX}|{room_id}|{client_nonce}|{server_nonce}".encode("utf-8")
    return hmac.new(token.encode("utf-8", "replace"), msg, sha256).hexdigest()


class JoinError(Exception):
    """A refused join: ``status`` is the HTTP status the page gets (403 bad token, 410 closed, 429 blocked...)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def clean_name(raw: Any, taken: set[str] | None = None) -> str:
    """The name a guest typed, made safe for the OSD and the page: no control/markup characters, spaces collapsed,
    at most NAME_MAX characters, unique inside the room ("Ana", "Ana (2)"). ValueError when nothing is left."""
    text = unicodedata.normalize("NFC", str(raw or ""))
    text = _CTRL.sub("", text)
    text = re.sub(r"[{}]", "", text)  # ASS override blocks in the host's OSD
    text = " ".join(text.split())[:NAME_MAX].strip()
    if not text:
        raise ValueError("escribe tu nombre")
    taken_l = {t.casefold() for t in (taken or set())}
    if text.casefold() not in taken_l:
        return text
    n = 2
    while True:
        cand = f"{text[:NAME_MAX - 4]} ({n})"
        if cand.casefold() not in taken_l:
            return cand
        n += 1


def clean_chat(raw: Any) -> str:
    """A chat message made safe to show: NFC, no control characters (new lines become spaces), spaces collapsed,
    ValueError when empty or longer than CHAT_MAX. Markup is kept as typed: it is always shown as plain text."""
    text = unicodedata.normalize("NFC", str(raw if raw is not None else ""))
    text = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]", " ", text)
    text = " ".join(text.split())
    if not text:
        raise ValueError("el mensaje está vacío")
    if len(text) > CHAT_MAX:
        raise ValueError(f"el mensaje es demasiado largo (máximo {CHAT_MAX} caracteres)")
    return text


def rate_ok(times: list[float], burst: int, window: float = RATE_WINDOW, now: float | None = None) -> bool:
    """Sliding window: True (and the attempt is counted) when fewer than ``burst`` happened in the last ``window``."""
    now = time.time() if now is None else now
    times[:] = [t for t in times if now - t < window]
    if len(times) >= burst:
        return False
    times.append(now)
    return True


class AttemptLimiter:
    """Failed join attempts per client address: MAX_FAILS_IP inside FAIL_WINDOW blocks it for BLOCK_SECONDS."""

    def __init__(self, max_fails: int = MAX_FAILS_IP, window: float = FAIL_WINDOW, block: float = BLOCK_SECONDS):
        self.max_fails = max_fails
        self.window = window
        self.block = block
        self._fails: dict[str, list[float]] = {}
        self._blocked: dict[str, float] = {}

    def blocked(self, ip: str, now: float | None = None) -> float:
        """Seconds left of the block of ``ip`` (0 = not blocked)."""
        now = time.time() if now is None else now
        until = self._blocked.get(ip, 0.0)
        if until <= now:
            self._blocked.pop(ip, None)
            return 0.0
        return until - now

    def fail(self, ip: str, now: float | None = None) -> bool:
        """Count one failure; True when ``ip`` is blocked from now on."""
        now = time.time() if now is None else now
        rows = [t for t in self._fails.get(ip, []) if now - t < self.window]
        rows.append(now)
        self._fails[ip] = rows
        if len(rows) >= self.max_fails:
            self._blocked[ip] = now + self.block
            self._fails.pop(ip, None)
            return True
        return False

    def success(self, ip: str) -> None:
        self._fails.pop(ip, None)

    def prune(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self._fails = {ip: [t for t in rows if now - t < self.window] for ip, rows in self._fails.items()}
        self._fails = {ip: rows for ip, rows in self._fails.items() if rows}
        self._blocked = {ip: t for ip, t in self._blocked.items() if t > now}


@dataclass
class Guest:
    id: str
    name: str
    ip: str = ""
    perm: str = PERM_VIEW
    pending: bool = False          # asked for control, the host has not answered yet
    joined_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    streams: int = 0               # open event streams (0 = not connected right now)
    kicked: bool = False
    # H55 · una credencial, no una persona: la que se da para abrir esto en VLC o en mpv. No sale en la lista de
    # invitados, no ocupa plaza y no se anuncia, porque no hay nadie detrás a quien saludar.
    hidden: bool = False
    chat_times: list[float] = field(default_factory=list)
    react_times: list[float] = field(default_factory=list)

    @property
    def connected(self) -> bool:
        # F3 · el invitado de navegador por el túnel no mantiene un SSE abierto: sondea cada segundo. Contarlo sólo
        # por `streams` lo enseñaba «desconectado» en la lista del anfitrión y no sumaba en «N personas viendo».
        return self.streams > 0 or time.time() - self.last_seen < POLL_ALIVE

    @property
    def can_control(self) -> bool:
        return self.perm == PERM_CONTROL and not self.kicked

    def public(self) -> dict[str, Any]:
        """What the host's menu and the other guests see."""
        return {"id": self.id, "name": self.name, "perm": self.perm, "pending": self.pending,
                "connected": self.connected, "joined_at": round(self.joined_at, 1)}


@dataclass
class Room:
    id: str
    token: str
    secret: bytes
    session_id: str | None = None
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    guests: dict[str, Guest] = field(default_factory=dict)
    fails: int = 0
    # when those wrong tokens happened: a sliding window, so honest typos spread over an afternoon never add up to
    # MAX_FAILS_ROOM and kill an invitation that is still valid
    fail_times: list[float] = field(default_factory=list)
    locked: bool = False            # too many wrong tokens: the link no longer works until rotate()
    closed: bool = False
    # F4 · pending challenge-response joins: client nonce → (server nonce, ip, issued at). Consumed on use.
    challenges: dict[str, tuple[str, str, float]] = field(default_factory=dict)
    max_guests: int = MAX_GUESTS
    # B · the size follows the host's measured upload unless the host chose a number (a public room opened with an
    # explicit ``max_viewers``). ``usable_mbps``/``suggested`` are None until a measurement exists («sin dato»).
    auto_cap: bool = True
    usable_mbps: float | None = None
    suggested: int | None = None
    # H55 · en una sala privada has invitado tú a quien entra, así que por defecto puede pausar y saltar: es lo
    # que significa «ver juntos». Se puede quitar desde el menú. En una sala pública nunca: ahí solo se mira.
    open_control: bool = False
    mode: str = MODE_PRIVATE
    viewer_seq: int = 0

    @classmethod
    def new(cls, session_id: str | None = None, ttl: float = ROOM_TTL, now: float | None = None,
            min_ttl: float = MIN_TTL, mode: str = MODE_PRIVATE, max_viewers: int | None = None) -> Room:
        if mode not in MODES:
            raise ValueError(f"tipo de sala desconocido: {mode}")
        now = time.time() if now is None else now
        ttl = max(min_ttl, min(MAX_TTL, float(ttl)))
        if mode == MODE_PRIVATE:
            cap = MAX_GUESTS
        else:
            cap = DEFAULT_VIEWERS if max_viewers is None else max(1, min(MAX_VIEWERS, int(max_viewers)))
        return cls(id=secrets.token_urlsafe(ROOM_ID_BYTES), token=secrets.token_urlsafe(TOKEN_BYTES),
                   secret=secrets.token_bytes(32), session_id=session_id, created_at=now, expires_at=now + ttl,
                   max_guests=cap, mode=mode, auto_cap=mode == MODE_PRIVATE or max_viewers is None)

    @property
    def public_mode(self) -> bool:
        return self.mode == MODE_PUBLIC

    # -- life -------------------------------------------------------------------------------------------

    def expired(self, now: float | None = None) -> bool:
        return (time.time() if now is None else now) >= self.expires_at

    def alive(self, now: float | None = None) -> bool:
        return not self.closed and not self.expired(now)

    def link_path(self) -> str:
        # v=1: the page joins by itself, without asking for a name (public «solo ver» room)
        return f"/s/{self.id}#k={self.token}" + ("&v=1" if self.public_mode else "")

    def rotate(self) -> str:
        """New invitation token (the old link stops working; guests inside stay). Unlocks the room."""
        self.token = secrets.token_urlsafe(TOKEN_BYTES)
        self.fails = 0
        self.fail_times = []
        self.locked = False
        self.challenges.clear()
        return self.token

    def hls_key(self) -> str:
        """The AES-128 key of this room's relay; the page derives the same one from the invitation token."""
        return hls_key(self.token, self.id)

    # -- joining ----------------------------------------------------------------------------------------

    def check_token(self, token: str) -> bool:
        return bool(token) and hmac.compare_digest(token.encode("utf-8", "replace"), self.token.encode())

    def _gate(self, ip: str, limiter: AttemptLimiter | None, now: float) -> None:
        if self.closed:
            raise JoinError(410, "la sala está cerrada")
        if self.expired(now):
            raise JoinError(410, "la sala ha caducado")
        if limiter is not None:
            left = limiter.blocked(ip, now)
            if left > 0:
                raise JoinError(429, f"demasiados intentos: espera {int(left // 60) + 1} min")
        if self.locked:
            raise JoinError(403, "este enlace ya no vale: pide uno nuevo al anfitrión")

    def _wrong(self, ip: str, limiter: AttemptLimiter | None, now: float) -> None:
        """One failed token/proof: counted against the room (locks it) and against the address (blocks it)."""
        self.fail_times = [t for t in self.fail_times if now - t < FAIL_WINDOW]
        self.fail_times.append(now)
        self.fails = len(self.fail_times)
        if self.fails >= MAX_FAILS_ROOM:
            self.locked = True
        if limiter is not None and limiter.fail(ip, now):
            raise JoinError(429, "demasiados intentos: espera unos minutos")
        raise JoinError(403, "enlace no válido o caducado")

    def challenge(self, client_nonce: Any, ip: str, now: float | None = None) -> str:
        """F4 · a server nonce for the guest to HMAC with the token it holds. Never reveals the token."""
        now = time.time() if now is None else now
        self._gate(ip, None, now)
        if not isinstance(client_nonce, str) or not re.fullmatch(r"[0-9a-f]{16,64}", client_nonce):
            raise JoinError(400, "nonce inválido")
        self.challenges = {k: v for k, v in self.challenges.items() if now - v[2] < CHALLENGE_TTL}
        while len(self.challenges) >= MAX_CHALLENGES:
            self.challenges.pop(next(iter(self.challenges)))
        server_nonce = secrets.token_hex(16)
        self.challenges[client_nonce] = (server_nonce, ip, now)
        return server_nonce

    def join_proof(self, client_nonce: Any, proof: Any, name: Any, ip: str,
                   limiter: AttemptLimiter | None = None, now: float | None = None) -> Guest:
        """F4 · join with an HMAC proof instead of the token: the challenge is single-use and dies in 60 s."""
        now = time.time() if now is None else now
        self._gate(ip, limiter, now)
        item = self.challenges.pop(client_nonce, None) if isinstance(client_nonce, str) else None
        ok = bool(item) and now - item[2] < CHALLENGE_TTL and item[1] == ip
        if ok and isinstance(proof, str):
            ok = hmac.compare_digest(proof_for(self.token, self.id, client_nonce, item[0]), proof.lower())
        if not ok:
            self._wrong(ip, limiter, now)
        return self._admit(name, ip, limiter, now)

    def join(self, token: Any, name: Any, ip: str, limiter: AttemptLimiter | None = None,
             now: float | None = None, hidden: bool = False) -> Guest:
        """Atalaya's guest (and the host's hidden player credential) still join by sending the token in the body."""
        now = time.time() if now is None else now
        self._gate(ip, limiter, now)
        if not isinstance(token, str) or not self.check_token(token):
            self._wrong(ip, limiter, now)
        return self._admit(name, ip, limiter, now, hidden)

    def _admit(self, name: Any, ip: str, limiter: AttemptLimiter | None, now: float,
               hidden: bool = False) -> Guest:
        active = [g for g in self.guests.values() if not g.kicked and not g.hidden]
        if len(active) >= self.max_guests:
            # viewers who closed the page do not say goodbye: their seats go to the new ones. Also in a private room,
            # where every new join (another device, a cleared cookie, wifi dropping) used to take a seat for ever
            for g in active:
                if g.streams == 0 and now - g.last_seen > STALE_SECONDS:
                    self.guests.pop(g.id, None)
            active = [g for g in self.guests.values() if not g.kicked and not g.hidden]
        if len(active) >= self.max_guests:
            # 429, not 403: «no cabes ahora» is not «tu enlace no vale», and the page shows the reason as it is
            why = f" (tu conexión aguanta ~{self.usable_mbps:.0f} Mb/s)" if self.usable_mbps else ""
            raise JoinError(429, f"la sala está llena: {len(active)} de {self.max_guests}{why}")
        if hidden:
            clean = str(name or "Reproductor")[:24]
        elif self.public_mode:
            self.viewer_seq += 1
            clean = f"Espectador {self.viewer_seq}"
        else:
            try:
                clean = clean_name(name, {g.name for g in active})
            except ValueError as exc:
                raise JoinError(400, str(exc)) from None
        if limiter is not None:
            limiter.success(ip)
        self.fails, self.fail_times = 0, []      # somebody got in with the right link: the counter starts over
        guest = Guest(id=secrets.token_hex(8), name=clean, ip=ip, joined_at=now, last_seen=now, hidden=hidden)
        if self.open_control and not self.public_mode and not hidden:
            guest.perm = PERM_CONTROL
        self.guests[guest.id] = guest
        return guest

    # -- cookies ----------------------------------------------------------------------------------------

    def cookie_value(self, guest_id: str, exp: float | None = None, now: float | None = None) -> str:
        """``guest.exp.signature``: a credential that belongs to one guest and dies on its own.

        The browser gets ``SESSION_TTL`` and the page renews it on every request; a player link (``?k=``) is
        minted with the room's expiry because mpv/VLC cannot renew anything mid-film."""
        now = time.time() if now is None else now
        exp = now + SESSION_TTL if exp is None else exp
        stamp = int(exp)
        sig = hmac.new(self.secret, f"{self.id}:{guest_id}:{stamp}".encode(), sha256).hexdigest()[:32]
        return f"{guest_id}.{stamp}.{sig}"

    def guest_from_cookie(self, raw: str | None, now: float | None = None) -> Guest | None:
        now = time.time() if now is None else now
        gid, _, rest = (raw or "").partition(".")
        stamp, _, sig = rest.partition(".")
        if not gid or not stamp or not sig or not stamp.isdigit() or not self.alive(now):
            return None
        if int(stamp) < now:
            return None
        guest = self.guests.get(gid)
        if guest is None or guest.kicked:
            return None
        if not hmac.compare_digest(self.cookie_value(gid, exp=int(stamp), now=now), raw or ""):
            return None
        guest.last_seen = now
        return guest

    # -- permissions ------------------------------------------------------------------------------------

    def _guest(self, guest_id: str) -> Guest:
        g = self.guests.get(guest_id)
        if g is None or g.kicked:
            raise KeyError(guest_id)
        return g

    def request_control(self, guest_id: str) -> bool:
        """The guest asks for control; True when this is a new request the host must answer."""
        g = self._guest(guest_id)
        if self.public_mode:
            raise PermissionError("en una sala pública solo se puede ver")
        if g.perm == PERM_CONTROL or g.pending:
            return False
        g.pending = True
        return True

    def set_perm(self, guest_id: str, perm: str) -> Guest:
        if perm not in PERMS:
            raise ValueError(f"permiso desconocido: {perm}")
        if perm == PERM_CONTROL and self.public_mode:
            raise ValueError("en una sala pública nadie más controla la reproducción")
        g = self._guest(guest_id)
        g.perm = perm
        g.pending = False
        return g

    def deny(self, guest_id: str) -> Guest:
        g = self._guest(guest_id)
        g.pending = False
        return g

    def kick(self, guest_id: str) -> Guest:
        g = self._guest(guest_id)
        g.kicked = True
        g.pending = False
        g.perm = PERM_VIEW
        return g

    def active_guests(self) -> list[Guest]:
        return sorted((g for g in self.guests.values() if not g.kicked and not g.hidden), key=lambda g: g.joined_at)

    def pending(self) -> list[Guest]:
        return [g for g in self.active_guests() if g.pending]

    def viewers(self) -> int:
        """Guests watching right now (an open event stream)."""
        return sum(1 for g in self.guests.values() if not g.kicked and not g.hidden and g.connected)

    def public(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        out = {"id": self.id, "created_at": round(self.created_at, 1), "expires_at": round(self.expires_at, 1),
               "expires_in": max(0, int(self.expires_at - now)), "locked": self.locked, "mode": self.mode,
               "max_guests": self.max_guests, "chat": not self.public_mode, "viewers": self.viewers()}
        # anonymous viewers of a public room do not see each other
        out["guests"] = [] if self.public_mode else [g.public() for g in self.active_guests()]
        return out
