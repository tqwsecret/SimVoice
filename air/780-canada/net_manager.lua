-- 网络管理器（2.1.0）：唯一决定业务出口的模块。设计和协议见 README.md 5.4。
--   - 看三条线：Wi‑Fi（wifi_link）、桥接（usb_bridge）、4G（LWIP_GP 有 IP 且这张卡允许）；
--   - 按「主用线路」顺序选能用的一条：往更优的线切要它稳定 30 秒并经它验证过主控；当前线断了立刻换；
--   - 通话中不主动切（当前线断了例外）；
--   - 切换后发 EXLIB_NETDRV_NETWORK_STATUS（长连接、SIP 换网卡重连）和 NET_DOWN / NET_UP（通话两侧挂断、SIP 等网）；
--   - 执行 App 命令（apply / scan / precheck）：先预检，事务切换，120 秒内验证不过就自己回退；降 4G 放在最后。
-- 没有 Wi‑Fi 的板子（780）用同一份代码：Wi‑Fi 这条线报 unsupported，扫描 / 连 Wi‑Fi 的命令回 no_wifi。
local M = {}

local board = require "board_profile"
local guard = require "net_guard"
local api_route = require "api_route"   -- 直连 / 国内中转
local policy = require "sim_policy"
local wifi_link = board.wifi and require "wifi_link" or nil
local bridge = require "usb_bridge"
local ok_ca, server_ca = pcall(require, "server_ca")   -- 780 没有主控证书文件，探测照老样子不校验
if not ok_ca then server_ca = nil end

local NETS = wifi_link and {"wifi", "usb", "cellular"} or {"usb", "cellular"}
local ADAPTER = {wifi = socket.LWIP_STA, usb = socket.LWIP_USER0, cellular = socket.LWIP_GP}
local ORDER = {auto = {"wifi", "usb", "cellular"}, wifi = {"wifi", "usb", "cellular"},
               usb = {"usb", "wifi", "cellular"}, cellular = {"cellular", "wifi", "usb"}}
local STABLE_MS = 30000          -- 往更优的线切：要它连续在线 30 秒
local VERIFY_FRESH_MS = 300000   -- 「验证过」有效 5 分钟
local PRECHECK_FRESH_MS = 60000  -- 事务里要求 1 分钟内验证过
local CELL_PROBE_MS = 1800000    -- 4G 不是当前线时最多 30 分钟探一次（省流量）
local TXN_VERIFY_MS = 90000      -- 切过去后等这么久确认能到主控
local CMD_TTL_MS = 1800000
-- 4G 掉网自恢复（2.4.3）：模块掉出蜂窝网络后不会自己回来（联通报「关机未接」，要断电重插才好）。
local RESCUE_FLY_MS = 600000     -- 出问题 10 分钟：开关一次飞行模式，让模块重新驻网
local RESCUE_FLY_GAP_MS = 600000 -- 飞行模式最多 10 分钟一次
local RESCUE_REBOOT_MS = 1800000 -- 30 分钟还到不了主控：整块重启；连续重启时等待翻倍，最长 4 小时
local RESCUE_REBOOT_MAX_MS = 14400000
-- 2.4.8：4G 注册着、卡允许 4G、却没有别的线也拿不到 4G 上网地址（运营商断了数据连接、模块不重拨）：
-- 2 分钟就开关一次飞行模式（设备 2 那次要等满 10 分钟才救回来）。
local RESCUE_NODATA_MS = 120000

