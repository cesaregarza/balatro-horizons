-- Steamodded recalculates the blind display every tick. Layout discards each
-- label's LÖVE Text even while the player is thinking. Reuse only that label's
-- last drawable, leaving all layout, animation and value updates in the game.
local hud = {}

function hud.install()
  local update = UIElement.update_text
  local labels = setmetatable({}, {__mode='k'})
  function UIElement:update_text()
    if not G.HUD_blind or self.UIBox ~= G.HUD_blind then return update(self) end
    local config = self.config
    -- The original update mutates the drawable in place on a reference change.
    -- Drop the old association before that happens, even if the label later
    -- changes back to the same text.
    if type(config.text) ~= 'string' or
        (config.ref_table and config.ref_table[config.ref_value] ~= config.prev_value) then
      labels[config] = nil
      return update(self)
    end
    if config.text_drawable then return update(self) end

    local font = (config.font or (config.lang or G.LANG).font).FONT
    local last = labels[config]
    if last and last.font == font and last.text == config.text then
      config.text_drawable = last.drawable
      return update(self)
    end
    update(self)
    labels[config] = {font=font, text=config.text, drawable=config.text_drawable}
  end
end

return hud
