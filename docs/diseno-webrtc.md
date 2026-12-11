# Diseño: la sala por WebRTC, sin pasar el vídeo por Cloudflare

Estado: borrador de diseño, 2026-12-11. No hay código de la app tocado ni commits. Lo que dice «medido» se midió en
este portátil (AMD A6-9225, 2 núcleos, 15 GB) el 2026-12-11, con la máquina bajo carga ajena (la CPU marcaba ~46 %
en `nice` antes de empezar), así que los techos de CPU son pesimistas y hay que repetirlos con la máquina quieta.
Lo que no se pudo medir dice «sin dato». Las pruebas usaron ffmpeg 7.1.6 y mpv 0.40.0 del sistema; el Flatpak lleva
ffmpeg n9.0.3 y mpv 0.42.0 (`tools/flatpak/es.solucionesconscientes.Atalaya.yml`), que **no** se han probado.

## 0. Resumen y recomendación

- El camino viable es: **ffmpeg (el que ya hay) codifica en H.264 + Opus y publica por RTSP a un MediaMTX local**;
  **mpvd hace de proxy** de WHEP hacia ese MediaMTX (que solo escucha en `127.0.0.1`); la página de la sala pide el
  vídeo con un cliente WHEP de ~200 líneas. El vídeo va del anfitrión al invitado por UDP; por el túnel de
  Cloudflare solo pasan HTML y el `POST` del SDP.
- La opción «mpv como codificador» (`--o=rtsp://`) y la de capturar la salida de mpv quedan descartadas (§1).
- La meta de la fase 1 es **solo ver el vídeo**, sin sincronía fina. La sincronía (pausa, salto, deriva) es fase 2.
- Tres cosas que el informe previo no decía y cambian el diseño:
  1. **Quick Tunnel no admite SSE** (documentado por Cloudflare, §4). La sala ya cae a sondeo cada segundo
     (`mpvd/share/www/room.js`, `transport = 'poll'`), así que no es un bloqueo, pero la sincronía de la fase 2
     hereda ese sondeo.
  2. **Las condiciones de Cloudflare sobre TURN son contradictorias** sobre si los 1.000 GB gratis valen sin su SFU (§5).
  3. **WebRTC directo enseña la IP pública del anfitrión** a todo el que tenga el enlace. Con HLS por el túnel no
     pasaba. Hay que decirlo en el menú (§7).
- El techo real de la fase 1 no es la subida sino **la CPU del anfitrión**: aquí x264 `veryfast` a 720p llega a 1,12x
  de tiempo real con los dos núcleos y sin que mpv esté reproduciendo a la vez (§1). Con VA-API sube a 2,17x.

## 1. De dónde sale el flujo

### Qué hay de verdad instalado

- `vendor/bin/` (comprobado): `cloudflared`, `deno`, `yt-dlp` y variantes, `appimagetool`, `runtime-aarch64`.
  **No hay ffmpeg ni MediaMTX.** El código busca ffmpeg con `shutil.which("ffmpeg")` (`mpvd/share/hls.py:93`).
- Flatpak: el manifiesto **sí compila ffmpeg n9.0.3** como módulo propio, con `--enable-gpl`, `libx264`, `libx265`,
  `libopus`, `libvpx`, `--enable-vaapi`, sin `--disable-muxer` ni `--disable-protocol`, así que el muxer `rtsp` debería
  estar. «Debería» no es «comprobado»: hay que correr `ffmpeg -muxers | grep rtsp` dentro del paquete.
- `.deb`: depende del ffmpeg del sistema (`tools/build_deb.sh:289`). Windows y AppImage: ffmpeg «en PATH o en
  vendor/bin» (`docs/PLATAFORMAS.md:133`), o sea que el usuario lo trae. La sala por WebRTC solo se puede prometer sin
  más en el Flatpak.
- Ya hay dos usos de ffmpeg para salas que sirven de plantilla: el relay HLS (`mpvd/share/hls.py`, con
  `Input.start` = `-ss` antes de `-i`, ADR-082 C5) y «Emitir en directo» (`mpvd/share/live.py`, con `-re`, H.264
  720p/30 fps, VA-API con reintento en CPU, `-progress pipe:1`, parada por PID propio). El publicador WebRTC es una
  tercera variante de `live.py` con otro destino; no hace falta ffmpeg nuevo.

