-- The comments' text beside the page, in floats either side of it.
local config = require('pdf.config')
local util = require('pdf.util')
local N = {}

-- shown(st, cols): whether the comments' text goes beside the page in a
-- window cols wide: not when hidden (`m`), the PDF has none or the window is
-- narrow. share(): the columns they take from the page for each of theirs (both
-- sides when it sits right or left of the middle).
local function shown(st, cols)
  local w = config.notes_width
  return st.margin ~= false and st.commented and w > 0 and cols - 2 * w >= 20
end
local function share()
  return math.min(2, 1 / (1 - util.fraction(config.position[1])))
end

-- base(st, cols): the columns a zoom of 1 fits the page in: those the
-- comments leave at notes_width, whether or not they take that, so each
-- zoom step grows the page by the same factor, also as they give way.
function N.base(st, cols)
  return shown(st, cols) and cols - math.floor(config.notes_width * share()) or cols
end

-- margin(st, cols, rows, cpx, rpx): how many of a window's cols go to the
-- comments' text on each side of the page: none unless shown; and zoomed in,
-- only what the page leaves (none under notes_min_width), so they never
-- cover it. Fitting the width, only what leaves the page taller than the
-- window, so it scrolls by rows. Where the page leaves more room beside it,
-- they take that too, up to notes_max_width, all but notes_gutter columns
-- for their lines.
function N.margin(st, cols, rows, cpx, rpx)
  local w = config.notes_width
  if not shown(st, cols) then
    return 0
  end
  if not st.pw then
    return w
  end
  local k, base = share(), N.base(st, cols)
  -- room(n): the page's columns when the comments get n
  local function room(n)
    return cols - math.floor(n * k)
  end
  -- fits(r): whether the page fits r columns of room; page(r): its columns
  local fits, page
  if type(st.zoom) == 'number' then
    -- its width at its zoom, the room it has no matter (see base)
    page = function()
      return st.pw * math.min(base * cpx / st.pw, rows * rpx / st.ph) * st.zoom / cpx
    end
    fits = function(r)
      return page(r) <= r + 0.01
    end
  elseif room(0) * cpx * st.ph / st.pw <= rows * rpx then
    -- the whole width shows all of it: nothing to scroll anyway
    page = function(r)
      return math.min(r, rows * rpx * st.pw / st.ph / cpx)
    end
    fits = function()
      return true
    end
  else
    -- taller than the window at the room's width, which it fills
    page = function(r)
      return r
    end
    fits = function(r)
      return r * cpx * st.ph / st.pw > rows * rpx
    end
  end
  for n = w, config.notes_min_width, -1 do
    if fits(room(n)) then
      -- more, while the page leaves room for it and the lines
      while n < config.notes_max_width and n + 1 <= (cols - 20) / 2 and fits(room(n + 1))
        and room(n + 1) - page(room(n + 1)) >= config.notes_gutter * k do
        n = n + 1
      end
      return n
    end
  end
  return 0
end

local ns = vim.api.nvim_create_namespace('pdf.nvim')
vim.api.nvim_set_hl(0, 'PdfNote', { default = true, link = 'Normal' })
vim.api.nvim_set_hl(0, 'PdfLink', { default = true, link = 'Underlined' })

-- hl(color): the highlight group in color ("#rrggbb"), defined once: defining
-- one redraws the whole screen, too slow for each scroll step.
local colored = {}
function N.hl(color)
  local name = 'PdfNote' .. color:sub(2)
  if not colored[name] then
    vim.api.nvim_set_hl(0, name, { fg = color })
    colored[name] = true
  end
  return name
end

-- The left side's text is the right side's in a mirror: its lines end where
-- those start, and its connectors turn the other way.
local mirrored = {}
for a, b in pairs({ ['╮'] = '╭', ['╰'] = '╯', ['┐'] = '┌', ['┘'] = '└', ['┤'] = '├' }) do
  mirrored[a], mirrored[b] = b, a
end

-- Each side's text is in a float of its own beside the page, not in the
-- page's window: nvim redraws a changed row from its first change to its
-- last, and in one window that would cross the page and erase it.
local sides = {} -- win: { left = float, right = float }

