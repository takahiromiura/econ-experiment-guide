-- HTML サイト出力の表について、各列の内容幅（日本語全角・英数字半角・インラインコード幅）から
-- 列幅比率を自動算出し、狭い画面でも安全に閲覧できるスクロールラッパーを付与する。
--
-- 前提:
--   _quarto.yml で `format.html.tbl-colwidths: false` を指定しているため、
--   明示的な `tbl-colwidths` 指定のない表は `colspec[2] == nil` でこのフィルタに渡される。
--   個別に `: {tbl-colwidths="[24,76]"}` などで列幅が指定された表はそのまま尊重する。

-- 文字コードポイントから視覚的な文字幅（全角 1 文字 ≒ 17.2px を 1.0em 基準）を推定する
local function char_width(cp, in_code)
  if cp <= 0x7F then
    -- code は font-size: 0.88em の等幅（~8.2px ≒ 0.48em）、通常英数字は ~8.5px ≒ 0.50em
    return in_code and 0.48 or 0.50
  end
  -- 半角カタカナ
  if cp >= 0xFF61 and cp <= 0xFF9F then
    return 0.50
  end
  -- 全角（CJK 記号・かな・漢字・全角英数記号）
  if (cp >= 0x3000 and cp <= 0x30FF)
    or (cp >= 0x3400 and cp <= 0x9FFF)
    or (cp >= 0xF900 and cp <= 0xFAFF)
    or (cp >= 0xFF01 and cp <= 0xFF60)
    or (cp >= 0xFFE0 and cp <= 0xFFE6) then
    return in_code and 0.88 or 1.0
  end
  -- その他（ダッシュ・矢印・ギリシャ文字・引用符など）
  return 0.85
end

local function string_width(s, in_code, mult)
  local w = 0.0
  for _, cp in utf8.codes(s) do
    w = w + char_width(cp, in_code)
  end
  return w * mult
end

-- インライン要素列から最大行幅（em）を算出する
local function inlines_max_width(inlines, is_header)
  local max_line = 0.0
  local cur_line = 0.0

  local function walk(list, bold, header)
    for _, el in ipairs(list) do
      local t = el.t
      if t == "Str" then
        -- 見出しは zephyr テーマで大文字・太字が掛かるため少し広めに見積もる
        local mult = header and 1.08 or (bold and 1.04 or 1.0)
        cur_line = cur_line + string_width(el.text, false, mult)
      elseif t == "Space" then
        cur_line = cur_line + 0.32
      elseif t == "SoftBreak" then
        cur_line = cur_line + 0.32
      elseif t == "LineBreak" then
        if cur_line > max_line then max_line = cur_line end
        cur_line = 0.0
      elseif t == "Code" then
        -- インラインコードは左右パディング分（~11px ≒ 0.65em）を加算
        cur_line = cur_line + string_width(el.text, true, 1.0) + 0.65
      elseif t == "Strong" then
        walk(el.content, true, header)
      elseif t == "Emph" or t == "Underline" or t == "Strikeout"
        or t == "Superscript" or t == "Subscript" or t == "SmallCaps"
        or t == "Span" or t == "Link" or t == "Quoted" or t == "Cite" then
        if el.content then
          walk(el.content, bold, header)
        end
      elseif t == "Math" then
        cur_line = cur_line + string_width(el.text, false, 0.85)
      end
    end
  end

  walk(inlines, is_header, is_header)
  if cur_line > max_line then max_line = cur_line end
  return max_line
end

-- セル内ブロック列の最大表示幅（em）を算出する
local function cell_width(cell, is_header)
  local max_w = 0.0
  for _, blk in ipairs(cell.contents) do
    local t = blk.t
    if t == "Plain" or t == "Para" then
      local w = inlines_max_width(blk.content, is_header)
      if w > max_w then max_w = w end
    elseif t == "CodeBlock" then
      for line in (blk.text .. "\n"):gmatch("(.-)\n") do
        local w = string_width(line, true, 1.0) + 1.0
        if w > max_w then max_w = w end
      end
    else
      local txt = pandoc.utils.stringify(blk)
      local w = string_width(txt, false, is_header and 1.04 or 1.0)
      if w > max_w then max_w = w end
    end
  end
  return max_w
end

