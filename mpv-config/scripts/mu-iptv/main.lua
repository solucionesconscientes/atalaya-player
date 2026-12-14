-- mu-iptv: "TV y radio" menus in uosc backed by mpvd (iptv.* / radio.* services), zapping, channel OSD,
-- ICY titles for radio and live recording (stream-record); TV guide («ahora» in the lists, a guide per channel) and
-- scheduled recordings made by mpvd (iptv.epg.*, iptv.schedule.*; H21, ADR-049). The channel's own audio and subtitle
-- tracks with readable names («Audio y subtítulos del canal», CC / VO / AD in the lists) and «Buscar en esta lista» in
-- every list (iptv.tracks, iptv.search with a scope; H30).
-- Script name: mu_iptv. Bindings: tv-menu, tv-search, tv-guide, tv-schedule, tv-tracks, zap-next, zap-prev,
-- record-toggle. The back key (Retroceso and MBTN_BACK) arrives as `mu-back`; Esc arrives as `mu_core/back-close`. With a
-- menu open they close it; with a channel playing, Retroceso opens its side panel (ADR-136). Neither ever quits.
local mp = require('mp')
local msg = require('mp.msg')
local utils = require('mp.utils')
local options = require('mp.options')
package.path = mp.command_native({ 'expand-path', '~~/script-modules/?.lua' }) .. ';' .. package.path
local rpc = require('mu.rpc')
local uosc = require('mu.uosc')
local nav = require('mu.nav')
local clip = require('mu.clip')
local prefs = require('mu.prefs')
local tr = require('mu.i18n').t
local N = nav.new()

-- H57 · qué se hace en una franja programada: grabarlo (lo de siempre), ponerlo o las dos. Se recuerda.
-- `origins`: por origen (fuente, país de iptv-org, país de radio) el último canal y la última búsqueda, para que
-- volver al panel devuelva al mismo sitio; `back_hint`: el aviso de Retroceso se enseña una sola vez.
local P = prefs.ns('mu-iptv', { sched_mode = 'record', origins = {}, last_source = '', back_hint = true })

local SCRIPT = mp.get_script_name()
local EVENT = 'mu-iptv-event'
local MENU = 'mu-iptv'
local SEARCH_MENU = 'mu-iptv-search'
local SOURCE_TITLES = { tdt_tv = 'España · TV', tdt_radio = 'España · Radio', iptv_org = 'Mundo · TV' }