-- Windows over a window's comments (an editor over its box): win: { [float]
-- = follow(sh), which moves it where they are drawn now }.
local over = {}

-- follow(win, float, f): f(sh) each time win's comments are drawn again (sh:
-- what win shows), while float is open.
function N.follow(win, float, f)
  over[win] = over[win] or {}
  over[win][float] = f
end

-- Rows held for comments being edited over their boxes: win: { [id] = n },
-- that comment's box n lines tall whatever its text, so the others are
-- placed around its editor, not under it.
local held = {}

-- hold(win, id, n): hold n lines for comment id beside win's page (nil: let
-- go), drawing win's comments again when that changes.
function N.hold(win, id, n)
  held[win] = held[win] or {}
  if held[win][id] == n then
    return
  end
  held[win][id] = n
  local sh = require('pdf.view').shown[win]
  if sh and vim.api.nvim_win_is_valid(win) then
    N.draw(win, sh)
  end
end

-- covered(win): whether a window is over win's comments; its rows then must
-- not roll, which would move it too, where nvim does not know.
function N.covered(win)
  for f in pairs(over[win] or {}) do
    if vim.api.nvim_win_is_valid(f) then
      return true
    end
    over[win][f] = nil
  end
  return false
end

-- unnote(win): close win's floats for its comments' text.
function N.unnote(win)
  for _, f in pairs(sides[win] or {}) do
    if vim.api.nvim_win_is_valid(f) then
      vim.api.nvim_win_close(f, true)
    end
  end
  sides[win] = nil
end

-- beside(win, side, col, width): side's float over win's columns col on, of
-- width, cleared; its buffer, or nil when it has no room.
local function beside(win, side, col, width)
  sides[win] = sides[win] or {}
  local f = sides[win][side]
  if width < 1 then
    if f and vim.api.nvim_win_is_valid(f) then
      vim.api.nvim_win_close(f, true)
    end
    sides[win][side] = nil
    return
  end
  local height = vim.api.nvim_win_get_height(win)
  local config = { relative = 'win', win = win, row = 0, col = col, width = width, height = height }
  if f and vim.api.nvim_win_is_valid(f) then
    vim.api.nvim_win_set_config(f, config)
  else
    local buf = vim.api.nvim_create_buf(false, true)
    f = vim.api.nvim_open_win(buf, false, vim.tbl_extend('force', config, {
      focusable = false, mouse = false, style = 'minimal', zindex = 1, noautocmd = true,
    }))
    vim.wo[f].winhighlight = 'NormalFloat:Normal'
    sides[win][side] = f
  end
  local buf = vim.api.nvim_win_get_buf(f)
  vim.api.nvim_buf_clear_namespace(buf, ns, 0, -1)
  if vim.api.nvim_buf_line_count(buf) ~= height then
    vim.api.nvim_buf_set_lines(buf, 0, -1, false, vim.fn['repeat']({ '' }, height))
  end
  return buf
end

-- clip(lines, most): at most most of lines, the last ending in … when there
-- are more
local function clip(lines, most)
  if #lines <= most then
    return lines
  end
  lines = vim.list_slice(lines, 1, most)
  local w = vim.fn.strdisplaywidth(lines[most])
  lines[most] = vim.fn.strcharpart(lines[most], 0, w - 1):gsub('[%s%p]+$', '') .. '…'
  return lines
end

