"""Offline Lua harness for the private native dispatcher patch."""

from lupa.lua51 import LuaRuntime

from balatro_horizons.config import ROOT

BOOTSTRAP = r"""
local function dump(value, seen)
  local kind = type(value)
  if kind == 'nil' then return 'nil' end
  if kind == 'string' then return string.format('%q', value) end
  if kind ~= 'table' then return kind..':'..tostring(value) end
  seen = seen or {}
  if seen[value] then return '<seen>' end
  seen[value] = true
  local keys = {}
  for key in pairs(value) do keys[#keys+1] = key end
  table.sort(keys, function(left, right)
    return type(left)..':'..tostring(left) < type(right)..':'..tostring(right)
  end)
  local parts = {}
  for _, key in ipairs(keys) do
    parts[#parts+1] = dump(key, seen)..'='..dump(value[key], seen)
  end
  return '{'..table.concat(parts, ',')..'}'
end

local function copy(value)
  if type(value) ~= 'table' then return value end
  local result = {}
  for key, item in pairs(value) do result[key] = copy(item) end
  return result
end

-- Encoding keeps a copy of the value under its text, so decoding gives the value as it was
-- when encoded, as a real encoder's text would. encode_fault, when set, decides which values
-- fail to encode; encoded_bytes counts the text produced.
encoded_values = {}
encoded_bytes = 0
encode_fault = nil
package.preload.json = function()
  return {
    encode=function(value)
      if encode_fault and encode_fault(value) then error('planted encode failure') end
      local text = dump(value, {})
      encoded_values[text] = copy(value)
      encoded_bytes = encoded_bytes + #text
      return text
    end,
    decode=function(text)
      local value = encoded_values[text]
      if value == nil then return {} end
      return copy(value)
    end,
  }
end

-- A value that is a ledger record, or holds one directly.
function ledger_value(value)
  if type(value) ~= 'table' then return false end
  if value.status ~= nil then return true end
  for _, item in pairs(value) do
    if type(item) == 'table' and item.status ~= nil then return true end
  end
  return false
end

responses = {}
upstream_requests = {}
call_log = {}
persist_count = 0
persist_payload = nil
reset_calls = 0
auto_respond = true
next_response = nil
pack_space = true
inspect_marker = 'INSPECTED_STATE'

warnings = {}
function sendWarnMessage(message, logger) warnings[#warnings+1] = logger .. ' :: ' .. message end

function pseudorandom() error('must not touch RNG') end
function pseudoseed() error('must not touch RNG') end

function make_area(cards, limit)
  local result = {
    cards=cards or {}, highlighted={},
    config={card_limit=limit or 5, highlighted_limit=5},
  }
  function result:unhighlight_all() self.highlighted = {} end
  function result:add_to_highlighted(card) self.highlighted[#self.highlighted+1] = card end
  return result
end

function make_card(options)
  options = options or {}
  local card = {
    id=options.id or 'card', cost=options.cost or 0,
    ability={set=options.set or 'Joker', consumeable=options.consumeable or false},
    config={center={key=options.key or 'center', config=options.requirements or {}}},
    edition=options.edition, forced_selection=options.forced_selection or false,
  }
  function card:can_sell_card() return options.sellable ~= false end
  function card:can_use_consumeable() return options.usable ~= false end
  return card
end

function highlighted_ids()
  local result = {}
  for _, card in ipairs(G.hand.highlighted or {}) do result[#result+1] = card.id end
  return result
end

local function record_action(name, event)
  call_log[#call_log+1] = {
    name=name,
    card=event and event.config and event.config.ref_table or nil,
    mode=event and event.config and event.config.id or nil,
    highlighted=highlighted_ids(),
  }
end

G = {
  STATE=3,
  STATES={MENU=1, BLIND_SELECT=2, SHOP=3, GAME_OVER=99, ROUND_EVAL=100},
  STATE_COMPLETE=true,
  CONTROLLER={locked=false},
  SETTINGS={profile=1},
  PROFILES={[1]={name='test-profile'}},
  GAME={
    won=false, STOP_USE=0, dollars=20, bankrupt_at=0, pack_choices=1,
    blind={chips=100}, blind_on_deck='Big', used_vouchers={},
    round_resets={boss_rerolled=false}, tags={}, pseudorandom='RNG_SENTINEL', round=1,
  },
  FUNCS={},
  P_CENTERS={}, P_BLINDS={}, P_TAGS={},
  localization={descriptions={}},
  playing_cards={},
  VERSION='test-version',
}
G.hand = make_area({}, 5)
G.jokers = make_area({}, 5)
G.consumeables = make_area({}, 2)
G.shop_jokers = make_area({}, 5)
G.shop_vouchers = make_area({}, 5)
G.shop_booster = make_area({}, 5)
G.pack_cards = make_area({}, 5)

G.FUNCS.sell_card = function(event) record_action('sell_card', event) end
G.FUNCS.buy_from_shop = function(event) record_action('buy_from_shop', event) end
G.FUNCS.use_card = function(event) record_action('use_card', event) end
G.FUNCS.play_cards_from_highlighted = function(event)
  record_action('play_cards_from_highlighted', event)
end
G.FUNCS.discard_cards_from_highlighted = function(event)
  record_action('discard_cards_from_highlighted', event)
end
G.FUNCS.skip_booster = function(event) record_action('skip_booster', event) end
G.FUNCS.reroll_boss = function(event) record_action('reroll_boss', event) end
G.FUNCS.check_for_buy_space = function() return pack_space end
G.FUNCS.evaluate_round = function() end

BH_ISOLATION = true
BB_SETTINGS = {headless=false, fast=false}
BB_ERROR_NAMES = {
  NOT_ALLOWED='NOT_ALLOWED_NAME',
  INFRASTRUCTURE='INFRASTRUCTURE_NAME',
  HARNESS_FAULT='HARNESS_FAULT_NAME',
}
BB_GAMESTATE = {get_gamestate=function() return {marker=inspect_marker} end}

love = {
  update=function() end,
  filesystem={
    getIdentity=function() return 'BalatroHorizons' end,
    getSaveDirectory=function() return '/isolated-save' end,
  },
}

os.getenv = function(name)
  local values = {
    BH_TOKEN='secret-token', BH_RUNTIME='/isolated-runtime',
    BH_INSTANCE_ID='instance', BH_CALIBRATION='0',
  }
  return values[name]
end

-- A small in-memory file system. Opening for writing truncates, as the C library does.
-- fs_fault(step, path, target) returns true to fail that step: open, write (which writes
-- only half), flush, close, rename and remove. rename_replaces chooses whether a rename
-- replaces an existing target, as on Linux, or refuses it, as the Windows C runtime does.
-- fs_watch, when set, runs after every change.
files = {}
fs_fault = nil
fs_watch = nil
rename_replaces = false

local function faulted(step, path, target)
  return fs_fault ~= nil and fs_fault(step, path, target)
end

local function changed()
  if fs_watch then fs_watch() end
end

io.open = function(path, mode)
  if path:match('environment%.lock%.json$') then
    return {read=function() return '{}' end, close=function() return true end}
  end
  if faulted('open', path) then return nil, 'planted open failure' end
  if mode:sub(1, 1) == 'r' and files[path] == nil then return nil, 'no such file' end
  if mode:sub(1, 1) == 'w' then files[path] = ''; changed() end
  local file = {}
  function file:read() return files[path] end
  function file:write(value)
    persist_count = persist_count + 1
    persist_payload = value
    if faulted('write', path) then
      files[path] = files[path] .. value:sub(1, math.floor(#value / 2)); changed()
      return nil, 'planted short write'
    end
    files[path] = files[path] .. value; changed()
    return self
  end
  function file:flush()
    if faulted('flush', path) then return nil, 'planted flush failure' end
    return true
  end
  function file:close()
    if faulted('close', path) then return nil, 'planted close failure' end
    return true
  end
  return file
end

os.rename = function(source, target)
  if faulted('rename', source, target) then return nil, 'planted rename failure' end
  if files[source] == nil then return nil, 'no such file' end
  if files[target] ~= nil and not rename_replaces then return nil, 'file exists' end
  files[target] = files[source]
  files[source] = nil
  changed()
  return true
end

os.remove = function(path)
  if faulted('remove', path) then return nil, 'planted remove failure' end
  if files[path] == nil then return nil, 'no such file' end
  files[path] = nil
  changed()
  return true
end

local public = {
  card_label=function() end,
  deck_key=function(card) return tostring(card.id) end,
  extend=function() end,
}
local settlement = {install=function() end, visible=function() return nil end}
local reset = {before_start=function() reset_calls=reset_calls+1 end}
SMODS = {
  load_file=function(name)
    if name == 'horizons_public.lua' then return function() return public end end
    if name == 'horizons_settlement.lua' then return function() return settlement end end
    if name == 'horizons_hud.lua' then return function() return {install=function() end} end end
    if name == 'horizons_reset.lua' then return function() return reset end end
    if name == 'horizons_fixtures.lua' then
      return function() return function() end end
    end
    error('unexpected module '..tostring(name))
  end,
}

registered = {}
BB_DISPATCHER = {}
BB_DISPATCHER.register = function(spec) registered[spec.name]=spec; return true end
BB_SERVER = {}
BB_SERVER.send_response = function(response)
  responses[#responses+1] = response
  return response
end
BB_DISPATCHER.dispatch = function(request)
  upstream_requests[#upstream_requests+1] = request
  local handler = registered[request.method]
  if handler then
    handler.execute(request.params or {}, function(response) BB_SERVER.send_response(response) end)
  elseif auto_respond then
    BB_SERVER.send_response(next_response or {ok=true, method=request.method})
  end
end

function snapshot_g() return dump(G, {}) end
function quietly(fn, ...) return (pcall(fn, ...)) end
function response_count() return #responses end
function upstream_count() return #upstream_requests end
function action_count() return #call_log end
function advance(frames)
  for _=1,frames do love.update(0.016) end
end
"""


