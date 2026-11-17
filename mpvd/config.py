"""Runtime settings for mpvd: where sockets, cache and logs live.

Development checkout (pyproject.toml + mpv-config/ next to the package): cache in ``<root>/.cache``.
Installed/packaged: XDG-style user directories (``$XDG_CACHE_HOME`` or ``~/.cache``).
Sockets always go to a per-user runtime dir shared with bin/mpv-uos (``$MPV_UOS_RUNTIME_DIR``,
else ``$XDG_RUNTIME_DIR/mpv-uos``, else ``$TMPDIR/mpv-uos``).
"""

from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

PROTOCOL_VERSION = 1
SOCKET_NAME = "mpvd.sock"
PID_NAME = "mpvd.pid"


def _package_root() -> Path:
    return Path(__file__).resolve().parents[1]


def project_root() -> Path | None:
    """Project checkout root (dev mode) or None when running installed.

    Un paquete instalado (Flatpak, AppImage) también lleva `pyproject.toml` y `mpv-config/`,
    pero su árbol es de **solo lectura**: si no se puede escribir, no es un checkout y la caché
    tiene que ir a los directorios del usuario. Sin esta comprobación, el daemon intentaba crear
    `<raíz>/.cache` dentro de `/app` y moría con «Read-only file system» al arrancar.
    """
    env = os.environ.get("MPV_UOS_ROOT")
    candidates = [Path(env)] if env else []
    candidates.append(_package_root())
    for c in candidates:
        if (c / "pyproject.toml").exists() and (c / "mpv-config").is_dir() and os.access(c, os.W_OK):
            return c.resolve()
    return None


def use_bundled_ca_bundle(bundle: Path | None = None, platform: str | None = None) -> bool:
    """Point OpenSSL at the CA bundle that travels in the package (Windows).

    OpenSSL does not read the Windows certificate store, and the CPython that goes inside the Windows package
    ships almost no roots: ``https://1.1.1.1`` (the DNS-over-HTTPS of F2) and the tunnel's own
    ``*.trycloudflare.com`` fail with ``CERTIFICATE_VERIFY_FAILED``, so the room never gets its public link.
    The package carries Mozilla's bundle in ``vendor/cacert.pem``; this only sets ``SSL_CERT_FILE`` when the
    caller has not already chosen one, and never on other systems (Linux/macOS read the system store).
    """
    if (platform or sys.platform) != "win32" or os.environ.get("SSL_CERT_FILE"):
        return False
    path = bundle or (_package_root() / "vendor" / "cacert.pem")
    if not path.is_file():
        return False
    os.environ["SSL_CERT_FILE"] = str(path)
    return True



def home_dir() -> Path:
    """El /home del usuario, también dentro de un Flatpak.

    En el sandbox `Path.home()` es la carpeta privada de la app (`~/.var/app/<id>`), que nace vacía y no tiene
    `user-dirs.dirs`: por eso el navegador de archivos solo enseñaba «Carpeta personal» y las descargas caían donde
    nadie las veía. `MPV_UOS_HOME` dice dónde está la carpeta de verdad y la pone el lanzador del paquete.
    """
    raw = (os.environ.get("MPV_UOS_HOME") or "").strip()
    return Path(raw) if raw else Path.home()


def home_config_dir() -> Path:
    """`~/.config` real (el `XDG_CONFIG_HOME` del sandbox es también el privado)."""
    raw = (os.environ.get("MPV_UOS_XDG_CONFIG_HOME") or "").strip()
    return Path(raw) if raw else Path(os.environ.get("XDG_CONFIG_HOME") or home_dir() / ".config")


def default_runtime_dir() -> Path:
    env = os.environ.get("MPV_UOS_RUNTIME_DIR")
    if env:
        return Path(env)
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return Path(base) / "mpv-uos"


def default_cache_dir() -> Path:
    env = os.environ.get("MPV_UOS_CACHE_DIR")
    if env:
        return Path(env)
    root = project_root()
    if root is not None:
        return root / ".cache"
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return base / "mpv-uos" / "cache"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "mpv-uos"
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "mpv-uos"


def default_data_dir() -> Path:
    """User data that is not a cache (favourites, recents, settings)."""
    env = os.environ.get("MPV_UOS_DATA_DIR")
    if env:
        return Path(env)
    # Always outside the checkout, also in development: a `rm -rf .cache` must never take the user's favourites,
    # notes or paired phones with it (bin/mpv-uos migrates the old <checkout>/.cache/data once).
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "mpv-uos"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "mpv-uos"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "mpv-uos"


@dataclass
class Settings:
    runtime_dir: Path = field(default_factory=default_runtime_dir)
    cache_dir: Path = field(default_factory=default_cache_dir)
    data_dir: Path = field(default_factory=default_data_dir)
    idle_timeout: float = 600.0  # seconds without sessions/clients before the daemon exits (0 = never)
    workers: int = max(1, (os.cpu_count() or 2) - 1)
    log_level: str = "INFO"

    @property
    def socket_path(self) -> Path:
        return self.runtime_dir / SOCKET_NAME

    @property
    def endpoint(self) -> str:
        """Where mpvd listens: ``socket_path`` on Linux/macOS, a named pipe on Windows (mpvd/transport.py)."""
        from mpvd.transport import default_endpoint  # noqa: PLC0415

        return default_endpoint(self.socket_path)

    @property
    def pid_path(self) -> Path:
        return self.runtime_dir / PID_NAME

    @property
    def log_path(self) -> Path:
        return self.cache_dir / "mpvd.log"

    def ensure_dirs(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.runtime_dir, 0o700)
        except OSError:
            pass

    @classmethod
    def from_env(cls, **overrides: object) -> Settings:
        s = cls()
        if os.environ.get("MPVD_IDLE_TIMEOUT"):
            s.idle_timeout = float(os.environ["MPVD_IDLE_TIMEOUT"])
        if os.environ.get("MPVD_LOG_LEVEL"):
            s.log_level = os.environ["MPVD_LOG_LEVEL"]
        for k, v in overrides.items():
            if v is not None:
                setattr(s, k, v)
        return s
