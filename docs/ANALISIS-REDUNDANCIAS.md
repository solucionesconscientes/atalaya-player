# Análisis de redundancias de acciones (solo análisis: no se ha tocado ningún menú)

Actualizado el 2026-12-12 (`.tareas/brief-u-ata1.md`) tras ADR-152 a ADR-156: ver «Estado» al final.

Fecha: 2026-12-12 · encargo `.tareas/brief-descargas-tv.md`, punto 5. Fuente: `grep` de los títulos de menú y de
`mpv-config/input.conf` en el árbol actual (no en `.claude/worktrees/` ni en `dist/`). **El dueño decide**; ninguna
de las propuestas está hecha.

## Tabla

| Acción | Dónde aparece (sitios) | Qué diferencia hay | Propuesta |
|---|---|---|---|
| **Grabar** (mu-record) frente a **grabar en el canal** (mu-iptv) | 1. Menú principal › *Grabar* (`mu-menu`, categoría `record`). 2. `alt+r` / `ctrl+alt+r` (`record-toggle` / `record-menu`). 3. *TV y radio* › «Grabar el directo» / «Detener grabación» (`mu-iptv:710`, abre su vista `record`). 4. *TV y radio* › «Programar una grabación…» (`mu-iptv:727`) y la misma fila dentro de *Grabar* (`mu-record:513`, que abre `mu_iptv/tv-schedule-new`). 5. Guía de un canal › «Grabar» / «Grabar lo que queda» / «Programar esta emisión…». 6. Lista de canales › `Tab` › «Programar grabación…». | **Grabar ahora** tiene un solo dueño: mu-iptv solo le pide a mu-record que empiece o pare (`record_toggle`, H18); no hay dos grabadores. Lo que se duplica es la **entrada**: «Grabar el directo» de TV y «Grabar desde ahora» de mu-record hacen lo mismo con otro texto. **Programar** sí es otra cosa (la hace mpvd, aunque el reproductor esté cerrado) pero tiene tres puertas (TV, Grabar, `Tab`) más la guía. | **Unificar los textos**: «Grabar desde ahora» en ambos sitios (mismo verbo que `alt+r`). **Dejar** las puertas de «Programar una grabación…»: cada una está en el sitio donde alguien la busca (H43/B2). **Quitar** la fila «Grabar el directo» de TV si el dueño prefiere un solo sitio; hoy duplica la de *Grabar*. |
| **Abrir URL** frente a **Abrir o descargar** | «Abrir o descargar…» (`ctrl+o`, `ytdl-gate`): 1. Menú principal › categoría *Abrir o descargar* › primera fila. 2. Raíz de *Descargas* (`mu-ytdl:534`). 3. Lista de atajos (`mu-menu:900`). «Abrir URL…» (`ctrl+u`, `open-url`): 4. Lista de atajos (`mu-menu:897`), sin fila de menú propia. «Abrir URL o ruta copiada» (`ctrl+v`, `open-clipboard`): 5. Lista de atajos (`mu-menu:896`). | **Abrir URL** es una paleta que solo abre (reproduce) lo pegado; **Abrir o descargar** es la caja única (H42): clasifica lo pegado (enlace, varios, lista, canal, ruta, `.txt`, portapapeles) y pregunta reproducir o descargar. La caja vacía ya ofrece lo del portapapeles, que es lo que hace `ctrl+v`. Desde H42 las filas de menú de «Abrir URL…» ya no existen; queda solo el atajo y la entrada de la lista de teclas. | **Dejar** `ctrl+o` y `ctrl+v` (son teclas, no filas). **Unificar** `ctrl+u` con la caja: que abra la misma caja con el texto puesto, y quitar la paleta `open_url` (3 funciones de `mu-ytdl` y su rama de eventos). Mientras no se haga, que la lista de teclas diga «Abrir URL (sin preguntar descargar)». |
| **Calidad y formato** repartidos | mu-ytdl: *Calidad* (reproducción y descarga, `mu-ytdl:538`), *Formato del fichero* (`:719`), *Formato para todos / de este* (lista de descarga, `:2392`). mu-record: *Formato* de la grabación (`:506`, `:561`). mu-convert: *Calidad* y *Formato del archivo* (`:361`, `:364`). mu-av: **ninguno**: es sonido e imagen (filtros, perfil ligero); el encargo lo nombraba pero no tiene calidad ni formato de salida. | Cuatro vocabularios distintos para lo mismo: mu-ytdl habla de presets (720p VP9+Opus, compatible, pistas…), mu-record de envases (MKV/MP4/…), mu-convert de calidad y contenedor al recodificar. Son operaciones distintas (bajar, grabar un directo, recodificar un archivo) pero el usuario ve «Calidad» y «Formato» en tres sitios con opciones que no coinciden. | **Dejar** cada uno en su sitio (cada operación tiene sus opciones reales) y **unificar la palabra**: «Calidad» = lo que se pide al origen; «Formato» = el envase. La grabación de TV no tiene calidad (`-c copy`): la guía y `docs/USO.md` ya lo dicen; no añadir un selector que no cumpla. |
| **Las dos entradas de descarga** | 1. *Descargas y conversión* (`alt+y`, `ytdl-menu`) › «Abrir o descargar…» (el mismo `ytdl-gate`). 2. La misma raíz › «Descargar» (`alt+d`, `ytdl-download`), solo con una URL abierta: baja *lo que se está reproduciendo*. 3. Menú principal › *Abrir o descargar* (categoría) y *Descargas y conversión* (otra categoría) llevan las dos al mismo módulo. | «Abrir o descargar…» es para algo **que aún no has abierto** (pegas, eliges); «Descargar» es para **lo que ya suena** (presets con ficha). Las dos categorías del menú principal comparten destino: *Abrir o descargar* abre la caja y *Descargas y conversión* abre la raíz, donde la primera fila vuelve a ser la caja. | **Dejar** «Descargar» (otra intención: lo que suena) pero **renombrarla** «Descargar lo que suena» para no confundirla. **Unificar** las dos categorías: *Descargas y conversión* podría quedarse solo con lo que no es abrir (Descargas, Suscripciones, Convertir, Ajustes) y no repetir la caja en su primera fila. |
| **Guía › programar** (nuevo en este encargo) | Guía de un canal: «Grabar» (programa futuro, directo), «Grabar lo que queda» (en curso) y «Programar esta emisión…» (formulario con horas y «todos los días»). | «Grabar» y «Programar esta emisión…» graban lo mismo; el formulario añade cambiar horas o repetir. | **Dejar**: el directo es lo que la gente espera al pulsar «Grabar»; el formulario queda como segunda fila con el hint «cambiar horas o repetir». |