### Comparación

| | A. ffmpeg a RTSP (`-re`) | B. mpv como codificador (`--o=rtsp://`) | C. Capturar la salida de mpv |
|---|---|---|---|
| Funciona | **Sí, probado.** MediaMTX aceptó `H264, Opus` (log) | Se ejecuta y codifica, pero ver «Sincronía» | No probado |
| Sincronía con lo que ve el anfitrión | Reloj propio: arranca en `time-pos` y corre en tiempo real; hay que reiniciarlo en cada pausa o salto | Es **otra instancia de mpv**, no la ventana del anfitrión, y no va a ritmo de reloj | Es lo único que sigue al anfitrión al milisegundo, a costa de lo demás |
| Pausa y salto | Reiniciar ffmpeg con `-ss` (mecanismo ya existente) | No sigue al mpv del anfitrión | Sigue solo |
| CPU aquí | Medido abajo | Medido: codificó 8 s de vídeo a 31,7 fps, o sea **más rápido que el tiempo real y sin ritmo**: inunda al servidor | `x11grab`/`kmsgrab`/PipeWire: copia de pantalla más codificación; en Wayland pide portal y permisos |
| Añade al paquete | 0 (ffmpeg ya está en el Flatpak) | 0 | 0 más permisos de captura (`--device=dri` ya está, el portal no) |
| Veredicto | **Elegida** | Descartada | Descartada: pierde audio limpio, captura notificaciones y la ventana del anfitrión, y no sirve en Windows ni macOS sin más |

Sobre B, en concreto: con `--o` mpv entra en modo codificación y no abre ventana ni sigue los comandos del mpv del
anfitrión. La salida de la prueba fue `[encode] video: encoded 2560443 bytes` y `AV: ... 31.7fps` para 8 s de
vídeo con `--length=8`. No sirve para «ver juntos». La captura (C) se descarta por diseño, no por medida.

### Medidas de A (fichero real: HEVC Main 1280x720, 24 fps, AAC, 54 min)

| Prueba | Resultado |
|---|---|
| ffmpeg `-re`, x264 `veryfast`, `-tune zerolatency`, Constrained Baseline, `-bf 0 -g 50`, 2500 kb/s, 720p, Opus 96 kb/s, a RTSP | `speed=1.01x`, 24 fps, ~100 % de un núcleo (`ps`), 126 MB de RSS |
| La misma codificación sin `-re` (techo de CPU) | `speed=1.12x`, 27 fps: **cabe, pero sin margen** |
| Solo decodificar el HEVC | `speed=4.06x`, unos 97 fps: ~25 % de un núcleo |
| VA-API `h264_vaapi -low_power 1` | **Falla** en esta GPU: «Nothing was written into output file» |
| VA-API `h264_vaapi` (sin `low_power`) | `speed=2.17x`, 52 fps |
| MediaMTX en reposo, con ese flujo publicado y sin lectores | 0,7 a 0,9 % de CPU, 43 a 44 MB de RSS |

Lectura: en esta máquina el anfitrión **no puede** reproducir con mpv y codificar con x264 a la vez sin que el
codificador se quede por debajo del tiempo real. VA-API sin `low_power` sí aguanta. El código de `hls.py` y `live.py`
ya elige `low_power` por la entrada `VAEntrypointEncSliceLP`, así que la selección existe; para WebRTC hay que **probar
al arrancar** (1 s de codificación a `-f null`) y bajar de plan si falla. Sin dato: 1080p de origen, fuentes H.264 con
`-c:v copy` (no vale: WebRTC exige perfil Baseline/Constrained Baseline en la práctica, MDN, 2026-10-08, y un H.264
High de un fichero hay que recodificarlo igualmente).

Ajuste visto en la prueba: MediaMTX avisó `RTP packets are too big (1472 > 1452), remuxing them into smaller ones`.
Poner `-pkt_size 1200` en la salida RTSP lo evita (sin probar).

## 2. MediaMTX dentro del Flatpak

