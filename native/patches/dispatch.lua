-- Private dispatcher admission, request ledger, and upstream bridge wrapping.
local dispatch = {}
  local action_codes = {
    UNKNOWN_CARD=true, INVALID_TARGET_COUNT=true, INVALID_TARGETS=true,
    SELL_NOT_AVAILABLE=true, UNAFFORDABLE=true, CAPACITY=true,
    USE_NOT_AVAILABLE=true, INVALID_CARD_COUNT=true, INVALID_SELECTION=true,
    FORCED_CARD_REQUIRED=true, PACK_NOT_OPEN=true, REROLL_NOT_AVAILABLE=true,
    UNKNOWN_ACTION=true,
  }
  local infrastructure_codes = {
    NOT_READY=true, BUSY=true, ACTION_STATUS_UNKNOWN=true, REQUEST_ID_REUSED=true,
  }
  local harness_codes = {UNAUTHORIZED=true, METHOD_FORBIDDEN=true, PATH_FORBIDDEN=true}
  local reads = {bh_inspect=true, bh_request_status=true, bh_rules=true}
  -- Keep this list synchronized with the Python and PowerShell bridges.
  local allowed = {
    bh_inspect=true, bh_request_status=true, bh_rules=true,
    bh_action=true, bh_fixture=true, start=true, menu=true, save=true,
    load=true, select=true, skip=true, cash_out=true, next_round=true,
    reroll=true, rearrange=true,
  }

  local function error_name(code)
    local kind = action_codes[code] and 'NOT_ALLOWED' or
      infrastructure_codes[code] and 'INFRASTRUCTURE' or
      harness_codes[code] and 'HARNESS_FAULT' or 'INFRASTRUCTURE'
    return (BB_ERROR_NAMES and BB_ERROR_NAMES[kind]) or kind
  end

  local function respond_error(send, code)
    send({message=code, name=error_name(code)})
  end

  -- The ledger file is a record for reading after a failure. Nothing reads it back: each
  -- launch starts with an empty ledger and answers status from memory. Each request's line
  -- holds its status, its intent and its reply's size, not the reply, and is encoded once
  -- per change, so a write costs the size of the index, not of every reply sent so far.
  local LEDGER_FILE = '/request-ledger.json'
  local TEMP_SUFFIX, PREVIOUS_SUFFIX = '.tmp', '.prev'

  local function ledger_line(state, id, record)
    if not record.line then
      record.line = state.json.encode(id) .. ':' .. state.json.encode({
        status=record.status, intent=record.intent,
        reply_bytes=record.reply and #record.reply or nil})
    end
    return record.line
  end

  local function ledger_text(state)
    local lines = {}
    for index, id in ipairs(state.order) do
      lines[index] = ledger_line(state, id, state.ledger[id])
    end
    return '{' .. table.concat(lines, ',') .. '}'
  end

  -- Writes the text to a new file and closes it, checking every step, and names the step
  -- that failed. A failed file is removed, so only a complete one is ever renamed into place.
  local function write_whole(path, text)
    local file = io.open(path, 'wb')
    if not file then return 'open' end
    local failed = (not file:write(text) and 'write') or (not file:flush() and 'flush')
    if not file:close() then failed = failed or 'close' end
    if failed then os.remove(path) end
    return failed
  end

  local function exists(path)
    local file = io.open(path, 'rb')
    if file then file:close() end
    return file ~= nil
  end

  -- Moves the finished file over the ledger file. A rename that replaces its target does it
  -- in one step. The Windows C runtime's rename, which the game uses under Wine, refuses an
  -- existing target, so the old file is first moved aside to the previous name: a complete
  -- copy stays at the ledger name or, between the two renames, at the previous name. If the
  -- second rename fails, the old file is moved back. Without a ledger file to move, the
  -- refusal had another cause, and the previous copy, which may be the only complete one
  -- left by a stop between the two renames, is not touched.
  local function replace(ledger, temp)
    local previous = ledger .. PREVIOUS_SUFFIX
    if os.rename(temp, ledger) then return nil end
    if not exists(ledger) then os.remove(temp); return 'replace' end
    os.remove(previous)
    if not os.rename(ledger, previous) then os.remove(temp); return 'replace' end
    if not os.rename(temp, ledger) then
      os.rename(previous, ledger); os.remove(temp); return 'replace'
    end
    os.remove(previous)
    return nil
  end

  local function persist_steps(state)
    local encoded, text = pcall(ledger_text, state)
    if not encoded then return 'encode' end
    local ledger = state.runtime .. LEDGER_FILE
    return write_whole(ledger .. TEMP_SUFFIX, text) or replace(ledger, ledger .. TEMP_SUFFIX)
  end

  -- A failed write leaves the last complete file in place and never stops the request: the
  -- ledger in memory keeps what the game did, and the reply goes out as it would have.
  local function persist_ledger(state)
    local ran, failed = pcall(persist_steps, state)
    if not ran then failed = 'error' end
    if failed and sendWarnMessage then
      pcall(sendWarnMessage, 'request ledger write failed: ' .. failed, 'BH.LEDGER')
    end
    return failed
  end

  -- An admitted request's record. Its reply is kept as the text it encoded to when it was
  -- sent, so a replay or a status answer gives that reply, not live game tables as they
  -- stand later. A reply that cannot be encoded keeps the status without a reply.
  local function record_result(state, id, status, response)
    local reply = nil
    if response ~= nil then
      local encoded, text = pcall(state.json.encode, response)
      reply = encoded and text or nil
    end
    state.ledger[id] = {status=status, intent=state.ledger[id].intent, reply=reply}
  end

  local function admit_record(state, id, intent)
    state.ledger[id] = {status='pending', intent=intent}
    state.order[#state.order + 1] = id
  end

  local function recorded_reply(state, record)
    if not record.reply then return nil end
    local decoded, response = pcall(state.json.decode, record.reply)
    return decoded and response or nil
  end

  local function unlock()
    for _, pool in ipairs({G.P_CENTERS, G.P_BLINDS, G.P_TAGS}) do
      for _, center in pairs(pool or {}) do
        center.unlocked = true
        center.discovered = true
      end
    end
  end

  local function register(name, schema, execute)
    assert(BB_DISPATCHER.register({name=name,
      description='Horizons private evaluator', schema=schema, execute=execute}))
  end

  local function complete(state, response)
    if state.active_id then
      record_result(state, state.active_id, response.message and 'rejected' or 'committed',
        response)
      persist_ledger(state)
      state.active_id = nil
      state.active_method = nil
      state.busy = false
    end
    return state.original_send(response)
  end

  local function expire(state)
    local id = state.active_id
    if not id then return end
    -- A timed-out mutation may have changed the game. Never turn it into a
    -- committed or rejected result, even if it becomes ready later.
    record_result(state, id, 'unknown', nil)
    persist_ledger(state)
    state.active_id = nil
    state.active_method = nil
    state.busy = false
    respond_error(state.original_send, 'ACTION_STATUS_UNKNOWN')
  end

  local function install_inspection(state)
    local inspect = state.context.inspect
    inspect.set_context({
      public=state.context.public, loaded_manifest=state.context.loaded_manifest,
      busy=function() return state.busy end,
      settlement_visible=function() return state.context.native_settlement_visible and
        state.context.native_settlement_visible() or nil end,
    })
    state.context.settle.install(inspect.ready, function() expire(state) end)
  end

  local function register_endpoints(state)
    local inspect = state.context.inspect
    register('bh_inspect', {}, function(_, send) send(inspect.read()) end)
    assert(SMODS.load_file('horizons_fixtures.lua'))()(register, inspect.read)
    register('bh_request_status', {request_id={type='string',required=true}}, function(args, send)
      local record = state.ledger[args.request_id]
      if not record then send({status='unknown'}); return end
      send({status=record.status, intent=record.intent,
        response=recorded_reply(state, record)})
    end)
    register('bh_rules', {}, function(_, send)
      local rules = {}
      for set, items in pairs(G.localization.descriptions or {}) do
        for key, value in pairs(items) do
          rules[key] = {set=set, name=value.name, text=value.text}
        end
      end
      send({rules=rules})
    end)
    state.context.action.install(register, {inspect=inspect, settle=state.context.settle,
      respond_error=respond_error})
  end

  local function checkpoint_path_ok(runtime, path)
    if type(path) ~= 'string' then return false end
    local root = runtime:gsub('\\', '/'):gsub('/+$', '')
    local prefix = root .. '/checkpoints/'
    if path:sub(1, #prefix) ~= prefix then return false end
    return path:sub(#prefix + 1):match('^[a-f0-9]+%.jkr$') ~= nil
  end

  local function install_response_wrapper(state)
    state.original_send = BB_SERVER.send_response
    BB_SERVER.send_response = function(response)
      if state.active_id and not state.servicing_read then
        -- Upstream menu responds only after its own menu-UI barrier. The
        -- gameplay ready predicate is false at the menu, so do not defer it.
        if response.message or state.context.settle.running() or state.active_method == 'menu' then
          return complete(state, response)
        end
        -- Hold upstream successes on the same pending queue as bh_action.
        state.context.settle.defer(function() complete(state, response) end)
        return response
      end
      return state.original_send(response)
    end
  end

  local function replay_or_admit(state, request, intent)
    local id = tostring(request.id)
    local record = state.ledger[id]
    if record then
      if record.intent ~= intent then
        respond_error(state.original_send, 'REQUEST_ID_REUSED')
      else
        -- Replays bypass busy and settlement. A pending replay, or one whose reply could
        -- not be kept, is uncertain.
        local reply = recorded_reply(state, record)
        if reply then state.original_send(reply)
        else respond_error(state.original_send, 'ACTION_STATUS_UNKNOWN') end
      end
      return false
    end
    if state.busy then respond_error(state.original_send, 'BUSY'); return false end
    if request.method == 'start' and G.STATE == G.STATES.MENU then
      state.context.reset.before_start()
    end
    unlock()
    state.busy = true
    state.active_id = id
    state.active_method = request.method
    admit_record(state, id, intent)
    persist_ledger(state)
    return true
  end

  local function route_request(state, request)
    local params = request.params or {}
    if params._bh_token ~= state.context.token then
      respond_error(state.original_send, 'UNAUTHORIZED'); return
    end
    params._bh_token = nil
    request.params = params
    if not allowed[request.method] then
      respond_error(state.original_send, 'METHOD_FORBIDDEN'); return
    end
    if (request.method=='save' or request.method=='load') and
        not checkpoint_path_ok(state.runtime, params.path) then
      respond_error(state.original_send, 'PATH_FORBIDDEN'); return
    end
    local intent = state.json.encode({method=request.method, params=params})
    if not reads[request.method] and not replay_or_admit(state, request, intent) then
      return
    end
    state.servicing_read = reads[request.method] or false
    state.original_dispatch(request)
    state.servicing_read = false
  end

  function dispatch.install(context)
    -- busy marks the single writer; active_id owns its ledger result.
    -- servicing_read prevents an interleaved read from completing that writer.
    local state = {context=context, json=context.json, runtime=context.runtime,
      ledger={}, order={}, busy=false, active_id=nil, servicing_read=false}
    unlock()
    install_inspection(state)
    register_endpoints(state)
    install_response_wrapper(state)
    state.original_dispatch = BB_DISPATCHER.dispatch
    BB_DISPATCHER.dispatch = function(request) route_request(state, request) end
  end

return dispatch
