-- 设备长连接（门铃）：Air780 的实现。协议和厂商无关，见 README.md 第 6 节。
-- 这条连接只传一个字节的心跳和「敲门」，业务仍走 HTTPS。连不上时 app_sms 继续用长轮询。
-- 【2026-11-18】服务器还会直接推「该用哪台语音服务器」：b"s<地址>\n"，收到后发 M.TOPIC "route"；
-- b"t" = App 点了「测速」，收到后发 M.TOPIC "probe"。
-- 跨国线路差时新建 HTTPS 常卡几分钟，已经连着的这条连接只要一个小包，切线路不用再等 poll。
local M = {}
M.TOPIC = "DEVICE_LINK_EVENT"  -- 敲门、连上、断开都发这个，poll 循环据此醒来

local PONG_TIMEOUT_MS = 20000
local STEP_TIMEOUT_MS = 20000
local TOPIC_INNER = "DEVICE_LINK_INNER"

local up = false
local running = false
local hb_ms = 120000
local generation = 0  -- close 后可能还有排队事件，用编号过滤旧 socket

function M.up() return up end
function M.running() return running end

-- 服务器可以随时调整心跳节奏，不用重新烧录。
function M.set_heartbeat(seconds)
    if type(seconds) == "number" and seconds >= 10 and seconds <= 3600 then hb_ms = seconds * 1000 end
end

local function run(base, ticket)
    local api_route = require "api_route"
    local host, port, hostport = api_route.host_port(base)
    if not host then return false end
    generation = generation + 1
    local mine = generation
    local head, upgraded, pending = "", false, ""
    local rxbuf = zbuff.create(256)

    local function handle(data)
        if not upgraded then
            head = head .. data
            local finish = head:find("\r\n\r\n", 1, true)
            if not finish then
                if #head > 1024 then sys.publish(TOPIC_INNER, "failed") end
                return
            end
            if not head:match("^HTTP/1%.1 101") then sys.publish(TOPIC_INNER, "failed"); return end
            upgraded = true
            sys.publish(TOPIC_INNER, "upgraded")
            data = head:sub(finish + 4)
        end
        -- 逐个字节解析：o=心跳回应，r=敲门，s...\n=线路推送（地址里也可能有 o、r，所以不能整段查找）。
        pending = pending .. data
        local i = 1
        while i <= #pending do
            local c = pending:sub(i, i)
            if c == "s" then
                local finish = pending:find("\n", i, true)
                if not finish then break end
                local host = pending:sub(i + 1, finish - 1)
                if #host <= 64 and host:match("^[%w%.%-]+$") then sys.publish(M.TOPIC, "route", host) end
                i = finish + 1
            else
                if c == "o" then sys.publish(TOPIC_INNER, "pong")
                elseif c == "r" then sys.publish(M.TOPIC, "ring")
                elseif c == "t" then sys.publish(M.TOPIC, "probe") end
                i = i + 1
            end
        end
        pending = pending:sub(i)
        if #pending > 80 then pending = "" end
    end

    local netc = socket.create((_G.NET_ADAPTER and _G.NET_ADAPTER()) or socket.dft() or socket.LWIP_GP, function(cb_netc, event, param)
        if mine ~= generation then return end
        -- 连接出错时事件带非 0 的 param（SIP 也这样判断）：立刻重连，不等下一次心跳才发现。
        if param ~= nil and param ~= 0 then
            sys.publish(TOPIC_INNER, "failed")
            return
        end
        if event == socket.ON_LINE then
            sys.publish(TOPIC_INNER, "online")
        elseif event == socket.EVENT then
            while true do
                local ok, length = socket.rx(cb_netc, rxbuf)
                if not ok then sys.publish(TOPIC_INNER, "failed"); return end
                if not length or length <= 0 then break end
                local data = rxbuf:toStr(0, rxbuf:used())
                rxbuf:del()
                handle(data)
            end
        elseif event == socket.CLOSED then
            sys.publish(TOPIC_INNER, "failed")
        end
    end)
    if not netc then return false end
    -- TLS 并校验主控证书（直连 server_ca.lua，国内中转 relay_ca.lua）：参数依次为 本地端口、是否 UDP、
    -- 是否 TLS、keepalive 三项（用默认）、服务器 CA。
    socket.config(netc, nil, false, true, nil, nil, nil, api_route.ca(base) or require("server_ca"))

    -- 网络换了（USB 桥接接上或断开）：这条连接已经没用，马上重连。
    local on_network = function() if mine == generation then sys.publish(TOPIC_INNER, "failed") end end
    sys.subscribe("EXLIB_NETDRV_NETWORK_STATUS", on_network)

    local function wait_for(what, timeout)
        local started = mcu.ticks()  -- 只比较差值：ticks 长时间运行后会回绕
        while true do
            local left = timeout - (mcu.ticks() - started)
            if left <= 0 then return false end
            local received, event = sys.waitUntil(TOPIC_INNER, left)
            if not received then return false end
            if event == "failed" then return false end
            if event == what then return true end
        end
    end

    local established = false
    -- 只有「连不上」才算这条路不通（交给 api_route 决定要不要换中转）；连上了但升级被拒是别的问题。
    local online = socket.connect(netc, host, port) and wait_for("online", STEP_TIMEOUT_MS)
    if online and socket.tx(netc, "GET /v1/device/link HTTP/1.1\r\nHost: " .. hostport
            .. "\r\nAuthorization: Bearer " .. ticket
            .. "\r\nConnection: Upgrade\r\nUpgrade: simvoice-link\r\n\r\n")
        and wait_for("upgraded", STEP_TIMEOUT_MS) then
        established = true
        up = true
        sys.publish("SERVER_CONTACT")   -- 4G 掉网自恢复用：到过主控
        log.info("LINK", "UP", "free", rtos.meminfo and rtos.meminfo("sys"))
        sys.publish(M.TOPIC, "up")
        while true do
            -- 心跳周期内只会收到多余的 pong 或断开；断开就立刻退出。
            local received, event = sys.waitUntil(TOPIC_INNER, hb_ms)
            if received and event == "failed" then break end
            if not received then
                if not socket.tx(netc, "p") or not wait_for("pong", PONG_TIMEOUT_MS) then break end
                sys.publish("SERVER_CONTACT")
            end
        end
    end

    sys.unsubscribe("EXLIB_NETDRV_NETWORK_STATUS", on_network)
    generation = generation + 1  -- 先让旧回调失效，再释放
    up = false
    socket.close(netc)
    socket.release(netc)
    log.warn("LINK", "DOWN", established and "after_up" or "connect_failed")
    if not online then api_route.report(base, "net") end
    sys.publish(M.TOPIC, "down")
    return established
end

-- 用 poll 拿到的一次性票据开连接。票据不写日志。
function M.open(base, ticket)
    if running then return end
    running = true
    sys.taskInit(function()
        local ok, result = pcall(run, base, ticket)
        running = false
        if not ok then
            up = false
            log.error("LINK", "TASK_ERROR", result)
            sys.publish(M.TOPIC, "down")
        end
    end)
end

return M
