# Imagen de compilación del paquete Flatpak de Atalaya.
#
# Existe porque server1 no tiene flatpak ni root: `tools/build_flatpak.sh` corre flatpak-builder dentro de
# este contenedor (--privileged) y deja el runtime y el árbol de build en los volúmenes `atalaya-flatpak-cache`
# y `atalaya-flatpak-runtimes`.
#
#   docker build -t atalaya-flatpak-builder:latest -f tools/flatpak/Dockerfile.builder .
#
# Se usa Ubuntu 24.04 porque trae flatpak-builder 1.4.x (Debian 13 trae una más vieja y el manifiesto usa
# --disable-rofiles-fuse y el formato de estado actual).
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8

RUN apt-get update && apt-get install -y --no-install-recommends \
        flatpak \
        flatpak-builder \
        ostree \
        bubblewrap \
        fakeroot \
        ca-certificates \
        git \
        xz-utils \
        zstd \
        elfutils \
    && rm -rf /var/lib/apt/lists/*

# El script compila con --disable-rofiles-fuse; no hace falta FUSE en el contenedor.
RUN flatpak-builder --version && flatpak --version

WORKDIR /src
