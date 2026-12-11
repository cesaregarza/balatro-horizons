-- Must execute before main.lua requires any game code or starts save threads.
assert(os.getenv('BH_ISOLATED_RUNTIME') == '1', 'Horizons requires its isolated launcher')
local identity = 'BalatroHorizons'
love.filesystem.setIdentity(identity, false)
assert(love.filesystem.getIdentity() == identity, 'Horizons save isolation failed')
local original_set_identity = love.filesystem.setIdentity
love.filesystem.setIdentity = function(requested, append)
  assert(requested == identity, 'Attempt to change isolated save identity')
  return original_set_identity(identity, append)
end
-- Isolated runs must never contact personal Steam services or upload crashes.
package.preload['luasteam'] = function() return {init=function() return false end} end
BH_ISOLATION = {identity=identity, save_directory=love.filesystem.getSaveDirectory()}
-- Old launches could append the empty metadata initializer more than once.
-- Repair only that exact payload, before the game's save thread starts.
local empty_meta = 'return {}'
local function repair_empty_meta(slot)
  if not slot:match('^%d+$') then return end
  local path = slot .. '/meta.jkr'
  local info = love.filesystem.getInfo(path, 'file')
  if not info or info.size <= #empty_meta or info.size % #empty_meta ~= 0 then return end
  local payload = love.filesystem.read(path)
  if payload ~= empty_meta:rep(info.size / #empty_meta) then return end
  local backup = path .. '.duplicate-empty.bak'
  if not love.filesystem.getInfo(backup) then assert(love.filesystem.write(backup, payload)) end
  assert(love.filesystem.write(path, empty_meta))
end
for _, slot in ipairs(love.filesystem.getDirectoryItems('')) do repair_empty_meta(slot) end

-- Always initialize from the game's default profile/settings. Prior isolated runs
-- may write statistics, but those files never influence a subsequent slot.
local original_read, original_info = love.filesystem.read, love.filesystem.getInfo
local original_append = love.filesystem.append
local function is_profile_input(path)
  return type(path) == 'string' and (path == 'settings.jkr' or
    path:match('^%d+/[^/]+%.jkr$'))
end
love.filesystem.read = function(path, ...)
  if is_profile_input(path) then return nil, 'Horizons frozen fresh profile' end
  return original_read(path, ...)
end
love.filesystem.getInfo = function(path, ...)
  if is_profile_input(path) then return nil end
  return original_info(path, ...)
end
-- Frozen reads make the main thread see metadata as missing on every start.
-- The save thread has its own Lua state and owns initialization on disk.
love.filesystem.append = function(path, data, ...)
  if type(path) == 'string' and path:match('^%d+/meta%.jkr$') and data == empty_meta then
    return true
  end
  return original_append(path, data, ...)
end