local opts = {
  osd_seconds = 3,
  world_limit = 1500,                -- channels per country (iptv-org)
  world_all_limit = 6000,            -- channels in «TODOS» (iptv-org; the search row finds the rest)
  radio_limit = 300,                 -- stations per country (Radio Browser)
  radio_countries = 80,              -- countries listed for world radio (by station count)
  search_limit = 60,
  epg_hours = 30,                    -- guide of a channel: from now on, this many hours
  epg_margin_before = 60,            -- «Grabar este programa»: seconds before its start...
  epg_margin_after = 180,            -- ...and after its end (programmes rarely run on time)
  now_hint_chars = 34,               -- «ahora: …» in the channel lists, cut to this length
  schedule_dir = '',                 -- folder of scheduled recordings ('' = mpvd's <Vídeos>/MPV-UOS/Grabaciones)
  stall_seconds = 8,                 -- H39/E1: segundos sin sonar antes de pasar al siguiente espejo (0 = nunca)
  sched_warn_seconds = 120,          -- aviso antes de que empiece una grabación programada (0 = sin aviso)
  sched_grid = false,                -- H18 · vista semanal en vez de la lista (en pruebas: desactivada por defecto)
}
options.read_options(opts, 'mu-iptv')

local state = {
  current = nil,      -- channel dict from iptv.play
  current_url = '',   -- URL actually loaded for it (other scripts compare it with `path`)
  recording = '',     -- path of the file being recorded
  icy_title = '',
  view = '',          -- id of the view shown (for tests/diagnostics)
  stack = {},         -- navigation stack of view specs {name=..., args=...}
  search_results = 0,
  last_error = '',    -- last mpvd/uosc error shown (diagnostics)
  force_open = false, -- next show() replaces the menu instead of updating it (leaving the palette)
  alternatives = {},  -- other copies of the current channel still untried ({id, name, url, options})
  entry_id = nil,     -- playlist entry of the URL we loaded (its end-file error triggers the next alternative)
  fallbacks = 0,      -- alternatives tried for the current channel
  epg_hints = 0,      -- channels with a known «ahora» (cache below)
  sched_marks = {},      -- H66: archivos marcados para programarlos juntos
  sched_defaults = nil,  -- H40/F1: {wake, after, power} que aplica mpvd a las grabaciones nuevas
  guide = nil,        -- guide shown: {id, programmes, epg_id}
  schedule_event = nil, -- last scheduled-recording event from mpvd {id, status, text}
  playing_id = nil,   -- id of the copy of the current channel really playing (an alternative after a fallback)
  tracks = nil,       -- the channel's audio/subtitle tracks named by mpvd: {type, id, label, role, selected, …}
  badges = {},        -- CC / VO / AD of the channel playing
  search_scope = '',  -- «Buscar en esta lista»: which list the palette searches (tests/diagnostics)
  panel = nil,        -- side panel open: {key, name, items, query, channel, selected}
  sched_warn = nil,   -- aviso ya dado de una programación que empieza: {id, text, start}
}

local back_visible = nil   -- whether the uosc «Canales» button is on the bar (only while a channel plays)

-- «What is on now» per channel id: {title, expires} (a programme is valid until it ends, at most 10 min) or
-- {expires} when the guide has nothing for it. Times are epoch seconds (os.time, the same clock as mpvd).
local epg_cache = {}

local function publish()
  mp.set_property_native('user-data/mu/iptv', {
    current = state.current or '', current_url = state.current_url, recording = state.recording, icy_title = state.icy_title,
    view = state.view, search_results = state.search_results, last_error = state.last_error,
    depth = #state.stack, fallbacks = state.fallbacks, alternatives_left = #state.alternatives,
    epg_hints = state.epg_hints, guide = state.guide or '', schedule_event = state.schedule_event or '',
    tracks = state.tracks or {}, badges = state.badges, search_scope = state.search_scope,
    panel = state.panel ~= nil, panel_source = state.panel and state.panel.key or '',
    panel_selected = state.panel and state.panel.selected or '', panel_query = state.panel and state.panel.query or '',
    last_source = P:get('last_source'), back_button = back_visible == true,
    sched_warn = state.sched_warn or '',
  })
end

local function osd(text)
  mp.osd_message(text, opts.osd_seconds)
end

local function fail(err, what)
  local m = err and (err.message or tostring(err)) or 'error'
  msg.warn(what .. ': ' .. m)
  state.last_error = what .. ': ' .. m
  publish()
  return m
end

local function hhmm(ts) return os.date('%H:%M', tonumber(ts) or os.time()) end

-- ---------------------------------------------------------------------------------------------
-- estado recordado por origen (ADR-136): el último canal y la última búsqueda de cada lista. `origins` es una tabla
-- de prefs (origen → {name, channel, search}); `last_source` es el último que se puso.

-- Clave del origen de un canal: la fuente de TV, el país de iptv-org o el país de Radio Browser.
local function origin_key(cur)
  local source = cur and cur.source or ''
  if source == 'radio_browser' then
    return (cur.country and cur.country ~= '') and ('radio:' .. cur.country) or 'radio:top'
  end
  if source == 'iptv_org' and cur.country and cur.country ~= '' then return 'country:' .. cur.country end
  return source
end

local function origin_for(key)
  local all = P:get('origins')
  local one = type(all) == 'table' and all[key]
  return type(one) == 'table' and one or {}
end

local function remember_origin(key, fields)
  if not key or key == '' then return end
  local all = P:get('origins')
  if type(all) ~= 'table' then all = {} end
  local one = type(all[key]) == 'table' and all[key] or {}
  for k, v in pairs(fields) do one[k] = v end
  all[key] = one
  P:set('origins', all)
end

-- ---------------------------------------------------------------------------------------------
-- playback

-- Live streams have no position to resume: forget any watch_later entry of the URL before loading it (the
-- per-file option save-position-on-quit=no from mpvd keeps a new one from being written).
local watch_stall   -- H39/E1: definido más abajo; load_url lo arranca en cada carga de canal
local function load_url(url, file_options)
  mp.commandv('delete-watch-later-config', url)
  if url:find('^file://') then  -- mpv keys local files by their plain path, not by the file:// URL
    local path = url:gsub('^file://', ''):gsub('%%(%x%x)', function(h) return string.char(tonumber(h, 16)) end)
    mp.commandv('delete-watch-later-config', path)
  end
  state.current_url = url
  if type(state.current) == 'table' then state.current.url = url end  -- mu-core names failures by this URL
  local res = mp.command_native({ 'loadfile', url, 'replace', -1, file_options or {} })
  if res == nil then msg.warn('loadfile failed for ' .. url) end
  -- H56 · `pause` es global en mpv y sobrevive al cambio de archivo: si venías de pausar algo o de la pantalla de
  -- inicio, el canal entraba pausado y había que darle al play. Eligiendo un canal lo que quieres es verlo.
  mp.set_property_bool('pause', false)
  state.entry_id = type(res) == 'table' and res.playlist_entry_id or nil
  if watch_stall then watch_stall(url) end
  publish()
end

local function apply_play_info(info)
  state.current = info.channel
  state.playing_id = info.channel and info.channel.id or nil
  state.tracks, state.badges = nil, {}
  state.alternatives = info.alternatives or {}
  state.fallbacks = 0
  load_url(info.url, info.options)
  osd((info.channel.kind == 'radio' and '📻 ' or '📺 ') .. info.channel.name)
  -- ADR-136 · recordar por origen el canal puesto, y decir una sola vez cómo se vuelve a la lista.
  local key = origin_key(info.channel)
  remember_origin(key, { channel = info.channel.id })
  P:set('last_source', key)
  if P:get('back_hint') then
    P:set('back_hint', false)
    local hint = tr('Retroceso: atrás · Canales en la barra · M menú')
    -- detrás del nombre del canal, que lo pinta file-loaded
    mp.add_timeout(1.0, function() mp.osd_message(hint, 3) end)
  end
end

-- The list repeats some channels (mirrors, FAST copies): when the preferred URL fails to open, try the next one.
local function try_next_alternative(why)
  local alt = table.remove(state.alternatives, 1)
  if not alt or type(state.current) ~= 'table' then publish() return false end
  state.fallbacks = state.fallbacks + 1
  local text = 'Probando otra fuente de «' .. (state.current.name or alt.name or '') .. '»…'
  msg.info((why or '') .. ' ' .. text .. ' (' .. alt.url .. ')')
  state.playing_id = alt.id
  load_url(alt.url, alt.options)
  osd(text)
  -- mu-core explains the failed load on the OSD at the same moment; keep ours on top
  mp.add_timeout(0.3, function() if state.current_url == alt.url then osd(text) end end)
  return true
end

mp.register_event('end-file', function(ev)
  if ev.reason ~= 'error' or not state.entry_id or ev.playlist_entry_id ~= state.entry_id then return end
  state.entry_id = nil
  try_next_alternative('error de carga:')
end)

-- H39/E1 · Lo que le pasó a Ser con las radios españolas: la lista trae «Cadena SER ×6» y los primeros espejos no dan
-- error, simplemente no suenan (se quedan conectando). El error de carga nunca llega, así que nadie pasaba al
-- siguiente. Esto vigila que el reloj avance de verdad; si no avanza, es como si hubiera fallado.
local stall_timer = nil

local function cancel_stall()
  if stall_timer then stall_timer:kill(); stall_timer = nil end
end

watch_stall = function(url)
  cancel_stall()
  if opts.stall_seconds <= 0 or #state.alternatives == 0 then return end
  local started = mp.get_property_number('time-pos')
  stall_timer = mp.add_timeout(opts.stall_seconds, function()
    stall_timer = nil
    if state.current_url ~= url or #state.alternatives == 0 then return end
    if mp.get_property_bool('pause', false) then return end          -- en pausa no se espera que avance
    local now = mp.get_property_number('time-pos')
    local moving = now ~= nil and (started == nil or now > started + 0.3)
    if moving and not mp.get_property_bool('core-idle', false) then return end
    state.entry_id = nil
    try_next_alternative('no empieza a sonar en ' .. opts.stall_seconds .. ' s:')
  end)
end

local function play(channel_id, cb)
  rpc.call('iptv.play', { id = channel_id }, function(err, info)
    if err then osd(tr('No se pudo reproducir: %s'):format(fail(err, 'iptv.play'))) return end
    apply_play_info(info)
    if cb then cb() end
  end)
end

local function zap(delta)
  if not state.current or state.current == '' then
    osd(tr('Sin canal activo: abre TV y radio (alt+t)'))
    return
  end
  rpc.call('iptv.zap', { id = state.current.id, delta = delta }, function(err, info)
    if err then osd(tr('Zapping: %s'):format(fail(err, 'iptv.zap'))) return end
    apply_play_info(info)
  end)
end

-- ---------------------------------------------------------------------------------------------
-- the channel's own audio and subtitle tracks (H30): mpvd names them (mpvd/iptv/tracks.py) and stores what the
-- channel carries for the CC / VO / AD hints of the lists. mpv track titles are read-only, so the names live here.

-- Is the file playing the channel mu-iptv loaded (and not something opened afterwards)?
local function channel_playing()
  return type(state.current) == 'table' and state.current_url ~= '' and mp.get_property('path') == state.current_url
end

local TRACK_FIELDS = { 'id', 'type', 'lang', 'title', 'codec', 'default', 'forced', 'selected', 'external', 'image',
                       'visual-impaired', 'hearing-impaired', 'program-id' }

local function track_list()
  local out = {}
  for _, t in ipairs(mp.get_property_native('track-list') or {}) do
    if t.type == 'audio' or t.type == 'sub' or (t.type == 'video' and t.selected) then
      local row = {}
      for _, k in ipairs(TRACK_FIELDS) do row[k] = t[k] end
      table.insert(out, row)
    end
  end
  return out
end

-- Without mpvd: the language code or title mpv shows (the menu still switches tracks).
local function raw_tracks()
  local out = {}
  for _, t in ipairs(mp.get_property_native('track-list') or {}) do
    if (t.type == 'audio' or t.type == 'sub') and not t.image then
      table.insert(out, { type = t.type, id = t.id, selected = t.selected,
                          label = t.title or t.lang or ((t.type == 'audio' and 'Audio ' or 'Subtítulos ') .. t.id) })
    end
  end
  return out
end

-- Ask mpvd for the names (and let it store the channel's badges); `cb(tracks)` gets the named list.
local function named_tracks(cb)
  local list = track_list()
  if not rpc.connected() then cb(raw_tracks()) return end
  local id = channel_playing() and state.playing_id or nil
  rpc.call('iptv.tracks', { tracks = list, id = id }, function(err, res)
    if err then fail(err, 'iptv.tracks') cb(raw_tracks()) return end
    if id and id == state.playing_id then
      state.tracks, state.badges = res.tracks or {}, res.badges or {}
      publish()
    end
    cb(res.tracks or {})
  end, 20)
end

mp.register_event('file-loaded', function()
  if state.current and state.current ~= '' then
    local title = state.current.name
    local group = state.current.group_label or state.current.group
    if group then title = title .. '  ·  ' .. group end
    osd((state.current.kind == 'radio' and '📻 ' or '📺 ') .. title)
  end
  if channel_playing() and state.current.kind ~= 'radio' then named_tracks(function() end) end
end)

-- A channel that fails to open is explained by mu-core (reason in Spanish + zapping hint).

-- ICY / stream titles (radio and some TV streams)
mp.observe_property('metadata/by-key/icy-title', 'string', function(_, value)
  state.icy_title = value or ''
  publish()
  if value and value ~= '' and state.current and state.current ~= '' then
    osd(tr('♪ %s'):format(value))
  end
end)

-- ---------------------------------------------------------------------------------------------
-- recording

-- H18: one «Grabar» for the whole player. mu-record owns stream-record, the folder, the red dot and the counter; the
-- TV menu only asks it to start or stop (two owners of stream-record left the counter running over a closed file).
local function record_toggle()
  local active = mp.get_property('stream-record') or ''
  if active ~= '' then
    mp.commandv('script-message-to', 'mu_record', 'mu-record-stop')
    state.recording = ''
    publish()
    return
  end
  if (mp.get_property('path') or '') == '' then
    osd(tr('Nada que grabar'))
    return
  end
  mp.commandv('script-message-to', 'mu_record', 'mu-record-start')
end

-- ---------------------------------------------------------------------------------------------
-- clipboard

-- H42/A4: el portapapeles vive en mu.clip (antes había tres copias de este código)
local function copy_to_clipboard(text) clip.copy_osd(text, osd, 'la URL del canal') end

-- ---------------------------------------------------------------------------------------------
-- menu building

local ACTIONS = {
  { name = 'fav', icon = 'star', label = tr('Favorito (añadir/quitar)') },
  { name = 'guide', icon = 'event_note', label = tr('Guía de programación') },
  { name = 'schedule', icon = 'schedule', label = tr('Programar grabación…') },
  { name = 'copy', icon = 'content_copy', label = tr('Copiar URL') },
}

-- Cut a UTF-8 string to `n` characters (with an ellipsis).
local function cut(text, n)
  text = tostring(text or '')
  local count = 0
  for pos in text:gmatch('()[%z\1-\127\194-\244][\128-\191]*') do
    count = count + 1
    if count > n then return (text:sub(1, pos - 1):gsub('%s+$', '')) .. '…' end
  end
  return text
end

local function now_title(id)
  local e = epg_cache[id]
  if e and e.title and os.time() < e.expires then return e.title end
  return nil
end

-- Hint of a channel: what we know about it, most useful first
-- ("ahora: Telediario · ★ · 720p50 · CC VO AD · con anuncios").
local function channel_hint(ch)
  local hints = {}
  local on_now = now_title(ch.id)
  if on_now then table.insert(hints, 'ahora: ' .. cut(on_now, opts.now_hint_chars)) end
  if ch.favorite then table.insert(hints, '★') end
  local quality = ch.quality_label or ch.quality
  if quality then table.insert(hints, quality) end
  if ch.low_bitrate then table.insert(hints, 'bitrate bajo') end
  -- the channel's own subtitles / original version / audio description (learnt by mpvd)
  if type(ch.badges) == 'table' and #ch.badges > 0 then table.insert(hints, table.concat(ch.badges, ' ')) end
  if ch.ads then table.insert(hints, 'con anuncios') end
  if ch.geo_blocked then table.insert(hints, 'geobloqueado') end
  local alts = tonumber(ch.alternatives) or 0
  if alts > 0 then table.insert(hints, '+' .. alts .. (alts == 1 and ' fuente' or ' fuentes')) end
  -- H39/E2: lo que dijo la comprobación, con palabras. Un «✕» a secas no decía si merecía la pena intentarlo, y con
  -- varias copias lo que importa es cuántas respondieron.
  local vivas = tonumber(ch.health_alive)
  if alts > 0 and vivas then
    table.insert(hints, vivas > 0 and (vivas .. ' comprobada' .. (vivas == 1 and '' or 's') .. ' OK')
      or 'ninguna respondió')
  elseif ch.health == false then
    table.insert(hints, '✕ ' .. (ch.health_detail or 'no se pudo abrir'))
  elseif ch.health == true then
    table.insert(hints, '✓ comprobado')
  end
  return #hints > 0 and table.concat(hints, ' · ') or nil
end

local function channel_item(ch)
  local current = type(state.current) == 'table' and state.current.id == ch.id
  local hint = channel_hint(ch)
  return {
    title = ch.name,
    hint = hint,
    icon = ch.kind == 'radio' and 'radio' or 'live_tv',
    value = { play = ch.id, name = ch.name },
    muted = (ch.health == false and (tonumber(ch.health_alive) or 0) == 0) or nil,
    bold = ch.favorite or current or nil,
    active = current or nil,
  }
end

-- «Buscar en esta lista»: first row of every list of channels. `scope` says which list ({kind, id, name}); the
-- palette asks mpvd's search (every word, accents ignored) limited to it.
local function search_row(scope)
  return { title = tr('Buscar en esta lista…'), icon = 'search', hint = tr('sin acentos vale'), actions = {},
           value = { view = 'scoped_search', scope = scope } }
end

local FOLD = {
  ['á'] = 'a', ['é'] = 'e', ['í'] = 'i', ['ó'] = 'o', ['ú'] = 'u', ['ü'] = 'u', ['ñ'] = 'n~', ['à'] = 'a', ['è'] = 'e',
  ['ò'] = 'o', ['ç'] = 'c', ['Á'] = 'a', ['É'] = 'e', ['Í'] = 'i', ['Ó'] = 'o', ['Ú'] = 'u', ['Ñ'] = 'n~', ['À'] = 'a',
}
local function sort_key(text)
  return (tostring(text):gsub('[%z\1-\127\194-\244][\128-\191]*', function(c) return FOLD[c] or c end):lower())
end

-- ---------------------------------------------------------------------------------------------
-- panel de canales (ADR-136 y ADR-138): la lista del origen que suena, encima del vídeo y con el buscador listo.
-- Se abre con Retroceso, con el botón «atrás» del ratón o con el botón «Canales» de la barra (Esc no lo abre: solo
-- cierra) y es una columna fija del 28 % pegada a la izquierda.

-- De dónde salen sus canales y con qué nombre se recuerda (el mismo `origin_key` que el estado recordado).
local function panel_source(cur)
  local key = origin_key(cur)
  local remembered = origin_for(key)
  if key == 'radio:top' then
    return { key = key, name = remembered.name or 'Más votadas', method = 'radio.stations',
             params = { top = 100, compact = true } }
  end
  if cur.source == 'radio_browser' then
    return { key = key, name = remembered.name or cur.group_label or cur.country, method = 'radio.stations',
             params = { country = cur.country, limit = opts.radio_limit, compact = true } }
  end
  if cur.source == 'iptv_org' and cur.country and cur.country ~= '' then
    return { key = key, name = remembered.name or cur.country, method = 'iptv.channels',
             params = { source = 'iptv_org', country = cur.country, compact = true, merge = true,
                        limit = opts.world_limit } }
  end
  if cur.source and cur.source ~= '' then
    return { key = key, name = remembered.name or SOURCE_TITLES[cur.source] or cur.source, method = 'iptv.channels',
             params = { source = cur.source, compact = true, merge = true, limit = 5000 } }
  end
end

-- Filtro del panel: todas las palabras, sin acentos ni mayúsculas (lo mismo que promete «Buscar en esta lista»).
local function panel_filter(items, query)
  if (query or '') == '' then return items end
  local words = {}
  for w in (query:lower() .. ' '):gmatch('(%S+)%s') do words[#words + 1] = sort_key(w) end
  local out = {}
  for _, ch in ipairs(items) do
    local hay = sort_key((ch.name or '') .. ' ' .. (ch.group_label or ch.category or ch.group or ''))
    local all = true
    for _, w in ipairs(words) do
      if not hay:find(w, 1, true) then all = false; break end
    end
    if all then out[#out + 1] = ch end
  end
  return out
end

-- Submenus by `key` (group/category), titled with the Spanish label mpvd sends (`<key>_label`).
local function grouped_items(channels, key)
  local order, groups = {}, {}
  for _, ch in ipairs(channels) do
    local g = ch[key .. '_label'] or ch[key] or 'Otros'
    if not groups[g] then groups[g] = {}; table.insert(order, g) end
    table.insert(groups[g], channel_item(ch))
  end
  if #order == 1 then return groups[order[1]] end
  table.sort(order, function(a, b) return sort_key(a) < sort_key(b) end)
  local items = {}
  for _, g in ipairs(order) do
    table.insert(items, { title = g, hint = tostring(#groups[g]), items = groups[g] })
  end
  return items
end

local function base_menu(title, items, extra)
  local menu = {
    type = MENU, title = title, items = items, callback = { SCRIPT, EVENT },
    on_close = 'callback', keep_open = false, item_actions = ACTIONS, search_submenus = true,
    footnote = tr('Enter reproduce · Tab acciones (★ favorito, guía, grabar, copiar URL) · / busca · Retroceso: atrás'),
  }
  for k, v in pairs(extra or {}) do menu[k] = v end
  return N:frame(menu, state.stack)
end

-- Titles and hints of the menu shown (two levels, capped): uosc does not expose its items (tests/diagnostics).
local function menu_rows(items, depth)
  local rows = {}
  for i, it in ipairs(items) do
    if i > 60 then break end
    local row = { title = it.title or '', hint = it.hint or '', separator = it.separator or false,
                  active = it.active or false, value = it.value }
    if it.items and depth < 2 then row.items = menu_rows(it.items, depth + 1) end
    table.insert(rows, row)
  end
  return rows
end

local function publish_menu(title, items)
  mp.set_property_native('user-data/mu/iptv-menu', { title = title, items = menu_rows(items, 1) })
end

-- Pinta el panel lateral con `query` (vacía = todos). `opening` lo abre; si no, actualiza el que ya está.
local function panel_render(query, opening)
  local p = state.panel
  if not p then return end
  p.query = query or ''
  local shown = #p.items > 0 and panel_filter(p.items, p.query) or {}
  local function pick(id)
    for i, ch in ipairs(shown) do if ch.id == id then return i end end
  end
  local selected = pick(p.channel) or pick(p.fallback)
  p.selected = selected and shown[selected].id or ''
  local rows = {}
  for i, ch in ipairs(shown) do rows[i] = channel_item(ch) end
  if #p.items == 0 then
    rows = uosc.loading_items(tr('Cargando canales…'))
  elseif #shown == 0 then
    rows = uosc.message_items(tr('Ningún canal coincide con «%s»'):format(p.query), 'search_off')
  end
  local title = tr('Canales · %s'):format(p.name or '')
  local menu = {
    type = MENU, title = title, items = rows, callback = { SCRIPT, EVENT },
    on_close = 'callback', keep_open = false, item_actions = ACTIONS,
    search_style = 'palette', search_debounce = 0, on_search = 'callback', search_suggestion = p.query,
    selected_index = selected and #rows > 0 and selected or nil,
    -- Campos propios del parche de uosc (patches/README.md): columna del 28 % pegada a la izquierda (ADR-138) y
    -- `follow_selection` para que, al cambiar de canal sin cerrar el panel, el resalte se vaya a la fila nueva
    -- sin perder lo escrito ni el sitio de la lista.
    panel_width = 0.28, panel_align = 'left', follow_selection = true,
    footnote = tr('Escribe para buscar · Enter cambia de canal · Esc o Retroceso cierran la lista'),
  }
  publish_menu(title, rows)
  publish()
  if opening then
    state.opening = false
    uosc.open(menu)
  else
    uosc.update(menu)
  end
end

-- ADR-138 · el resalte del panel se va al canal que acaba de ponerse, sin cerrarlo. `channel` es lo que busca
-- `pick()` en la lista, así que basta con apuntarlo y volver a pintar: `follow_selection` (el parche de uosc) lleva
-- el resalte a esa fila y `update` conserva lo escrito y el sitio de la lista.
local function highlight_panel_channel(channel_id)
  local p = state.panel
  if not p or channel_id == nil or channel_id == '' then return end
  if state.view ~= 'panel' or not uosc.mine(MENU) then return end
  p.channel, p.fallback = channel_id, nil
  panel_render(p.query, false)
end

-- H65 · un menú que se ha cerrado NO se reabre. Cada vista pinta dos veces (las filas de «cargando» al entrar y
-- las de verdad cuando contesta mpvd); si entre las dos se cierra el menú, la segunda lo abría otra vez y volvía a
-- aparecer solo. El reinicio de la navegación va con un retardo a propósito —uosc pasa por `nil` al sustituir un
-- menú— y ese retardo es justamente la ventana por la que se colaba. Así que abrir solo se abre cuando se ha
-- pedido (`opening`, que pone `open_view`, o `force_open`); una respuesta que llega tarde, como mucho, actualiza.
local function show(title, items, extra)
  publish_menu(title, items)
  local open = uosc.open_type() == MENU
  if open and not state.force_open then
    uosc.update(base_menu(title, items, extra))
  elseif state.opening or state.force_open or open then
    uosc.open(base_menu(title, items, extra))
    state.opening = false
  end
  state.force_open = false
end

local function show_loading(title)
  show(title, uosc.loading_items())
end

-- «ahora» for the channels of a list: one batch request to mpvd for what the cache lacks, then `cb()` re-renders.
-- While mpvd is still downloading the guide (first use, every ~12 h) it asks again a few times.
local function want_now(channels, cb, tries)
  local ids, t = {}, os.time()
  for _, ch in ipairs(channels or {}) do
    if ch.id and ch.kind ~= 'radio' and ch.source ~= 'radio_browser' then
      local e = epg_cache[ch.id]
      if not e or t >= e.expires then table.insert(ids, ch.id) end
    end
    if #ids >= 2000 then break end
  end
  if #ids == 0 or not rpc.connected() then return end
  rpc.call('iptv.epg.now', { ids = ids }, function(err, res)
    if err then fail(err, 'iptv.epg.now') return end
    local t2 = os.time()
    local got = type(res.channels) == 'table' and res.channels or {}
    local changed = false
    for _, id in ipairs(ids) do
      local e = got[id]
      if type(e) == 'table' and type(e.now) == 'table' then
        epg_cache[id] = { title = e.now.title, expires = math.min(tonumber(e.now.stop) or t2, t2 + 600) }
        changed = true
      else
        epg_cache[id] = { expires = t2 + (res.loading and 0 or 600) }
      end
    end
    local n = 0
    for _, e in pairs(epg_cache) do if e.title and t2 < e.expires then n = n + 1 end end
    state.epg_hints = n
    publish()
    if changed then cb() end
    tries = (tries or 0) + 1
    if res.loading and tries < 20 then
      mp.add_timeout(3, function() want_now(channels, cb, tries) end)
    end
  end, 30)
end

-- A list of channels: shown at once, shown again when their «ahora» arrives (if the user is still there).
local function show_channels(title, channels, build, extra)
  local view = state.view
  local function render()
    if state.view == view and uosc.open_type() == MENU then show(title, build(), extra) end
  end
  show(title, build(), extra)
  want_now(channels, render)
end

local views = {}

local function open_view(spec, push)
  if push ~= false then table.insert(state.stack, spec) end
  state.view = spec.name .. (spec.args and spec.args.id and (':' .. spec.args.id) or '')
  state.opening = true          -- esta vista se ha pedido: su primer pintado SÍ puede abrir el menú
  publish()
  views[spec.name](spec.args or {})
end

local function reopen_current()
  local spec = state.stack[#state.stack]
  if spec then open_view(spec, false) end
end

local function require_mpvd(title)
  if rpc.connected() then return true end
  local core = mp.get_property_native('user-data/mu/core') or {}
  show(title, {
    { title = tr('mpvd no está disponible'), hint = core.mpvd or '', icon = 'error', selectable = false, muted = true },
    { title = tr('Reintentar conexión'), icon = 'refresh', value = { view = 'root', ensure = true } },
  })
  return false
end

-- H18 · fila fija de estado mientras se graba, arriba del menú de TV y radio (y del de Grabar, que la pinta
-- mu-record): «⏺ Grabando 21:30–22:15 · Canal · Parar». Sirve para lo que graba el reproductor y para una
-- programación de mpvd, y desaparece sola cuando la grabación acaba.
local function recording_status_row()
  local active = mp.get_property('stream-record') or ''
  if active ~= '' then
    local rec = mp.get_property_native('user-data/mu/record') or {}
    local start = tonumber(rec.started_wall) or os.time()
    if start <= 0 then start = os.time() end
    local stop = tonumber(rec.until_wall) or os.time()
    if stop <= 0 then stop = os.time() end
    local name = (type(state.current) == 'table' and state.current.name) or tr('este canal')
    return { title = tr('⏺ Grabando %s–%s · %s · Parar'):format(hhmm(start), hhmm(stop), name),
             icon = 'stop_circle', bold = true, value = { stop_rec = true } }
  end
  local ev = state.schedule_event
  if type(ev) == 'table' and ev.status == 'recording' and ev.id then
    local name = ev.channel and ev.channel.name or ''
    local what = (ev.title and ev.title ~= name) and ev.title or name
    return { title = tr('⏺ Grabando %s–%s · %s · Parar'):format(hhmm(ev.begin or ev.start),
                                                               hhmm(ev['end'] or ev.stop), what or ''),
             icon = 'stop_circle', bold = true, value = { sched_cancel = ev.id } }
  end
  return nil
end

views.root = function()
  local items = {
    { title = tr('Buscar canal o emisora…'), icon = 'search', value = { view = 'search' } },
    { title = tr('España · TV'), icon = 'live_tv', value = { view = 'source', id = 'tdt_tv' } },
    { title = tr('España · Radio'), icon = 'radio', value = { view = 'source', id = 'tdt_radio' } },
    { title = tr('Mundo · TV por país'), icon = 'public', hint = tr('iptv.org · sin España'),
      value = { view = 'world' } },
    { title = tr('Radio mundial'), icon = 'language', value = { view = 'radio' } },
    { title = tr('Favoritos'), icon = 'star', value = { view = 'favorites' } },
    { title = tr('Recientes'), icon = 'history', value = { view = 'recents' } },
    { title = tr('Mis listas'), icon = 'playlist_add', value = { view = 'lists' }, separator = true },
  }
  local status = recording_status_row()
  if status then table.insert(items, 1, status) end
  if state.current and state.current ~= '' and not status then
    local rec = (mp.get_property('stream-record') or '') ~= ''
    table.insert(items, {
      title = rec and 'Detener grabación' or 'Grabar el directo',
      icon = rec and 'stop_circle' or 'fiber_manual_record',
      hint = rec and '⏺' or nil, value = { view = 'record' },
    })
  end
  if state.current and state.current ~= '' and state.current.kind ~= 'radio' then
    table.insert(items, { title = tr('Guía de «%s»'):format(state.current.name), icon = 'event_note',
                          hint = now_title(state.current.id) and ('ahora: ' .. cut(now_title(state.current.id), 30)) or nil,
                          value = { view = 'guide', id = state.current.id, name = state.current.name } })
  end
  if channel_playing() and state.current.kind ~= 'radio' then
    table.insert(items, { title = tr('Audio y subtítulos del canal'), icon = 'subtitles',
                          hint = #state.badges > 0 and table.concat(state.badges, ' ') or nil,
                          value = { view = 'tracks' } })
  end
  -- H43/B2 · programar una grabación nueva, en el primer nivel: antes solo se llegaba con Tab dentro de la lista
  -- de un canal, y nadie lo encontraba.
  table.insert(items, { title = tr('Programar una grabación…'), hint = tr('TV o radio: canal, inicio y fin'),
                        icon = 'add_alarm', value = { view = 'sched_new' } })
  table.insert(items, { title = tr('Grabaciones programadas'), icon = 'schedule', value = { view = 'schedule' } })
  table.insert(items, { title = tr('Actualizar listas'), icon = 'refresh', value = { view = 'refresh' } })
  show(tr('TV y radio'), items)
end

views.source = function(args)
  local title = args.name or SOURCE_TITLES[args.id] or args.id
  remember_origin(args.id, { name = title })
  if not require_mpvd(title) then return end
  show_loading(title)
  rpc.call('iptv.channels', { source = args.id, compact = true, merge = true, limit = 5000 }, function(err, res)
    if err then show(title, uosc.message_items(fail(err, 'iptv.channels'), 'error')) return end
    if #res.items == 0 then
      local detail = res.error and ('\n' .. res.error) or ''
      local items = uosc.message_items(tr('Lista vacía o no descargada (Actualizar listas)') .. detail, 'error')
      table.insert(items, { title = tr('Actualizar listas'), icon = 'refresh', value = { view = 'refresh' } })
      show(title, items)
      return
    end
    show_channels(title, res.items, function()
      local items = grouped_items(res.items, 'group')
      table.insert(items, 1, search_row({ kind = 'source', id = args.id, name = title }))
      table.insert(items, {
        title = tr('Comprobar canales en segundo plano'), hint = tostring(#res.items), icon = 'network_check',
        value = { health = args.id }, keep_open = true, actions = {}, separator = true,
      })
      return items
    end)
  end, 60)
end

-- Panel de canales (ADR-136 y ADR-138): la lista del origen que suena, encima del vídeo y sin parar nada. Se abre
-- con las teclas de atrás o el botón «Canales» de la barra. Escribir filtra en el acto; elegir cambia de canal y el
-- panel se queda abierto, con el resalte en el canal nuevo.
views.panel = function()
  local cur = type(state.current) == 'table' and state.current or nil
  if not cur then
    if uosc.open_type() == MENU then uosc.close(MENU) end
    return
  end
  local src = panel_source(cur)
  if not src then return end
  local remembered = origin_for(src.key)
  state.panel = {
    key = src.key, name = src.name, items = {}, query = remembered.search or '',
    channel = state.playing_id or cur.id, fallback = remembered.channel, selected = '',
  }
  panel_render(state.panel.query, true)
  rpc.call(src.method, src.params, function(err, rows)
    local p = state.panel
    if not p or p.key ~= src.key then return end   -- cerrado (o cambiado de origen) mientras llegaba
    if err then
      state.panel, state.stack, state.view = nil, {}, ''
      publish()
      osd(tr('Canales: %s'):format(fail(err, src.method)))
      if uosc.open_type() == MENU then uosc.close(MENU) end
      return
    end
    if uosc.open_type() ~= MENU and not uosc.asking(MENU) then   -- se cerró con Esc mientras llegaba
      state.panel, state.stack, state.view = nil, {}, ''
      publish()
      return
    end
    -- iptv.channels contesta {items = …}; radio.stations, una lista suelta
    p.items = type(rows) == 'table' and (rows.items or rows) or {}
    panel_render(p.query, false)
  end, 60)
end

local function health_check(source_id)
  rpc.call('iptv.health.check', { source = source_id, limit = 500 }, function(err, job)
    if err then osd(tr('Comprobación: %s'):format(fail(err, 'iptv.health.check'))) return end
    osd(tr('Comprobando canales en segundo plano (trabajo %s); los caídos saldrán con ✕'):format(tostring(job.id or '?')))
  end, 60)
end

-- user M3U lists -------------------------------------------------------------------------------

local function list_name_from_url(url)
  local last = url:match('([^/?#]+)[?#]?[^/]*$') or ''
  last = last:gsub('%.m3u8?$', ''):gsub('[%-_%.]+', ' ')
  if last == '' or last:match('^%s*$') then last = url:match('^%a+://([^/:]+)') or 'Lista' end
  return (last:gsub('^%l', string.upper))
end

local function add_list(url)
  url = (url or ''):gsub('^%s+', ''):gsub('%s+$', '')
  if not url:match('^https?://') and not url:match('^file://') then
    osd(tr('No parece una URL de lista M3U: %s'):format(url))
    return
  end
  show_loading('Descargando lista…')
  rpc.call('iptv.sources.add', { url = url, name = list_name_from_url(url) }, function(err, st)
    if err then show(tr('Mis listas'), uosc.message_items(fail(err, 'iptv.sources.add'), 'error')) return end
    if st.error then
      osd(tr('Lista añadida, pero no se pudo cargar: %s'):format(st.error))
    else
      osd(tr('Lista añadida: %s (%s canales)'):format(st.name, tostring(st.channels)))
    end
    state.stack = { { name = 'root' }, { name = 'lists' } }
    state.force_open = true  -- the palette is replaced by a normal list menu
    open_view({ name = 'source', args = { view = 'source', id = st.id, name = st.name } })
  end, 120)
end

views.lists = function()
  if not require_mpvd('Mis listas') then return end
  show_loading('Mis listas')
  rpc.call('iptv.sources', nil, function(err, rows)
    if err then show(tr('Mis listas'), uosc.message_items(fail(err, 'iptv.sources'), 'error')) return end
    local items = {
      { title = tr('Añadir lista M3U…'), hint = tr('URL'), icon = 'add', value = { view = 'add_list' }, actions = {} },
    }
    local n = 0
    for _, st in ipairs(rows) do
      if not st.builtin then
        n = n + 1
        table.insert(items, {
          title = st.name, icon = st.kind == 'radio' and 'radio' or 'playlist_play',
          hint = st.error and 'error' or (tostring(st.channels) .. ' canales'), muted = st.error ~= nil,
          value = { view = 'source', id = st.id, name = st.name },
          actions = { { name = 'remove', icon = 'delete', label = tr('Quitar lista') } },
        })
      end
    end
    if n == 0 then
      table.insert(items, { title = tr('Sin listas propias: añade una URL M3U/M3U8'), icon = 'info',
                            align = 'center', selectable = false, muted = true })
    end
    show(tr('Mis listas'), items)
  end)
end

views.add_list = function()
  uosc.open({
    type = MENU, title = tr('Pega (ctrl+v) o escribe la URL de la lista M3U y pulsa Enter'),
    items = uosc.message_items(tr('La lista se descarga y queda en «Mis listas»'), 'playlist_add'),
    callback = { SCRIPT, EVENT }, search_style = 'palette', search_debounce = 200,
    on_search = 'callback', on_paste = 'callback', on_close = 'callback',
    footnote = tr('Enter añade · Retroceso: atrás'),
  })
end

local function add_list_prompt(query)
  local items
  if (query or '') == '' then
    items = uosc.message_items(tr('La lista se descarga y queda en «Mis listas»'), 'playlist_add')
  else
    items = { { title = tr('Añadir %s'):format(query), icon = 'add', value = { add_url = query }, actions = {} } }
  end
  uosc.update({
    type = MENU, title = tr('Pega (ctrl+v) o escribe la URL de la lista M3U y pulsa Enter'), items = items,
    callback = { SCRIPT, EVENT }, search_style = 'palette', search_debounce = 200,
    on_search = 'callback', on_paste = 'callback', on_close = 'callback', search_suggestion = query,
    footnote = tr('Enter añade · Retroceso: atrás'),
  })
end

local function remove_list(source_id)
  rpc.call('iptv.sources.remove', { id = source_id }, function(err)
    if err then osd(tr('Quitar lista: %s'):format(fail(err, 'iptv.sources.remove'))) return end
    osd(tr('Lista quitada'))
    if uosc.open_type() == MENU then reopen_current() end
  end)
end

views.world = function()
  if not require_mpvd('Mundo · TV') then return end
  show_loading('Mundo · TV')
  rpc.call('iptv.countries', { source = 'iptv_org', all = true }, function(err, rows)
    if err then show(tr('Mundo · TV'), uosc.message_items(fail(err, 'iptv.countries'), 'error')) return end
    local items = {}
    for _, c in ipairs(rows) do
      -- TODOS goes first (all channels); then the user's country (mpvd marks it `home`), set apart from the A-Z list
      table.insert(items, { title = ((c.flag or '') ~= '' and (c.flag .. ' ') or '') .. c.name, hint = tostring(c.count),
                            value = { view = 'country', id = c.code, name = c.name },
                            separator = (c.all or c.home) or nil })
    end
    if #items == 0 then items = uosc.message_items(tr('Sin canales (Actualizar listas)'), 'info') end
    show(tr('Mundo · TV'), items)
  end, 120)
end

views.country = function(args)
  local title = args.name or args.id
  remember_origin('country:' .. args.id, { name = title })
  show_loading(title)
  local todos = (args.id or '') == ''
  rpc.call('iptv.channels', { source = 'iptv_org', country = (not todos) and args.id or nil, compact = true,
                              merge = true, limit = todos and opts.world_all_limit or opts.world_limit },
    function(err, res)
      if err then show(title, uosc.message_items(fail(err, 'iptv.channels'), 'error')) return end
      show_channels(title, res.items, function()
        local items = grouped_items(res.items, 'category')
        if #res.items > 0 then
          table.insert(items, 1, search_row({ kind = 'country', id = args.id, name = args.name or args.id }))
        end
        return items
      end)
    end, 60)
end

views.radio = function()
  if not require_mpvd('Radio mundial') then return end
  show_loading('Radio mundial')
  rpc.call('radio.countries', nil, function(err, rows)
    if err then show(tr('Radio mundial'), uosc.message_items(fail(err, 'radio.countries'), 'error')) return end
    local items = { search_row({ kind = 'radio', name = 'Radio mundial' }),
                    { title = tr('Más votadas del mundo'), icon = 'trending_up', value = { view = 'radio_top' } } }
    for i, c in ipairs(rows) do
      if i > opts.radio_countries then break end
      table.insert(items, { title = ((c.flag or '') ~= '' and (c.flag .. ' ') or '') .. c.name, hint = tostring(c.count),
                            value = { view = 'radio_country', id = c.code, name = c.name }, separator = c.home or nil })
    end
    show(tr('Radio mundial'), items)
  end, 60)
end

local function radio_list(title, params, scope)
  show_loading(title)
  rpc.call('radio.stations', params, function(err, rows)
    if err then show(title, uosc.message_items(fail(err, 'radio.stations'), 'error')) return end
    local items = {}
    if #rows > 0 then table.insert(items, search_row(scope)) end
    for _, st in ipairs(rows) do
      local it = channel_item(st)
      it.hint = st.category or it.hint
      table.insert(items, it)
    end
    if #items == 0 then items = uosc.message_items(tr('Sin emisoras'), 'info') end
    show(title, items)
  end, 60)
end

views.radio_country = function(args)
  local title = args.name or args.id
  remember_origin('radio:' .. args.id, { name = title })
  radio_list(title, { country = args.id, limit = opts.radio_limit, compact = true },
             { kind = 'radio_country', id = args.id, name = title })
end

views.radio_top = function()
  remember_origin('radio:top', { name = 'Más votadas' })
  radio_list('Radio · más votadas', { top = 100, compact = true }, { kind = 'radio_top', name = 'Más votadas' })
end

local function simple_list(title, method, params, empty_text, scope)
  if not require_mpvd(title) then return end
  show_loading(title)
  rpc.call(method, params, function(err, rows)
    if err then show(title, uosc.message_items(fail(err, method), 'error')) return end
    show_channels(title, rows, function()
      local items = {}
      if #rows > 0 then table.insert(items, search_row(scope)) end
      for _, ch in ipairs(rows) do table.insert(items, channel_item(ch)) end
      if #items == 0 then items = uosc.message_items(empty_text, 'info') end
      return items
    end)
  end)
end

views.favorites = function()
  simple_list('Favoritos', 'iptv.favorites.list', { compact = true }, 'Sin favoritos: pulsa Tab sobre un canal y elige ★',
              { kind = 'favorites', name = 'Favoritos' })
end

views.recents = function()
  simple_list('Recientes', 'iptv.recents.list', { limit = 30, compact = true }, 'Todavía no has visto nada',
              { kind = 'recents', name = 'Recientes' })
end

views.refresh = function()
  if not require_mpvd('TV y radio') then return end
  show_loading('Actualizando listas…')
  rpc.call('iptv.refresh', { force = true }, function(err, states)
    if err then show(tr('TV y radio'), uosc.message_items(fail(err, 'iptv.refresh'), 'error')) return end
    local items = {}
    for _, st in ipairs(states) do
      table.insert(items, { title = st.name, hint = st.error and 'error' or (tostring(st.channels) .. ' canales'),
                            icon = st.error and 'error' or 'check_circle', selectable = false, muted = st.error ~= nil })
    end
    table.insert(items, { title = tr('Volver'), icon = 'arrow_back', value = { view = 'root' }, separator = false })
    show(tr('Listas actualizadas'), items)
  end, 300)
end

views.record = function()
  record_toggle()
  table.remove(state.stack)  -- not a real view
  uosc.close(MENU)
end

-- «Audio y subtítulos del canal»: the channel's tracks with readable names; Enter switches aid/sid.
local ROLE_HINTS = { vo = 'VO', ad = 'AD', sdh = 'para sordos' }

local function track_row(t)
  return {
    title = t.label, icon = t.selected and 'radio_button_checked' or 'radio_button_unchecked', active = t.selected or nil,
    hint = ROLE_HINTS[t.role], keep_open = true, actions = {},
    value = { track = { type = t.type, id = t.id, label = t.label } },
  }
end

views.tracks = function()
  local name = type(state.current) == 'table' and state.current.name or ''
  local title = name ~= '' and tr('Audio y subtítulos · %s'):format(name) or tr('Audio y subtítulos')
  if not channel_playing() then
    show(tr('Audio y subtítulos'), uosc.message_items(tr('Pon un canal de TV para elegir su audio y sus subtítulos'), 'info'))
    return
  end
  local view = state.view
  if not state.tracks then show_loading(title) end
  named_tracks(function(list)
    if state.view ~= view then return end
    local audio, subs = {}, {}
    local sub_on = false
    for _, t in ipairs(list) do
      if t.type == 'audio' then table.insert(audio, track_row(t)) end
      if t.type == 'sub' then
        table.insert(subs, track_row(t))
        if t.selected then sub_on = true end
      end
    end
    local items = {}
    table.insert(items, { title = tr('Audio'), icon = 'graphic_eq', selectable = false, muted = true })
    if #audio == 0 then
      table.insert(items, { title = tr('Sin audio'), selectable = false, muted = true })
    end
    for _, it in ipairs(audio) do table.insert(items, it) end
    items[#items].separator = true
    table.insert(items, { title = tr('Subtítulos'), icon = 'subtitles', selectable = false, muted = true })
    table.insert(items, { title = tr('Sin subtítulos'), icon = sub_on and 'radio_button_unchecked' or 'radio_button_checked',
                          active = (not sub_on) or nil, keep_open = true, actions = {},
                          value = { track = { type = 'sub', id = 'no', label = tr('Sin subtítulos') } } })
    for _, it in ipairs(subs) do table.insert(items, it) end
    if #subs == 0 then
      table.insert(items, { title = tr('Este canal no trae subtítulos'), icon = 'info', selectable = false, muted = true })
    end
    show(title, items, { footnote = tr('Pistas del propio canal (sin traducción en directo) · Enter elige · Retroceso: atrás') })
  end)
end

local function select_track(t)
  local prop = t.type == 'audio' and 'aid' or 'sid'
  if t.id == 'no' then mp.set_property(prop, 'no') else mp.set_property_native(prop, t.id) end
  osd((t.type == 'audio' and 'Audio: ' or 'Subtítulos: ') .. (t.label or tostring(t.id)))
  -- the selection flags of track-list change a moment later
  mp.add_timeout(0.15, function() if state.view == 'tracks' and uosc.open_type() == MENU then reopen_current() end end)
end

-- ---------------------------------------------------------------------------------------------
-- TV guide and scheduled recordings (mpvd: iptv.epg.*, iptv.schedule.*)

local DAYS = { 'domingo', 'lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado' }

local function day_title(ts)
  local d, today = os.date('*t', ts), os.date('*t')
  local tomorrow = os.date('*t', os.time() + 86400)
  local name = DAYS[d.wday] .. ' ' .. d.day
  if d.year == today.year and d.yday == today.yday then return 'Hoy, ' .. name end
  if d.year == tomorrow.year and d.yday == tomorrow.yday then return 'Mañana, ' .. name end
  return name:gsub('^%l', string.upper)
end

local function minutes(seconds)
  local m = math.floor((seconds + 30) / 60)
  if m < 60 then return m .. ' min' end
  return math.floor(m / 60) .. ' h' .. (m % 60 > 0 and string.format(' %02d', m % 60) or '')
end

-- H57 · qué se hace en la franja: grabarlo, verlo/oírlo, o las dos cosas. Se recuerda, como el formato de grabar.
local MODES = {
  { id = 'record', title = tr('Grabarlo'), hint = tr('queda el archivo'), icon = 'fiber_manual_record' },
  { id = 'play', title = tr('Reproducirlo'), hint = tr('se enciende y suena a esa hora'), icon = 'play_circle' },
  { id = 'both', title = tr('Grabar y reproducir'), hint = tr('se ve y además queda grabado'), icon = 'library_add' },
}
local function mode_label(id)
  for _, m in ipairs(MODES) do if m.id == id then return m.title end end
  return 'Grabarlo'
end

-- J5 · `media` es una lista guardada, una canción, una carpeta o una dirección de este equipo; el programador la
-- envuelve como canal de pega y hereda franja, despertador y apagado (ADR-094). Con `media` el modo es «ponerlo»:
-- grabar algo que ya está en el disco no tiene sentido, y mpvd lo fuerza igual por su lado.
local function schedule_params(channel_id, start, stop, title, programme, media, repite, dias)
  local p = { start = start, stop = stop, title = title, mode = P:get('sched_mode') or 'record' }
  -- `repeat` es palabra reservada en Lua, así que la clave va entre corchetes (H67)
  if repite and repite ~= '' then p['repeat'], p.days = repite, dias or {} end
  if media and media ~= '' then
    p.media, p.mode = media, (p.mode == 'record' and 'play' or p.mode)
  else
    p.channel = channel_id
  end
  if programme then
    p.programme = programme
    p.margin_before, p.margin_after = opts.epg_margin_before, opts.epg_margin_after
  end
  if opts.schedule_dir ~= '' then p.dir = mp.command_native({ 'expand-path', opts.schedule_dir }) end
  return p
end

local arm_schedule_warning   -- forward: se define más abajo, después de poder leer la lista de programadas

local function schedule_add(params, after)
  rpc.call('iptv.schedule.add', params, function(err, rec)
    if err then osd(tr('No se pudo programar: %s'):format(fail(err, 'iptv.schedule.add'))) return end
    -- H67 · dos reproducciones a la vez no caben (unos altavoces); grabar varios canales a la vez sí. Se avisa.
    if rec.warning and rec.warning ~= '' then osd('⚠ ' .. rec.warning, 6) end
    local verbo = (rec.mode == 'play' and '▶ Programado') or (rec.mode == 'both' and '⏺▶ Programado')
      or '⏺ Grabación programada'
    osd(verbo .. ': ' .. (rec.title or '') .. ' · ' .. (rec.label or ''))
    if arm_schedule_warning then arm_schedule_warning() end
    if after then after(rec) end
  end)
end

-- Guía de varios días: todos los que traiga la EPG de ese canal (0.1.20; antes, cuatro fijos). mpvd dice dónde acaba
-- (`until`). El día 0 va desde ahora; los demás, de medianoche a medianoche local (así el cambio de hora no
-- descuadra el día de 23 o 25 h).
local GUIDE_DAYS_MAX = 60   -- solo contra una guía con fechas absurdas, no un límite de verdad

local function midnight(offset)
  local d = os.date('*t')
  return os.time({ year = d.year, month = d.month, day = d.day + offset, hour = 0 })
end

local function guide_days(hasta)
  local n = 0
  while n < GUIDE_DAYS_MAX and midnight(n) < (tonumber(hasta) or 0) do n = n + 1 end
  return math.max(1, n)
end

local function day_choice_label(n)
  if n == 0 then return tr('Hoy') end
  if n == 1 then return tr('Mañana') end
  return '+' .. n .. ' · ' .. DAYS[os.date('*t', midnight(n)).wday] .. ' ' .. os.date('*t', midnight(n)).day
end

-- Una fila con el día que se mira; al elegirla se abre la lista de los días que trae la guía (`guide_day`).
local function day_selector(args, name, day, days)
  return { title = tr('Día: %s'):format(day_choice_label(day)), icon = 'date_range',
           hint = days == 1 and tr('solo hoy') or tr('%d días con guía'):format(days), id = 'guide-days',
           value = { view = 'guide_day', id = args.id, name = name, day = day, days = days } }
end

views.guide_day = function(args)
  local items = {}
  for n = 0, (tonumber(args.days) or 1) - 1 do
    items[#items + 1] = { title = day_choice_label(n), icon = 'calendar_today', active = n == (args.day or 0),
                          value = { view = 'guide', id = args.id, name = args.name, day = n } }
  end
  show(tr('Guía · %s'):format(args.name or ''), items, { footnote = tr('Elige el día · Retroceso: atrás') })
end

views.guide = function(args, tries)
  local title = tr('Guía · %s'):format(args.name or '')
  if not require_mpvd(title) then return end
  show_loading(title)
  local view = state.view
  tries = (tries or 0) + 1
  local day = math.max(0, math.min(GUIDE_DAYS_MAX - 1, tonumber(args.day) or 0))
  local params = { id = args.id, hours = opts.epg_hours }
  if day > 0 then
    params.start = midnight(day)
    params.hours = (midnight(day + 1) - params.start) / 3600
  end
  rpc.call('iptv.epg.channel', params, function(err, res)
    if state.view ~= view then return end
    if err then show(title, uosc.message_items(fail(err, 'iptv.epg.channel'), 'error')) return end
    local name = res.channel and res.channel.name or args.name or ''
    title = tr('Guía · %s'):format(name)
    local progs = res.programmes or {}
    local days = guide_days(res['until'])
    state.guide = { id = args.id, programmes = #progs, epg_id = res.epg_id or '', day = day, days = days }
    publish()
    if #progs == 0 then
      local text = (res.loading and 'Descargando la guía…')
        or (not res.has_guide and 'Esta lista no trae guía de programación')
        or (not res.epg_id and 'La guía no incluye este canal')
        or (day > 0 and 'Sin programas ese día') or 'Sin programas en las próximas horas'
      local vacio = {}
      if res.epg_id and not res.loading then vacio[#vacio + 1] = day_selector(args, name, day, days) end
      vacio[#vacio + 1] = { title = text, icon = res.loading and 'spinner' or 'info', selectable = false, muted = true,
                            align = 'center' }
      vacio[#vacio + 1] = { title = tr('Ver el canal'), icon = 'live_tv', value = { play = args.id } }
      show(title, vacio)
      -- first download of the guide: look again in a moment, but not for ever (the server may be down)
      if res.loading and tries < 20 then
        mp.add_timeout(2, function()
          if state.view == view then views.guide(args, tries) end
        end)
      end
      return
    end
    local items, last_day, now = { day_selector(args, name, day, days) }, nil, os.time()
    for i, p in ipairs(progs) do
      local d = os.date('%Y%m%d', p.start)
      if d ~= last_day and (i > 1 or day > 0) then
        table.insert(items, { title = day_title(p.start), icon = 'calendar_today', selectable = false, muted = true })
      end
      last_day = d
      local hint
      if p.now then
        hint = tr('ahora · quedan %s'):format(minutes(p.stop - now))
      elseif i == 2 and progs[1].now then
        hint = tr('después')
      else
        hint = minutes(p.stop - p.start)
      end
      if p.scheduled then hint = '⏺ ' .. hint end
      local rec = { rec_prog = { channel = args.id, start = p.start, stop = p.stop, title = p.title } }
      local sub = {}
      if p.desc and p.desc ~= '' then
        table.insert(sub, { title = cut(p.desc, 160), selectable = false, muted = true, icon = 'notes' })
      end
      if p.stop <= now then
        -- terminado: no se ofrece grabarlo (mpvd tampoco lo programaría), pero se dice por qué no hay botón
        table.insert(sub, { title = tr('Grabar'), hint = tr('ya ha terminado'), icon = 'fiber_manual_record',
                            selectable = false, muted = true })
      elseif p.scheduled then
        table.insert(sub, { title = tr('Ya está programada'), icon = 'check', selectable = false, muted = true })
        table.insert(sub, { title = tr('Grabaciones programadas'), icon = 'schedule', value = { view = 'schedule' } })
      elseif p.now then
        -- empezado: se graba desde ahora hasta su fin, y se dice que el principio no estará
        table.insert(sub, { title = tr('Grabar lo que queda'), icon = 'fiber_manual_record', value = rec,
                            hint = tr('desde ahora hasta las %s · falta el principio'):format(hhmm(p.stop)) })
      else
        -- no ha empezado: se programa entero, con el inicio y el fin de la guía
        table.insert(sub, { title = tr('Grabar'), icon = 'fiber_manual_record', value = rec,
                            hint = hhmm(p.start) .. '–' .. hhmm(p.stop) })
        -- H18 · abrir el formulario con las horas de la emisión ya puestas (y la casilla «todos los días»),
        -- en vez de programar a ciegas con los márgenes de siempre
        table.insert(sub, { title = tr('Programar esta emisión…'), icon = 'schedule',
                            hint = tr('cambiar horas o repetir') .. ' · ' .. hhmm(p.start) .. '–' .. hhmm(p.stop),
                            value = { view = 'sched_time', id = args.id, name = name, title = p.title,
                                      start = p.start, stop = p.stop, form = true } })
      end
      if p.stop > now then
        table.insert(sub, { title = tr('Grabar siempre este programa'), icon = 'event_repeat',
                            hint = tr('cada vez que lo emitan en este canal'),
                            value = { series_prog = { channel = args.id, title = p.title } } })
      end
      table.insert(sub, { title = p.now and 'Ver ahora' or 'Ver el canal ahora', icon = 'live_tv',
                          value = { play = args.id } })
      -- `id` propio: dos programas con el mismo título (una reposición, «Cine») chocarían (ver ADR-079)
      table.insert(items, { title = os.date('%H:%M', p.start) .. '  ' .. p.title, hint = hint, items = sub,
                            id = 'prog:' .. tostring(p.start),
                            bold = p.now or nil, icon = p.now and 'play_arrow' or nil })
    end
    show(title, items, { footnote = tr('Enter abre el programa (grabar, ver) · la calidad es la que emite el canal · Retroceso: atrás') })
  end, 30)
end

local STATUS_ICONS = { scheduled = 'schedule', recording = 'fiber_manual_record', done = 'check_circle',
                       failed = 'error', missed = 'event_busy', cancelled = 'block' }

-- H40/F1 · lo que se aplica a las grabaciones nuevas: despertar el equipo antes y qué hacer al terminar. Lo guarda
-- mpvd (sobrevive a cerrar el reproductor, que es justo cuando hace falta), y si el equipo no puede poner el
-- despertador se dice qué falta en vez de ofrecer algo que no va a pasar.
local AFTER_LABEL = { nothing = 'nada', suspend = 'suspender el equipo', shutdown = 'apagar el equipo' }
local AFTER_NEXT = { nothing = 'suspend', suspend = 'shutdown', shutdown = 'nothing' }

local function power_rows(d, out)
  local p = (d and d.power) or {}
  local wake_hint
  if d and d.wake then wake_hint = 'sí' else wake_hint = 'no' end
  if p.can_wake == false then wake_hint = wake_hint .. ' · ' .. (p.reason or 'este equipo no puede') end
  out[#out + 1] = { title = tr('Despertar el equipo 5 min antes'), hint = wake_hint, icon = 'alarm',
                    active = (d and d.wake) or false, value = { sched_pref = 'wake' } }
  local after = (d and d.after) or 'nothing'
  local hint = AFTER_LABEL[after] or after
  if after == 'suspend' and p.can_suspend == false then hint = hint .. ' · este equipo no deja suspender' end
  if after == 'shutdown' and p.can_shutdown == false then hint = hint .. ' · este equipo no deja apagar' end
  out[#out + 1] = { title = tr('Al terminar la grabación'), hint = hint, icon = 'bedtime',
                    active = after ~= 'nothing', value = { sched_pref = 'after' } }
  -- grabar cuesta pocos puntos de CPU (se copia el flujo, no se recodifica): el límite real es el disco. Al llegar
  -- al tope, la siguiente espera hueco y, si no lo hay antes de su fin, queda perdida con el motivo.
  out[#out + 1] = { title = tr('Grabaciones a la vez'), hint = tostring((d and d.max_recordings) or 2)
                      .. ' · ' .. tr('al llegar, la siguiente espera hueco'),
                    icon = 'splitscreen', value = { sched_pref = 'max' } }
  if p.install_hint and p.install_hint ~= '' and d and d.wake then
    out[#out + 1] = { title = tr('Para el despertador hace falta una orden con sudo, una sola vez'),
                      hint = tr('está en NEEDS_HUMAN.md'), icon = 'info', selectable = false, muted = true }
  end
end

-- Acciones de una franja programada (cancelar, saltarse hoy, dejar de repetir, quitar). Las usan la lista y la
-- vista semanal, para que las dos ofrezcan lo mismo.
local function sched_actions(r)
  local sub = {}
  if r.message and r.message ~= '' then
    table.insert(sub, { title = cut(r.message, 120), icon = 'info', selectable = false, muted = true })
  end
  if r.status == 'scheduled' then
    -- H67 · en una serie hay que poder decir «hoy no» sin acabar con la repetición, y también «ya no más»
    if (r.repeat_label or '') ~= '' then
      table.insert(sub, { title = tr('Saltarse solo esta vez'), hint = r.repeat_label,
                          icon = 'skip_next', value = { sched_cancel = r.id } })
      table.insert(sub, { title = tr('Dejar de repetir'), hint = tr('se queda solo esta franja'),
                          icon = 'event_busy', value = { sched_norepeat = r.id } })
      table.insert(sub, { title = tr('Quitar la serie entera'), icon = 'delete_forever',
                          value = { sched_remove = r.id } })
    else
      table.insert(sub, { title = tr('Cancelar grabación'), icon = 'block', value = { sched_cancel = r.id } })
    end
  elseif r.status == 'recording' then
    table.insert(sub, { title = tr('Detener grabación'), icon = 'stop_circle', value = { sched_cancel = r.id } })
  else
    if r.file and r.file ~= '' then
      table.insert(sub, { title = tr('Reproducir'), icon = 'play_arrow', value = { open_file = r.file } })
      table.insert(sub, { title = tr('Buscar anuncios…'), icon = 'content_cut',
                          hint = tr('negros y silencios · no cambia el archivo'), value = { adcut = r.file } })
    end
    table.insert(sub, { title = tr('Quitar de la lista'), hint = tr('el archivo se queda'), icon = 'delete',
                        value = { sched_remove = r.id } })
  end
  return sub
end

-- H18 · vista semanal: un día por fila y, dentro, sus emisiones en orden. uosc no tiene rejilla de dos
-- dimensiones, así que las horas viven dentro del día (inicio–fin) en vez de en columnas. Desactivada por defecto.
local function sched_grid_items(list)
  local now = os.time()
  local days, index = {}, {}
  for i = 0, 6 do
    local t = now + i * 86400
    local key = os.date('%Y-%m-%d', t)
    local d = { key = key, title = day_title(t), blocks = {} }
    days[#days + 1] = d
    index[key] = d
  end
  for _, r in ipairs(list or {}) do
    local d = index[os.date('%Y-%m-%d', tonumber(r.start) or now)]
    if d then d.blocks[#d.blocks + 1] = r end
  end
  local items = { { title = tr('Programar una franja…'), hint = tr('canal, inicio y fin'), icon = 'add',
                    value = { view = 'sched_new' }, separator = true } }
  for _, d in ipairs(days) do
    table.sort(d.blocks, function(a, b) return (tonumber(a.start) or 0) < (tonumber(b.start) or 0) end)
    local subs = {}
    for _, r in ipairs(d.blocks) do
      local ch = r.channel and r.channel.name or ''
      local what = (r.title and r.title ~= ch) and (ch .. ' · ' .. r.title) or ch
      subs[#subs + 1] = { title = string.format('%s–%s  %s', hhmm(r.start), hhmm(r.stop), what),
                          hint = r.status_label or r.status, icon = STATUS_ICONS[r.status] or 'event',
                          items = sched_actions(r) }
    end
    items[#items + 1] = { title = d.title, icon = 'calendar_today',
                          hint = #subs > 0 and tr('%d emisiones'):format(#subs) or tr('nada programado'),
                          selectable = #subs > 0, muted = #subs == 0, items = subs }
  end
  return items
end

-- Anuncios de una grabación (mpvd/iptv/adcut.py): detecta con ffmpeg (negro + silencio + cambio de escena), escribe la
-- lista de cortes y un EDL junto al vídeo, y ofrece verla sin anuncios o guardar una copia (-c copy). En directo no.
views.adcut = function(args)
  local rep = args.report or {}
  local title = tr('Anuncios')
  local items = {
    { title = rep.summary or '', icon = 'content_cut', selectable = false, muted = true },
  }
  if #(rep.blocks or {}) > 0 then
    table.insert(items, { title = tr('Ver sin anuncios'), icon = 'play_arrow', bold = true,
                          hint = tr('reproduce solo el programa'), value = { open_file = rep.edl } })
    table.insert(items, { title = tr('Guardar copia sin anuncios'), icon = 'save',
                          hint = tr('sin recodificar · pierde la precisión al fotograma'),
                          value = { adcut_save = rep.file, keep = rep.keep } })
  else
    table.insert(items, { title = tr('No se han encontrado tandas de anuncios'), icon = 'info', selectable = false,
                          muted = true })
  end
  show(title, items, { footnote = tr('Es una estimación: revísala antes de guardar la copia · Retroceso: atrás') })
end

-- «Grabar siempre este programa»: las reglas por título y canal. Quitar una no borra nada de lo ya programado.
views.series = function()
  local title = tr('Series')
  if not require_mpvd(title) then return end
  show_loading(title)
  local view = state.view
  rpc.call('iptv.series.list', nil, function(err, res)
    if state.view ~= view then return end
    if err then show(title, uosc.message_items(fail(err, 'iptv.series.list'), 'error')) return end
    local items = {}
    for _, r in ipairs(res.items or {}) do
      table.insert(items, { title = r.title, hint = r.channel_name .. ' · ' .. (r.repeat_label or ''), icon = 'event_repeat',
                            id = 'series:' .. r.id,
                            items = { { title = tr('Quitar la regla'), hint = tr('lo programado y lo grabado se queda'),
                                        icon = 'delete', value = { series_remove = r.id } } } })
    end
    if #items == 0 then
      items[1] = { title = tr('No hay series: elige «Grabar siempre este programa» en la guía de un canal'),
                   icon = 'info', selectable = false, muted = true }
    end
    show(title, items, { footnote = tr('Cada emisión que traiga la guía se programa sola · Retroceso: atrás') })
  end, 20)
end

views.schedule = function(args)
  local title = tr('Grabaciones programadas')
  if not require_mpvd(title) then return end
  -- Un refresco (una grabación que empieza o termina mientras se mira la lista) no debe dejarla en «Cargando…»:
  -- parpadea, y además encoger a dos filas un menú que uosc tiene abierto le hace perder el alto de sus submenús
  -- (`Menu:set_scroll_to` acaba con `scroll_height` nil y uosc revienta). Se refresca con la lista puesta.
  if not (args and args.refresh) then show_loading(title) end
  local view = state.view
  rpc.call('iptv.schedule.defaults', nil, function(derr, defaults)
    if not derr and type(defaults) == 'table' then state.sched_defaults = defaults end
  end, 10)
  rpc.call('iptv.schedule.list', nil, function(err, res)
    if state.view ~= view then return end
    if err then show(title, uosc.message_items(fail(err, 'iptv.schedule.list'), 'error')) return end
    -- H57 · lo mismo sirve para grabar y para que SUENE: el modo es una fila y se recuerda
    local modo = P:get('sched_mode') or 'record'
    local items = {
      { title = tr('Programar una franja…'), hint = tr('canal, inicio y fin'), icon = 'add', value = { view = 'sched_new' } },
      { title = tr('Qué hacer en esa franja'), icon = 'tune', hint = mode_label(modo), value = { view = 'sched_mode' } },
      { title = tr('Series'), icon = 'event_repeat', hint = tr('grabar siempre estos programas'),
        value = { view = 'series' } },
    }
    local list = res.items or {}
    if opts.sched_grid then
      show(tr('Semana de grabaciones'), sched_grid_items(list),
           { footnote = tr('Vista semanal · Enter abre el día · Retroceso: atrás') })
      if arm_schedule_warning then arm_schedule_warning() end
      return
    end
    for i, r in ipairs(list) do
      local sub = sched_actions(r)
      local ch = r.channel and r.channel.name or ''
      local what = (r.title and r.title ~= ch) and (ch .. ' · ' .. r.title) or ch
      table.insert(items, {
        title = what,
        hint = ((r.repeat_label or '') ~= '' and (r.repeat_label .. ' · ') or '')
               .. (r.label or '') .. ' · ' .. (r.status_label or r.status),
        icon = STATUS_ICONS[r.status],
        items = sub, id = 'sched:' .. tostring(r.id),
        separator = (i == #list) or nil, muted = (r.status == 'cancelled' or r.status == 'missed') or nil,
        bold = r.status == 'recording' or nil,
      })
    end
    if #list == 0 then
      table.insert(items, { title = tr('No hay grabaciones: prográmalas desde la guía de un canal (Tab › Guía)'),
                            icon = 'info', selectable = false, muted = true })
    end
    power_rows(state.sched_defaults, items)
    table.insert(items, { title = tr('Carpeta: %s'):format(opts.schedule_dir ~= '' and opts.schedule_dir
                                                          or res.dir or ''),
                          icon = 'folder', selectable = false, muted = true })
    show(title, items, { footnote = tr('Se graba aunque veas otro contenido o cierres el reproductor (con el equipo encendido)') })
    -- al mirar la lista se rearma el aviso de la próxima: si se acaba de programar algo, ya queda contado
    if arm_schedule_warning then arm_schedule_warning() end
  end)
end

-- «Programar grabación…»: pick the channel (the one playing, favourites, recents; any other: Tab › Programar
-- grabación… in its list), then type the times.
views.sched_mode = function()
  local cur = P:get('sched_mode') or 'record'
  local items = {}
  for _, m in ipairs(MODES) do
    items[#items + 1] = { title = m.title, hint = m.hint, icon = m.id == cur and 'radio_button_checked'
                          or 'radio_button_unchecked', active = m.id == cur, value = { sched_mode = m.id } }
  end
  items[#items + 1] = { title = tr('Ponerlo enciende el reproductor a esa hora, aunque esté cerrado'), icon = 'info',
                        muted = true, selectable = false, separator = true,
                        hint = tr('con el despertador, también si el equipo está suspendido') }
  show(tr('Qué hacer en esa franja'), items)
end

views.sched_new = function()
  local title = tr('Programar grabación')
  if not require_mpvd(title) then return end
  state.sched_marks = {}        -- H66 · cada vez que se empieza, la selección de archivos está vacía
  show_loading(title)
  local view = state.view
  local items, seen, pending = {}, {}, 2
  local function add(ch, hint)
    -- H43/B3 · la radio también: mpvd la graba en .mka sin problema, era este `kind ~= 'radio'` el que la excluía
    if ch and ch.id and not seen[ch.id] then
      seen[ch.id] = true
      table.insert(items, { title = ch.name, hint = hint, icon = ch.kind == 'radio' and 'radio' or 'live_tv',
                            value = { view = 'sched_time', id = ch.id, name = ch.name } })
    end
  end
  if state.current and state.current ~= '' then add(state.current, 'viendo ahora') end
  -- J5 · no todo lo que se programa es un canal: una lista guardada o lo que está puesto ahora mismo también
  table.insert(items, { title = tr('Una lista guardada…'), hint = tr('música'), icon = 'queue_music',
                        value = { view = 'sched_lists' } })
  table.insert(items, { title = tr('Un archivo o una carpeta del equipo…'), hint = tr('vídeo o sonido'),
                        icon = 'folder_open', value = { view = 'sched_places' } })
  local ahora = mp.get_property('path') or ''
  if ahora ~= '' and not (state.current and state.current.url == ahora) then
    table.insert(items, { title = tr('Lo que está puesto ahora'), hint = mp.get_property('media-title') or ahora,
                          icon = 'play_circle', separator = true,
                          value = { view = 'sched_time', media = ahora,
                                    name = mp.get_property('media-title') or ahora } })
  end
  local favs, recents = {}, {}
  local function done()
    pending = pending - 1
    if pending > 0 or state.view ~= view then return end
    for _, ch in ipairs(favs) do add(ch, '★') end
    for _, ch in ipairs(recents) do add(ch, 'reciente') end
    if #items == 0 then
      items = uosc.message_items(tr('Elige el canal en su lista: Tab › Programar grabación…'), 'info')
    end
    show(title, items, { footnote = tr('Otro canal: en su lista, Tab › Programar grabación…') })
  end
  rpc.call('iptv.favorites.list', { compact = true }, function(err, rows) if not err then favs = rows end done() end)
  rpc.call('iptv.recents.list', { limit = 15, compact = true }, function(err, rows)
    if not err then recents = rows end
    done()
  end)
end

-- qué se va a hacer en la franja, en infinitivo, para el título y la fila: con algo del disco solo cabe ponerlo
local function sched_verb(args)
  local mode = P:get('sched_mode') or 'record'
  if args and args.media and args.media ~= '' and mode == 'record' then mode = 'play' end
  if mode == 'play' then return 'Poner' end
  if mode == 'both' then return 'Ver y grabar' end
  return 'Grabar'
end

views.sched_lists = function()
  local title = tr('Programar una lista')
  if not require_mpvd(title) then return end
  show_loading(title)
  local view = state.view
  rpc.call('music.playlists.list', nil, function(err, rows)
    if state.view ~= view then return end
    if err then show(title, uosc.message_items(fail(err, 'music.playlists.list'), 'error')) return end
    local items = {}
    for _, l in ipairs(rows or {}) do
      items[#items + 1] = { title = l.name, icon = 'queue_music',
                            hint = (l.count or 0) .. (l.count == 1 and ' canción' or ' canciones'),
                            value = { view = 'sched_time', media = l.file, name = l.name } }
    end
    if #items == 0 then
      items = uosc.message_items(tr('No hay listas guardadas todavía: se crean en Música › Listas'), 'info')
    end
    show(title, items, { footnote = tr('La lista se repite hasta que acabe la franja · Retroceso: atrás') })
  end)
end

-- H66 · programar lo que haya en el equipo: un archivo, varios o una carpeta entera. Hasta ahora solo se podía
-- programar un canal, una lista de Música o lo que estuviera puesto en ese momento, así que para poner una
-- película a una hora había que acordarse de dejarla abierta. Se explora con los mismos `files.*` que la
-- biblioteca (H64), así que un pincho USB aparece solo.
local SCHED_PLACE_ICON = { user = 'folder_special', library = 'video_library', drive = 'usb', home = 'home' }
local SCHED_KIND_ICON = { dir = 'folder', video = 'movie', audio = 'music_note', playlist = 'queue_music' }
local SCHED_ACTIONS = { { name = 'mark', icon = 'playlist_add', label = tr('Añadir a la selección') } }
local browse_seq = 0

local function size_hint(n)
  n = tonumber(n) or 0
  if n >= 1024 * 1024 * 1024 then return string.format('%.1f GB', n / 1073741824) end
  if n >= 1024 * 1024 then return string.format('%.0f MB', n / 1048576) end
  return string.format('%.0f kB', math.max(1, n / 1024))
end

local function count_hint(n)
  n = tonumber(n) or 0
  if n < 0 then return tr('no se puede leer') end
  if n == 0 then return tr('vacía') end
  return n .. ' ' .. (n == 1 and tr('elemento') or tr('elementos'))
end

local function marked(path)
  for i, p in ipairs(state.sched_marks) do if p == path then return i end end
  return nil
end

local function toggle_mark(path)
  local i = marked(path)
  if i then table.remove(state.sched_marks, i) else table.insert(state.sched_marks, path) end
end

views.sched_places = function()
  local title = tr('Programar algo del equipo')
  if not require_mpvd(title) then return end
  show_loading(title)
  local view = state.view
  rpc.call('files.places', nil, function(err, res)
    if state.view ~= view then return end
    if err then show(title, uosc.message_items(fail(err, 'files.places'), 'error')) return end
    local items = {}
    for _, pl in ipairs((res or {}).places or {}) do
      items[#items + 1] = { title = pl.title, hint = pl.path, icon = SCHED_PLACE_ICON[pl.kind] or 'folder',
                            value = { view = 'sched_browse', path = pl.path } }
    end
    if #items == 0 then items = uosc.message_items(tr('No encuentro ninguna carpeta por donde empezar'), 'info') end
    show(title, items, { footnote = tr('Enter entra en la carpeta · Retroceso: atrás') })
  end, 15)
end

views.sched_browse = function(args)
  local path = args.path or ''
  if not require_mpvd(tr('Programar algo del equipo')) then return end
  browse_seq = browse_seq + 1
  local mine, view = browse_seq, state.view
  show_loading(path)
  rpc.call('files.browse', { path = path }, function(err, res)
    if mine ~= browse_seq or state.view ~= view then return end
    if err then show(path, uosc.message_items(fail(err, 'files.browse'), 'error')) return end
    local items = {}
    if #state.sched_marks > 0 then
      items[#items + 1] = { title = tr('Programar los %s seleccionados'):format(#state.sched_marks),
                            icon = 'playlist_play', bold = true, value = { sched_marked = true } }
    end
    if (res.parent or '') ~= '' then
      items[#items + 1] = { title = tr('Subir'), icon = 'arrow_upward', value = { view = 'sched_browse', path = res.parent } }
    end
    items[#items + 1] = { title = tr('Programar toda esta carpeta'), icon = 'playlist_play', separator = true,
                          hint = tr('en orden'), value = { view = 'sched_time', media = res.path, name = res.name } }
    for _, e in ipairs(res.entries or {}) do
      if e.dir then
        items[#items + 1] = { title = e.name, icon = 'folder', hint = count_hint(e.items),
                              value = { view = 'sched_browse', path = e.path } }
      else
        items[#items + 1] = { title = (marked(e.path) and '✓ ' or '') .. e.name,
                              icon = SCHED_KIND_ICON[e.kind] or 'insert_drive_file', hint = size_hint(e.size),
                              active = marked(e.path) ~= nil, actions = SCHED_ACTIONS,
                              value = { sched_file = e.path, name = e.name } }
      end
    end
    show(res.name ~= '' and res.name or res.path, items,
         { footnote = tr('Enter programa ese archivo · Tab lo añade a la selección · Retroceso: atrás') })
  end, 20)
end

-- H67 · la ayuda de la paleta de horas, que ahora enseña también la repetición
local function AYUDA_HORA()
  return tr('Hora de inicio y de fin (o minutos). Delante: «cada día», «de lunes a viernes», «los martes»')
end

local function sched_time_title(args)
  -- H67 · el título es donde se mira, así que ahí se dice también que la repetición va delante
  return sched_verb(args) .. ' «' .. (args.name or '') .. '»: '
    .. tr('inicio y fin o minutos (21:30 22:15 · 21:30 90), con «cada día» o «l-v» delante')
end

local function sched_time_menu(args, items, query)
  return {
    type = MENU, title = sched_time_title(args),
    items = items, callback = { SCRIPT, EVENT }, search_style = 'palette', search_debounce = 250,
    on_search = 'callback', on_close = 'callback', search_suggestion = query,
    footnote = tr('También «mañana 9:00 1h30» · Enter programa · Retroceso: atrás'),
  }
end

-- H18 · duraciones a un toque, para no tener que escribir «21:30 90». Se calculan sobre la hora de referencia: la
-- del programa si se viene de la guía y aún no ha empezado, o ahora mismo. «Hasta el final del programa» solo
-- aparece cuando la guía dice cuándo acaba; el campo de texto sigue estando para los casos raros.
local function sched_duration_rows(args)
  local now = os.time()
  local ref = (args.start and args.start > now + 30) and args.start or now
  local out = {}
  local function fixed(title, start, stop, hint, extra)
    local value = { channel = args.id, media = args.media, start = start, stop = stop,
                    title = args.title or args.name, daily = args.daily }
    if extra then for k, v in pairs(extra) do value[k] = v end end
    out[#out + 1] = { title = title, hint = hint or string.format('%s–%s', hhmm(start), hhmm(stop)),
                      icon = 'timer', value = { sched_fixed = value } }
  end
  -- la guía ya dice las horas: confirmarlas sin tocar nada es una sola pulsación
  if args.form and args.start and args.stop and args.stop > args.start then
    out[#out + 1] = { title = tr('Programar «%s» %s–%s'):format(args.title or args.name or '',
                                                               hhmm(args.start), hhmm(args.stop)),
                      hint = tr('las horas de la guía'), icon = 'event_available', bold = true,
                      value = { sched_fixed = { channel = args.id, media = args.media, start = args.start,
                                                stop = args.stop, title = args.title or args.name,
                                                daily = args.daily, programme = true } } }
  end
  fixed(tr('Desde ahora'), now, (args.stop and args.stop > now + 60) and args.stop or now + 3600)
  fixed(tr('1 hora'), ref, ref + 3600)
  fixed(tr('2 horas'), ref, ref + 7200)
  if args.stop and args.stop > ref + 60 and ref > now then
    fixed(tr('Hasta el final del programa'), ref, args.stop)
  end
  if args.form then
    out[#out + 1] = { title = tr('Todos los días'), icon = 'event_repeat', active = args.daily == true,
                      hint = args.daily and tr('sí') or tr('no'), keep_open = true,
                      value = { sched_daily = true } }
  end
  return out
end

-- Debajo de lo que se va a hacer: las horas resultantes, antes de confirmar.
local function sched_preview_row(start, stop)
  return { title = tr('Empieza a las %s y termina a las %s'):format(hhmm(start), hhmm(stop)),
           icon = 'info', selectable = false, muted = true }
end

local function sched_time_items(args, query, res, err)
  local items = {}
  if query ~= '' then
    if err then
      items = uosc.message_items(fail(err, 'iptv.schedule.parse'), 'error')
    elseif res and res.error then
      items = uosc.message_items(res.error, 'help')
    elseif res then
      items[#items + 1] = { title = sched_verb(args) .. ' «' .. (args.name or '') .. '» ' .. res.label,
                            icon = (args.media and args.media ~= '') and 'play_circle' or 'fiber_manual_record',
                            hint = (res['repeat'] or '') ~= '' and tr('se repite hasta que lo quites') or nil,
                            value = { sched_add = { channel = args.id, media = args.media, start = res.start,
                                                    stop = res.stop, title = args.name, repite = res['repeat'],
                                                    dias = res.days, daily = args.daily } } }
      items[#items + 1] = sched_preview_row(res.start, res.stop)
    end
  end
  for _, row in ipairs(sched_duration_rows(args)) do items[#items + 1] = row end
  items[#items + 1] = { title = AYUDA_HORA(), icon = 'schedule', selectable = false, muted = true }
  return items
end

views.sched_time = function(args)
  args.query = args.query or ''
  local items = sched_time_items(args, '')
  publish_menu(sched_time_title(args), items)
  uosc.open(sched_time_menu(args, items))
end

local sched_seq = 0
local function sched_time_prompt(args, query)
  args.query = query or ''
  sched_seq = sched_seq + 1
  local seq = sched_seq
  if (query or '') == '' then
    local items = sched_time_items(args, '')
    publish_menu(sched_time_title(args), items)
    uosc.update(sched_time_menu(args, items, query))
    return
  end
  rpc.call('iptv.schedule.parse', { text = query }, function(err, res)
    if seq ~= sched_seq then return end
    local items = sched_time_items(args, query, res, err)
    publish_menu(sched_time_title(args), items)
    uosc.update(sched_time_menu(args, items, query))
  end)
end

local function sched_cancel(id, remove)
  local method = remove and 'iptv.schedule.remove' or 'iptv.schedule.cancel'
  rpc.call(method, { id = id }, function(err)
    if err then osd(tr('Grabaciones: %s'):format(fail(err, method))) return end
    osd(remove and 'Quitada de la lista' or 'Grabación cancelada')
    if arm_schedule_warning then arm_schedule_warning() end
    if uosc.open_type() == MENU then reopen_current() end
  end, 40)
end

-- H18 · aviso 2 minutos antes (opts.sched_warn_seconds) de que empiece una programación. Un solo temporizador:
-- se rearma con la próxima que haya, y al disparar se cuenta en pantalla y se publica para quien lo quiera probar.
local warn_timer = nil
arm_schedule_warning = function()
  if warn_timer then warn_timer:kill(); warn_timer = nil end
  if (tonumber(opts.sched_warn_seconds) or 0) <= 0 or not rpc.connected() then return end
  rpc.call('iptv.schedule.list', nil, function(err, res)
    if err or type(res) ~= 'table' then return end
    local now, begin, row = os.time(), nil, nil
    for _, r in ipairs(res.items or {}) do
      local b = tonumber(r.begin or r.start)
      if r.status == 'scheduled' and b and b > now and (not begin or b < begin) then begin, row = b, r end
    end
    state.sched_warn = nil
    if not row then publish() return end
    local wait = begin - now - (tonumber(opts.sched_warn_seconds) or 0)
    if wait <= 0 then
      -- ya dentro del plazo: se avisa ahora, salvo que falten segundos (una prueba corta no necesita aviso)
      if begin - now < 30 then publish() return end
      wait = 0
    end
    warn_timer = mp.add_timeout(wait, function()
      warn_timer = nil
      local name = row.channel and row.channel.name or ''
      local what = (row.title and row.title ~= name) and (row.title .. ' (' .. name .. ')') or name
      local mins = math.max(1, math.floor((begin - os.time()) / 60 + 0.5))
      local text = tr('⏺ Empieza en %d min: %s'):format(mins, what)
      state.sched_warn = { id = row.id, text = text, start = begin }
      publish()
      mp.osd_message(text, 8)
    end)
    publish()
  end, 20)
end

mp.register_script_message('mu-iptv-sched-stop', function(id)
  if id and id ~= '' then sched_cancel(id, false) end
end)

-- mpvd tells every player when a scheduled recording starts and ends (mpvd/iptv/schedule.py).
mp.register_script_message('mu-event', function(payload)
  local ev = utils.parse_json(payload or '')
  if type(ev) ~= 'table' then return end
  if ev.event == 'schedule' and type(ev.item) == 'table' then
    local r = ev.item
    local name = r.channel and r.channel.name or ''
    local what = (r.title and r.title ~= name) and ('«' .. r.title .. '» (' .. name .. ')') or name
    local text
    if r.status == 'recording' then text = '⏺ Empieza la grabación programada: ' .. what
    elseif r.status == 'done' then text = '✔ Grabación terminada: ' .. what
    elseif r.status == 'failed' then
      text = '✕ Falló la grabación de ' .. what .. ((r.message or '') ~= '' and (': ' .. r.message) or '')
    elseif r.status == 'missed' then text = 'Grabación perdida: ' .. what
    end
    state.schedule_event = { id = r.id, status = r.status, text = text or '', file = r.file or '',
                             channel = r.channel, title = r.title, start = r.start, stop = r.stop,
                             begin = r.begin, ['end'] = r['end'] }
    publish()
    if arm_schedule_warning then arm_schedule_warning() end
    if text then mp.osd_message(text, math.max(opts.osd_seconds, 5)) end
    if state.view == 'schedule' and uosc.open_type() == MENU then
      open_view({ name = 'schedule', args = { refresh = true } }, false)
    end
  elseif ev.event == 'epg' then
    -- a guide was just (re)loaded: forget the «nothing on» answers so the next list asks again
    for id, e in pairs(epg_cache) do if not e.title then epg_cache[id] = nil end end
  end
end)

-- Search palette (its own type so the search event is unambiguous)
local search_seq = 0

-- `scope` (optional): «Buscar en esta lista» of one list ({kind, id, name}, see search_row).
local function search_menu(items, query, scope)
  return {
    type = SEARCH_MENU, title = scope and ('Buscar en «' .. (scope.name or '') .. '»') or 'Buscar canal o emisora',
    items = items, callback = { SCRIPT, EVENT },
    search_style = 'palette', search_debounce = 300, on_search = 'callback', on_close = 'callback',
    item_actions = ACTIONS, search_suggestion = query,
    footnote = scope and 'Solo los canales de esta lista · Tab acciones · Retroceso vuelve a la lista'
      or 'Busca en España, iptv-org y Radio Browser · Tab acciones',
  }
end

views.search = function()
  if not rpc.connected() then require_mpvd('Buscar') return end
  state.search_scope = ''
  publish()
  uosc.open(search_menu(uosc.message_items(tr('Escribe para buscar (sin acentos vale)'), 'search')))
end

views.scoped_search = function(args)
  local scope = args.scope or {}
  if not rpc.connected() then require_mpvd('Buscar') return end
  state.search_scope = (scope.kind or '') .. (scope.id and (':' .. scope.id) or '')
  state.search_results = 0
  publish()
  uosc.open(search_menu(uosc.message_items(tr('Escribe para buscar en esta lista (sin acentos vale)'), 'search'), nil,
                        scope))
end

-- iptv.search parameters of each kind of list (mpvd/iptv/service.py: filters of the catalogue or a scope).
local function scope_params(scope)
  local k = scope.kind
  if k == 'source' then return { source = scope.id, merge = true } end
  if k == 'country' then return { source = 'iptv_org', country = (scope.id ~= '' and scope.id) or nil, merge = true } end
  if k == 'favorites' or k == 'recents' then return { scope = k } end
  if k == 'radio_country' then return { scope = 'radio', country = scope.id, pool = opts.radio_limit } end
  if k == 'radio_top' then return { scope = 'radio_top', pool = 100 } end
  return { scope = 'radio' }
end

local function render_results(seq, query, results, scope)
  state.search_results = #results
  publish()
  local function render(first)
    if not first and (seq ~= search_seq or uosc.open_type() ~= SEARCH_MENU) then return end
    local items = {}
    for _, ch in ipairs(results) do
      local it = channel_item(ch)
      local where = (ch.source == 'radio_browser' and (scope and (ch.category or '') or 'radio mundial'))
        or (ch.source == 'iptv_org' and (scope and (ch.category_label or ch.category or '')
                                         or ('iptv-org · ' .. (ch.country or ''):upper())))
        or (ch.group_label or ch.group or ch.source)
      if where ~= '' then it.hint = it.hint and (where .. ' · ' .. it.hint) or where end
      table.insert(items, it)
    end
    if #items == 0 then
      items = uosc.message_items(tr('Sin resultados para «%s»'):format(query), 'search_off')
    end
    publish_menu('Buscar: ' .. query, items)
    uosc.update(search_menu(items, query, scope))
  end
  render(true)
  want_now(results, function() render(false) end)
end

local function run_search(query, scope)
  search_seq = search_seq + 1
  local seq = search_seq
  if query == '' then
    uosc.update(search_menu(uosc.message_items(tr('Escribe para buscar'), 'search'), query, scope))
    return
  end
  if scope then
    local params = scope_params(scope)
    params.q, params.limit, params.compact = query, opts.search_limit, true
    rpc.call('iptv.search', params, function(err, rows)
      if seq ~= search_seq then return end
      if err then
        uosc.update(search_menu(uosc.message_items(fail(err, 'iptv.search'), 'error'), query, scope))
        return
      end
      render_results(seq, query, rows, scope)
    end, 30)
    return
  end
  local results, done = {}, 0
  local function finish()
    done = done + 1
    if done < 2 or seq ~= search_seq then return end
    render_results(seq, query, results)
  end
  rpc.call('iptv.search', { q = query, limit = opts.search_limit, compact = true, merge = true }, function(err, rows)
    if not err then for _, r in ipairs(rows) do table.insert(results, r) end end
    finish()
  end)
  rpc.call('radio.stations', { q = query, limit = 20, compact = true }, function(err, rows)
    if not err then for _, r in ipairs(rows) do table.insert(results, r) end end
    finish()
  end, 20)
end

-- ---------------------------------------------------------------------------------------------
-- uosc events

local function toggle_favorite(channel_id)
  rpc.call('iptv.favorites.toggle', { id = channel_id }, function(err, res)
    if err then osd(tr('Favoritos: %s'):format(fail(err, 'favorites.toggle'))) return end
    osd(res.favorite and '★ Añadido a favoritos' or '☆ Quitado de favoritos')
    if uosc.open_type() == MENU then reopen_current() end
  end)
end

local function copy_channel(channel_id)
  rpc.call('iptv.channel', { id = channel_id }, function(err, ch)
    if err then osd(tr('Copiar: %s'):format(fail(err, 'iptv.channel'))) return end
    copy_to_clipboard(ch.url)
  end)
end

-- El panel se cierra olvidando su navegación: no pasa por `N:leave()` (Retroceso en el panel cierra, no vuelve al menú).
local function close_panel()
  if not state.panel then return false end
  state.panel, state.stack, state.view = nil, {}, ''
  publish()
  return true
end

mp.register_script_message(EVENT, function(json)
  local ev = utils.parse_json(json or '') or {}
  local back, handled = nav.classify(ev)
  if handled then return end
  if back then ev.type = 'back' end
  if ev.type == 'activate' then
    local v = type(ev.value) == 'table' and ev.value or {}
    if v.health then
      health_check(v.health)
    elseif v.add_url then
      add_list(v.add_url)
    elseif v.view and ev.action == 'remove' and v.view == 'source' then
      remove_list(v.id)
    elseif v.adcut then
      osd(tr('Buscando anuncios… puede tardar unos minutos'), 4)
      rpc.call('iptv.adcut.detect', { file = v.adcut }, function(err, rep)
        if err then osd(tr('Anuncios: %s'):format(fail(err, 'iptv.adcut.detect'))) return end
        osd(rep.summary or '', 6)
        open_view({ name = 'adcut', args = { report = rep } })
      end, 1800)
    elseif v.adcut_save then
      osd(tr('Guardando la copia sin anuncios…'), 4)
      rpc.call('iptv.adcut.save', { file = v.adcut_save, keep = v.keep }, function(err, res)
        if err then osd(tr('Anuncios: %s'):format(fail(err, 'iptv.adcut.save'))) return end
        osd(tr('Copia guardada: %s'):format(res.file or ''), 6)
      end, 1800)
    elseif v.series_prog then
      local p = v.series_prog
      rpc.call('iptv.series.add', { channel = p.channel, title = p.title, margin_before = opts.epg_margin_before,
                                    margin_after = opts.epg_margin_after,
                                    dir = opts.schedule_dir ~= '' and mp.command_native({ 'expand-path', opts.schedule_dir }) or nil },
               function(err, res)
        if err then osd(tr('No se pudo programar: %s'):format(fail(err, 'iptv.series.add'))) return end
        osd(tr('⏺ Se grabará siempre: %s · %d programadas ahora'):format(p.title, res.created or 0), 5)
        if arm_schedule_warning then arm_schedule_warning() end
        if uosc.open_type() == MENU then reopen_current() end
      end, 30)
    elseif v.series_remove then
      rpc.call('iptv.series.remove', { id = v.series_remove }, function(err)
        if err then osd(tr('Series: %s'):format(fail(err, 'iptv.series.remove'))) return end
        osd(tr('Regla quitada · lo programado y lo grabado se queda'))
        if uosc.open_type() == MENU then reopen_current() end
      end, 20)
    elseif v.rec_prog then
      local p = v.rec_prog
      schedule_add(schedule_params(p.channel, p.start, p.stop, p.title,
                                   { title = p.title, start = p.start, stop = p.stop }),
                   function() if uosc.open_type() == MENU then reopen_current() end end)
    elseif v.sched_file then
      -- Enter programa ese archivo; Tab lo añade a la selección, para programar varios de una vez
      if ev.action == 'mark' then
        toggle_mark(v.sched_file)
        reopen_current()
      else
        open_view({ name = 'sched_time', args = { media = v.sched_file, name = v.name } })
      end
    elseif v.sched_marked then
      local paths, carpeta = state.sched_marks, state.stack[#state.stack]
      local nombre = (carpeta and carpeta.args and carpeta.args.path or ''):match('([^/\\]+)$') or ''
      rpc.call('files.playlist', { paths = paths, name = nombre }, function(err, res)
        if err then osd(tr('No se pudo programar: %s'):format(fail(err, 'files.playlist'))) return end
        state.sched_marks = {}
        open_view({ name = 'sched_time', args = { media = res.file, name = res.name } })
      end, 20)
    elseif v.sched_add then
      local p = v.sched_add
      schedule_add(schedule_params(p.channel, p.start, p.stop, p.title, nil, p.media,
                                   p.daily and 'daily' or p.repite, p.dias),
                   function()
        state.stack = { { name = 'root' } }
        state.force_open = true  -- the palette is replaced by the list
        open_view({ name = 'schedule' })
      end)
    elseif v.sched_fixed then
      -- una duración de un toque (1 hora, 2 horas, hasta el final, desde ahora) o las horas de la guía
      local p = v.sched_fixed
      local prog = p.programme and { title = p.title, start = p.start, stop = p.stop } or nil
      schedule_add(schedule_params(p.channel, p.start, p.stop, p.title, prog, p.media,
                                   p.daily and 'daily' or nil, nil),
                   function()
        state.stack = { { name = 'root' } }
        state.force_open = true
        open_view({ name = 'schedule' })
      end)
    elseif v.sched_daily then
      -- la casilla se queda en el sitio: no cierra la paleta, solo vuelve a pintarla con el estado nuevo
      local top = state.stack[#state.stack]
      if top and top.name == 'sched_time' then
        top.args.daily = not top.args.daily
        sched_time_prompt(top.args, top.args.query or '')
      end
    elseif v.sched_norepeat then
      -- H67 · se queda la franja que ya está puesta y no se crea ninguna más
      rpc.call('iptv.schedule.repeat', { id = v.sched_norepeat, ['repeat'] = '' }, function(err)
        if err then osd(tr('Grabaciones: %s'):format(fail(err, 'iptv.schedule.repeat'))) return end
        osd(tr('Ya no se repite'))
        if uosc.open_type() == MENU then reopen_current() end
      end, 20)
    elseif v.sched_mode then
      P:set('sched_mode', v.sched_mode)
      table.remove(state.stack)
      state.view = 'schedule'
      reopen_current()
    elseif v.sched_pref then
      -- H40/F1: lo guarda mpvd, así que vale también con el reproductor cerrado
      local d = state.sched_defaults or { wake = false, after = 'nothing' }
      local params = {}
      if v.sched_pref == 'wake' then params.wake = not d.wake
      elseif v.sched_pref == 'max' then params.max_recordings = ((d.max_recordings or 2) % 4) + 1   -- 1 → 2 → 3 → 4 → 1
      else params.after = AFTER_NEXT[d.after or 'nothing'] or 'nothing' end
      rpc.call('iptv.schedule.defaults', params, function(err, res)
        if err then osd(tr('No se pudo guardar: %s'):format(fail(err, 'iptv.schedule.defaults'))) return end
        state.sched_defaults = res
        publish()
        reopen_current()
      end, 10)
    elseif v.sched_cancel then
      sched_cancel(v.sched_cancel, false)
    elseif v.sched_remove then
      sched_cancel(v.sched_remove, true)
    elseif v.stop_rec then
      -- «Parar» de la fila de estado: lo graba el reproductor, así que se para por el camino de siempre
      record_toggle()
      uosc.close(MENU)
    elseif v.open_file then
      mp.commandv('loadfile', v.open_file, 'replace')
      uosc.close(MENU)
    elseif v.track then
      select_track(v.track)
    elseif v.play then
      if ev.action == 'fav' then toggle_favorite(v.play)
      elseif ev.action == 'copy' then copy_channel(v.play)
      elseif ev.action == 'guide' then
        open_view({ name = 'guide', args = { id = v.play, name = v.name } })
      elseif ev.action == 'schedule' then
        open_view({ name = 'sched_time', args = { id = v.play, name = v.name } })
      else
        -- ADR-138 · elegir un canal NO cierra el panel: cambia al instante, se queda abierto y el resalte pasa al
        -- canal nuevo, con la búsqueda y el sitio de la lista como estaban (se cierra con Retroceso o con el botón
        -- «Canales», no al elegir). En las listas de siempre, elegir cierra el menú, como hasta ahora.
        if state.panel then remember_origin(state.panel.key, { channel = v.play, search = state.panel.query }) end
        local in_panel = state.panel ~= nil and state.view == 'panel'
        if not in_panel then close_panel() end
        play(v.play, in_panel and function() highlight_panel_channel(v.play) end or nil)
        if not in_panel and not ev.keep_open then
          uosc.close(MENU)
          uosc.close(SEARCH_MENU)
        end
      end
    elseif v.view == 'guide' and v.day then
      -- cambiar de día sustituye a la guía que se miraba: Retroceso vuelve a donde se estaba, no al día anterior
      while #state.stack > 0 and (state.stack[#state.stack].name == 'guide_day' or state.stack[#state.stack].name == 'guide') do
        table.remove(state.stack)
      end
      open_view({ name = 'guide', args = v })
    elseif v.view then
      if v.ensure then mp.commandv('script-message-to', 'mu_core', 'mu-ensure') end
      if v.view == 'root' then state.stack = {} end
      open_view({ name = v.view, args = v })
    end
  elseif ev.type == 'search' then
    local top = state.stack[#state.stack]
    if state.view == 'add_list' then add_list_prompt(ev.query or '')
    elseif top and top.name == 'panel' and state.panel then
      state.panel.query = ev.query or ''
      remember_origin(state.panel.key, { search = state.panel.query })
      if #state.panel.items > 0 then panel_render(state.panel.query, false) end
    elseif top and top.name == 'sched_time' then sched_time_prompt(top.args or {}, ev.query or '')
    elseif top and top.name == 'scoped_search' then run_search(ev.query or '', (top.args or {}).scope or {})
    else run_search(ev.query or '') end
  elseif ev.type == 'paste' then
    if state.view == 'add_list' then add_list(ev.value or '') end
  elseif ev.type == 'back' then
    if state.panel then
      close_panel()
      uosc.close(MENU)
      return
    end
    local from = table.remove(state.stack)
    if from and from.name == 'sched_time' then state.force_open = true end  -- leaving the palette
    if #state.stack == 0 then
      -- the search palette closes (Retroceso there is mostly "delete text"); menus return to their opener
      if (from and from.name == 'search') or not N:leave() then uosc.close(MENU); uosc.close(SEARCH_MENU) end
    else
      reopen_current()
    end
  elseif ev.type == 'close' then
    -- Not used for state: uosc dispatches `close` from its own thread while replacing a menu (old destroyed,
    -- new not yet created), so it is racy. The observer of user-data/uosc/menu/type below owns the reset.
    return
  end
end)

-- Navigation state follows the menu uosc really has open. Transient nil values (menu being replaced) are
-- filtered with a short delay before resetting.
local reset_timer = nil
mp.observe_property('user-data/uosc/menu/type', 'native', function(_, t)
  -- el permiso para ABRIR caduca en el momento en que no hay menú, sin esperar al retardo: si lo que viene es una
  -- sustitución, el `open_view` de la vista nueva lo dará otra vez. Esa es la ventana por la que un menú cerrado
  -- se reabría solo al llegar una respuesta tarde.
  if t == nil then state.opening = false end
  if reset_timer then reset_timer:kill(); reset_timer = nil end
  if t == MENU or t == SEARCH_MENU then return end
  reset_timer = mp.add_timeout(0.2, function()
    reset_timer = nil
    local open = uosc.open_type()
    if open == MENU or open == SEARCH_MENU then return end
    -- H63/N3 · si acabamos de pedir nuestro menú y uosc aún no lo ha confirmado, no hay nada que olvidar
    if uosc.asking(MENU) then return end
    -- H63/N2 · ni si estamos esperando a mpvd: al pulsar una fila, uosc cierra el menú y nosotros lo reabrimos
    -- cuando llega la respuesta. Esperar un plazo era una carrera que se pierde con el equipo cargado; lo que
    -- hay que mirar es si queda algo en vuelo.
    if rpc.pending() > 0 then return end
    if #state.stack > 0 or state.view ~= '' then
      msg.info('menu closed (type=' .. tostring(open) .. '): navigation reset from view ' .. state.view)
      state.stack = {}
      state.view = ''
      state.panel = nil
      publish()
    end
  end)
end)

-- ---------------------------------------------------------------------------------------------
-- bindings and controls button

local function open_root()
  if not uosc.available() then
    osd(tr('uosc no está cargado'))
    return
  end
  state.stack = {}
  open_view({ name = 'root' })
end

-- «Cambiar de canal»: la lista de la fuente que estás viendo, sin pasar por el menú raíz. La reproducción sigue
-- debajo del menú; al elegir, cambia el canal y el menú se cierra. En radio de Radio Browser se abre su país.
local function open_current_channels()
  if not uosc.available() then osd(tr('uosc no está cargado')) return end
  local cur = state.current
  if type(cur) ~= 'table' then
    osd(tr('No hay un canal activo: abre TV y radio (alt+t)'))
    open_root()
    return
  end
  state.stack = {}
  if cur.source == 'radio_browser' then
    if cur.country and cur.country ~= '' then
      open_view({ name = 'radio_country', args = { id = cur.country, name = cur.country } })
    else
      open_view({ name = 'radio' })
    end
  elseif cur.source and cur.source ~= '' then
    open_view({ name = 'source', args = { id = cur.source, name = SOURCE_TITLES[cur.source] or cur.source } })
  else
    open_root()
  end
end

-- ---------------------------------------------------------------------------------------------
-- atrás: Retroceso y el botón «atrás» del ratón llegan aquí (input.conf → mu_core/back). Nunca cierran el reproductor.

-- mpv entrega las URL file:// como ruta simple; algunas listas de usuario (y las de prueba) apuntan a archivos.
local function same_path(url, path)
  if url == path then return true end
  if url:sub(1, 7) == 'file://' then
    return path == (url:sub(8):gsub('%%(%x%x)', function(h) return string.char(tonumber(h, 16)) end))
  end
  return false
end

-- Solo si lo que suena es el canal que cargó este script (no un vídeo local abierto después ni un podcast).
local function channel_on_screen()
  return type(state.current) == 'table' and state.current_url ~= ''
    and same_path(state.current_url, mp.get_property('path') or '')
end

-- Panel lateral (ADR-136): la lista del origen que suena, encima del vídeo y sin parar la reproducción.
local function open_panel()
  if not uosc.available() or not channel_on_screen() then return end
  state.stack = {}
  open_view({ name = 'panel' })
end

mp.register_script_message('mu-back', function()
  -- con un menú (o un panel) abierto, atrás lo cierra; si no hay nada y suena un canal, abre su panel; si no, nada
  if uosc.open_type() ~= nil or uosc.asking(MENU) or uosc.asking(SEARCH_MENU) then
    uosc.close()
    return
  end
  open_panel()
end)

N:binding('tv-menu', open_root)
N:binding('tv-channels', open_current_channels)
mp.register_script_message('mu-iptv-play', function(channel_id) if channel_id and channel_id ~= '' then play(channel_id) end end)
N:binding('tv-search', function()
  state.stack = {}
  open_view({ name = 'search' })
end)
-- Guide of the channel being watched (or the channel menu when none is), and the scheduled recordings.
N:binding('tv-guide', function()
  if not uosc.available() then osd(tr('uosc no está cargado')) return end
  state.stack = {}
  if state.current and state.current ~= '' and state.current.kind ~= 'radio' then
    open_view({ name = 'guide', args = { id = state.current.id, name = state.current.name } })
  else
    osd(tr('Elige un canal: Tab › Guía de programación'))
    open_view({ name = 'root' })
  end
end)
-- Audio and subtitles of the channel being watched (its own tracks with readable names).
N:binding('tv-tracks', function()
  if not uosc.available() then osd(tr('uosc no está cargado')) return end
  state.stack = {}
  open_view({ name = 'tracks' })
end)
N:binding('tv-schedule', function()
  if not uosc.available() then osd(tr('uosc no está cargado')) return end
  state.stack = {}
  open_view({ name = 'schedule' })
end)
-- H43/B2 · entrada para «Programar una grabación…» desde el menú de Grabar (mu-record la abre como hija)
N:binding('tv-schedule-new', function()
  if not uosc.available() then osd(tr('uosc no está cargado')) return end
  state.stack = {}
  open_view({ name = 'sched_new' })
end)
mp.add_key_binding(nil, 'zap-next', function() zap(1) end)
mp.add_key_binding(nil, 'zap-prev', function() zap(-1) end)
mp.add_key_binding(nil, 'record-toggle', record_toggle)

-- Dos botones: TV y radio (siempre) y «Canales», que solo está en la barra mientras suena un canal y hace lo
-- mismo que la tecla de atrás. Se oculta cuando no hay canal (uosc recoloca el resto).
local function set_buttons()
  uosc.set_button('mu-tv', {
    icon = 'live_tv', tooltip = 'TV y radio (alt+t)', active = state.current ~= nil and state.current ~= '',
    command = { 'script-binding', SCRIPT .. '/tv-menu' },
  })
  local visible = channel_on_screen()
  uosc.set_button('mu-back', {
    -- ADR-138 · al ver TV/radio este botón abre la lista de canales, así que se llama «Canales» y lleva icono de
    -- lista (el ⌫ se leía como «borrar»). Dentro de un menú sigue siendo el de atrás, y la barra está oculta
    -- mientras hay un menú, así que el nombre no engaña.
    icon = 'format_list_bulleted', tooltip = 'Canales', hide = not visible,
    command = { 'script-binding', 'mu_core/back' },
  })
  if visible ~= back_visible then
    back_visible = visible
    publish()
  end
end
mp.register_script_message('uosc-version', set_buttons)
local last_mpvd = ''
mp.observe_property('user-data/mu/core', 'native', function(_, core)
  if core and core.uosc then set_buttons() end
  local now = core and core.mpvd or ''
  if now == 'connected' and last_mpvd ~= 'connected' and arm_schedule_warning then arm_schedule_warning() end
  last_mpvd = now
end)
mp.observe_property('path', 'string', function() set_buttons() end)

publish()
msg.info('mu-iptv loaded')