- **Versión:** v1.22.1, publicada 2026-12-03, licencia MIT (API de GitHub y `LICENSE`, leídos 2026-12-11).
- **Tamaño:** `linux_amd64.tar.gz` 28,81 MB; el binario desempaquetado pesa 57,2 MB (medido). Para comparar:
  `cloudflared` pesa 39 MB. En Flatpak se cuenta lo que se descarga comprimido; el instalado real **sin dato**
  (OSTree comprime). `linux_arm64.tar.gz` 30,96 MB; `windows_amd64.zip` 29,05 MB; macOS 27,9 y 29,8 MB.
- **Cómo se añade:** módulo de manifiesto de tipo `file`/`archive` con el `sha256` de `checksums.sha256` de la
  release (el de amd64 comprobado: `654fefea…0c31d13`, coincide con el descargado) y `install -Dm755`. Es Go
  estático: sin dependencias. Mismo patrón que `cloudflared`, que ya viaja en el paquete.
- **Arranque y parada:** mpvd lanza `mediamtx <config>` al abrir la sala con WebRTC activado y lo para al cerrarla,
  guardando el PID y matando solo ese (igual que `Tunnel` en `mpvd/share/tunnel.py`, que ya tiene `pid_file` y
  limpieza del huérfano del arranque anterior). El `mediamtx.yml` lo escribe mpvd en el directorio de datos de la
  sala con permisos 0600 (por si más adelante lleva credenciales TURN).
- **Configuración mínima probada** (arrancó y escuchó solo lo esperado):
  ```
  moq: no                       # OJO
  api: no
  metrics: no
  pprof: no
  playback: no
  rtmp: no
  hls: no
  srt: no
  rtsp: yes
  rtspAddress: 127.0.0.1:<p1>
  rtspTransports: [tcp]
  webrtc: yes
  webrtcAddress: 127.0.0.1:<p2>
  webrtcLocalUDPAddress: :<p3>
  webrtcLocalTCPAddress: ""
  paths:
    all_others:
  ```
- **Hallazgo:** en v1.22.1 el servidor **MoQ viene activado por defecto** y escucha en `:8892` (TCP y UDP) y
  `:8893` (UDP) en todas las interfaces, además de generar un certificado `auto.key` en el directorio de trabajo
  (visto en el log y con `ss -lntup`). Con `moq: no` desaparece. Hay que ejecutarlo siempre con un directorio de
  trabajo propio y esa clave a `no`; los listeners por defecto de las versiones nuevas pueden volver a cambiar, así
  que **el test debe listar los sockets abiertos** y fallar si aparece alguno fuera de la lista.
- **Puertos:** WHEP/HTTP en TCP (por defecto `:8889`), ICE en UDP (por defecto `:8189`), RTSP en TCP (por defecto
  `:8554`). Se eligen puertos libres al azar en cada sala, como ya hace `Tunnel` con el puerto local.
- **Limitarlo a `127.0.0.1`:** vale para HTTP y RTSP (`webrtcAddress`, `rtspAddress`; comprobado con `ss`:
  `127.0.0.1:18554` y `127.0.0.1:18889`). **No vale para el UDP de ICE:** el invitado tiene que poder enviarle
  paquetes, así que `webrtcLocalUDPAddress` queda en todas las interfaces (o en la IP de la LAN). Eso es inevitable en
  WebRTC directo y lo que protege es que ese puerto solo habla DTLS con quien haya hecho antes el intercambio de SDP.
- **Autenticación:** la configuración por defecto deja publicar, leer y reproducir a cualquiera (`authInternalUsers`,
  `user: any`, sin IP). Como todo escucha en loopback, el único cliente es mpvd, y **la autenticación real es la de
  la sala**: el proxy WHEP de mpvd exige la cookie firmada del invitado (la misma de `/s/<sala>/…`) antes de reenviar.
  El nombre del camino (`sala`) puede ser un aleatorio por sala para que dos salas no se pisen.
- **Permisos del sandbox:** `--share=network` (ya está) basta para abrir los listeners y para la salida UDP. Ningún
  permiso nuevo. Sin dato: si el cortafuegos del usuario filtra el UDP entrante; `mpvd/remote/lan_ip/firewall_hint`
  ya existe para ese aviso en LAN.

## 3. WHEP en la página de la sala

- **Estado del estándar:** WHEP es todavía un borrador del IETF (`draft-ietf-wish-whep-05`, octubre de 2026, «Submitted
  to IESG for Publication»). WHIP (ingesta) sí es RFC 9725. MediaMTX implementa WHEP; hoy es la forma de
  entregar a navegadores sin librerías propias.