local active = "none"
local trial = nil                -- 事务进行中的临时策略 {mode, cell}
local verified, up_since, last_probe = {}, {}, {}
local offline_since = mcu.ticks()
local running_cmd = nil
local requester, imei_fn, key_fn = nil, nil, nil
local pending_reports = {}       -- 联网后要补报的终态（开机发现中断的事务）
local last_server = mcu.ticks()  -- 最近一次确认到过主控（HTTPS 200、探测成功、长连接握手 / 心跳回应）；开机算一次
local unreg_since = nil          -- 蜂窝驻网掉了的起点
local nodata_since = nil         -- 4G 注册着却没上网地址（且没别的线）的起点
local last_fly = nil
local rescue_n = nil             -- 连续自救重启次数（fskv「cell_rescue_n」的缓存，start 时读）
-- 定时关机（2.4.5）：服务器按用户设的时段、时区算好绝对时间戳下发（poll 回应的 quiet.off），
-- 板子存进 fskv，到点自己开 / 关飞行模式。只关手机网络：Wi‑Fi、桥接照常，板子照样在线可控。
-- 2.4.7 起只在业务走 Wi‑Fi / 桥接时才关（用户定：走 4G 的卡不支持关机，只能静音）。时钟不可信（没对过时）时一律保持开机。
local QUIET_MAX = 10
local QUIET_MAX_LEN = 86400      -- 单段最长 24 小时（服务器给的都短于这个；防坏数据关机不回来）
local quiet_off = {}             -- {{开始, 结束}, ...}
local quiet_fly = false          -- 现在是不是按计划开着飞行模式
local quiet_hold_since = nil     -- 开机时窗口还没结束、飞行模式保持中：从这一刻开始等 Wi‑Fi
local quiet_boot_hold = false    -- true = 刚开机还不知道走哪条线；false = 运行中掉线，要马上开回射频
local QUIET_HOLD_MS = 10 * 60 * 1000   -- 保持关机时最多等 Wi‑Fi 10 分钟；还连不上就开回射频，保证还能远程控制

local function info(...) log.info("NET", ...) end
local function warn(...) log.warn("NET", ...) end
local function ticks() return mcu.ticks() end
local function age(t) return t and (ticks() - t) or math.huge end

local function busy()
    if voice_bridge and voice_bridge.busy and voice_bridge.busy() then return true end
    local ok, transport = pcall(require, "sms_transport")
    return ok and transport.busy()
end

local function has_ip(adapter)
    local ok, ip = pcall(socket.localIP, adapter)
    return ok and type(ip) == "string" and ip ~= "" and ip ~= "0.0.0.0"
end

local function current_policy()
    local p = policy.get()
    if trial then return {mode = trial.mode, cell = trial.cell, rev = p.rev} end
    return p
end

local function net_allowed(net, p)
    if net == "cellular" then return p.cell == "allow" and policy.sim_ready() end
    if net == "usb" then return bridge.supported() end
    if net == "wifi" then return wifi_link ~= nil end
    return true
end

function M.link_up(net)
    if net == "wifi" then return wifi_link ~= nil and wifi_link.has_ip() end
    if net == "usb" then return bridge.present() end
    if net == "cellular" then return has_ip(socket.LWIP_GP) end
    return false
end

local function choose(p)
    for _, net in ipairs(ORDER[p.mode] or ORDER.auto) do
        if net_allowed(net, p) and M.link_up(net) then return net end
    end
    return "none"
end

function M.active() return active end
function M.adapter() return ADAPTER[active] or guard.DEFAULT end
function M.ready() return active ~= "none" and M.link_up(active) end
function M.offline_seconds()
    if M.ready() then return 0 end
    return math.floor(age(offline_since) / 1000)
end
-- 老字段 net：服务器按它定心跳节奏；没线时按默认网卡报（反正也发不出去）。
function M.net_name() return active ~= "none" and active or (wifi_link and "wifi" or "usb") end

local function apply_guard()
    local p = current_policy()
    guard.set_cell(p.cell == "allow")
    guard.set_current(ADAPTER[active] or guard.DEFAULT)
end

local function switch_to(net, why)
    if net == active then return end
    local old = active
    active = net
    apply_guard()
    info("SWITCH", old, "->", net, why)
    if net == "none" then offline_since = ticks() end
    -- 旧出口上的长连接、SIP、通话都要放掉，在新出口上重建。
    sys.publish("NET_DOWN", why or "switch")
    sys.publish("EXLIB_NETDRV_NETWORK_STATUS", net, ADAPTER[net])
    if net ~= "none" then sys.publish("NET_UP", net) end
end

