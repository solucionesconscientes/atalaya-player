# Informe · Atalaya 0.1.19 → 0.1.20: los seis fallos de Ser (14-XII-2026)

Rama `feat/share-internet`. Sin push. VERSION, `pyproject.toml`, `mpvd/__init__.py` y metainfo en **0.1.20**.

| # | Lo que dijo Ser | Causa | Arreglo | Commit | Test |
|---|---|---|---|---|---|
| 1 | «timeout waiting for mpvd presets» al guardar fragmentos | `ytdl.presets` miraba la tarjeta gráfica (`vainfo` + `ffmpeg -encoders`) en **cada** llamada y en parte dentro del bucle de mpvd: más de 15 s y el Lua se rendía | La detección se hace una vez, en un hilo y con 5 s como mucho; `convert.presets` también en un hilo; el menú espera hasta 60 s | `94f39c2` | `tests/test_ytdl_presets_lento.py`, `tests/test_mu_ytdl_6fallos.py` |
| 2 | Deja poner el enlace pero no se descarga | En el Flatpak `MPV_UOS_VENDOR_BIN` apunta a una carpeta de datos vacía y `project_root()` es `None`: mpvd no encontraba el yt-dlp ni el deno empaquetados y el trabajo no arrancaba | También se buscan en `vendor/bin` del paquete | `94f39c2` | `tests/test_ytdl_binary.py`, `test_pegar_un_enlace_y_descargar_lo_baja_sin_srt` |
| 3 | Subs SRT por defecto no | La lista «Elegir qué bajar» traía el SRT aparte encendido | Apagado por defecto; se puede encender a mano en la lista y en Opciones | `94f39c2` | `tests/test_mu_ytdl_batch.py`, `tests/test_mu_ytdl.py` (las dos filas de subtítulos en «–») |
| 4 | Parámetros como el bot yt-dlp | — (no era un fallo: faltaban nombres y la ficha) | Perfiles con los nombres del bot, Archivar primero y por defecto en las listas; «Ficha (.info.json)» opcional y apagada; «Capítulos y cortes…» | commit de 0.1.20 | `tests/test_mu_ytdl.py`, `tests/test_mu_ytdl_palettes.py`, `tests/test_mu_ytdl_capitulos.py`, `tests/test_ytdl_presets.py` |
| 5 | Playlist y canales enteros, eligiendo vídeos | Un canal pegado por su raíz se leía de `/videos`, pero la descarga pedía `--playlist-items 1,3` a la raíz, donde los números son las pestañas (Vídeos, Shorts, Directos): bajaba pestañas enteras | `ytdl.playlist` devuelve `list_url` y la lista con casillas descarga de ahí | `450730b` | `tests/test_mu_ytdl_6fallos.py` |
| 6 | Programación de TV: todos los días | El selector ofrecía cuatro días fijos | `iptv.epg.channel` devuelve `until` (dónde acaba la guía del canal) y se ofrecen todos hasta ahí («7 días con guía») | `fcac541` | `tests/test_mu_iptv_guia_dias.py` (guía de siete días) |

## Correspondencia bot ↔ Atalaya (fallo 4)

| Bot (`bot-ytdlp/FUNCIONALIDADES.md`) | Atalaya 0.1.20 |
|---|---|
| Archivar (defecto): MKV VP9 + Opus del origen, 720p | «Archivar · VP9 + Opus 720p» (`video_720`), primera fila y defecto de las listas de playlist/canal |
| Ver: MP4 H.264 + AAC | «Ver · H.264 + AAC» (`compatible`, MP4) |
| Solo audio | «Solo audio · Opus del origen» (`audio_opus_origen`, sin recodificar) |
| Pistas reales del origen (altura, kbps, códec) | «Elegir pistas del origen…» (ya existía) |
| Calidad (480 / 720 / 1080 / máxima) | Opciones → «Otras descargas…»: mejor calidad, 1080p, 480p, 360p (ya existían) |
| Capítulos · Cortar | «Capítulos y cortes…» → «Capítulos…» y «Cortar por tiempos…» |
| Subtítulos | Opciones: dentro del vídeo / SRT aparte (los dos apagados) e idiomas |
| Ficha (`.info.json`) | Opciones → «Ficha (.info.json)», apagada → `--write-info-json` |
| Miniatura | Opciones → «Miniatura como portada», apagada |
| Entrega por Telegram, cuotas, nota de voz, enlace temporal | No aplica: es un reproductor, no un bot |
| Regla música/voz (Opus más alto o más bajo) | No adoptada: Atalaya baja el Opus del origen tal cual |

## Para Ser

- Probar en el flatpak 0.1.20 los seis casos (guardar un fragmento, pegar un enlace de YouTube y descargar, una playlist y un canal marcando dos vídeos, la guía de un canal con EPG de varios días).
- Si algo falla, manda el log de mpvd:
  `cp ~/.var/app/es.solucionesconscientes.Atalaya/cache/mpv-uos/mpvd.log ~/Escritorio/mpvd-$(date +%F).log`
  (si no está ahí: `find ~/.var/app/es.solucionesconscientes.Atalaya -name mpvd.log`).
- `tools/check.sh` no sale verde en server1 porque no hay `luacheck` ni `luajit`; el Lua se valida al cargarlo mpv en los tests headless.