- **Cliente JS, sin build, MIT:**
  - `reader.js` de MediaMTX (`internal/servers/webrtc/reader.js`): ~18,9 mil caracteres, MIT, JavaScript plano
    que deja `window.MediaMTXWebRTCReader`. Lee `Link: rel="ice-server"` con un `OPTIONS`, envía el SDP con
    `POST application/sdp`, hace trickle con `PATCH application/trickle-ice-sdpfrag` y **reintenta cada 2 s sin
    tope ni espera creciente**. Usa campos privados `#` (necesita un navegador reciente).
  - `medooze/whip-whep-js` (`whep.js`): ~13,7 mil caracteres, MIT, módulo ES sin importaciones, sin reconexión
    automática, trickle solo de la primera m-line.
  - Recomendación: **escribir uno propio de ~150 a 200 líneas** que haga lo mínimo (offer sin trickle, un `POST`,
    `DELETE` al salir, reconexión con espera creciente) y se parezca a `sync.js` en estilo. Los dos anteriores sirven
    de referencia y de prueba cruzada. Tamaño final: sin dato (no se ha escrito).
- **Cómo se pide el `offer`:** `RTCPeerConnection` con `iceServers` que llegan de mpvd (`api/ice`, §5);
  `addTransceiver('video',{direction:'recvonly'})` y `addTransceiver('audio',{direction:'recvonly'})`;
  `createOffer`, **esperar a que acabe la recogida de candidatos** (con tope de 3 s) y un único
  `POST /s/<sala>/whep` con `Content-Type: application/sdp`. Sin trickle: una sola petición de ida y una de vuelta
  por el túnel, y no hay `PATCH` que pueda tropezar con un intermediario.
- **Reproducción:** `<video muted playsinline autoplay>`. La política de autoplay no bloquea un vídeo sin pista de
  audio o con el audio silenciado, y `playsinline` es obligatorio en Safari (MDN, 2026-09-10). El audio se activa
  con el botón «Empezar a ver» que la página ya tiene (`#start`).
- **Safari e iOS:** WebRTC existe desde Safari 11 (caniuse, noviembre de 2026). Safari de iOS introdujo WebRTC con
  H.264 como único códec de vídeo (MDN, 2026-10-08), de ahí el H.264 Constrained Baseline obligatorio. No se ha probado
  en un iPhone: **sin dato** de que reciba nuestro SDP concreto.
- **Cuando el invitado pausa o busca:** en un flujo en directo no hay línea de tiempo. Un `video.pause()` solo
  detiene el pintado y el navegador sigue recibiendo; al reanudar se salta al presente. El invitado **no puede**
  buscar por sí mismo: los botones de pausa y ±10 s siguen el modelo ya existente de «pedir el control» (§6). En la
  fase 1 esos controles se ocultan y se deja un aviso.
- **Si falla** (sin pista de vídeo a los 8 s, `iceConnectionState` en `failed`, o `POST` distinto de 201):
  1. Un reintento (ICE restart o nueva oferta).
  2. Texto concreto en pantalla con la causa probable: sin TURN configurado, UDP bloqueado en tu red, etc. (§5).
  3. Respaldo HLS **solo si el anfitrión lo permite** (§8, decisión 3): es el relay de hoy y **pasa por Cloudflare**,
     que es justo lo que se quiere evitar. Por defecto debería ofrecerse solo en la red local.

## 4. Señalización por el túnel actual

- El Quick Tunnel sirve HTTP normal. Los datos de Cloudflare (página de Quick Tunnels, `dateModified` 2026-12-03):
  «Quick Tunnels have no uptime guarantee», «up to 200 in-flight requests. Additional requests return a `429`»,
  **«Quick Tunnels do not support Server-Sent Events (SSE)»**, «The hostname changes each time you create a Quick
  Tunnel», y «Quick Tunnels are for testing and development. For production, create a Cloudflare Tunnel».
- **Lo que no dice la página:** tamaño máximo de cuerpo, WebSockets, UDP, métodos. El `POST` de WHEP lleva un SDP de
  unos pocos kilobytes (rango razonable, pero **sin dato medido**: la prueba con Chrome no llegó a ejecutarse en
  esta sesión) y devuelve `201 Created` con `Location` y el SDP de respuesta. El método `POST` con
  `Content-Type: application/sdp` es una petición HTTP corriente; no hay motivo documentado para que un Quick Tunnel
  la rechace, pero **no está probado por el túnel real**. Esa prueba es el primer paso de la fase 1 (§6).
