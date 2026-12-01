-- USB 桥接（Air8000W 和 780 共用同一份）：板子用 USB 插在电脑 / NAS 上、那边运行 SimVoiceBridge 时，经它上网。
-- 这里**不自己决定路由**，只报告「在不在」，用不用桥接由 net_manager 决定。串口由 usb_transport 统一收发。
-- 桥接网卡（LWIP_USER0 + netdrv.WHALE）建不起来就报 unsupported，不影响别的线路。
-- 另外：桥接程序勾了「记录短信和通话」时，把收发短信、通话记录经 USB 发给它；开了串口日志就转发脚本日志（log_tap）。
local M = {}

local transport = require "usb_transport"
local guard = require "net_guard"
local tap_ok, log_tap = pcall(require, "log_tap")
if not tap_ok or type(log_tap) ~= "table" then log_tap = {attach = function() end, detach = function() end} end

local ADAPTER = socket.LWIP_USER0
local BOARD_IP, BRIDGE_IP = "10.77.0.2", "10.77.0.1"
local HOST_TIMEOUT_MS = 7000   -- 桥接程序每 2 秒问候一次，连续错过就算断开

local nic_ready, nic_failed = false, false
local present = false
local host_system = nil
local last_hello = nil
local record_wanted = false

M.ADAPTER = ADAPTER
function M.supported() return not nic_failed and netdrv ~= nil and type(netdrv.setup) == "function" end
function M.present() return present end
function M.host_system() return present and host_system or nil end

local function setup_nic()
    if nic_ready then return true end
    if nic_failed or not M.supported() then return false end
    if not netdrv.setup(ADAPTER, netdrv.WHALE) then
        nic_failed = true
        log.error("USB_BRIDGE", "NIC_SETUP_FAILED（这块板可能不支持桥接网卡）")
        return false
    end
    netdrv.dhcp(ADAPTER, false)
    netdrv.ipv4(ADAPTER, BOARD_IP, "255.255.255.0", BRIDGE_IP)
    netdrv.ctrl(ADAPTER, netdrv.CTRL_UPDOWN, 1)
    socket.setDNS(ADAPTER, 1, BRIDGE_IP)
    -- 板子发往这块网卡的 IP 包全部交给串口
    if not netdrv.on(ADAPTER, netdrv.EVT_PKG, function(_, _, zb)
        if present then transport.frame(0x5A, zb:toStr(0, zb:used())) end
    end, {layer = "lwip"}) then
        nic_failed = true
        log.error("USB_BRIDGE", "NIC_HOOK_FAILED")
        return false
    end
    nic_ready = true
    return true
end

local function set_present(value)
    if present == value then return end
    present = value
    guard.set_usb(value)
    log.info("USB_BRIDGE", value and "PRESENT" or "GONE", host_system)
    sys.publish("NET_LINK_CHANGED", "usb")
end

local function host_alive()
    return last_hello ~= nil and mcu.ticks() - last_hello <= HOST_TIMEOUT_MS
end

-- 桥接程序开了记录才发，内容只经 USB 到电脑。没有运行桥接程序时什么都不发。
function M.record(item)
    if not record_wanted or not host_alive() then return end
    item.t = "log"
    transport.frame(0x5C, json.encode(item))
end

local function send_debug(line)
    transport.frame(0x5C, json.encode({t = "dbg", m = line}))
end

-- 回给桥接程序：板子型号、脚本版本、现在走哪条线（程序窗口里显示）。
local function ready_message()
    local reply = {t = "ready", ver = _G.VERSION, model = nil, net = nil, wifi = nil, bridge = present}
    pcall(function() reply.model = tostring(hmeta.model() or ""):sub(1, 32) end)
    local ok_net, net = pcall(require, "net_manager")
    if ok_net and type(net.active) == "function" then reply.net = net.active() end
    local ok_board, board = pcall(require, "board_profile")
    reply.wifi = ok_board and board.wifi == true
    reply.usb_only = ok_board and board.cell_locked == true   -- 只走电脑版：关掉桥接就离线
    return json.encode(reply)
end

local function on_control(payload)
    local ok, message = pcall(json.decode, payload)
    if not ok or type(message) ~= "table" then return end
    if message.t == "bye" then
        last_hello = nil
        record_wanted = false
        log_tap.detach()
        set_present(false)
        return
    end
    if message.t == "setup" then
        -- 桥接程序里的「Wi‑Fi 设置」：交给 usb_setup（780 没有 Wi‑Fi，回 no_wifi）。扫描、试连要等，放进任务。
        local send = function(value) transport.frame(0x5C, json.encode({t = "setup", r = value})) end
        local ok_board, board = pcall(require, "board_profile")
        local ok_setup, setup = false, nil
        if ok_board and board.wifi == true then ok_setup, setup = pcall(require, "usb_setup") end
        if not ok_setup or type(setup) ~= "table" or type(setup.handle_frame) ~= "function" then
            send({t = "error", reason = "no_wifi"})
            return
        end
        sys.taskInit(setup.handle_frame, message, send)
        return
    end
    if message.t ~= "hello" then return end
    last_hello = mcu.ticks()
    if type(message.os) == "string" and message.os:match("^%l+$") and #message.os <= 16 then host_system = message.os end
    record_wanted = message.log == 1
    if message.dbg == 1 then log_tap.attach(send_debug) else log_tap.detach() end
    -- 2.4.1：辅助工具可以关掉桥接（hello 带 bridge=0）：串口照常（日志、配 Wi‑Fi、记录），但不把电脑当上网线路。
    if message.bridge == 0 then
        set_present(false)
    elseif not present and setup_nic() then
        set_present(true)
    end
    transport.frame(0x5C, ready_message())
end

local function inject(packet)
    local zb = zbuff.create(#packet)
    zb:write(packet)
    netdrv.send_raw(ADAPTER, netdrv.CH_LWIP, zb)
end

function M.start()
    transport.on_frame(function(kind, payload)
        if kind == 0x5C then on_control(payload)
        elseif present and nic_ready then inject(payload) end
    end)
    sys.timerLoopStart(function()
        if not host_alive() then log_tap.detach() end
        if present and not host_alive() then set_present(false) end
    end, 2000)
end

return M