-- 经某条线显式请求主控的无副作用接口，证明「这条线能到主控、身份有效」。返回 ok, rtt_ms。
function M.probe(net)
    if not M.link_up(net) or not net_allowed(net, current_policy()) then return false end
    if not (imei_fn and key_fn) then return false end
    last_probe[net] = ticks()
    local started = ticks()
    local body = json.encode({imei = imei_fn(), device_key = key_fn(), nonce = tostring(started)})
    local function try(base)
        return guard.request(ADAPTER[net], "POST", base .. "/v1/device/net-probe",
            {["Content-Type"] = "application/json", ["Authorization"] = "Bearer " .. config.APP_DEVICE_TOKEN},
            body, 20000, api_route.ca(base) or server_ca)
    end
    -- 用当前这条路（直连或国内中转）；连不上记一笔，连续几次就换另一条（api_route）。
    -- Wi‑Fi 试连验证会探 4 次：直连到美国不通时，第 4 次就走中转了。
    local base = api_route.base()
    local code = try(base)
    api_route.report(base, code)
    if code == 200 then
        verified[net] = ticks()
        M.note_server()
        return true, ticks() - started, code
    end
    info("PROBE_FAILED", net, code)
    return false, nil, code
end

-- app_sms 每次 HTTPS 结束调用：当前出口能到主控就算验证过。
function M.note_http(ok)
    if ok then M.note_server() end
    if ok and active ~= "none" then verified[active] = ticks() end
end

-- 到过主控：清掉连续自救重启的计数（下次又出事从 30 分钟算起）。
function M.note_server()
    last_server = ticks()
    if rescue_n and rescue_n > 0 then rescue_n = 0; fskv.del("cell_rescue_n") end
end

-- ---------------------------------------------------------------- 4G 掉网自恢复
local function cell_registered()
    if not (mobile and type(mobile.status) == "function") then return true end
    local ok, status = pcall(mobile.status)
    if not ok or type(status) ~= "number" then return true end
    return status == 1 or status == 5   -- 1 已注册本地网，5 已注册漫游
end

-- 返回「出问题的起点」，没问题返回 nil。只管插了卡的板子。
--   A. 蜂窝驻网掉了（通话、短信也收不到）；
--   B. 业务靠 4G（当前线是 4G，或没线而这张卡允许 4G）却 10 分钟没到过主控；
--   C. 4G 注册着、没线可用、卡允许 4G，却拿不到 4G 上网地址：2 分钟就算（第二个返回值是要等多久）。
local function cell_trouble_since()
    if not policy.sim_ready() then unreg_since, nodata_since = nil, nil; return nil end
    local since = nil
    local registered = cell_registered()
    if registered then unreg_since = nil else unreg_since = unreg_since or ticks(); since = unreg_since end
    local p = policy.get()
    if p.cell == "allow" and (active == "cellular" or active == "none") and age(last_server) > RESCUE_FLY_MS then
        if since == nil or (since - last_server) > 0 then since = last_server end
    end
    if registered and p.cell == "allow" and active == "none" and not M.link_up("cellular") then
        nodata_since = nodata_since or ticks()
        if since == nil and age(nodata_since) >= RESCUE_NODATA_MS then return nodata_since, RESCUE_NODATA_MS end
    else
        nodata_since = nil
    end
    return since, RESCUE_FLY_MS
end

local function reboot_wait_ms()
    local n = rescue_n or 0
    local wait = RESCUE_REBOOT_MS
    for _ = 1, n do wait = wait * 2 end
    return math.min(wait, RESCUE_REBOOT_MAX_MS), n
end

function M.rescue_check()
    if busy() or running_cmd then return end
    if quiet_fly then return end   -- 按计划关着手机网络：4G 不通是正常的，不自救
    local since, need = cell_trouble_since()
    if since == nil or age(since) < need then return end
    local nodata = need == RESCUE_NODATA_MS
    local reg = cell_registered() and (nodata and "nodata" or "registered") or "unregistered"
    local wait, n = reboot_wait_ms()
    -- 重启只在到不了主控时做：Wi‑Fi / 桥接还通的话，蜂窝坏了也不打断业务。
    if age(last_server) >= wait and age(since) >= wait then
        warn("CELL_RESCUE", "REBOOT", reg, "active", active, "no_server_s", math.floor(age(last_server) / 1000), "n", n + 1)
        rescue_n = n + 1
        fskv.set("cell_rescue_n", rescue_n)
        fskv.set("cell_rescue_last", {kind = "reboot", reg = reg, active = active, n = n + 1})
        sys.wait(2000)
        rtos.reboot()
        -- 正常不会走到这里；万一没重启成功，按刚开机重新计时，别每分钟都重启。
        last_server, unreg_since, nodata_since, last_fly = ticks(), nil, nil, nil
        return
    end
    if age(last_fly) >= RESCUE_FLY_GAP_MS and mobile and type(mobile.flymode) == "function" then
        last_fly = ticks()
        warn("CELL_RESCUE", "FLYMODE", reg, "active", active, "no_server_s", math.floor(age(last_server) / 1000))
        pcall(mobile.flymode, 0, true)
        sys.wait(5000)
        pcall(mobile.flymode, 0, false)
    end