- **Dos puntos concretos por mpvd:** (1) las peticiones llegan al túnel como `127.0.0.1` desde `cloudflared`, así que
  la comprobación de «petición local» de mpvd no debe confiar en la IP origen; (2) `Location` que devuelve MediaMTX
  apunta a su propio puerto, así que **el proxy de mpvd debe reescribirlo** a `/s/<sala>/whep/<sesión>`.
- **SSE:** el túnel rápido no lo admite y la sala ya lo sabe (ADR de F3, `room.js` línea 42 y siguientes: si el primer
  evento no llega en 2,5 s, sondeo cada segundo). Esto limita la sincronía de la fase 2 (§6).
- **Túnel con nombre, qué cambia:** hostname estable (el enlace de invitación deja de cambiar), sin los límites de la
  lista anterior ni la restricción de SSE (la lista dice que son solo de Quick Tunnels), y se podría poner Cloudflare
  Access delante. Cuesta una cuenta de Cloudflare y un dominio en ella, o sea una **decisión de Ser** (§8). El diseño
  de este documento no depende de ello.
- **Términos:** la cláusula de Cloudflare sobre vídeo (Service-Specific Terms, «Content Delivery Network (Free, Pro,
  or Business)», actualizada el 2026-09-28) habla de servir vídeo **«via the CDN»** y reserva ese servicio a productos
  de pago. En las tres páginas que se leyeron (Service-Specific Terms, índice y Self-Serve Subscription Agreement de
  2025-09-12) no aparece ninguna cláusula específica de Tunnel sobre vídeo, pero la 2.2.1(b) prohíbe crear «undue burden
  on the Services or the networks». Es una lectura del texto, **no asesoramiento jurídico**; con WebRTC el vídeo
  deja de estar en juego en cualquier caso.

## 5. TURN

- **Cuándo hace falta de verdad:** cuando no se consigue un camino UDP directo. Casos esperables: invitado en datos
  móviles con CGNAT, red de empresa o de hotel que solo deja salir TCP 443, y anfitrión detrás de un NAT simétrico.
  Con NAT doméstico «de cono» en el anfitrión y STUN, el camino directo suele salir. **Sin dato** del porcentaje real
  de fallos; la fase 1 debe contar conexiones directas, relayed y fallidas para tenerlo.
- **STUN:** `stun:stun.cloudflare.com:3478` y `:443`, «free and unlimited» según Cloudflare Realtime (página de
  TURN, `dateModified` 2026-09-25). MediaMTX lo usa con `webrtcICEServers2: [{url: stun:…}]`; el tope de espera es
  `webrtcSTUNGatherTimeout: 5s`, que se suma a la primera conexión si el STUN no contesta.
- **TURN de Cloudflare Realtime:**
  - Hosts: `turn.cloudflare.com` UDP 3478 (y 443/udp), TCP 3478 (y 80), TLS 5349 (y 443/tcp). Solo IPv4 en la
    asignación. Sin TCP relay (RFC 6062).
  - **Credenciales efímeras:** `POST https://rtc.live.cloudflare.com/v1/turn/keys/<TURN_KEY_ID>/credentials/generate-ice-servers`
    con `Authorization: Bearer <TURN_KEY_API_TOKEN>`, `Content-Type: application/json` y cuerpo `{"ttl": 86400}`.
    Responde `201` con `{"iceServers":[{"urls":[…],"username":"…","credential":"…"}]}`. **Caducidad máxima: 48 h**
    (la unidad no está escrita en la página; el ejemplo 86400 sugiere segundos). La respuesta **no incluye el TTL**:
    hay que apuntarlo uno mismo. Revocación: `POST …/credentials/<username>/revoke`, `204`.
    (Documentación de Cloudflare, `generate-credentials` modificada el 2026-12-10.)
  - **Para esta sala, un TTL de 2 a 4 h** basta: se pide al abrir la sala y se renueva con `setConfiguration()` si dura más.
  - El secreto de la clave TURN **se queda en el servidor**: «Clients never receive the TURN key». El navegador solo
    recibe `username` y `credential`.
  - **Precio, y contradicción:** la FAQ (2026-07-14) dice «$0.05 per GB» y «a free tier of 1,000 GB»; la página de
    precios del SFU (2026-09-22) dice que el primer 1.000 GB al mes es gratis y se **comparte** con el SFU; la
    página general de TURN (2026-09-25) dice que es gratis **«when used together with the Realtime SFU. Otherwise,
    it costs $0.05/real-time GB»**. Dos de tres respaldan lo del informe previo; la tercera, no. **Hay que mirar la
    factura/panel de una cuenta real antes de prometer nada.** Facturan por la salida de Cloudflare al cliente.
  - **Cuánto es un GB:** con 2,5 Mb/s de vídeo y 96 kb/s de audio son ~2,6 Mb/s, es decir ~1,17 GB por invitado
    y hora (2,6/8 MB/s por 3600 s). 1.000 GB serían ~850 horas de invitado a través del relay (cálculo, no medida).
  - Límites por asignación: «more than 50-100 Mbps» y 5 a 10 kpps se descartan; no afectan a 2,6 Mb/s.
