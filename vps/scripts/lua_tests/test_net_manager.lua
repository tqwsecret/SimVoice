-- Air8000W 2.1.0 网络管理器的主机侧模拟测试（不需要板子）：
-- 选线、防抖、卡策略、守卫放行/拦截、App 命令（apply 成功 / 回退、precheck、scan）、USB 串口分流、断电恢复。
-- 运行：XD_BOARD=8000|780|780only lua vps/scripts/lua_tests/test_net_manager.lua（在项目根目录）
package.path = 'air/8000-china/?.lua;' .. package.path

-- ---------------------------------------------------------------- 模拟的 LuatOS
local clock = 0
local tasks, timers, subs = {}, {}, {}
local log_lines = {}
log = {info = function(...) log_lines[#log_lines + 1] = table.concat({...}, " ") end,
       warn = function(...) log_lines[#log_lines + 1] = "W " .. table.concat({...}, " ") end,
       error = function(...) log_lines[#log_lines + 1] = "E " .. table.concat({...}, " ") end,
       debug = function() end}
mcu = {ticks = function() return clock end}
os.time = function() return 1795800000 + math.floor(clock / 1000) end

sys = {}
function sys.publish(topic, ...)
    local args = {...}
    for _, fn in ipairs(subs[topic] or {}) do fn(table.unpack(args)) end
    for _, t in ipairs(tasks) do
        if t.wait_topic == topic then t.wait_topic = nil; t.resume_args = {true, table.unpack(args)} ; t.wake = clock end
    end
end
function sys.subscribe(topic, fn) subs[topic] = subs[topic] or {}; table.insert(subs[topic], fn) end
function sys.unsubscribe() end
function sys.taskInit(fn, ...)
    local args = {...}
    local co = coroutine.create(function() fn(table.unpack(args)) end)
    local t = {co = co, wake = clock}
    table.insert(tasks, t)
    return t
end
function sys.wait(ms) coroutine.yield({ms = ms}) end
function sys.waitUntil(topic, ms) return table.unpack(coroutine.yield({topic = topic, ms = ms or 1e12}) or {}) end
function sys.timerLoopStart(fn, ms) table.insert(timers, {fn = fn, every = ms, at = clock + ms}) end
function sys.timerStart(fn, ms, ...) local a = {...}; table.insert(timers, {fn = function() fn(table.unpack(a)) end, at = clock + ms}) end

local function step_tasks()
    local progressed = true
    while progressed do
        progressed = false
        for _, t in ipairs(tasks) do
            if coroutine.status(t.co) ~= "dead" and t.wake and t.wake <= clock then
                local args = t.resume_args; t.resume_args = nil
                local ok, req = coroutine.resume(t.co, args)
                if not ok then error("task error: " .. tostring(req)) end
                progressed = true
                if coroutine.status(t.co) ~= "dead" and type(req) == "table" then
                    t.wake = clock + (req.ms or 0)
                    t.wait_topic = req.topic
                    if req.topic then t.resume_args = {false} end
                end
            end
        end
    end
end

local function run(ms)
    local stop = clock + ms
    while clock < stop do
        clock = clock + 100
        for _, tm in ipairs(timers) do
            if tm.at and tm.at <= clock then
                if tm.every then tm.at = clock + tm.every else tm.at = nil end
                tm.fn()
            end
        end
        step_tasks()
    end
end

-- 网卡、IP、HTTP
socket = {LWIP_STA = 2, LWIP_AP = 3, LWIP_GP = 1, LWIP_USER0 = 10}
local ips = {}
local created = {}
socket.localIP = function(a) return ips[a] end
socket.create = function(a) created[#created + 1] = a; return {} end
socket.dft = function() end
socket.sntp = function() end
socket.setDNS = function() return true end
local probe_ok = {}       -- 每个网卡探测结果
local probes = {}
http = {request = function(method, url, headers, body, opts)
    if url:find("net%-probe") then probes[#probes + 1] = opts.adapter end
    local ok = probe_ok[opts.adapter]
    if type(ok) == "function" then ok = ok() end
    local code = (url:find("net%-probe") and (ok and 200 or -8)) or 200
    return {wait = function() return code, {}, "" end}
end}
mob_status = 1          -- 蜂窝驻网状态（1 已注册）
local flys, reboots = 0, 0
mobile = {iccid = function() return M_ICCID end, dataTraffic = function() return 0, 0, 0, 0 end,
          status = function() return mob_status end,
          flymode = function(_, on) if on then flys = flys + 1 end end}
rtos = {reboot = function() reboots = reboots + 1 end}
crypto = {sha256 = function(s) local h = 0; for i = 1, #s do h = (h * 31 + s:byte(i)) % 4294967296 end
    return string.format("%08X", h):rep(8) end, trng = function() return "abcd" end}
string.toHex = function(s) return (s:gsub(".", function(c) return string.format("%02X", c:byte()) end)) end
local store = {}
-- 和板子上一样：没有这个键时什么都不返回（不是返回 nil），tonumber(fskv.get(x)) 这种写法会在板子上报错。
fskv = {get = function(k) if store[k] == nil then return end return store[k] end, set = function(k, v) store[k] = v; return true end,
        del = function(k) store[k] = nil end}
wlan = {scan = function() sys.timerStart(function() sys.publish("WLAN_SCAN_DONE") end, 500) end,
        scanResult = function() return {{ssid = "HJH", rssi = -40, channel = 1}, {ssid = "", rssi = -50}} end}
json = {encode = function(v)
    local function e(x) local t = type(x)
        if t == "table" then
            if #x > 0 then local r = {} for _, y in ipairs(x) do r[#r + 1] = e(y) end return "[" .. table.concat(r, ",") .. "]" end
            local r = {} for k, y in pairs(x) do r[#r + 1] = string.format("%q:%s", k, e(y)) end return "{" .. table.concat(r, ",") .. "}"
        elseif t == "string" then return string.format("%q", x) else return tostring(x) end end
    return e(v) end,
    decode = function(s) local f = load("return " .. s:gsub('"([%w_]+)":', '%1=')) return f and f() end}
uart = {VUART_0 = 32, NONE = 0, setup = function() end, write = function() end, on = function() end, read = function() end}
config = {APP_API_URL = "https://server", APP_DEVICE_TOKEN = string.rep("t", 32)}
package.loaded.server_ca = "CA"
voice_busy = false
voice_bridge = {busy = function() return voice_busy end}
package.loaded.sms_transport = {busy = function() return false end}

-- 模拟 wifi_link / usb_bridge
local wifi = {ssid = nil, trial_result = true, trial_reason = nil}
local verifier
package.loaded.wifi_link = {
    has_ip = function() return ips[2] ~= nil end, saved = function() return wifi.ssid end, rssi = function() return -40 end,
    set_verifier = function(fn) verifier = fn end,
    trial = function(ssid, pwd)
        if wifi.trial_result then wifi.ssid = ssid; ips[2] = "192.168.1.9"; sys.publish("NET_LINK_CHANGED", "wifi")
            local ok = verifier(); if not ok then return false, "failed" end; return true end
        package.loaded.wifi_link.last_trial_reason = wifi.trial_reason; return false, "failed" end,
}
local usb = {present = false}
package.loaded.usb_bridge = {supported = function() return true end, present = function() return usb.present end,
                             host_system = function() return usb.present and "windows" or nil end}

-- ---------------------------------------------------------------- 被测模块
-- 板型：XD_BOARD=8000（默认，Air8000W）/ 780（没有 Wi‑Fi）/ 780only（加拿大只走电脑：新卡强制关 4G、主用桥接）
local BOARD = os.getenv("XD_BOARD") or "8000"
-- 用真的 board_profile.lua，板型由 config 的 BOARD_PROFILE 决定（和板子上一样）。
package.loaded.config = package.loaded.config or {}
package.loaded.config.BOARD_PROFILE = ({["8000"] = "air8000", ["780"] = "air780", ["780only"] = "air780_usb_only"})[BOARD]
package.loaded.board_profile = nil
assert(require("board_profile").name == package.loaded.config.BOARD_PROFILE, "board_profile 没按 config 选板型")
if BOARD ~= "8000" then package.loaded.wifi_link = nil; package.preload.wifi_link = function() error("780 没有 wifi_link") end end
M_ICCID = "89860012345678901622"
local guard = require "net_guard"; guard.install()
local policy = require "sim_policy"
local manager = require "net_manager"
local reports = {}
manager.set_requester(function(route, body) reports[#reports + 1] = {route = route, body = body}; return true end,
    function() return "864793081031622" end, function() return string.rep("k", 64) end)

local failures = 0
local function check(name, cond, extra)
    print((cond and "PASS " or "FAIL ") .. name .. (extra and (" [" .. tostring(extra) .. "]") or ""))
    if not cond then failures = failures + 1 end
end
local function last_report() return reports[#reports] and reports[#reports].body end
local function phases(id) local r = {} for _, x in ipairs(reports) do if x.body.cmd_id == id then r[#r + 1] = x.body.phase end end return table.concat(r, ",") end

if BOARD == "780" then
    local USB, GP = 10, 1
    policy.start(); manager.start()
    ips[GP] = "10.0.0.5"; sys.publish("IP_READY", "10.0.0.5", GP); run(3000)
    check("780: only 4G -> cellular", manager.active() == "cellular" and guard.current() == GP)
    probe_ok[USB] = true
    usb.present = true; guard.set_usb(true); sys.publish("NET_LINK_CHANGED", "usb"); run(10000)
    check("780: bridge not taken before 30s", manager.active() == "cellular")
    run(25000)
    check("780: bridge taken after stable", manager.active() == "usb" and guard.current() == USB)
    local f = manager.report_fields()
    check("780: wifi reported unsupported", f.net_state.links.wifi.state == "unsupported" and f.net_state.links.wifi.reason == "no_wifi")
    check("780: usb verified", f.net_state.links.usb.state == "verified")
    usb.present = false; guard.set_usb(false); sys.publish("NET_LINK_CHANGED", "usb"); run(1000)
    check("780: bridge gone -> 4G at once", manager.active() == "cellular")
    manager.on_poll_response({net_cmd = {id = "s7", kind = "scan"}}); run(2000)
    check("780: scan -> no_wifi", last_report().phase == "failed" and last_report().reason == "no_wifi")
    manager.on_poll_response({net_cmd = {id = "w7", kind = "apply", rev = 2, mode = "wifi", cell = "allow"}}); run(2000)
    check("780: wifi mode -> no_wifi", last_report().phase == "failed" and last_report().reason == "no_wifi")
    usb.present = true; guard.set_usb(true); sys.publish("NET_LINK_CHANGED", "usb"); run(35000)
    manager.on_poll_response({net_cmd = {id = "u7", kind = "apply", rev = 3, mode = "usb", cell = "off"}}); run(15000)
    check("780: apply usb + 4G off", phases("u7") == "received,checking,switching,verifying,done" and policy.get().cell == "off")
    usb.present = false; guard.set_usb(false); sys.publish("NET_LINK_CHANGED", "usb"); run(3000)
    check("780: bridge gone + 4G off -> offline", manager.active() == "none" and guard.current() == USB)
    local before = #created
    check("780: offline sockets go to USB, never 4G", socket.create(nil) ~= nil and created[#created] == USB and #created == before + 1)
    check("780: explicit 4G blocked", socket.create(GP) == nil)
    -- 4G 掉网自恢复（2.4.3）
    manager.note_server(); run(65000)
    check("rescue: healthy -> nothing", flys == 0 and reboots == 0)
    mob_status = 2   -- 掉出蜂窝网络（联通「关机未接」）
    run(9 * 60000)
    check("rescue: <10 min -> wait", flys == 0)
    run(2 * 60000 + 1000)
    check("rescue: 10 min unregistered -> flymode", flys == 1 and reboots == 0)
    run(5 * 60000)
    check("rescue: flymode at most every 10 min", flys == 1)
    voice_busy = true; run(6 * 60000)
    check("rescue: nothing during a call", flys == 1)
    voice_busy = false; run(2 * 60000)
    check("rescue: flymode again after call", flys == 2 and reboots == 0)
    -- 期间一直到得了主控（长连接心跳）：只开关飞行模式，不重启
    for _ = 1, 8 do sys.publish("SERVER_CONTACT"); run(5 * 60000) end
    check("rescue: server reachable -> never reboot", reboots == 0 and flys >= 3)
    run(31 * 60000)
    check("rescue: 30 min no server -> reboot", reboots == 1 and store.cell_rescue_n == 1
        and store.cell_rescue_last and store.cell_rescue_last.reg == "unregistered")
    local f2 = reboots; run(35 * 60000)
    check("rescue: 2nd reboot waits 60 min", reboots == f2)
    run(30 * 60000)
    check("rescue: 2nd reboot after 60 min", reboots == f2 + 1 and store.cell_rescue_n == 2)
    sys.publish("SERVER_CONTACT"); run(1000)
    check("rescue: server contact resets count", store.cell_rescue_n == nil)
    -- 驻网正常、卡允许 4G、当前线是 4G，却到不了主控
    mob_status = 1; flys = 0; reboots = 0
    manager.on_poll_response({net_cmd = {id = "c7", kind = "apply", rev = 9, mode = "auto", cell = "allow"}})
    probe_ok[GP] = true; run(20000); probe_ok[GP] = false
    check("rescue: back on 4G", manager.active() == "cellular" and policy.get().cell == "allow")
    run(9 * 60000)
    check("rescue: 4G data ok-ish <10 min -> wait", flys == 0)
    run(3 * 60000)
    check("rescue: 4G no server 10 min -> flymode", flys == 1 and reboots == 0)
    run(20 * 60000)
    check("rescue: 4G no server 30 min -> reboot", reboots == 1)
    -- 2.4.8：4G 注册着却没上网地址、也没别的线（设备 2 那次）：2 分钟就开关飞行模式
    -- 先让上一次自救的 10 分钟间隔过去（期间一直到得了主控，不触发新的自救）
    for _ = 1, 3 do sys.publish("SERVER_CONTACT"); run(4 * 60000) end
    sys.publish("SERVER_CONTACT"); flys = 0; reboots = 0
    local saved_ip = ips[GP]; ips[GP] = nil; sys.publish("IP_LOSE", GP); sys.publish("NET_EVAL"); run(5000)
    check("rescue: 4G lost its IP -> offline", manager.active() == "none", manager.active())
    run(60000)
    check("rescue: no data <2 min -> wait", flys == 0)
    run(2 * 60000)
    check("rescue: no data 2 min -> flymode", flys == 1 and reboots == 0, flys)
    run(5 * 60000)
    check("rescue: no data, flymode at most every 10 min", flys == 1)
    ips[GP] = saved_ip; sys.publish("IP_READY", saved_ip, GP); probe_ok[GP] = true; run(20000)
    check("rescue: IP back -> 4G", manager.active() == "cellular", manager.active())
    probe_ok[GP] = false
    -- 定时关机：走 4G 时一律不关（用户定：4G 的卡只能静音）；走桥接时到点关、到点开
    sys.publish("SERVER_CONTACT"); run(1000)
    local fly_on = false
    local fly_off_calls = 0
    local raw_fly = mobile.flymode
    mobile.flymode = function(i, on) fly_on = on; if on == false then fly_off_calls = fly_off_calls + 1 end; raw_fly(i, on) end
    reboots = 0
    local t0 = os.time()
    manager.on_poll_response({quiet = {off = {{t0 + 60, t0 + 3600}}}})
    run(5000)
    check("quiet: before window -> radio on", not fly_on and not manager.quiet_flying() and store.quiet_off)
    run(80000)
    check("quiet: on 4G -> never off", manager.active() == "cellular" and not fly_on and not manager.quiet_flying())
    probe_ok[USB] = true
    usb.present = true; guard.set_usb(true); sys.publish("NET_LINK_CHANGED", "usb"); run(40000)
    check("quiet: on bridge -> flymode", manager.active() == "usb" and fly_on and manager.quiet_flying()
        and store.quiet_fly == 1 and manager.report_fields().quiet_fly == 1)
    mob_status = 2
    run(40 * 60000)
    check("quiet: no rescue while off", reboots == 0 and fly_on)
    usb.present = false; guard.set_usb(false); sys.publish("NET_LINK_CHANGED", "usb"); run(30000)
    check("quiet: bridge gone while off -> radio back on", not fly_on and not manager.quiet_flying() and store.quiet_fly == nil)
    mob_status = 1
    usb.present = true; guard.set_usb(true); sys.publish("NET_LINK_CHANGED", "usb"); run(60000)
    check("quiet: bridge back -> off again", fly_on, manager.active())
    run(20 * 60000)
    check("quiet: window over -> radio on", not fly_on and manager.report_fields().quiet_fly == 0)
    run(5 * 60000)
    check("quiet: rescue restarts its clock after power-on", reboots == 0)
    -- 通话中不关，结束再关
    t0 = os.time()
    manager.on_poll_response({quiet = {off = {{t0 + 10, t0 + 600}}}})
    voice_busy = true; run(30000)
    check("quiet: not during a call", not fly_on)
    voice_busy = false; run(30000)
    check("quiet: after the call", fly_on)
    -- 服务器给空表（用户关了关机计划）：马上开机
    manager.on_poll_response({quiet = {off = {}}}); run(1000)
    check("quiet: cleared -> radio on", not fly_on and store.quiet_off == nil)
    -- 坏数据（超过 24 小时）不收；时钟没对过不关
    t0 = os.time()
    manager.on_poll_response({quiet = {off = {{t0 - 10, t0 + 90000}, "x", {t0 + 5, t0}}}}); run(30000)
    check("quiet: bad windows ignored", not fly_on)
    local real_time = os.time
    os.time = function() return 1000 end
    manager.on_poll_response({quiet = {off = {{1, 2000}}}}); run(30000)
    check("quiet: no clock -> stay on", not fly_on)
    os.time = real_time
    print(failures == 0 and "ALL OK" or ("FAILED " .. failures)); os.exit(failures == 0 and 0 or 1)
elseif BOARD == "780only" then
    policy.start(); manager.start()
    ips[1] = "10.0.0.5"; sys.publish("IP_READY", "10.0.0.5", 1); run(3000)
    check("780only: new card forced off", policy.get().cell == "forbid" and policy.source() == "local")
    check("780only: saved to card storage", (function() for k, v in pairs(store) do if k:find("^netpol_") and v.cell == "forbid" then return true end end end)())
    check("780only: mode usb", policy.get().mode == "usb")
    check("780only: 4G never used", manager.active() == "none" and socket.create(1) == nil)
    manager.on_poll_response({sim_policy = {iccid_ref = policy.ref(), cell = "allow"}}); run(1000)
    check("780only: server cannot reopen 4G", policy.get().cell == "forbid")
    usb.present = true; guard.set_usb(true); probe_ok[10] = true; sys.publish("NET_LINK_CHANGED", "usb"); run(35000)
    manager.on_poll_response({net_cmd = {id = "l1", kind = "apply", rev = 5, mode = "auto", cell = "allow"}}); run(15000)
    check("780only: App cannot reopen 4G", last_report().phase == "failed" and last_report().reason == "card_forbid"
        and policy.get().cell == "forbid")
    for k in pairs(store) do if k:find("^netpol_") then store[k] = {cell = "allow"} end end
    package.loaded.sim_policy = nil
    local fresh = require "sim_policy"; fresh.start()
    check("780only: stored allow ignored after reboot", fresh.get().cell == "forbid")
    print(failures == 0 and "ALL OK" or ("FAILED " .. failures)); os.exit(failures == 0 and 0 or 1)
end

-- 1. 开机：只有 4G，新卡默认 allow → 走 4G
policy.start(); manager.start()
ips[1] = "10.0.0.5"; sys.publish("IP_READY", "10.0.0.5", 1)
run(3000)
check("new card defaults to allow", policy.get().cell == "allow" and policy.source() == "default")
check("only 4G -> active cellular", manager.active() == "cellular" and guard.current() == 1)
check("4G sockets allowed when cell allow", socket.create(nil) ~= nil and created[#created] == 1)

-- 2. Wi‑Fi 拿到 IP、探测通过：稳定 30 秒后才切过去
probe_ok[2] = true
wifi.ssid = "HJH"; ips[2] = "192.168.1.9"; sys.publish("NET_LINK_CHANGED", "wifi")
run(10000)
check("wifi not taken before 30s stable", manager.active() == "cellular")
run(25000)
check("wifi taken after stable + verified", manager.active() == "wifi" and guard.current() == 2)

-- 3. Wi‑Fi 掉了：立刻回 4G
ips[2] = nil; sys.publish("NET_LINK_CHANGED", "wifi"); run(1000)
check("wifi lost -> immediate fallback to 4G", manager.active() == "cellular")

-- 4. 通话中 Wi‑Fi 恢复：不主动切
voice_busy = true
ips[2] = "192.168.1.9"; sys.publish("NET_LINK_CHANGED", "wifi"); run(40000)
check("no voluntary switch during call", manager.active() == "cellular")
voice_busy = false; run(3000)
check("switch after call ends", manager.active() == "wifi")

-- 5. App：4G 扫描在 Wi‑Fi 出口下被拒
manager.on_poll_response({net_cmd = {id = "scan1", kind = "scan"}}); run(2000)
check("scan refused while on wifi", phases("scan1") == "received,failed" and last_report().reason == "scan_while_wifi")

-- 6. App：在 4G 上配新 Wi‑Fi 并关 4G → 成功提交
ips[2] = nil; wifi.ssid = nil; sys.publish("NET_LINK_CHANGED", "wifi"); run(2000)
check("back on 4G before apply", manager.active() == "cellular")
manager.on_poll_response({net_cmd = {id = "a1", kind = "apply", rev = 4, mode = "wifi", cell = "off",
                                     wifi = {ssid = "HJH", password = "secret123"}}})
run(15000)
check("apply phases", phases("a1") == "received,checking,switching,verifying,done")
check("committed wifi + cell off", manager.active() == "wifi" and policy.get().cell == "off" and policy.get().mode == "wifi")
check("4G blocked after commit", socket.create(1) == nil)
check("txn marker cleared", store.net_txn == nil and store.net_cmd_done.id == "a1")

-- 7. 再下发同一个命令：只补报终态，不重做
local n = #reports
manager.on_poll_response({net_cmd = {id = "a1", kind = "apply", rev = 4, mode = "wifi", cell = "off"}}); run(1000)
check("duplicate command re-reports only", #reports == n + 1 and last_report().phase == "done")

-- 8. precheck 4G：卡已 off → 拒绝
manager.on_poll_response({net_cmd = {id = "p1", kind = "precheck", target = "cellular"}}); run(1000)
check("precheck 4G refused when card off", last_report().phase == "failed" and last_report().reason == "card_off")

-- 9. 关 4G 后 Wi‑Fi 断：没有 4G 兜底 → 离线（不偷偷开 4G）
ips[2] = nil; sys.publish("NET_LINK_CHANGED", "wifi"); run(5000)
check("cell off + wifi down -> offline, 4G never used", manager.active() == "none" and not guard.cell_allowed())

-- 10. 桥接来了：走桥接
usb.present = true; guard.set_usb(true); probe_ok[10] = true; sys.publish("NET_LINK_CHANGED", "usb"); run(2000)
check("bridge takes over when nothing else", manager.active() == "usb" and guard.current() == 10)

-- 11. 切换验证不过 → 自动回退，策略不变
ips[2] = "192.168.1.9"; sys.publish("NET_LINK_CHANGED", "wifi"); run(40000)   -- 回到 wifi
check("wifi preferred again", manager.active() == "wifi")
local before = policy.get()
probe_ok[1] = false
-- 把卡改回 allow 且主用 4G：4G 探测不通 → 预检失败，不切换
manager.on_poll_response({net_cmd = {id = "a2", kind = "apply", rev = 5, mode = "cellular", cell = "allow"}}); run(30000)
check("failed precheck keeps current", last_report().phase == "failed" and manager.active() == "wifi"
    and policy.get().cell == before.cell and policy.get().mode == before.mode)
-- 预检通过但切过去后验证失败 → 回退
local calls = 0
probe_ok[1] = function() calls = calls + 1; return calls == 1 end   -- 预检通过，切过去后再也不通
manager.on_poll_response({net_cmd = {id = "a3", kind = "apply", rev = 6, mode = "cellular", cell = "allow"}}); run(120000)
probe_ok[1] = true
check("verify failure rolls back", phases("a3"):find("switching,verifying,failed") ~= nil
    and last_report().reason == "rolled_back" and manager.active() ~= "cellular" and policy.get().cell == "off")

-- 12. 断电时事务没提交：开机补报
store.net_txn = {id = "lost1"}
package.loaded.net_manager = nil
local m2 = require "net_manager"
m2.set_requester(function(route, body) reports[#reports + 1] = {route = route, body = body}; return true end,
    function() return "1" end, function() return "k" end)
m2.start(); m2.on_poll_response({}); run(1000)
check("interrupted txn reported as rolled back", store.net_txn == nil and phases("lost1") == "failed")

-- 13. 换卡：新卡默认 allow；forbid 卡记住
store["netpol_" .. policy.ref():sub(1, 16)] = {cell = "forbid"}
M_ICCID = "89860099999999990000"; policy.refresh()
check("swapped to new card -> default allow", policy.get().cell == "allow" and policy.source() == "default")
M_ICCID = "89860012345678901622"; policy.refresh()
check("old card policy remembered", policy.get().cell == "forbid")

-- 14. USB 串口分流
local transport = require "usb_transport"
local frames, lines = {}, {}
transport.on_frame(function(kind, payload) frames[#frames + 1] = payload end)
transport.on_line(function(line) lines[#lines + 1] = line end)
local receive
uart.on = function(_, _, fn) receive = fn end
local inbox = {}
uart.read = function() return table.remove(inbox, 1) end
transport.start()
local frame = string.char(0xA5, 0x5C, 0, 11) .. '{"t":"bye"}'
inbox = {"junk" .. frame:sub(1, 6), frame:sub(7) .. '{"cmd":"info"}\n' .. string.char(0xA5, 0x5A, 0, 2) .. "\n{"}
receive(32)
check("transport splits frames and lines", #frames == 2 and frames[1] == '{"t":"bye"}' and frames[2] == "\n{"
    and #lines == 1 and lines[1] == '{"cmd":"info"}')

-- 15. 关机窗口内重启：保持飞行模式；Wi‑Fi 没连上不能立刻开射频，10 分钟兜底；Wi‑Fi 连上继续关。
local fly_on2, fly_off2 = false, 0
local raw_fly2 = mobile.flymode
mobile.flymode = function(i, on) fly_on2 = on; if on == false then fly_off2 = fly_off2 + 1 end; raw_fly2(i, on) end
ips[2] = nil; usb.present = false; guard.set_usb(false); mob_status = 0
sys.publish("NET_LINK_CHANGED", "wifi"); sys.publish("NET_LINK_CHANGED", "usb"); run(5000)
local t0 = os.time()
manager.on_poll_response({quiet = {off = {{t0 - 10, t0 + 3600}}}}); run(30000)
check("boot quiet: no link -> active none", manager.active() == "none", manager.active())
fly_off2 = 0
check("boot quiet: resume keeps flymode", manager.quiet_resume(1) and manager.quiet_flying())
run(60000)
check("boot quiet: wait for Wi‑Fi, no radio yet", fly_off2 == 0 and manager.quiet_flying(), manager.active())
run(11 * 60000)
check("boot quiet: 10 min no link -> radio on", fly_off2 >= 1 and not manager.quiet_flying(), fly_off2)
t0 = os.time(); manager.on_poll_response({quiet = {off = {{t0 - 10, t0 + 3600}}}})
fly_off2 = 0
check("boot quiet: resume again", manager.quiet_resume(1) and manager.quiet_flying())
probe_ok[2] = true; wifi.ssid = "HJH"; ips[2] = "192.168.1.9"; sys.publish("NET_LINK_CHANGED", "wifi")
run(60000)
check("boot quiet: Wi‑Fi ok -> stay off", manager.active() == "wifi" and manager.quiet_flying() and fly_off2 == 0,
      manager.active())
manager.on_poll_response({quiet = {off = {}}}); run(30000)
check("boot quiet: window over -> radio on", fly_off2 == 1 and not manager.quiet_flying())

print(failures == 0 and "ALL OK" or (failures .. " FAILED"))
if failures > 0 then
    for i = math.max(1, #log_lines - 30), #log_lines do print("  log:", log_lines[i]) end
    os.exit(1)
end