-- 各列の最大内容幅（em）から最適な幅比率（0〜1, 合計 1.0）を計算する
local function compute_col_ratios(max_w)
  local ncols = #max_w
  -- 実測テーブル幅 761px / 全角 1 文字実効幅 17.2px ≒ 44.2em
  local target_em = 44.5
  local pad_em = 2.0      -- セル左右余白（27.2px ≒ 1.58em）+ 泣き別れ防止の余裕（~0.42em）

  local nat = {}
  local total_nat = 0.0
  for j = 1, ncols do
    nat[j] = max_w[j] + pad_em
    total_nat = total_nat + nat[j]
  end

  local raw = {}
  if total_nat <= target_em then
    for j = 1, ncols do
      raw[j] = nat[j] / total_nat
    end
  else
    local widths = {}
    local remaining = {}
    for j = 1, ncols do
      widths[j] = 0.0
      remaining[j] = j
    end
    local rem_em = target_em

    -- 短いラベル・ステータス列（12.5em ≒ 約 28% 以下）は、残り列に十分な幅が残る限り
    -- 1 行で収まる自然幅を確保する
    local changed = true
    while changed and #remaining > 1 do
      changed = false
      table.sort(remaining, function(a, b) return nat[a] < nat[b] end)
      local s = remaining[1]
      local avg_others = (rem_em - nat[s]) / (#remaining - 1)
      if nat[s] <= 12.5 and avg_others >= math.max(11.0, nat[s]) then
        widths[s] = nat[s]
        rem_em = rem_em - nat[s]
        table.remove(remaining, 1)
        changed = true
      end
    end

    -- 残りの長い列には、極端な偏りを防ぐため緩やかなべき乗（0.65 乗）で幅を配分する
    local wsum = 0.0
    local weights = {}
    for _, j in ipairs(remaining) do
      local wt = (max_w[j] + pad_em) ^ 0.65
      weights[j] = wt
      wsum = wsum + wt
    end
    for _, j in ipairs(remaining) do
      widths[j] = rem_em * (weights[j] / wsum)
    end

    local tot = 0.0
    for j = 1, ncols do tot = tot + widths[j] end
    for j = 1, ncols do raw[j] = widths[j] / tot end
  end

  -- 整数パーセントに丸め（下限 8%）、合計が 100% になるよう最長列で調整
  local pcts = {}
  local sum_pct = 0
  local idx_max = 1
  for j = 1, ncols do
    local p = math.max(8, math.floor(raw[j] * 100 + 0.5))
    pcts[j] = p
    sum_pct = sum_pct + p
    if p > pcts[idx_max] then idx_max = j end
  end
  pcts[idx_max] = pcts[idx_max] + (100 - sum_pct)

  local ratios = {}
  for j = 1, ncols do
    ratios[j] = pcts[j] / 100.0
  end
  return ratios
end

function Table(tbl)
  -- HTML サイト出力時のみ適用（revealjs スライドや PDF には影響させない）
  if not quarto.doc.is_format("html") or quarto.doc.is_format("revealjs") then
    return nil
  end

  local ncols = #tbl.colspecs
  if ncols < 2 then
    return nil
  end

  -- 明示的な列幅指定（: {tbl-colwidths="[...]"}）やオプトアウトクラスがある場合は幅計算をスキップ
  local has_explicit_width = false
  for j = 1, ncols do
    if tbl.colspecs[j][2] ~= nil then
      has_explicit_width = true
      break
    end
  end

  local opt_out = tbl.attr and tbl.attr.classes:includes("no-auto-width")

  if not has_explicit_width and not opt_out then
    local max_w = {}
    for j = 1, ncols do max_w[j] = 0.0 end

    local has_span = false
    local function scan_rows(rows, is_header)
      for _, row in ipairs(rows) do
        local col_idx = 1
        for _, cell in ipairs(row.cells) do
          if (cell.col_span and cell.col_span > 1) or (cell.row_span and cell.row_span > 1) then
            has_span = true
            return
          end
          if col_idx <= ncols then
            local w = cell_width(cell, is_header)
            if w > max_w[col_idx] then
              max_w[col_idx] = w
            end
          end
          col_idx = col_idx + 1
        end
      end
    end

    if tbl.head and tbl.head.rows then
      scan_rows(tbl.head.rows, true)
    end
    if not has_span and tbl.bodies then
      for _, body in ipairs(tbl.bodies) do
        if body.head then scan_rows(body.head, true) end
        if body.body then scan_rows(body.body, false) end
        if has_span then break end
      end
    end
    if not has_span and tbl.foot and tbl.foot.rows then
      scan_rows(tbl.foot.rows, false)
    end

    if not has_span then
      local ratios = compute_col_ratios(max_w)
      local new_colspecs = {}
      for j = 1, ncols do
        new_colspecs[j] = { tbl.colspecs[j][1], ratios[j] }
      end
      tbl.colspecs = new_colspecs
    end
  end

  -- 狭い画面でもキーボード・スワイプで安全に閲覧できるようスクロール領域でラップする
  local label = "表"
  if tbl.caption and tbl.caption.long and #tbl.caption.long > 0 then
    local cap_txt = pandoc.utils.stringify(tbl.caption.long):gsub("^%s+", ""):gsub("%s+$", "")
    if cap_txt ~= "" then
      label = cap_txt
    end
  end

  local wrapper_attr = pandoc.Attr(
    "",
    { "table-responsive-wrap" },
    { tabindex = "0", role = "region", ["aria-label"] = label }
  )
  return pandoc.Div({ tbl }, wrapper_attr)
end