- **De dónde sale la clave (el problema real):** una clave TURN dentro de una app distribuida se extrae en minutos
  y cualquiera factura a Ser a 0,05 $/GB. Por eso no puede ir en el paquete. Tres caminos, para decidir (§8):
  (a) cada usuario pone **su propia** clave TURN en ajustes (apagado por defecto, coherente con «servicios de nube
  opcionales y desactivados» del proyecto); (b) un **servicio de credenciales** mínimo de Ser (un Worker) que reparte
  credenciales de vida corta con límite por sala; (c) nada de TURN y la sala lo dice. El diseño soporta los tres con
  el mismo endpoint `api/ice` de mpvd.
- **Si no hay TURN configurado:** la sala **lo dice, no se queda muda.** Al abrirla, el menú del anfitrión
  muestra «Sin respaldo para redes difíciles (TURN no configurado)». En la página del invitado, si falla la
  conexión, el texto es «No se pudo conectar directamente. Es habitual en datos móviles y redes de empresa. El
  anfitrión puede activar un servidor de respaldo.» Y el anfitrión ve un contador «n invitados no han podido conectar».
  Texto final a revisar por Ser.

## 6. Sincronía

**Fase 1 (esta): solo ver el vídeo.** No se corrige deriva. El flujo arranca donde está el anfitrión (`-ss` con su
`time-pos`, que ya existe) y el invitado ve el presente de ese flujo, con un retraso por codificar, transportar y la
cola del navegador. **Sin dato** de ese retraso: se mide en el primer prototipo (hora de reloj de pared del
fotograma contra el del anfitrión). Alcance de la fase 1:

1. Prueba por el túnel real: `POST` WHEP con un SDP, `201`, `Location`, `DELETE` (§4).
2. Publicador ffmpeg y MediaMTX bajo mpvd, con el proxy y el cliente WHEP en `room.html`/`room.js`.
3. Si el anfitrión **pausa o salta**: mpvd detiene el ffmpeg y lo relanza con `-ss <time-pos>`. Si MediaMTX corta a los
   lectores al caer el publicador (**por comprobar**; en `reader.js` el reintento a los 2 s lo cubriría), la página
   reconecta sola; si no, el flujo se queda congelado hasta el nuevo. La pausa se señala por el canal de sondeo ya
   existente para que el invitado vea «En pausa» y no una imagen congelada.
4. Una caída de ICE se trata como fallo (§3), sin reintentos infinitos.
5. El invitado **no** controla. Se ocultan los botones de pausa y ±10 s.

**Fase 2: sincronía fina.** Reutilizar `mpvd/share/www/sync.js` (`clockFrom`, `anchor`, `expected`, `correction`; HARD 1,5 s,
SOFT 0,15 s) con una diferencia de fondo: **un flujo WebRTC no tiene `currentTime` de película**; el reloj del
`<video>` cuenta desde la conexión. Hay que enviar por el canal de sondeo, con el estado, la pareja
`(start_ffmpeg, instante de pared en que arrancó)`, y que la página calcule «posición del anfitrión menos retraso
estimado». La compensación de reloj (`clockFrom`, ida y vuelta mínima) se aplica igual. Sin SSE por el túnel rápido,
el sondeo de 1 s fija un límite inferior de ~1 s a lo que tarda un cambio de estado en llegar. Para pausa y salto
con control: «pedir el control» envía la orden al mpv del anfitrión, que reinicia el flujo (el mismo reinicio de la
fase 1). Un `RTCDataChannel` por la misma conexión permitiría un canal rápido sin SSE; sin probar.

