"""El navegador de archivos dentro de un Flatpak: HOME es la carpeta privada de la app.

El síntoma era «no puede abrir las carpetas del equipo»: en el sandbox `Path.home()` no es la carpeta del
usuario, así que `files.places` solo enseñaba «Carpeta personal» (vacía) y las descargas caían donde nadie las
ve. El lanzador del paquete dice dónde está el /home de verdad con `MPV_UOS_HOME`.
"""

from __future__ import annotations

from pathlib import Path

from mpvd import files
from mpvd.ytdl.downloads import default_media_dir


def _casa_falsa(tmp_path: Path) -> Path:
    casa = tmp_path / "pc"
    for nombre in ("Vídeos", "Descargas", "Música", "Imágenes"):
        (casa / nombre).mkdir(parents=True)
    cfg = casa / ".config"
    cfg.mkdir()
    (cfg / "user-dirs.dirs").write_text(
        'XDG_VIDEOS_DIR="$HOME/Vídeos"\nXDG_DOWNLOAD_DIR="$HOME/Descargas"\n'
        'XDG_MUSIC_DIR="$HOME/Música"\nXDG_PICTURES_DIR="$HOME/Imágenes"\n',
        encoding="utf-8")
    return casa


def test_las_puertas_son_las_del_home_de_verdad(tmp_path, monkeypatch):
    casa = _casa_falsa(tmp_path)
    monkeypatch.setenv("MPV_UOS_HOME", str(casa))
    monkeypatch.setenv("MPV_UOS_XDG_CONFIG_HOME", str(casa / ".config"))
    titulos = [p["title"] for p in files.places()]
    for esperado in ("Vídeos", "Descargas", "Música", "Imágenes"):
        assert esperado in titulos, titulos
    assert all(not p["path"].startswith(str(tmp_path / "privado")) for p in files.places())


def test_la_descarga_por_defecto_cae_en_la_carpeta_del_usuario(tmp_path, monkeypatch):
    casa = _casa_falsa(tmp_path)
    monkeypatch.setenv("MPV_UOS_HOME", str(casa))
    monkeypatch.setenv("MPV_UOS_XDG_CONFIG_HOME", str(casa / ".config"))
    destino = default_media_dir("video")
    assert destino.parent == casa / "Vídeos"
    assert destino.name == "Atalaya"   # la carpeta de descargas del producto


def test_sin_la_variable_se_comporta_como_siempre(monkeypatch):
    monkeypatch.delenv("MPV_UOS_HOME", raising=False)
    monkeypatch.delenv("MPV_UOS_XDG_CONFIG_HOME", raising=False)
    from mpvd.config import home_dir
    assert home_dir() == Path.home()
