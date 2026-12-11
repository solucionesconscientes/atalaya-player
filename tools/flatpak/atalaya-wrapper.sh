#!/bin/sh
# Atalaya dentro del Flatpak.
#
# Aquí SÍ llevamos mpv (lo instala la receta en /app/bin): es el sentido del paquete, una sola versión de mpv y sus
# drivers en el mismo runtime para todas las distribuciones. Por eso no se busca el mpv del sistema.
#
# El reproductor vive en /app/lib/atalaya con la misma forma que en el AppImage, así que bin/mpv-uos encuentra sus
# scripts, mpvd y sus datos igual que siempre.
set -eu

ROOT=/app/lib/atalaya
export MPV_UOS_MPV="${MPV_UOS_MPV:-/app/bin/mpv}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
export PATH="/app/bin:$PATH"   # python3 sale del runtime (/usr/bin/python3)

# Datos del usuario: dentro del sandbox, en $HOME/.var/app/<id>/.local/share/mpv-uos. La primera vez se copian los
# que dejó el paquete .deb o el AppImage (posiciones, preferencias, favoritos): cambiar de formato no puede costar
# el historial de nadie. Se copia, no se mueve: si vuelve al paquete viejo, lo encuentra donde estaba.
DATA="${XDG_DATA_HOME:-$HOME/.local/share}/mpv-uos"
if [ ! -d "$DATA" ] && [ -d /home/user/.local/share/mpv-uos ]; then
    mkdir -p "$DATA"
    cp -a /home/user/.local/share/mpv-uos/. "$DATA/" 2>/dev/null || true
fi

# Lo mismo que hacen el .deb y el AppImage: marcar que esto es un paquete (aviso de versión nueva, copia de
# cloudflared dentro) y dar a mpvd un directorio ESCRIBIBLE para lo que descarga (/app es de solo lectura).
# Sin esto, «Que se pueda entrar desde internet» decía «no disponible en este sistema» y una sala solo valía
# dentro de la misma wifi.
export MPV_UOS_PACKAGED=flatpak

# El /home de verdad, también si Flatpak cambia HOME a la carpeta privada de la app: sin esto el navegador de
# archivos solo enseñaba la carpeta privada (vacía) y las descargas caían donde nadie las encuentra.
REAL_HOME="${MPV_UOS_HOME:-$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6)}"
if [ -n "${REAL_HOME:-}" ] && [ -d "$REAL_HOME" ]; then
    export MPV_UOS_HOME="$REAL_HOME"
    export MPV_UOS_XDG_CONFIG_HOME="$REAL_HOME/.config"
fi
# cloudflared viaja en el paquete. Se le dice la ruta exacta: dentro del sandbox project_root() es None
# (la raíz es de solo lectura) y sin esto la sala no encontraba el binario y caía al enlace de red local.
if [ -x "$ROOT/vendor/bin/cloudflared" ]; then
    export MPV_UOS_CLOUDFLARED="${MPV_UOS_CLOUDFLARED:-$ROOT/vendor/bin/cloudflared}"
fi
export MPV_UOS_VENDOR_BIN="${MPV_UOS_VENDOR_BIN:-$DATA/bin}"
mkdir -p "$MPV_UOS_VENDOR_BIN" 2>/dev/null || true

exec "$ROOT/bin/mpv-uos" "$@"