class NativeHarness:
    def __init__(self):
        self.lua = LuaRuntime(unpack_returned_tuples=True)
        self.lua.execute(BOOTSTRAP)
        sources = self.lua.table()
        for name in ("inspect.lua", "settle.lua", "action.lua", "dispatch.lua"):
            sources[name] = (ROOT / "native/patches" / name).read_text()
        self.lua.globals().module_sources = sources
        self.lua.execute(
            """
            local previous = SMODS.load_file
            SMODS.load_file = function(name)
              local source = module_sources[name]
              if source then
                local chunk, err = (loadstring or load)(source)
                assert(chunk, err)
                return chunk
              end
              return previous(name)
            end
            """
        )
        self.lua.execute((ROOT / "native/patches/horizons.lua").read_text())

    @property
    def globals(self):
        return self.lua.globals()

    def execute(self, source):
        return self.lua.execute(source)

    def eval(self, source):
        return self.lua.eval(source)

    def request(self, method, params=None, *, request_id=1, token="secret-token"):
        before = self.eval("response_count()")
        payload = dict(params or {})
        payload["_bh_token"] = token
        request = self.lua.table_from(
            {"id": request_id, "method": method, "params": payload}, recursive=True
        )
        self.globals.BB_DISPATCHER.dispatch(request)
        if self.eval("response_count()") == before:
            return None
        return self.globals.responses[self.eval("response_count()")]

    def request_quietly(self, method, params=None, *, request_id=1):
        """Like request, but a Lua error comes back as (False, None) instead of raising."""
        before = self.eval("response_count()")
        payload = dict(params or {}, _bh_token="secret-token")
        request = self.lua.table_from(
            {"id": request_id, "method": method, "params": payload}, recursive=True
        )
        ran = self.globals.quietly(self.globals.BB_DISPATCHER.dispatch, request)
        if not ran or self.eval("response_count()") == before:
            return ran, None
        return ran, self.globals.responses[self.eval("response_count()")]

    def advance_quietly(self, frames):
        """Advance frames, returning False if a frame raised a Lua error."""
        return self.globals.quietly(self.globals.advance, frames)

    def status(self, request_id):
        return self.request(
            "bh_request_status", {"request_id": str(request_id)}, request_id=f"status-{request_id}"
        )

    def snapshot(self):
        return self.eval("snapshot_g()")

    def advance(self, frames):
        self.globals.advance(frames)


def assert_error_unchanged(harness, code, method, params=None, **request_options):
    before = harness.snapshot()
    response = harness.request(method, params, **request_options)
    assert response.message == code
    assert harness.snapshot() == before
    return response
