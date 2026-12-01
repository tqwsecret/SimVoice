-- 诊断日志上传（2.3.0 起）。开关在 App 里，主控经 poll 回应带下来：
--   response.log = {secs = 开关还剩几秒（0 = 关）, now = true/false（立即上传一次缓存）, gen = 日志归属代次}
-- 2.4.1：设备换了机主，主控把 gen 加 1；板子看到新 gen 就跳过缓存里的旧日志（前任的），上传时带上 gen。
-- 开着时每 60 秒把 log_tap 里新增的日志成批传到 /v1/device/log；「立即上传」把还没传过的一次传完。
-- 通话和发短信时不传（HTTPS 会影响通话），等空闲再补；连不上主控时留在缓存里（最多 300 行），网好了再传。
-- 主控回 keep=false（开关已关或已过期）就停。
local M = {}
local INTERVAL_MS = 60000
local BATCH_LINES, BATCH_BYTES = 40, 11000   -- nginx 单个请求体上限 16 KB
local TOPIC = "LOG_UPLOAD_KICK"

local tap_ok, tap = pcall(require, "log_tap")
if not tap_ok or type(tap) ~= "table" or type(tap.since) ~= "function" then tap = nil end

local deadline = nil      -- 开关到期（开机计时 ms）；nil = 关
local now_until = nil     -- 「立即上传」要传到的序号
local sent = 0            -- 已经传到的序号
local gen = nil           -- 日志归属代次（存在 fskv，重启后接着用）
pcall(function() gen = fskv.get("log_gen") end)
local requester, is_busy, is_online = nil, function() return false end, function() return true end

local function active()
    return (deadline ~= nil and mcu.ticks() < deadline) or now_until ~= nil
end

-- 主控带来的开关状态。
function M.on_poll(state)
    if type(state) ~= "table" or not tap then return end
    local new_gen = tonumber(state.gen)
    if new_gen and new_gen ~= gen then
        gen = new_gen
        pcall(fskv.set, "log_gen", new_gen)
        sent, now_until = tap.latest(), nil   -- 换机主之前的日志一行都不传
        log.info("LOG_UPLOAD", "new owner generation", new_gen)
    end
    local secs = tonumber(state.secs) or 0
    local was = deadline ~= nil and mcu.ticks() < deadline
    if secs > 0 then
        deadline = mcu.ticks() + math.min(secs, 86400) * 1000
        if not was then log.info("LOG_UPLOAD", "on", secs) end
    elseif deadline then
        deadline = nil
        log.info("LOG_UPLOAD", "off")
    end
    if state.now == true then
        now_until = tap.latest()
        log.info("LOG_UPLOAD", "upload now", now_until - sent)
    end
    if active() then sys.publish(TOPIC) end
end

-- 传一轮：把序号 sent 之后的（或「立即上传」要求的）日志成批传完。返回 false = 这轮传失败。
local function flush()
    local limit = tap.latest()
    if now_until and not (deadline and mcu.ticks() < deadline) then limit = now_until end
    while sent < limit do
        if is_busy() or not is_online() then return false end
        local lines, last, dropped = tap.since(sent, BATCH_LINES, BATCH_BYTES)
        if #lines == 0 then sent = limit; break end
        if dropped > 0 then
            -- 提示行额外加在批次前面（主控一批最多收 60 行，41 行没问题），不挤掉真正的日志，游标 last 不变
            table.insert(lines, 1, {t = lines[1].t, l = "W", m = "LOG_UPLOAD dropped " .. dropped .. " lines (buffer full)"})
        end
        -- 这一批读缓存和打代次是同一步（中间不让出），代次就是这批日志真正所属的机主。
        local batch_gen = gen
        local response = requester("log", {lines = lines, gen = batch_gen}, 20000)
        -- 等回复期间换了机主（on_poll 已把 sent 推到缓存末尾）：这一轮作废，不能把游标退回旧日志
        if gen ~= batch_gen then return true end
        if not response then return false end
        sent = last
        if response.keep == false then
            deadline, now_until = nil, nil
            return true
        end
    end
    if now_until and sent >= now_until then now_until = nil end
    return true
end

-- request(route, body, timeout) → decoded / nil；busy() → 通话或发短信中；online() → 有网。
function M.start(request, busy, online)
    if not tap or requester then return end
    requester = request
    if type(busy) == "function" then is_busy = busy end
    if type(online) == "function" then is_online = online end
    sys.taskInit(function()
        while true do
            sys.waitUntil(TOPIC, INTERVAL_MS)
            if active() then
                local ok = pcall(flush)
                if not ok then log.warn("LOG_UPLOAD", "flush error") end
            elseif deadline and mcu.ticks() >= deadline then
                deadline = nil
                log.info("LOG_UPLOAD", "expired")
            end
        end
    end)
end

return M