## 7. Riesgos y límites

- **Subida.** El ADR-082 (C7) midió ~167 Mb/s de subida desde esta casa el 2026-10-01 (dos pasadas: 22,7 y
  19,1 MB/s contra el `__up` de Cloudflare), **no remedido hoy**. A ~2,6 Mb/s por invitado son 64 invitados
  en teoría, con las salas reales entre 2 y 5. El flujo se codifica **una vez** y MediaMTX lo reenvía
  sin recodificar. CPU de MediaMTX con varios lectores: **sin dato** (solo se midió con cero lectores).
- **Códec y valores por defecto propuestos:** H.264 Constrained Baseline (`-profile:v baseline -level 3.1`),
  `-bf 0 -g 50` (un fotograma clave cada ~2 s a 24 a 25 fps), 720p máximo, 2.500 kb/s, Opus 96 kb/s a 48 kHz
  estéreo (el audio de WebRTC va en Opus). Es lo que se probó, con `speed=1.01x` aquí. Con CPU escasa, bajar a
  480p y 1.200 kb/s es el primer recurso (**sin medir**); con VA-API, la codificación sube a 2,17x.
- **Qué se degrada primero, en orden:** (1) la **CPU del anfitrión** (ffmpeg por debajo del tiempo real: el
  invitado ve tirones y MediaMTX recibe a ráfagas); (2) la subida del anfitrión, que afecta a todos por igual porque no hay
  simulcast ni recodificación por invitado; (3) la red de un invitado concreto, que ve pérdida y congelaciones sin
  afectar a los demás; (4) el túnel (200 peticiones en vuelo, solo señalización).
- **Privacidad:** WebRTC directo revela la IP pública del anfitrión a quien abra la sala (y la del invitado al
  anfitrión). El HLS por el túnel la ocultaba. Hay que decirlo en el menú antes de activar WebRTC.
- **Cifrado del vídeo:** DTLS-SRTP de WebRTC, cifrado de extremo a extremo entre navegador y MediaMTX. Sustituye a la clave AES-128 del HLS
  (ADR F4), que no aplica aquí; la capa de acceso pasa a ser la cookie de la sala en el proxy.
- **Estabilidad del proveedor:** Quick Tunnel «sin garantía de disponibilidad» (afecta solo a la señalización: una vez
  conectado, el vídeo sigue aunque el túnel caiga; ese comportamiento hay que comprobarlo). Cloudflare TURN y
  MediaMTX son dependencias con releases frecuentes: el binario va fijado por versión y `sha256`.
- **Plataformas:** la fase 1 es Flatpak-primero; `.deb`, AppImage y Windows dependen de ffmpeg y MediaMTX del
  usuario o de `vendor/bin`. Sin probar en Windows ni macOS.
- **Coste del paquete:** +28,8 MB descargados por arquitectura (MediaMTX amd64), sin ffmpeg nuevo.

## 8. Decisiones que necesita Ser

- **1. Aprobar el rumbo:** ffmpeg a RTSP + MediaMTX + proxy WHEP en mpvd, y la fase 1 como «solo ver».
- **2. TURN, de dónde sale la clave:** (a) cada usuario la suya, apagado por defecto; (b) un servicio de credenciales
  de Ser; (c) sin TURN. Cualquier opción con clave de Ser exige crear la clave TURN en la cuenta de Cloudflare y fijar un
  tope de gasto.
- **3. Respaldo HLS por Cloudflare:** ¿se conserva para invitados que no conectan por WebRTC (con aviso), solo en la LAN,
  o se elimina? Conservarlo mantiene el problema de los términos de vídeo para ese camino.
- **4. Túnel con nombre:** ¿se crea? Aporta URL estable, sin límite de 200 peticiones ni la restricción de SSE, y
  permite poner Access delante. Cuesta cuenta y dominio en Cloudflare.