end

-- 选线：当前线断了立刻换；往更优的线切要稳定 + 验证过；通话中不主动切。
local function evaluate()
    if running_cmd and running_cmd.switching then return end
    local p = current_policy()
    local want = choose(p)
    if want == active then return end
    local current_ok = active ~= "none" and M.link_up(active) and net_allowed(active, p)
    if not current_ok then
        switch_to(want, "current_lost")
        return
    end
    if want == "none" or busy() then return end
    -- 更优的线：稳定 30 秒，且 1 分钟内验证过（不够就探一次）
    if age(up_since[want]) < STABLE_MS then return end
    if age(verified[want]) > PRECHECK_FRESH_MS and not M.probe(want) then return end
    switch_to(want, "better")
end

local function track_links()
    for _, net in ipairs(NETS) do
        if M.link_up(net) then up_since[net] = up_since[net] or ticks() else up_since[net] = nil end
    end
end

-- 后台验证非当前线（给 App 显示 / 主控判断「降 4G 有没有别的线」）。4G 很少探，省流量。
local function background_verify()
    if busy() or (running_cmd ~= nil) then return end
    local p = current_policy()
    for _, net in ipairs(NETS) do
        if net ~= active and M.link_up(net) and net_allowed(net, p) and age(verified[net]) > VERIFY_FRESH_MS then
            local gap = net == "cellular" and CELL_PROBE_MS or VERIFY_FRESH_MS
            if age(last_probe[net]) > gap then M.probe(net) end
        end
    end
end

-- ---------------------------------------------------------------- 上报
local function link_state(net, p)
    local item = {}
    if net == "wifi" and not wifi_link then
        item.state, item.reason = "unsupported", "no_wifi"
    elseif net == "usb" and not bridge.supported() then
        item.state = "unsupported"
    elseif net == "cellular" and not policy.sim_ready() then
        item.state, item.reason = "blocked", "no_sim"
    elseif not net_allowed(net, p) then
        item.state, item.reason = "blocked", p.cell == "forbid" and "card_forbid" or "card_off"
    elseif not M.link_up(net) then
        item.state = net == "usb" and "absent" or "idle"
        if net == "usb" then item.reason = "no_bridge" end
        if net == "wifi" and not wifi_link.saved() then item.reason = "wifi_not_configured" end
    elseif age(verified[net]) < VERIFY_FRESH_MS then
        item.state = "verified"
        item.at = os.time() - math.floor(age(verified[net]) / 1000)
    else
        item.state = "up"
    end
    if net == "wifi" and wifi_link then
        local ssid = wifi_link.saved()
        if ssid then item.ssid = ssid end
        item.rssi = wifi_link.rssi()
    end
    if net == "usb" then item.os = bridge.host_system() end
    return item
end

function M.report_fields()
    local p = policy.get()   -- 上报已提交的策略（事务里的临时策略不算）
    local links = {}
    for _, net in ipairs({"wifi", "usb", "cellular"}) do links[net] = link_state(net, current_policy()) end
    -- relay_default：家用烧录包（config.VOICE_RELAY_DEFAULT）请主控第一次上线时自动勾「经中转」；普通包不带。
    return {network_api = 1, quiet_fly = quiet_fly and 1 or 0, iccid_ref = policy.ref(), iccid_tail = policy.tail(),
            relay_default = (config.VOICE_RELAY_DEFAULT == true) and 1 or nil,
            net_state = {active = active, mode = p.mode, cell = p.cell, cell_source = policy.source(),
                         rev = p.rev, links = links}}
end

local last_terminal = nil
local function report(cmd_id, phase, extra)
    if not requester then return false end
    local body = extra or {}
    body.cmd_id, body.phase = cmd_id, phase
    if phase == "done" or phase == "failed" then last_terminal = {phase = phase, reason = body.reason} end
    for _ = 1, 3 do
        if requester("net-report", body) then return true end
        sys.wait(3000)
    end
    return false
end

