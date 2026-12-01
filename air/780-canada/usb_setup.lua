-- 电脑配网（2026-11-27）：板子用 USB 插在 Windows 电脑上时，电脑上的「SimVoice 配网」小程序经「用户虚拟串口」
-- 让板子扫描附近 Wi‑Fi、填 Wi‑Fi 名称和密码。不借电脑上网、不碰电脑的网络，和热点配网走同一套试连逻辑（成功才保存）。
-- 协议：每行一条 JSON（\n 结尾）。
--   电脑 → 板子：{"cmd":"info"} / {"cmd":"scan"} / {"cmd":"wifi","ssid":"...","pwd":"..."}
--   板子 → 电脑：{"t":"info",...} / {"t":"scan","list":[{"ssid","rssi","ch"}]} / {"t":"wifi","state":"trying|ok|failed|busy|invalid"}
-- 桥接程序（SimVoiceBridge）占着这个串口时，同样的命令装在桥接控制帧里：{"t":"setup","cmd":...}，
-- 回复也装进控制帧：{"t":"setup","r":{...上面的回复...}}（见 usb_bridge.lua）。
-- 密码不写日志、不回传。
local M = {}
local wifi_link = require "wifi_link"
local transport = require "usb_transport"   -- 2.1.0 起：和桥接共用 USB 虚拟串口，由 usb_transport 分流

local scanning = false
local trying = false

local function info(...) log.info("USB_SETUP", ...) end

local reply_line = function(value) transport.write(json.encode(value) .. "\n") end
local reply = reply_line

local function sta_ip()
    local ok, ip = pcall(socket.localIP, socket.LWIP_STA)
    if ok and type(ip) == "string" and ip ~= "" and ip ~= "0.0.0.0" then return ip end
    return nil
end

local function imei()
    local value = ""
    pcall(function() value = tostring(mobile.imei() or "") end)
    return value
end

local function cmd_info()
    local saved = wifi_link.saved()
    local ok, setup = pcall(require, "wifi_setup")
    reply({t = "info", imei = imei(), version = _G.VERSION, wifi = wifi_link.state(), ip = sta_ip(),
           saved = saved, rssi = wifi_link.rssi(), hotspot = ok and setup.active() or false})
end

local function cmd_scan()
    if scanning then return end
    scanning = true
    local list = {}
    if wlan and wlan.scan and pcall(wlan.scan) then
        sys.waitUntil("WLAN_SCAN_DONE", 15000)
        local ok, result = pcall(wlan.scanResult)
        if ok and type(result) == "table" then
            for _, item in pairs(result) do
                if type(item) == "table" and type(item.ssid) == "string" and #item.ssid > 0 then
                    list[#list + 1] = {ssid = item.ssid, rssi = tonumber(item.rssi), ch = tonumber(item.channel or item.ch)}
                end
            end
        end
    end
    table.sort(list, function(a, b) return (a.rssi or -200) > (b.rssi or -200) end)
    info("SCAN", #list)
    scanning = false
    reply({t = "scan", list = list})
end

local function cmd_wifi(ssid, pwd)
    if trying then reply({t = "wifi", state = "trying"}); return end
    if type(ssid) ~= "string" or #ssid < 1 or #ssid > 32 or type(pwd) ~= "string"
        or (#pwd > 0 and (#pwd < 8 or #pwd > 63)) then
        reply({t = "wifi", state = "invalid"})
        return
    end
    trying = true
    info("SUBMIT", ssid)
    reply({t = "wifi", state = "trying"})
    -- 热点开着时收不到路由器的 DHCP 回复（2026-11-28 台架）：先关热点再试连。
    local ok_setup, setup = pcall(require, "wifi_setup")
    if ok_setup and setup.pause_for_usb() then sys.wait(2000) end
    local success, why = wifi_link.trial(ssid, pwd, "usb")
    trying = false
    if success then
        reply({t = "wifi", state = "ok", ip = sta_ip()})
        -- 热点已在试连前关掉；万一还开着（例如关闭失败），按热点配网的做法空闲后重启回正常模式。
        if ok_setup and setup.active() then setup.close("usb_configured") end
    else
        reply({t = "wifi", state = why == "busy" and "busy" or "failed"})
    end
end

local function dispatch(message)
    if message.cmd == "info" then
        cmd_info()
    elseif message.cmd == "scan" then
        cmd_scan()
    elseif message.cmd == "wifi" then
        cmd_wifi(message.ssid, message.pwd)
    end
end

local function handle(line)
    local ok, message = pcall(json.decode, line)
    if not ok or type(message) ~= "table" then return end
    reply = reply_line
    dispatch(message)
end

-- 桥接程序经控制帧发来的配网命令（在任务里调用）。send(value) 把回复装进控制帧发回去。
-- 两个入口不会同时用：串口同一时刻只有一个程序打开。
function M.handle_frame(message, send)
    reply = send
    dispatch(message)
    reply = reply_line
end

function M.start()
    -- 扫描、试连都要等：放进任务里做，串口回调里不能 yield。
    transport.on_line(function(line) sys.taskInit(handle, line) end)
    info("READY")
end

return M
