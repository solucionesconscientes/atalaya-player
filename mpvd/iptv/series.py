"""«Grabar siempre este programa»: reglas por título de programa y canal que programan cada emisión que trae la guía.

Una regla es (canal, título normalizado) y, si se quiere, ``repeat``/``days`` con el mismo sentido que en las
franjas (solo de lunes a viernes, solo los sábados…). Vive en ``<data>/iptv-series.json`` (escritura atómica).

Cada vez que se importa una guía (y cada hora, por si nadie abre la interfaz) se recorren los programas
que vienen por delante y, por cada emisión que casa y aún no ha empezado, se crea una grabación programada. La
identidad de una emisión es (canal, inicio): si ya hay una franja con ese programa, en cualquier estado, no se
vuelve a crear; por eso aplicar dos veces seguidas no duplica nada y una emisión cancelada a mano no resucita.
Quitar la regla no toca nada de lo ya programado ni de lo ya grabado.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mpvd.i18n import t
from mpvd.iptv.index import normalize
from mpvd.iptv.schedule import REPEATS, repeat_days, repeat_label
from mpvd.rpc import INVALID_PARAMS, NOT_FOUND, RpcError

if TYPE_CHECKING:
    from mpvd.server import MpvdServer, RpcContext

log = logging.getLogger("mpvd.iptv.series")

HORIZON = 7 * 86400.0   # la guía de TDTChannels trae cuatro días; si otra trae más, hasta una semana
SWEEP = 3600.0          # cada cuánto se repasa la guía aunque nadie abra la interfaz
_PUNCT = re.compile(r"[:\-–—·|]")


def title_key(text: str | None) -> str:
    """Título para casar emisiones: sin tildes, minúsculas, sin ``:`` ``-`` ``·`` y sin espacios dobles."""
    return re.sub(r"\s+", " ", _PUNCT.sub(" ", normalize(text or ""))).strip()


@dataclass
class Rule:
    id: str
    channel_id: str
    channel_name: str
    title: str
    key: str
    repeat: str = ""        # "" (todas las emisiones) | daily | weekdays | weekly
    days: list[int] = field(default_factory=list)
    margin_before: float = 0.0
    margin_after: float = 0.0
    dir: str = ""
    created_at: float = field(default_factory=time.time)

    def public(self) -> dict[str, Any]:
        d = asdict(self)
        d["repeat_label"] = repeat_label(self.repeat, self.days) if self.repeat else t("todas las emisiones")
        return d

    def allows(self, start: float) -> bool:
        return not self.repeat or dt.datetime.fromtimestamp(start).weekday() in repeat_days(self.repeat, self.days)


class SeriesService:
    def __init__(self, server: MpvdServer, path: Path | None = None):
        self.server = server
        self.path = path or server.settings.data_dir / "iptv-series.json"
        self.rules: dict[str, Rule] = {}
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._load()

    # -- persistence --------------------------------------------------------------------------

    def _load(self) -> None:
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("series %s unreadable (%s): starting empty", self.path, exc)
            with contextlib.suppress(OSError):
                self.path.replace(self.path.with_suffix(f".bad-{int(time.time())}"))
            return
        for row in rows if isinstance(rows, list) else []:
            try:
                rule = Rule(**{k: row[k] for k in Rule.__dataclass_fields__ if k in row})
            except TypeError:
                continue
            self.rules[rule.id] = rule

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(r) for r in self.rules.values()], ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, self.path)

    # -- rules --------------------------------------------------------------------------------

    def add(self, channel_id: str, channel_name: str, title: str, repeat: str = "", days: list[int] | None = None,
            margin_before: float = 0.0, margin_after: float = 0.0, folder: str = "") -> Rule:
        key = title_key(title)
        if not key:
            raise RpcError(INVALID_PARAMS, t("el programa no tiene título"))
        repeat = (repeat or "").strip()
        if repeat not in REPEATS:
            raise RpcError(INVALID_PARAMS, "repeat: daily, weekdays o weekly")
        dias = repeat_days(repeat, days)
        if repeat == "weekly" and not dias:
            raise RpcError(INVALID_PARAMS, "weekly: days 0 (Monday) to 6 (Sunday)")
        for rule in self.rules.values():
            if rule.channel_id == channel_id and rule.key == key:   # la misma regla otra vez: se actualiza
                rule.repeat, rule.days = repeat, dias if repeat == "weekly" else []
                self.save()
                return rule
        rule = Rule(id=uuid.uuid4().hex[:10], channel_id=channel_id, channel_name=channel_name, title=title.strip(),
                    key=key, repeat=repeat, days=dias if repeat == "weekly" else [],
                    margin_before=max(0.0, min(float(margin_before or 0), 3600.0)),
                    margin_after=max(0.0, min(float(margin_after or 0), 3600.0)), dir=folder or "")
        self.rules[rule.id] = rule
        self.save()
        return rule

    def remove(self, rid: str) -> bool:
        """Solo la regla: lo ya programado y lo ya grabado se queda."""
        if self.rules.pop(rid, None) is None:
            raise RpcError(NOT_FOUND, t("no existe la regla %s") % (rid,))
        self.save()
        return True

    def listing(self) -> list[dict[str, Any]]:
        return [r.public() for r in sorted(self.rules.values(), key=lambda r: (r.channel_name, r.title))]

    # -- applying -----------------------------------------------------------------------------

    @staticmethod
    def _has_job(schedule: Any, channel_id: str, start: float) -> bool:
        """Ya hay una franja (en el estado que sea) para esta emisión."""
        for rec in schedule.items.values():
            prog = rec.programme or {}
            if rec.channel.get("id") == channel_id and abs(float(prog.get("start", -1)) - start) < 1:
                return True
        return False

    async def apply(self, now: float | None = None) -> int:
        """Crea las grabaciones que faltan para todas las reglas; devuelve cuántas. Idempotente."""
        if not self.rules:
            return 0
        now = time.time() if now is None else now
        async with self._lock:
            await self.server.iptv.ensure_loaded()
            created = 0
            for rule in list(self.rules.values()):
                try:
                    ch = self.server.iptv.get(rule.channel_id)
                except RpcError:
                    continue                      # el canal ya no está en las listas: la regla espera
                url, epg_id = self.server.epg.locate(ch)
                if not url or not epg_id:
                    continue
                progs = await asyncio.to_thread(self.server.epg.store.grid, url, epg_id, now, now + HORIZON)
                for p in progs:
                    if p.start <= now or title_key(p.title) != rule.key or not rule.allows(p.start) \
                            or self._has_job(self.server.schedule, ch.id, p.start):
                        continue
                    try:
                        self.server.schedule.add(
                            ch, p.start, p.stop, p.title, rule.margin_before, rule.margin_after,
                            programme={"title": p.title, "start": p.start, "stop": p.stop}, folder=rule.dir or None,
                            now=now, rule=rule.id)
                        created += 1
                    except RpcError as exc:        # DRM, más de 12 h…: se dice y se sigue con las demás
                        log.info("series %s: %s no se programa (%s)", rule.id, p.title, exc.message)
        if created:
            log.info("series: %d grabaciones nuevas", created)
        return created

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="mpvd-series")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _loop(self) -> None:
        """Nadie tiene por qué abrir la guía: se pide a mano la de los canales con regla y se aplica."""
        while True:
            try:
                if self.rules:
                    await self.server.iptv.ensure_loaded()
                    for rule in list(self.rules.values()):
                        with contextlib.suppress(RpcError):
                            self.server.epg.prepare([rule.channel_id])   # lanza el refresco si toca
                    await self.apply()
            except Exception:  # noqa: BLE001 - un fallo de red no debe matar el repaso de la hora siguiente
                log.exception("series: el repaso falló")
            await asyncio.sleep(SWEEP)


def register(server: MpvdServer, service: SeriesService) -> None:
    d = server.dispatcher

    @d.method("iptv.series.add")
    async def add(ctx: RpcContext, channel: str, title: str, repeat: str = "", days: list[int] | None = None,
                  margin_before: float = 0.0, margin_after: float = 0.0, dir: str | None = None) -> dict[str, Any]:  # noqa: A002
        """«Grabar siempre este programa»: una regla por título y canal; programa ya las emisiones que trae la guía."""
        await server.iptv.ensure_loaded()
        ch = server.iptv.get(channel)
        rule = service.add(ch.id, ch.name, title, repeat, days, margin_before, margin_after, dir or "")
        return {"rule": rule.public(), "created": await service.apply()}

    @d.method("iptv.series.list")
    async def listing(ctx: RpcContext) -> dict[str, Any]:
        """Las reglas de «grabar siempre»."""
        return {"items": service.listing()}

    @d.method("iptv.series.remove")
    async def remove(ctx: RpcContext, id: str) -> dict[str, Any]:  # noqa: A002
        """Quita la regla (lo programado y lo grabado se queda)."""
        return {"removed": service.remove(id)}
