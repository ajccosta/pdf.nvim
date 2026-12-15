-- Which files open as pages: PDFs, and images (config.images).
local config = require('pdf.config')
local F = {}

local function extensions()
  return { 'pdf', unpack(config.images) }
end

-- opens(path): whether path is a file pdf.nvim opens, by its extension.
function F.opens(path)
  local ext = path:match('%.([^./]+)$')
  return ext ~= nil and vim.tbl_contains(extensions(), ext:lower())
end

-- view(path): the zoom path opens at, with no view of it kept: an image's
-- whole, a PDF's width.
function F.view(path)
  local ext = (path:match('%.([^./]+)$') or ''):lower()
  return vim.tbl_contains(config.images, ext) and config.image_view or config.view
end

local group = vim.api.nvim_create_augroup('pdf.nvim.files', {})

-- claim(): open those files in pdf.nvim from now on, instead of reading them
-- as text; again when setup changes config.images.
function F.claim()
  vim.api.nvim_clear_autocmds({ group = group })
  local pattern = {}
  for _, ext in ipairs(extensions()) do
    vim.list_extend(pattern, { '*.' .. ext, '*.' .. ext:upper() })
  end
  vim.api.nvim_create_autocmd('BufReadCmd', {
    group = group,
    pattern = pattern,
    callback = function(ev)
      require('pdf').open(ev.buf)
    end,
  })
end

return F
