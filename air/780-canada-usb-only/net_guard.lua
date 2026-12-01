-- 业务出口守卫（2.1.0 起，替代 wifi_only_guard）。设计见 README.md 5.4。
-- 任何时刻只有一张网卡承载业务（主控 HTTPS、长连接、SIP、RTP、DNS、对时、升级），由 net_manager 选定后 set_current。
--   - 没指定网卡、或写死 Wi‑Fi（LWIP_STA）的调用：改到当前出口（老代码到处写 LWIP_STA，不逐个改）；
--   - 指定配网热点（LWIP_AP）：放行，只给本地配网页和 DHCP 用；
--   - 指定 4G：只有这张卡「允许 4G 上网」时放行；指定桥接：只有桥接在线时放行；其余拒绝并记 CELL_DATA_OFF BLOCK_*。
-- 候选探测（net_manager.probe）用 M.request 显式走某张网卡，不受「当前出口」改写。
-- 4G「关闭」只是不让业务走 4G：LuatOS 没有关蜂窝数据的开关（飞行模式会连通话短信一起断），VoLTE 和短信照常。
-- 管不到的（固件层）：LTE 默认承载、IMS、固件内部后台流量。用 mobile.dataTraffic() 核对。
local M = {}

local board = require "board_profile"
local STA, AP, GP, USB = socket.LWIP_STA, socket.LWIP_AP, socket.LWIP_GP, socket.LWIP_USER0
M.STA, M.AP, M.GP, M.USB = STA, AP, GP, USB
-- 没有出口时的默认网卡：有 Wi‑Fi 的板子是 Wi‑Fi；780 没有 Wi‑Fi，是桥接网卡（桥接不在时发不出去，绝不落到 4G）。
local DEFAULT = board.wifi and STA or USB
M.DEFAULT = DEFAULT

local raw_socket, raw_http = socket, http
local raw_dft, raw_create, raw_sntp, raw_setdns = raw_socket.dft, raw_socket.create, raw_socket.sntp, raw_socket.setDNS
local raw_request = raw_http and raw_http.request
local installed = false
local blocked = 0
local current = DEFAULT  -- 当前业务出口
local cell_ok = false    -- 这张卡允许 4G 上网
local usb_ok = false     -- 桥接在线

function M.set_current(adapter)
    current = adapter or DEFAULT
    pcall(raw_dft, current)
end
function M.current() return current end
function M.set_cell(ok) cell_ok = ok == true end
function M.cell_allowed() return cell_ok end
function M.set_usb(ok) usb_ok = ok == true end

local function allowed(adapter)
    return adapter == nil or (board.wifi and adapter == STA) or (AP ~= nil and adapter == AP)
        or (adapter == USB and (usb_ok or current == USB)) or (adapter == GP and cell_ok)
end
M.allowed = allowed

-- 没指定或写死 Wi‑Fi 的调用改到当前出口。
local function pick(adapter)
    if adapter == nil or adapter == STA then return current end
    return adapter
end

local function block(kind, adapter)
    blocked = blocked + 1
    log.warn("CELL_DATA_OFF", "BLOCK_" .. kind, "adapter", adapter, "count", blocked)
end

function M.blocked() return blocked end

function M.install()
    if installed then return end
    installed = true
    local socket_proxy = setmetatable({}, {__index = raw_socket})

    -- 默认网卡只由 net_manager 决定；别的模块设置一律忽略。
    socket_proxy.dft = function(adapter)
        if adapter ~= nil and adapter ~= current then block("DFT", adapter) end
        return current
    end

    socket_proxy.create = function(adapter, ...)
        local target = pick(adapter)
        if not allowed(target) then
            block("SOCKET", target)
            return nil
        end
        return raw_create(target, ...)
    end

    if raw_sntp then
        socket_proxy.sntp = function(servers, adapter)
            local target = pick(adapter)
            if not allowed(target) then block("SNTP", target); return end
            return raw_sntp(servers, target)
        end
    end

    if raw_setdns then
        -- 设 DNS 只是配置、不产生流量，一律放行（桥接网卡上线前、4G 关着时都要能先配好）。
        -- 没指定网卡：有 Wi‑Fi 的板子配给 Wi‑Fi，780 配给 4G（和以前默认网卡是 4G 时一样）。
        socket_proxy.setDNS = function(adapter, index, ip)
            if adapter == nil then adapter = board.wifi and STA or GP end
            return raw_setdns(adapter, index, ip)
        end
    end

    _G.socket = socket_proxy

    if raw_request then
        local http_proxy = setmetatable({}, {__index = raw_http})
        http_proxy.request = function(method, url, headers, body, opts, ...)
            if type(opts) ~= "table" then opts = {} end
            local target = pick(opts.adapter)
            if not allowed(target) or target == AP then
                block("HTTP", target)
                -- 与 http.request 返回值同结构：调用方照常 .wait()，拿到「连接失败」。
                return {wait = function() return -4, {}, "" end}
            end
            opts.adapter = target
            return raw_request(method, url, headers, body, opts, ...)
        end
        _G.http = http_proxy
    end

    raw_dft(DEFAULT)
    -- 固件自带的错误日志上报（dev_msg1.openluat.com）默认走 4G：关掉。
    if errDump and type(errDump.config) == "function" then pcall(errDump.config, false) end
end

-- 显式走某张网卡的 HTTPS（只给 net_manager 的候选探测用）。返回 code, headers, body。
function M.request(adapter, method, url, headers, body, timeout, ca)
    if not allowed(adapter) or adapter == AP then
        block("PROBE", adapter)
        return -4, {}, ""
    end
    return raw_request(method, url, headers, body, {adapter = adapter, timeout = timeout or 20000}, ca).wait()
end

-- 本次开机的 4G 流量。dataTraffic 返回 (上行GB, 上行字节, 下行GB, 下行字节)，分段上报，避开 32 位整数上限。
local boot_id = nil
local uptime_min = 0
function M.traffic()
    local result = {cell_uptime = uptime_min * 60, boot_id = boot_id}
    if mobile and type(mobile.dataTraffic) == "function" then
        local ok, up_gb, up_b, down_gb, down_b = pcall(mobile.dataTraffic)
        if ok and type(up_b) == "number" and type(down_b) == "number" then
            result.cell_up_gb, result.cell_up_b = up_gb or 0, up_b
            result.cell_down_gb, result.cell_down_b = down_gb or 0, down_b
        end
    end
    result.cell_blocked = blocked
    return result
end

function M.start()
    if crypto and type(crypto.trng) == "function" then
        local ok, raw = pcall(crypto.trng, 4)
        if ok and type(raw) == "string" then boot_id = raw:toHex() end
    end
    boot_id = boot_id or tostring(mcu.ticks())
    sys.timerLoopStart(function() uptime_min = uptime_min + 1 end, 60000)
    sys.timerLoopStart(function()
        local t = M.traffic()
        log.info("CELL_DATA", "TRAFFIC", "up", t.cell_up_gb, t.cell_up_b, "down", t.cell_down_gb, t.cell_down_b,
            "blocked", blocked, "allowed", cell_ok, "current", current)
    end, 600000)
end

return M
