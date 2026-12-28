function Linemode:size_and_mtime()
	local time = math.floor(self._file.cha.mtime or 0)
	if time == 0 then
		time = ""
	elseif os.date("%Y", time) == os.date("%Y") then
		time = os.date("%b %d %H:%M", time)
	else
		time = os.date("%b %d  %Y", time)
	end

	local size = self._file:size()
	local size_str = size and ya.readable_size(size) or ""
	return string.format("%5s %12s", size_str, time)
end

require("copy-file-contents"):setup {
	append_char = "\n",
	notification = true,
}

require("downloads-sort"):setup()

require("git"):setup {
	-- Order of status signs showing in the linemode
	order = 900,
}

-- Keybinding hints in the header, right side (before the selection counter).
-- Hidden on narrow terminals so it never squeezes the cwd.
local HINTS = "vV visual  y copy  cC copy content  x cut  pP paste  d trash  , sort  F2 rename  oO open  z fzf  F1 help"
local HINTS_MIN_WIDTH = 150

Header:children_add(function(self)
	if self._area.w < HINTS_MIN_WIDTH then
		return ""
	end
	return ui.Line { ui.Span(HINTS):fg("darkgray"), "  " }
end, 500, Header.RIGHT)
