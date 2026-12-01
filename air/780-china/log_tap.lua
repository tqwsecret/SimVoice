-- 把脚本日志留一份（环形缓存：8000 最近 300 行，780 最近 80 行）：
--   1. 桥接程序窗口打开时经 USB 发给它显示（原有功能）；
--   2. App 打开「诊断日志」开关或点「立即上传」时，由 log_upload 成批传到主控（2.3.0 起）。
-- 只收 Lua 脚本自己的日志，底层固件的日志（dns_run、D/net 等）不在这里。
-- 进缓存前就打码，USB 和上传看到的都是打过码的：
--   - 含凭据的行只留标签；
--   - 收到的短信内容不留（smsCallback 只留标签和时间）；
--   - 7 位以上的数字串（电话号码、IMEI 等，含带空格 / 横线 / 括号的写法）只留后 4 位。
local M = {}
-- 缓存行数按板型：8000 有外挂 PSRAM，留 300 行；780 的 Lua 内存只有 128 KB，只留 80 行。
local board_ok, board = pcall(require, "board_profile")
local MAX_LINES = (board_ok and type(board) == "table" and board.wifi) and 300 or 80
local MAX_LENGTH = 240
local ring, first, seq = {}, 1, 0     -- ring[i] = {seq, t, l, m}；first = 最旧一条的下标
local sender = nil
local raw = log

local SECRETS = {"auth", "passw", "token", "ticket", "bearer", "digest", "device_key", "nonce", "cookie", "secret",
                 "claim_code", "[claim"}
-- 这些标签的行只留前两段（标签和时间），后面是短信内容或号码。
local CONTENT_TAGS = {smsCallback = true}
-- 通话统计行全是计数（收发包数、字节数），没有号码；整行打码会把「231 0 0」连成一串打掉，
-- 排查断话时就看不到收没收到语音包。这些标签（第二段）不做号码打码。
local STATS_TAGS = {RTP_STATS = true, RTP_DELTA = true, RTP_RX_DETAIL = true, RTP_ENGINE_DETAIL = true,
                    CC_PCM_STATS = true, CC_PCM_RX_DETAIL = true}

-- 号码可能带空格、横线、括号（+86 138 0013 8000、(416) 555-1234）：一串「数字和这些分隔符」里数字够 7 位就整串打码，
-- 只留最后 4 位数字。
local function mask_numbers(line)
    return (line:gsub("%+?%(?%d[%d%-%(%) ]*%d", function(run)
        local digits = run:gsub("%D", "")
        if #digits < 7 then return run end
        -- 末尾的空格不算号码，原样留着
        local tail = run:match("(%s*)$")
        return "***" .. digits:sub(-4) .. tail
    end))
end

local function stamp()
    local now = os.time()
    if now and now > 1700000000 then return os.date("%m-%d %H:%M:%S", now) end
    return "+" .. tostring(mcu.ticks() // 1000) .. "s"
end

local function capture(level, ...)
    local count = select("#", ...)
    local parts = {}
    for i = 1, count do parts[i] = tostring((select(i, ...))) end
    if CONTENT_TAGS[parts[1]] then
        parts = {parts[1], parts[2] or "", "(content hidden)"}
    end
    local line = table.concat(parts, " ")
    local lower = line:lower()
    for _, word in ipairs(SECRETS) do
        if lower:find(word, 1, true) then line = tostring(parts[1]) .. " (hidden)"; break end
    end
    -- 第二段形如 "RTP_STATS tx/rx/lost"：取第一个词当标签。
    local tag = parts[1] == "VOICE" and tostring(parts[2] or ""):match("^(%S+)")
    if not (tag and STATS_TAGS[tag]) then line = mask_numbers(line) end
    if #line > MAX_LENGTH then line = line:sub(1, MAX_LENGTH) end
    -- 以序号为下标存，挤掉最旧的那条时把它置空（不用 table.remove，避免每行都搬动 300 个元素）。
    seq = seq + 1
    local index = seq
    ring[index] = {seq, stamp(), level, line}
    if index - first + 1 > MAX_LINES then
        ring[first] = nil
        first = first + 1
    end
    if sender then pcall(sender, level .. " " .. line) end
end

local function wrap(level, short)
    return function(...)
        raw[level](...)
        pcall(capture, short, ...)
    end
end

log = setmetatable({debug = wrap("debug", "D"), info = wrap("info", "I"), warn = wrap("warn", "W"), error = wrap("error", "E")},
    {__index = raw})

-- 最新一条的序号（没有日志时为 0）。
function M.latest() return seq end
-- 缓存里最旧一条的序号。
function M.oldest() return first end

-- 取序号大于 after 的日志，最多 max 行、总长不超过 max_bytes。返回 {t,l,m} 列表和最后一条的序号。
-- after 比缓存里最旧的还旧（中间被挤掉了）时，从最旧的开始，dropped 返回被挤掉的行数。
function M.since(after, max, max_bytes)
    local start = math.max(after + 1, first)
    local dropped = math.max(0, first - (after + 1))
    local out, last, bytes = {}, after, 0
    for index = start, seq do
        local item = ring[index]
        if item then
            local size = #item[4] + 40
            if #out >= max or (#out > 0 and bytes + size > max_bytes) then break end
            out[#out + 1] = {t = item[2], l = item[3], m = item[4]}
            bytes = bytes + size
            last = item[1]
        end
    end
    return out, last, dropped
end

-- 连上桥接程序时先补发缓存里的日志，开机阶段的问题也能看到。
function M.attach(send)
    if sender then return end
    sender = send
    for index = first, seq do
        local item = ring[index]
        if item then pcall(send, item[3] .. " " .. item[4]) end
    end
end

function M.detach() sender = nil end

return M
