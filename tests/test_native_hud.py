"""Exercise the blind display's per-tick layout and in-place text changes."""

import pytest
from lupa.lua51 import LuaRuntime

from balatro_horizons.config import ROOT


@pytest.fixture
def hud():
    lua = LuaRuntime()
    lua.execute("""
      G = {HUD_blind={}, LANG={font={FONT={}}}}
      created, updates = 0, 0
      UIElement = {}
      function UIElement:update_text()
        updates = updates + 1
        local c = self.config
        if not c.text_drawable then
          created = created + 1
          c.text_drawable = {value=c.text, font=(c.font or G.LANG.font).FONT}
        end
        if c.ref_table and c.prev_value ~= c.ref_table[c.ref_value] then
          c.prev_value = c.ref_table[c.ref_value]
          c.text_drawable.value = tostring(c.prev_value)
        end
      end
      function layout(node)
        node.config.text_drawable = nil
        UIElement.update_text(node)
        return node.config.text_drawable
      end
      node = {UIBox=G.HUD_blind, config={text='Score'}}
    """)
    lua.execute((ROOT / "native/patches/horizons_hud.lua").read_text()).install()
    return lua.execute


def test_idle_layout_keeps_updating_without_allocating_per_tick(hud):
    hud("""
      for i=1,3600 do layout(node) end
      assert(created == 1 and updates == 3600)
      local other = {UIBox=G.HUD_blind, config={text='Score'}}
      assert(layout(other) ~= layout(node))
      G.HUD_blind = {}
      assert(layout(node) ~= layout(node))
    """)


def test_text_font_and_reference_changes_invalidate_the_drawable(hud):
    hud("""
      local first = layout(node)
      node.config.font = {FONT={}}
      local second = layout(node)
      assert(first ~= second and second.font == node.config.font.FONT)
      node.config.text = '300'
      local score = layout(node)
      assert(score.value == '300' and score ~= second)
      node.config.ref_table, node.config.ref_value = {chips=400}, 'chips'
      UIElement.update_text(node)
      assert(score.value == '400')
      node.config.ref_table = nil
      assert(layout(node).value == '300')
    """)


def test_cache_releases_removed_labels(hud):
    hud("""
      local weak = setmetatable({layout(node)}, {__mode='v'})
      node = nil
      collectgarbage('collect')
      collectgarbage('collect')
      assert(weak[1] == nil)
    """)