-- place(items, height): each of a side's items, top to bottom ({ row: of what
-- it is on, text: its lines, hold: rows held for it }), its box:
-- .lines, at most notes_lines of its text, or fewer when that leaves them all
-- within height rows (hold lines, if held); .t, its top,
-- in order and apart, within height when they fit and, all told, as near as
-- they can be to each first line on its row (least squares: runs of boxes
-- that would overlap go where their rows are on average); .into, the row its
-- line goes into it, its own row when the box is there.
local function place(items, height)
  local most = config.notes_lines
  if most <= 0 then
    most = 1
    for _, it in ipairs(items) do
      most = math.max(most, #it.text)
    end
  end
  local function rows(most)
    local n = 0
    for _, it in ipairs(items) do
      n = n + (it.hold or math.max(math.min(#it.text, most), 1)) + 2
    end
    return n
  end
  while most > 1 and rows(most) > height do
    most = most - 1
  end
  -- with the rows of the boxes above each taken out, the tops must only not
  -- go up: pool adjacent ones that would
  local above, runs = 0, {}
  for i, it in ipairs(items) do
    it.lines = clip(#it.text > 0 and it.text or { '' }, it.hold or most)
    while it.hold and #it.lines < it.hold do
      it.lines[#it.lines + 1] = ''
    end
    it.above = above
    above = above + #it.lines + 2
    runs[#runs + 1] = { sum = it.row - 1 - it.above, n = 1, from = i }
    while #runs > 1 and runs[#runs - 1].sum / runs[#runs - 1].n > runs[#runs].sum / runs[#runs].n do
      local last = table.remove(runs)
      runs[#runs].sum, runs[#runs].n = runs[#runs].sum + last.sum, runs[#runs].n + last.n
    end
  end
  for _, run in ipairs(runs) do
    local t = math.max(math.min(math.floor(run.sum / run.n + 0.5), height - above), 0)
    for i = run.from, run.from + run.n - 1 do
      local it = items[i]
      it.t = t + it.above
      it.into = math.max(math.min(it.row, it.t + #it.lines), it.t + 1)
    end
  end
end

-- route(items): for each item whose line goes up or down to its box, .lane,
-- how many columns left of the boxes its vertical runs (from 0), so that no
-- two lines cross: right of the lines whose start it passes, left of those
-- whose end it passes.
local function route(items)
  local bent = vim.tbl_filter(function(it) return it.into ~= it.row end, items)
  local nearer = {} -- { a, b }: a's lane nearer the boxes than b's
  for _, a in ipairs(bent) do
    a.lane = 0
    local lo, hi = math.min(a.row, a.into), math.max(a.row, a.into)
    for _, b in ipairs(bent) do
      if b ~= a and b.row ~= a.row and b.row >= lo and b.row <= hi then
        nearer[#nearer + 1] = { a, b }
      end
      if b ~= a and b.into >= lo and b.into <= hi then
        nearer[#nearer + 1] = { b, a }
      end
    end
  end
  for _ = 1, #bent do
    for _, n in ipairs(nearer) do
      n[2].lane = math.max(n[2].lane, n[1].lane + 1)
    end
  end
end

-- draw(win, sh): the comments on the pages win shows (sh: what it shows) as
-- text beside them, each in a box in its colour, placed by place() over all
-- of the window's rows, a line in that colour from the row of where it is. A
-- line that has to go up or down to its box does so in a lane of its own
-- (route()), so lines never cross or merge. A link in the text is underlined
-- (PdfLink) and carries its url, so the terminal opens all of it though the
-- box breaks it over lines; sh.words has each row's words for a click on
-- one (N.link()).
-- Laid out as on the right, then mirrored for the left.
local function draw(win, sh)
  if not sh or not vim.api.nvim_win_is_valid(win) then
    return N.unnote(win)
  end
  sh.noted, sh.boxes, sh.layout = { left = {}, right = {} }, {}, nil
  sh.words = { left = {}, right = {} }
  if sh.margin == 0 then
    return N.unnote(win)
  end
  local info = vim.fn.getwininfo(win)[1]
  local b = sh.box
  local cols = info.width - info.textoff
  local first = b.row - info.winrow -- the page's first row in the window
  local left = b.col - info.wincol - info.textoff -- the page's first column
  local past = { right = left + b.w, left = cols - left } -- the column past it
  local to = cols - sh.margin + 1 -- the text's column
  local bufs = {
    left = beside(win, 'left', info.textoff, left),
    right = beside(win, 'right', info.textoff + past.right, cols - past.right),
  }
  -- put(side, row, col, s, hl, m, w): s at row and col as laid out on the
  -- right; on the left, w (s's width when none) wide, ending where it starts
  local function put(side, row, col, s, hl, m, w)
    if row < 0 or row >= info.height or not bufs[side] then
      return
    end
    if side == 'left' then
      w = w or vim.fn.strdisplaywidth(s)
      if not m then
        s = vim.fn.join(vim.tbl_map(function(c) return mirrored[c] or c end, vim.fn.reverse(vim.fn.split(s, '\\zs'))), '')
      end
      col = cols - col - w
    else
      col = col - past.right
    end
    vim.api.nvim_buf_set_extmark(bufs[side], ns, row, 0,
      { virt_text = { { s, hl } }, virt_text_win_col = col, virt_text_pos = 'overlay' })
    sh.noted[side][row] = m or sh.noted[side][row]
  end
  local found = {} -- the comments of the pages shown, top to bottom
  local pages = vim.tbl_keys(sh.pages)
  table.sort(pages)
  for _, n in ipairs(pages) do
    for _, m in ipairs(sh.pages[n].marks) do
      found[#found + 1] = vim.tbl_extend('force', m, { top = sh.pages[n].top, page = n })
    end
  end
  local width = sh.margin - 4 -- of the text in a box, a column of room each side
  local on = { left = {}, right = {} } -- each side's items, as place() takes them
  for _, m in ipairs(found) do
    local row = first + math.floor((m.top + m.y * sh.scale - sh.py) / sh.rpx)
    if row >= first and row < first + b.h then
      local text, parts = util.wrap(util.text(m.content), width)
      table.insert(on[m.side], { m = m, row = row, text = text, parts = parts, hold = (held[win] or {})[m.id] })
    end
  end
  local bar = string.rep('─', sh.margin - 2)
  sh.layout = { textoff = info.textoff, to = to, first = first, cols = cols, width = width }
  -- Each line of a comment's text in pieces ({ col: in the line, s, url: of
  -- a link's }). A link's piece is its float's own text under a mark with
  -- its url, which only real text can carry; the rest is virtual text over
  -- empty lines. The lines are set before anything is marked: setting them
  -- after would move the marks.
  local base = { left = cols - to - 1 - width, right = to + 1 - past.right } -- the text's column in its float
  for side, items in pairs(on) do
    place(items, info.height)
    route(items)
    local lines = vim.fn['repeat']({ '' }, info.height)
    for _, it in ipairs(items) do
      it.pieces = {}
      for i, l in ipairs(it.lines) do
        local pieces, at = {}, 0
        for _, p in ipairs(it.parts[i] or {}) do
          local url = util.link(p.word)
          if url and p.col >= at then
            pieces[#pieces + 1] = { col = at, s = vim.fn.strcharpart(l, at, p.col - at) }
            pieces[#pieces + 1] = { col = p.col, s = vim.fn.strcharpart(l, p.col, p.w), url = url }
            at = p.col + p.w
          end
        end
        pieces[#pieces + 1] = { col = at, s = vim.fn.strcharpart(l, at) }
        it.pieces[i] = pieces
        local row = it.t + i
        if row >= 0 and row < info.height then
          local line = lines[row + 1]
          for _, piece in ipairs(pieces) do
            if piece.url and piece.s ~= '' then
              line = line .. string.rep(' ', math.max(base[side] + piece.col - vim.fn.strdisplaywidth(line), 0))
              piece.byte = #line
              line = line .. piece.s
            end
          end
          lines[row + 1] = line
        end
      end
    end
    local buf = bufs[side]
    if buf and not vim.deep_equal(vim.api.nvim_buf_get_lines(buf, 0, -1, false), lines) then
      vim.api.nvim_buf_set_lines(buf, 0, -1, false, lines)
    end
  end
  -- write(side, row, piece, m): a piece of comment m's text on row.
  local function write(side, row, piece, m)
    if row < 0 or row >= info.height or not bufs[side] then
      return
    end
    sh.noted[side][row] = m
    if piece.byte then
      vim.api.nvim_buf_set_extmark(bufs[side], ns, row, piece.byte,
        { end_col = piece.byte + #piece.s, hl_group = 'PdfLink', url = piece.url })
    elseif piece.s ~= '' then
      vim.api.nvim_buf_set_extmark(bufs[side], ns, row, 0, {
        virt_text = { { piece.s, piece.url and 'PdfLink' or 'PdfNote' } },
        virt_text_win_col = base[side] + piece.col, virt_text_pos = 'overlay',
      })
    end
  end
  for side, items in pairs(on) do
    local from = past[side]
    for _, it in ipairs(items) do
      local m, t = it.m, it.t
      local hl = N.hl(m.color)
      sh.boxes[m.id] = { side = side, t = t, hl = hl, height = #it.lines }
      put(side, t, to - 1, '┌' .. bar .. '┐', hl)
      for i, l in ipairs(it.lines) do
        put(side, t + i, to - 1, t + i == it.into and '┤' or '│', hl)
        for _, piece in ipairs(it.pieces[i]) do
          write(side, t + i, piece, m)
        end
        sh.words[side][t + i] = it.parts[i]
        put(side, t + i, cols - 1, '│', hl)
      end
      put(side, t + #it.lines + 1, to - 1, '└' .. bar .. '┘', hl)
      if it.into == it.row then
        put(side, it.row, from, string.rep('─', to - 1 - from), hl)
      else
        local lane = math.max(to - 2 - it.lane, math.min(from + 1, to - 2), from)
        local down = it.into > it.row
        put(side, it.row, from, string.rep('─', lane - from) .. (down and '╮' or '╯'), hl)
        for r = math.min(it.row, it.into) + 1, math.max(it.row, it.into) - 1 do
          put(side, r, lane, '│', hl)
        end
        put(side, it.into, lane, (down and '╰' or '╭') .. string.rep('─', to - 2 - lane), hl)
      end
    end
  end
end

-- link(sh, side, row, col): the link under column col of the window (from
-- 0) on row of side's comments, as sh has them drawn; nil when none.
function N.link(sh, side, row, col)
  local l, parts = sh.layout, sh.words and sh.words[side][row]
  if not l or not parts then
    return
  end
  local from = side == 'left' and l.cols - l.to - 1 - l.width or l.to + 1
  col = col - l.textoff - from
  for _, p in ipairs(parts) do
    if col >= p.col and col < p.col + p.w then
      return util.link(p.word)
    end
  end
end

function N.draw(win, sh)
  draw(win, sh)
  if N.covered(win) and sh then
    for _, f in pairs(over[win]) do
      f(sh)
    end
  end
end

-- box(sh, id, at): where to edit in place the comment id of the window sh
-- is what it shows: over its box beside the page; with no id, a new one's,
-- right of the row of at ({ page, y }). { row, col: its border's corner in
-- the window, width, height: inside it, hl: its border's highlight, nil for
-- a new one }; nil when the comment has no box shown, or there is no room.
function N.box(sh, id, at)
  local l = sh and sh.layout
  if not l then
    return
  end
  local box = id and sh.boxes[id]
  if not box then
    local g = at and sh.pages[at.page]
    if id or not g then
      return
    end
    local row = l.first + math.floor((g.top + at.y * sh.scale - sh.py) / sh.rpx)
    box = { side = 'right', t = math.max(row - 1, 0), height = 1 }
  end
  return {
    row = box.t, col = l.textoff + (box.side == 'right' and l.to - 1 or 0), width = sh.margin - 2,
    height = box.height, hl = box.hl,
  }
end

-- clear(win): take win's comments' text off the screen, to draw it again
-- where the page's rows move it: the marks, and the links' own text.
function N.clear(win)
  for _, f in pairs(sides[win] or {}) do
    local buf = vim.api.nvim_win_get_buf(f)
    vim.api.nvim_buf_clear_namespace(buf, ns, 0, -1)
    local lines = vim.api.nvim_buf_get_lines(buf, 0, -1, false)
    if table.concat(lines) ~= '' then
      vim.api.nvim_buf_set_lines(buf, 0, -1, false, vim.fn['repeat']({ '' }, #lines))
    end
  end
end

return N