- **5. Confirmar el precio real de TURN:** mirar el panel de una cuenta (las páginas de Cloudflare se contradicen
  sobre si los 1.000 GB valen sin SFU).
- **6. Plataformas:** ¿WebRTC solo en el Flatpak al principio, o también hay que empaquetar MediaMTX y ffmpeg para
  `.deb`, AppImage y Windows?
- **7. Aviso de IP:** aprobar el texto de «tu IP será visible para los invitados» al activar WebRTC.
- **8. Probar con un iPhone** (Safari iOS) y una conexión de datos móviles antes de dar la fase 1 por buena.

## 9. Lo que no se pudo comprobar

- La prueba con Chrome real (tamaño del SDP, primer fotograma, retraso, estadísticas de `getStats`) **no llegó a
  correr**: el navegador de Playwright no tuvo permiso y Chrome headless no cargó la página en el tiempo disponible. Las
  cifras de SDP, retraso y tiempo hasta el primer fotograma son **sin dato**.
- El `POST` WHEP **por el Quick Tunnel real** no se ha probado.
- Si MediaMTX cierra las sesiones de lectura cuando el publicador cae: sin comprobar.
- ffmpeg n9.0.3 y mpv 0.42 del Flatpak: no ejecutados; todo se probó con ffmpeg 7.1.6 y mpv 0.40.0 del sistema.
- Varios lectores a la vez y consumo de MediaMTX con carga: sin dato.
- En esta GPU, `h264_vaapi -low_power 1` falla y sin `low_power` funciona; otras GPU pueden ir al revés.
- La máquina estaba con carga ajena durante las medidas de CPU.

## 10. Fuentes (todas leídas el 2026-12-11)

- MediaMTX, release v1.22.1 (publicada 2026-12-03), assets y tamaños: https://api.github.com/repos/bluenviron/mediamtx/releases/latest
- MediaMTX, configuración por defecto (`main`, puede diferir del tag): https://raw.githubusercontent.com/bluenviron/mediamtx/main/mediamtx.yml
- MediaMTX, licencia MIT: https://raw.githubusercontent.com/bluenviron/mediamtx/main/LICENSE
- MediaMTX, lectura por WebRTC/WHEP: https://mediamtx.org/docs/read/webrtc y https://mediamtx.org/docs/features/webrtc-specific-features
- MediaMTX, `reader.js`: https://raw.githubusercontent.com/bluenviron/mediamtx/main/internal/servers/webrtc/reader.js
- Cliente WHEP de Medooze (MIT): https://github.com/medooze/whip-whep-js
- IETF, WHEP, `draft-ietf-wish-whep-05` (octubre de 2026): https://datatracker.ietf.org/doc/html/draft-ietf-wish-whep-05
- Cloudflare Realtime TURN (modificada 2026-09-25): https://developers.cloudflare.com/realtime/turn/
- Cloudflare TURN FAQ (2026-07-14): https://developers.cloudflare.com/realtime/turn/faq/
- Cloudflare, generar credenciales (2026-12-10): https://developers.cloudflare.com/realtime/turn/generate-credentials/
- Cloudflare, precios SFU y TURN (2026-09-22): https://developers.cloudflare.com/realtime/sfu/pricing/
- Cloudflare, Quick Tunnels (2026-12-03): https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/
- Cloudflare, Service-Specific Terms (2026-09-28): https://www.cloudflare.com/service-specific-terms-application-services/
- Cloudflare, Self-Serve Subscription Agreement (2025-09-12): https://www.cloudflare.com/terms/
- MDN, códecs en WebRTC (2026-10-08): https://developer.mozilla.org/en-US/docs/Web/Media/Guides/Formats/WebRTC_codecs
- MDN, autoplay (2026-09-10): https://developer.mozilla.org/en-US/docs/Web/Media/Guides/Autoplay
- caniuse, `RTCPeerConnection` (noviembre de 2026): https://caniuse.com/rtcpeerconnection
- Del repositorio: `docs/DECISIONS.md` (ADR-082 C7, ADR-150), `mpvd/share/hls.py`, `mpvd/share/live.py`,
  `mpvd/share/tunnel.py`, `mpvd/share/www/room.js`, `mpvd/share/www/sync.js`, `tools/flatpak/es.solucionesconscientes.Atalaya.yml`.