-- ---------------------------------------------------------------- 命令
local function wait_idle(cmd, deadline)
    local told = false
    while busy() do
        if not told then report(cmd.id, "waiting_idle"); told = true end
        if ticks() - deadline >= 0 then return false end
        sys.wait(2000)
    end
    return true
end

local function do_scan(cmd)
    if not wifi_link then report(cmd.id, "failed", {reason = "no_wifi"}); return end
    if active == "wifi" then report(cmd.id, "failed", {reason = "scan_while_wifi"}); return end
    report(cmd.id, "checking")
    local ok_setup, setup = pcall(require, "wifi_setup")
    if ok_setup and setup.pause_for_usb() then sys.wait(2000) end
    local list = {}
    if pcall(wlan.scan) then
        sys.waitUntil("WLAN_SCAN_DONE", 15000)
        local ok, result = pcall(wlan.scanResult)
        if ok and type(result) == "table" then
            for _, item in pairs(result) do
                if type(item) == "table" and type(item.ssid) == "string" and #item.ssid > 0 and #list < 30 then
                    list[#list + 1] = {ssid = item.ssid, rssi = tonumber(item.rssi), ch = tonumber(item.channel or item.ch)}
                end
            end
        end
    end
    table.sort(list, function(a, b) return (a.rssi or -200) > (b.rssi or -200) end)
    report(cmd.id, "done", {scan = list})
end

local function do_precheck(cmd)
    local target = cmd.target
    if not ADAPTER[target] then report(cmd.id, "failed", {reason = "invalid"}); return end
    if target == "wifi" and not wifi_link then report(cmd.id, "failed", {reason = "no_wifi"}); return end
    report(cmd.id, "checking")
    local p = current_policy()
    if target == "cellular" and not policy.sim_ready() then report(cmd.id, "failed", {reason = "no_sim"}); return end
    if not net_allowed(target, p) then
        local reason = target == "usb" and "unsupported" or (p.cell == "forbid" and "card_forbid" or "card_off")
        report(cmd.id, "failed", {reason = reason}); return
    end
    if not M.link_up(target) then
        report(cmd.id, "failed", {reason = target == "usb" and "no_bridge" or (target == "wifi" and "wifi_no_ip" or "no_server")})
        return
    end
    local ok, rtt = M.probe(target)
    if ok then report(cmd.id, "done", {result = {active = target, rtt_ms = rtt}})
    else report(cmd.id, "failed", {reason = "no_server"}) end
end

local function do_apply(cmd, deadline)
    local before = policy.get()
    local new = {mode = cmd.mode, cell = cmd.cell}
    if not ORDER[new.mode] or not (new.cell == "allow" or new.cell == "off" or new.cell == "forbid") then
        report(cmd.id, "failed", {reason = "invalid"}); return
    end
    if not wifi_link and (new.mode == "wifi" or type(cmd.wifi) == "table") then
        report(cmd.id, "failed", {reason = "no_wifi"}); return
    end
    -- 加拿大只走电脑：4G 锁死为禁止，App 想打开 4G 一律拒绝。
    if board.cell_locked and new.cell ~= "forbid" then
        report(cmd.id, "failed", {reason = "card_forbid"}); return
    end
    if not wait_idle(cmd, deadline) then report(cmd.id, "failed", {reason = "expired"}); return end
    report(cmd.id, "checking")
    -- 1. 带 Wi‑Fi：先试连（成功才保存；验证走 Wi‑Fi 自己的网卡）。热点不能同时开（会拿不到 IP）。
    if type(cmd.wifi) == "table" and type(cmd.wifi.ssid) == "string" then
        local ok_setup, setup = pcall(require, "wifi_setup")
        if ok_setup and setup.pause_for_usb() then sys.wait(2000) end
        local success, why = wifi_link.trial(cmd.wifi.ssid, type(cmd.wifi.password) == "string" and cmd.wifi.password or "", "app")
        if not success then
            report(cmd.id, "failed", {reason = why == "busy" and "busy_call" or (wifi_link.last_trial_reason or "no_server")})
            return
        end
        verified.wifi = ticks()
    end
    -- 2. 新策略下会选哪条线，它必须 1 分钟内验证过。
    trial = new
    local target = choose(new)
    trial = nil
    if target == "none" then report(cmd.id, "failed", {reason = "need_other_link"}); return end
    if age(verified[target]) > PRECHECK_FRESH_MS then
        trial = new   -- 4G 预检要按新策略放行（卡从 off 改 allow 的情况）
        apply_guard()
        local ok = M.probe(target)
        trial = nil
        apply_guard()
        if not ok then report(cmd.id, "failed", {reason = "no_server"}); return end
    end
    -- 3. 切换（落盘事务标记：中途断电，开机回旧策略）
    if not fskv.set("net_txn", {id = cmd.id}) then report(cmd.id, "failed", {reason = "invalid"}); return end
    report(cmd.id, "switching")
    running_cmd.switching = true
    trial = new
    switch_to(target, "command")
    apply_guard()
    -- 4. 验证：经新出口到主控（poll 成功或探测成功）
    report(cmd.id, "verifying")
    local started = ticks()
    local ok, rtt = false, nil
    while ticks() - started < TXN_VERIFY_MS do
        if age(verified[target]) < (ticks() - started) then ok = true; break end
        ok, rtt = M.probe(target)
        if ok then break end
        sys.wait(5000)
    end
    -- 5. 提交或回退。降 4G 随提交一起生效（此时业务已在非 4G 线上验证过）。
    if ok and policy.commit(new.mode, new.cell, cmd.rev) then
        trial = nil
        running_cmd.switching = false
        fskv.del("net_txn")
        apply_guard()
        report(cmd.id, "done", {result = {active = active, rtt_ms = rtt}})
        info("APPLY_DONE", new.mode, new.cell, active)
    else
        trial = nil
        running_cmd.switching = false
        fskv.del("net_txn")
        apply_guard()
        switch_to(choose(policy.get()), "rollback")
        report(cmd.id, "failed", {reason = "rolled_back"})
        warn("APPLY_ROLLED_BACK", before.mode, before.cell, active)
    end
end

local function run_cmd(cmd)
    local done = fskv.get("net_cmd_done")
    if type(done) == "table" and done.id == cmd.id then
        report(cmd.id, done.phase or "failed", {reason = done.reason})   -- 主控没收到终态：补报
        return
    end
    running_cmd = {id = cmd.id}
    last_terminal = nil
    report(cmd.id, "received")
    local deadline = ticks() + CMD_TTL_MS
    local ok, err = pcall(function()
        if cmd.kind == "scan" then do_scan(cmd)
        elseif cmd.kind == "precheck" then do_precheck(cmd)
        elseif cmd.kind == "apply" then do_apply(cmd, deadline)
        else report(cmd.id, "failed", {reason = "invalid"}) end
    end)
    if not ok then
        warn("CMD_ERROR", tostring(err))
        trial = nil
        fskv.del("net_txn")
        apply_guard()
        report(cmd.id, "failed", {reason = "rolled_back"})
    end
    local final = last_terminal or {phase = "failed", reason = "rolled_back"}
    fskv.set("net_cmd_done", {id = cmd.id, phase = final.phase, reason = final.reason})
    running_cmd = nil
end

-- ---------------------------------------------------------------- 定时关机
local function quiet_clean(list)
    local out = {}
    if type(list) ~= "table" then return out end
    for _, w in ipairs(list) do
        if #out >= QUIET_MAX then break end
        if type(w) == "table" and type(w[1]) == "number" and type(w[2]) == "number"
                and w[2] > w[1] and w[2] - w[1] <= QUIET_MAX_LEN then
            out[#out + 1] = {math.floor(w[1]), math.floor(w[2])}
        end
    end
    return out
end

local function quiet_same(a, b)
    if #a ~= #b then return false end
    for i = 1, #a do
        if a[i][1] ~= b[i][1] or a[i][2] ~= b[i][2] then return false end
    end
    return true
end

-- 只看时间：现在是不是在关机时段里（不看当前走哪条线）。
local function quiet_in_window()
    local now = os.time()
    if type(now) ~= "number" or now < 1714500000 then return false end   -- 还没对过时：不关
    for _, w in ipairs(quiet_off) do
        if now >= w[1] and now < w[2] then return true end
    end
    return false
end

local function quiet_want()
    -- 只在业务走 Wi‑Fi / 电脑桥接时才关：走 4G（或没有线）时关了手机网络就谁也联系不上了。
    if active ~= "wifi" and active ~= "usb" then return false end
    return quiet_in_window()
end

-- 真正切飞行模式：openluat 文档没写 mobile.flymode 的返回值，只按 pcall 成败判断，
-- 失败保留原状态、60 秒后重试（不猜返回值，避免把成功当失败反复开关）。
local function quiet_fly_apply(want)
    local ok = pcall(mobile.flymode, 0, want)
    if not ok then
        warn("QUIET_FLY_FAIL", tostring(want))
        sys.timerStart(function() sys.publish("QUIET_EVAL") end, 60000)
        return false
    end
    quiet_fly = want
    if want then
        quiet_boot_hold = false
        fskv.set("quiet_fly", 1)
        info("QUIET_OFF", "flymode on")
    else
        quiet_hold_since = nil
        fskv.del("quiet_fly")
        -- 关机期间 4G 不通是计划内的：掉网自救从开机这一刻重新计时，别一开机就判成掉网去重启。
        last_server, unreg_since, nodata_since, last_fly = ticks(), nil, nil, ticks()
        info("QUIET_OFF", "flymode off")
    end
    sys.publish("NET_EVAL")
    -- 马上 poll 一次，把「关机中 / 已开机」报给主控（不然要等下一轮 poll，Wi‑Fi 下最多 5 分钟）。
    sys.publish("DEVICE_LINK_EVENT", "ring")
    return true
end

-- 按时段开 / 关飞行模式。通话、发短信时先不关，等结束；开机（退出飞行模式）不等。
function M.quiet_tick()
    if not (mobile and type(mobile.flymode) == "function") then return end
    if quiet_fly then
        if not quiet_in_window() then
            quiet_fly_apply(false)            -- 时段结束：开回
            return
        end
        if active == "wifi" or active == "usb" then
            quiet_hold_since = nil            -- 关机期间 Wi‑Fi / 桥接在：继续关着
            quiet_boot_hold = false
            return
        end
        if active == "cellular" then
            -- 关机开着、业务却跑到 4G 上：关了手机网络就联系不上，安全优先，开回。
            warn("QUIET_OFF", "fail-safe cellular")
            quiet_fly_apply(false)
            return
        end
        if not quiet_boot_hold then
            -- 运行中 Wi‑Fi / 桥接断了（active 变成 none）：马上开回来，改走 4G 保持在线。
            warn("QUIET_OFF", "fail-safe no link")
            quiet_fly_apply(false)
            return
        end
        -- 刚开机：Wi‑Fi 还没连上。保持关闭，最多等 10 分钟。
        quiet_hold_since = quiet_hold_since or ticks()
        if ticks() - quiet_hold_since >= QUIET_HOLD_MS then
            warn("QUIET_OFF", "fail-safe boot no link")
            quiet_fly_apply(false)
        end
        return
    end
    if not quiet_want() then return end
    if busy() then return end
    quiet_fly_apply(true)
end

-- 服务器下发的时段（每次 poll 都带；空表 = 没有关机计划）。
function M.set_quiet(q)
    if type(q) ~= "table" or type(q.off) ~= "table" then return end
    local list = quiet_clean(q.off)
    if quiet_same(list, quiet_off) then return end
    quiet_off = list
    if #list > 0 then fskv.set("quiet_off", list) else fskv.del("quiet_off") end
    info("QUIET_OFF", "windows", #list)
    sys.publish("QUIET_EVAL")
end

function M.quiet_flying() return quiet_fly end

-- 开机恢复：上次关机中重启、现在还在窗口内 → 继续关着（等 Wi‑Fi 或 10 分钟兜底）。
-- 单独拆出来是为了主机侧测试能直接覆盖这个分支。
function M.quiet_resume(saved)
    if saved and quiet_in_window() then
        quiet_fly = true
        quiet_boot_hold = true
        quiet_hold_since = ticks()
        -- 模块重启后射频状态不一定保留：这里真的再关一次，不能只改标记。
        if mobile and type(mobile.flymode) == "function" then
            pcall(mobile.flymode, 0, true)
        end
        return true
    end
    return false
end

-- app_sms 每次 poll 回应后调用。
function M.on_poll_response(response)
    if type(response.quiet) == "table" then M.set_quiet(response.quiet) end
    if type(response.sim_policy) == "table" then policy.apply_server(response.sim_policy) end
    local cmd = response.net_cmd
    if type(cmd) == "table" and type(cmd.id) == "string" and #cmd.id <= 32 and not running_cmd then
        sys.taskInit(run_cmd, cmd)
    end
    -- 开机发现中断的事务：补报
    for i = #pending_reports, 1, -1 do
        local item = table.remove(pending_reports, i)
        sys.taskInit(function() report(item.id, "failed", {reason = "rolled_back"}) end)
    end
end

-- requester(route, body)：app_sms 提供的设备请求（自动带 device_key、imei）。
function M.set_requester(fn, imei, key) requester, imei_fn, key_fn = fn, imei, key end

function M.start()
    local txn = fskv.get("net_txn")
    if type(txn) == "table" and type(txn.id) == "string" then
        warn("TXN_INTERRUPTED", txn.id)   -- 断电时事务还没提交：策略没落盘，就是旧策略
        pending_reports[#pending_reports + 1] = {id = txn.id}
        fskv.del("net_txn")
    end
    apply_guard()
    -- 试连 Wi‑Fi 的验证：主控回 403 也算这条 Wi‑Fi 通（板子清过 KV、要机主重新添加才能换身份；
    -- 不算的话这种板子永远配不上网，也就没法重新添加）。
    if wifi_link then
        wifi_link.set_verifier(function()
            local ok, _, code = M.probe("wifi")
            return ok or code == 403
        end)
    end
    -- 选线可能要发探测（会等网络），只能在任务里做：事件只是叫醒它，平时每 2 秒巡检一次。
    local function wake() sys.publish("NET_EVAL") end
    sys.subscribe("NET_LINK_CHANGED", wake)
    sys.subscribe("SIM_POLICY_CHANGED", function() apply_guard(); wake() end)
    sys.subscribe("IP_READY", wake)
    sys.subscribe("IP_LOSE", wake)
    sys.taskInit(function()
        while true do
            sys.waitUntil("NET_EVAL", 2000)
            track_links()
            local ok, err = pcall(evaluate)
            if not ok then warn("EVALUATE_ERROR", tostring(err)) end
        end
    end)
    sys.taskInit(function()
        while true do
            sys.wait(60000)
            pcall(background_verify)
        end
    end)
    -- fskv.get 没有这个键时什么都不返回（连 nil 都没有），直接传给 tonumber 会报错重启：先接到变量里。
    local saved_n = fskv.get("cell_rescue_n")
    rescue_n = tonumber(saved_n) or 0
    local last = fskv.get("cell_rescue_last")
    if type(last) == "table" then
        warn("CELL_RESCUE", "LAST", last.kind, last.reg, last.active, last.n)   -- 上次是自救重启起来的
        fskv.del("cell_rescue_last")
    end
    sys.subscribe("SERVER_CONTACT", M.note_server)   -- 长连接握手 / 心跳回应
    -- 定时关机：读回存下的时段。上次关机时重启了、窗口还没结束 → 保持飞行模式，
    -- 不能因为此时 active 还是 none 就把射频开回来；等 Wi‑Fi 连上（或 10 分钟兜底）。
    local saved_quiet = fskv.get("quiet_off")
    quiet_off = quiet_clean(saved_quiet)
    local saved_fly = fskv.get("quiet_fly")
    if saved_fly then
        if M.quiet_resume(saved_fly) then
            info("QUIET_OFF", "keep flymode after reboot")
        elseif mobile and type(mobile.flymode) == "function" then
            if pcall(mobile.flymode, 0, false) then
                fskv.del("quiet_fly")
                info("QUIET_OFF", "flymode off after reboot")
            else
                warn("QUIET_FLY_FAIL", "off after reboot")   -- 保留标记，下次开机再试
            end
        end
    end
    sys.taskInit(function()
        while true do
            sys.waitUntil("QUIET_EVAL", 20000)
            local ok, err = pcall(M.quiet_tick)
            if not ok then warn("QUIET_ERROR", tostring(err)) end
        end
    end)
    sys.taskInit(function()
        while true do
            sys.wait(60000)
            local ok, err = pcall(M.rescue_check)
            if not ok then warn("RESCUE_ERROR", tostring(err)) end
        end
    end)
    _G.NET_ADAPTER = M.adapter
    info("START", "mode", policy.get().mode, "cell", policy.get().cell)
end

return M
