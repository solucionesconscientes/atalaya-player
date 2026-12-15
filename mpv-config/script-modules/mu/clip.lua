-- mu.clip: the one place that puts text in the system clipboard. mpv 0.41 has a native `clipboard/text` property
-- (Wayland, X11, Windows and macOS); when the build or the session has no backend, the usual command line helpers
-- are tried in order, asynchronously, so the Lua thread never blocks.
-- H42/A4: every link that has to travel to another device is copied through here. Before this module mu-iptv,
-- mu-remote and mu-share each carried their own copy of the same code.
local mp = require('mp')
local utils = require('mp.utils')

local M = {}

-- ¿está el programa? Lanzar un subproceso que no existe deja un error en el registro de mpv que se lee como
-- avería («Subprocess failed: init»), y en un equipo sin X ni Wayland no hay ninguno: se comprueba antes.
local function existe(nombre)
  for _, dir in ipairs({ '/usr/bin/', '/usr/local/bin/', '/bin/', '/opt/homebrew/bin/' }) do
    local info = utils.file_info(dir .. nombre)
    if info and not info.is_dir then return true end
  end
  return false
end

local function helpers()
  local platform = mp.get_property_native('platform')
  if platform == 'windows' then return { { 'cmd', '/c', 'clip' } } end
  if platform == 'darwin' then return existe('pbcopy') and { { 'pbcopy' } } or {} end
  local out = {}
  if existe('wl-copy') then table.insert(out, { 'wl-copy' }) end
  if existe('xclip') then table.insert(out, { 'xclip', '-selection', 'clipboard' }) end
  if existe('xsel') then table.insert(out, { 'xsel', '--clipboard', '--input' }) end
  return out
end

-- copy(text[, done]) → true when mpv's own clipboard took the text right away (nothing else is run). Otherwise the
-- helpers are started and `done(ok)` is called when one of them succeeds or all of them fail. `done` runs exactly
-- once either way, so a caller can show the same notice on both paths.
function M.copy(text, done)
  text = tostring(text or '')
  local function finish(ok)
    if done then done(ok) end
    return ok
  end
  if text == '' then return finish(false) end
  local called, native = pcall(mp.set_property, 'clipboard/text', text)
  if called and native then return finish(true) end
  local candidates = helpers()
  local function try(i)
    local args = candidates[i]
    if not args then finish(false) return end
    mp.command_native_async({ name = 'subprocess', args = args, stdin_data = text, playback_only = false,
                              capture_stdout = true, capture_stderr = true }, function(ok, res)
      if ok and res and res.status == 0 then finish(true) else try(i + 1) end
    end)
  end
  try(1)
  return false
end

-- read() → what is in the clipboard right now, or ''. mpv 0.41 reads it natively; a build or a session without a
-- backend simply has nothing to give, and that is not an error: the caller asks for the text instead.
-- mpv 0.42 dejó de devolver el contenido actual si no hay monitorización (--clipboard-monitor está en «no» por
-- defecto, y en Wayland solo la tiene el backend `wayland`): hay que pedir `update-clipboard text` antes de leer o
-- llega vacío y «Abrir URL pegada» se queda sin nada. En 0.41 el comando no existe y el pcall lo deja pasar.
-- Asking 0.41 for the missing command logs an error even inside pcall, so look it up once in command-list.
local has_update
local function refresh()
  if has_update == nil then
    has_update = false
    for _, c in ipairs(mp.get_property_native('command-list') or {}) do
      if c.name == 'update-clipboard' then has_update = true break end
    end
  end
  if has_update then pcall(mp.command_native, { 'update-clipboard', 'text', 100 }) end
end

function M.read()
  refresh()
  local ok, text = pcall(mp.get_property, 'clipboard/text')
  return (ok and type(text) == 'string') and text or ''
end

-- first_line() → the first non-empty line, trimmed: what someone pastes is usually one link with a newline stuck
-- to it, and every caller was trimming it by hand.
function M.first_line()
  return (M.read():match('^%s*([^\r\n]*)') or ''):gsub('%s+$', '')
end

-- The notice to show on the OSD: the same wording everywhere, and when there is no clipboard at all the text
-- itself, so that it can still be read off the screen.
function M.notice(ok, text, what)
  if ok then return 'Copiado: ' .. (what or text) end
  return 'Sin portapapeles · ' .. tostring(text or '')
end

-- copy(text) plus the notice through the caller's own `osd` function (every mu-* script has one, with its own
-- duration). `what` replaces the text in the notice when the text itself is too long to read.
function M.copy_osd(text, osd, what)
  return M.copy(text, function(ok) osd(M.notice(ok, text, what)) end)
end

return M
