"""La versión se escribe en cinco sitios y los cinco tienen que decir lo mismo.

El 8-dic-2026 el paquete era 0.1.10, el daemon seguía en 0.1.9 y la ficha del Flatpak
declaraba 0.1.6: el aviso de versión nueva y `flatpak info` mentían. Esta prueba lo impide.
"""
import re
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent


def test_version_en_los_cinco_sitios():
    version = (RAIZ / "VERSION").read_text(encoding="utf-8").strip()
    pyproject = tomllib.loads((RAIZ / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    init = re.search(r'^__version__ = "([^"]+)"',
                     (RAIZ / "mpvd/__init__.py").read_text(encoding="utf-8"), re.M).group(1)
    lock = re.search(r'\[\[package\]\]\nname = "mpvd"\nversion = "([^"]+)"',
                     (RAIZ / "uv.lock").read_text(encoding="utf-8")).group(1)
    meta = ET.parse(RAIZ / "tools/flatpak/es.solucionesconscientes.Atalaya.metainfo.xml").getroot()
    release = meta.find("releases/release").get("version")
    assert {version, pyproject, init, lock, release} == {version}, {
        "VERSION": version, "pyproject": pyproject, "mpvd": init, "uv.lock": lock,
        "appstream": release,
    }