## Cómo se ha contado

Se buscaron los títulos entre comillas de `tr('…')` en `mu-menu`, `mu-ytdl`, `mu-record`, `mu-iptv`, `mu-av` y
`mu-convert`, y los atajos en `input.conf`. No se cuentan los textos de ayuda, los pies de página ni las copias en
`dist/` y `tools/flatpak/stage/`. Los números de línea son de este árbol y se mueven con cualquier edición.

## Lo que este análisis no resuelve

- No se ha medido cuánto usa cada puerta la gente: sin telemetría no hay dato. La propuesta se basa en que dos filas con
  el mismo verbo y destino confunden más de lo que ayudan.
- «Quitar» una fila no es neutro: `Tab`, `alt+r` y la lista de teclas la citan; antes de quitar, comprobar los tests de
  menús (`tests/test_mu_menu.py`, `tests/test_mu_iptv*.py`) que fijan sus títulos.

## Estado a 2026-12-12 (tras las series, la guía de días y el lenguaje de la interfaz)

| Tema | Estado | Detalle |
|---|---|---|
| Palabras «Ponerlo», «Las dos cosas», «Trabajando por detrás» | **Resuelto** | ADR-156: «Reproducirlo», «Grabar y reproducir», «Acciones en segundo plano». |
| «Subtítulos IA» / «Pista IA» como etiquetas | **Resuelto** | ADR-156: «Subtítulos generados». Quedan «Capítulos con una IA» (IA externa, a propósito). |
| Calidad de la emisión (antes «stream») | **Resuelto** | Un solo texto en menú y atajos. |
| Programar una grabación: «Grabar», «Programar esta emisión…», «Grabar siempre este programa», TV › «Programar una grabación…», `Tab` › «Programar grabación…» | **Sigue duplicado en la entrada, no en el motor** | Todo acaba en `ScheduleService`; hay seis puertas. Las tres de la guía hacen cosas distintas (una emisión / con horas / regla), las otras tres son el mismo formulario. Propuesta: dejar las de la guía y reducir las del formulario libre a *Grabaciones programadas*. |
| «Grabar el directo» (TV) frente a «Grabar desde ahora» (mu-record) | **Sigue duplicado** | Propuesta de la tabla anterior sin hacer. |
| Abrir URL (`ctrl+u`) frente a «Abrir o descargar» | **Sigue duplicado** | Sin cambios. |
| Calidad / Formato en cuatro módulos | **Sigue repartido** | Sin cambios. |
| Descargas: dos categorías en el menú principal con el mismo destino | **Sigue duplicado** | Sin cambios. |
| «mpvd» visible en avisos («mpvd no está conectado») | **Pendiente de decidir** | Nombre interno que el usuario no necesita; renombrar toca muchas cadenas y tests. |
