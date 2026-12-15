"""Pegar en un campo de uosc (ctrl+v): en mpv 0.42 `clipboard/text` llega vacío hasta pedir `update-clipboard`, así que
el campo «Abrir o descargar» no pegaba nada. uosc 5.13 no lo pide: va en patches/uosc-5.13.0-clipboard.patch."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_get_clipboard_refresca_antes_de_leer():
    src = (ROOT / "mpv-config/scripts/uosc/lib/utils.lua").read_text(encoding="utf-8")
    body = src[src.index("function get_clipboard()"):]
    body = body[:body.index("\nend")]
    assert "update-clipboard" in body, "get_clipboard no pide update-clipboard: en mpv 0.42 pegar llega vacío"
    assert body.index("update-clipboard") < body.index("clipboard/text")


def test_el_parche_queda_en_patches_para_vendor_sh():
    patch = (ROOT / "patches/uosc-5.13.0-clipboard.patch").read_text(encoding="utf-8")
    assert re.search(r"^\+.*update-clipboard", patch, re.M)


def test_mu_ytdl_lee_el_portapapeles_por_mu_clip():
    """«Pegar: …» y la casilla de «Vídeos» leían `clipboard/text` a pelo: en mpv 0.42 llegaba vacío (0.1.22)."""
    src = (ROOT / "mpv-config/scripts/mu-ytdl/main.lua").read_text(encoding="utf-8")
    assert "get_property, 'clipboard/text'" not in src and "require('mu.clip').read()" in src
