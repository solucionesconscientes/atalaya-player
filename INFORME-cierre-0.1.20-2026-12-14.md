# Informe · Cierre de Atalaya 0.1.20 (turno de noche 14→15-XII-2026)

Rama `feat/share-internet`; `main` avanzado con `--ff-only` al mismo commit. Sin push, sin etiqueta, sin publicar.

## Paquetes (`dist/`)

| Paquete | Tamaño | SHA-256 |
|---|---|---|
| `Atalaya-x86_64.flatpak` | 89 234 640 B (89,2 MB) | `0ba5c3e2bcbede537701a39a28565fde235a4ea9da88e0ee9dd48e568f738ea3` |
| `Atalaya-0.1.20-setup.exe` | 74 296 328 B (74,3 MB) | `f9b933c76ea286211331087bc5594ac34a230c96060304f1a9660e27dec189a5` |
| `Atalaya-0.1.20-windows-x86_64.zip` | 42 437 178 B (42,4 MB) | `b3dda276d6587a68961bfa5bb6d9feeef8ff32bbd8b2164cd2b37fced170a7d5` |

- `dist/SHA256SUMS` regenerado y comprobado con `sha256sum -c` (los tres «La suma coincide»).
- `dist/latest.json` en 0.1.20 (exe y flatpak, como el anterior).
- Los paquetes de 0.1.19 (y su `latest.json` y `SHA256SUMS`) están en `dist/antiguos/2026-12-14/`.
- El flatpak lleva `VERSION` 0.1.20 y la release 0.1.20 en el metainfo (comprobado en `tools/flatpak/stage`).
- Los paquetes salen del commit `b8d9922`. El commit siguiente (`3a37375`) solo quita de `locales/*.json` nueve
  traducciones que ya no se usan, así que no hacía falta reempaquetar.

## Tests

`TMPDIR=/tmp/at .venv/bin/python -m pytest tests -q`: 12 fallos en la pasada completa. Repetidos aislados:

- **Navegador, no se pueden correr aquí**: 7 de `test_share_browser` y `test_downloads_panel::test_browser_panel_pairs_adds_and_warns_when_done`.
- **Corregido**: `test_i18n::test_los_catalogos_estan_completos_y_al_dia`. Quedaban 9 cadenas viejas en los catálogos; ya pasa (`3a37375`).
- **Siguen fallando, pero no los causa la 0.1.20**:
  - `test_asr_service::test_asr_service_end_to_end`: se pasa de 180 s con whisper en server1.
  - `test_install::test_default_player_is_restored_on_uninstall`: queda `video/mp4=vlc.desktop`. Ni `install.sh` ni este test cambian desde 0.1.19.
  - `test_schedule_play::test_el_modo_viaja_hasta_mpvd_desde_el_menu`: `sched_mode` no se guarda. Falla igual con el `mu-iptv` de 0.1.19.
- `tools/check.sh` no sale verde en server1 porque no hay `luacheck` ni `luajit`.

## Para Ser

- Instalar el flatpak 0.1.20 y probar los seis casos de `INFORME-atalaya-6fallos-2026-12-14.md` (allí está también el comando para mandar `mpvd.log`).
- Probar el instalador de Windows en un equipo con Windows.
- Publicar (push, subir paquetes y `latest.json` a la web) cuando lo des por bueno.
- Mirar los tres tests que fallan sin relación con esta versión (sobre todo `test_schedule_play` y `test_install`).
- Los nombres de los perfiles («Archivar · VP9 + Opus 720p», «Ver · H.264 + AAC», «Solo audio · Opus del origen») se
  pasan por `tr()` en tiempo de ejecución y el extractor no los ve, así que en inglés y francés salen en castellano.
  Ya pasaba con los nombres anteriores.
