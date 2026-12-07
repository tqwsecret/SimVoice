-- 热点配网（定稿第 4 节）：照市面 Wi‑Fi 智能设备的做法，几种入口都支持。
--   首次配置：没有任何已保存的 Wi‑Fi → 开机自动开热点，直到配好；
--   重置：快速断电重启 3 次（每次通电不到 10 秒）→ 开热点 10 分钟；
--         板上按键长按 5 秒（config.WIFI_RESET_GPIO，台架确认运行时能读到再填，默认不启用）；
--         Luatools 重烧并清除 KV → 回到「首次配置」；
--   自动兜底：连续 30 分钟连不上 Wi‑Fi 且没在通话 → 开热点 10 分钟。
-- 规则：
--   - 热点 SimVoice-<IMEI后4位>，密码 12345678（2026-11-27 用户定）；手机连上后浏览器打开 http://192.168.4.1
--   - 用 STATIONAP：开热点的同时继续重试已保存的 Wi‑Fi；自动兜底时旧 Wi‑Fi 先恢复就关热点；
--   - 热点不做 NAT、不转发 DNS（官方示例的 dnsproxy.setup(LWIP_AP, LWIP_GP) 不能用）：连热点的手机不能借板子上网，更不会走 4G；
--   - 配置页只在热点网卡上监听；提交后先试连，成功才保存，然后重启进入正常模式。
--   - 热点开着时板子能和路由器握手、却可能拿不到 DHCP（台架见过）：试连「连上了但没 IP」时，
--     记下这组 Wi‑Fi（fskv wifi_after_reboot），关热点重启，只开 STA 再试一次；成功照常绑定，失败重新开热点。
--     手机这边热点会消失，App 配网向导会转去主控那边等板子上线绑定。
-- 密码不写日志。
local M = {}
local cfg = require "config"
local wifi_link = require "wifi_link"

local AP = socket.LWIP_AP
local AP_IP = "192.168.4.1"
local QUICK_BOOT_KEY = "wifi_quick_boots"
local QUICK_BOOT_MS = 10000
local QUICK_BOOT_COUNT = 3
local FALLBACK_OFFLINE_S = 30 * 60
local PORTAL_MINUTES = 10

local active = false
local mode = nil            -- "first" / "reset" / "fallback" / "button"
local opened_at = nil
local scan_list = {}
local result = {state = "idle"}   -- 给配置页轮询：idle / trying / ok / failed
local srv_started = false
local dhcp_started = false  -- DHCP 服务只建一次：重开热点不再新增一套
local deadline = nil         -- 到点关热点（只比较差值）；首次配置为 nil，一直开到配好
local start_services        -- 下面定义：热点上的 DHCP 和配网网页
local closing = false       -- 已决定关热点、正在等空闲重启

local function info(...) log.info("WIFI_SETUP", ...) end
local function warn(...) log.warn("WIFI_SETUP", ...) end

local function imei()
    local value = ""
    pcall(function() value = tostring(mobile.imei() or "") end)
    return value
end

-- 通话中、正在发短信算忙（见 wifi_link.busy）。已落盘待上报的短信结果不算：
-- 旧 Wi‑Fi 永久失效时它报不出去，若也等它，热点就永远配不了新 Wi‑Fi。
local function busy()
    return wifi_link.busy()
end

-- 业务空闲后重启：先让 app_sms 停止领新短信任务并等当前这轮 poll 处理完，再等通话、发短信结束。
local function reboot_when_idle()
    local ok, app_sms = pcall(require, "app_sms")
    if ok and type(app_sms) == "table" and type(app_sms.reboot_when_idle) == "function" then
        app_sms.reboot_when_idle("wifi_setup")
        return
    end
    while busy() do sys.wait(1000) end
    rtos.reboot()
end

local function html_escape(text)
    return (tostring(text or ""):gsub("[&<>\"']", {["&"]="&amp;", ["<"]="&lt;", [">"]="&gt;", ["\""]="&quot;", ["'"]="&#39;"}))
end

-- 配网页默认英文（通用出厂包给海外用户）；手机系统是中文时页面脚本换成中文。
local PAGE = [[<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>SimVoice Wi-Fi</title>
<style>body{font-family:-apple-system,sans-serif;margin:0;padding:16px;background:#f5f5f7;color:#111}
.c{max-width:420px;margin:auto;background:#fff;border-radius:14px;padding:18px}
h1{font-size:20px;margin:0 0 6px}p{color:#555;font-size:14px}label{display:block;margin:14px 0 6px;font-size:14px}
input,select{width:100%;box-sizing:border-box;padding:11px;font-size:16px;border:1px solid #ccc;border-radius:9px}
button{margin-top:18px;width:100%;padding:13px;font-size:17px;border:0;border-radius:10px;background:#1f6feb;color:#fff}
.m{margin-top:14px;font-size:14px}.k{color:#888;font-size:13px}</style></head><body><div class="c">
<h1 data-t="h">Set up Wi-Fi for the gateway</h1><p data-t="i">2.4 GHz only. The gateway tests the network before saving; if it fails, your current settings stay unchanged.</p>
<label data-t="n">Wi-Fi name</label><select id="l" onchange="if(this.value)s.value=this.value"><option value="" data-t="o">Nearby Wi-Fi...</option></select>
<input id="s" maxlength="32">
<label data-t="w">Password (leave empty for open networks)</label><input id="p" type="password" maxlength="63">
<button onclick="go()" data-t="b">Save and connect</button><div class="m" id="m"></div>
<p class="k">IMEI: __IMEI__<br><span data-t="c">Claim code</span>: __CLAIM__</p></div><script>
function $(i){return document.getElementById(i)}
var T={h:'Set up Wi-Fi for the gateway',i:'2.4 GHz only. The gateway tests the network before saving; if it fails, your current settings stay unchanged.',n:'Wi-Fi name',o:'Nearby Wi-Fi...',w:'Password (leave empty for open networks)',b:'Save and connect',c:'Claim code',ph:'Or type the name',
e1:'Please enter the Wi-Fi name',e2:'Password must be at least 8 characters',t:'Connecting, about 1 minute. Your phone may briefly drop this hotspot...',bz:'The gateway is on a call or sending SMS. Please save again later.',ok:'Connected. The gateway is restarting into normal mode. You can leave this hotspot now.',f:'Could not connect: check the name and password, and make sure it is 2.4 GHz.'};
if(/^zh/i.test(navigator.language||'')){T={h:'给网关配置 Wi‑Fi',i:'只支持 2.4 GHz。保存后网关会先试连，成功才生效；失败会提示，原来的设置不受影响。',n:'Wi‑Fi 名称',o:'附近的 Wi‑Fi…',w:'密码（开放网络留空）',b:'保存并连接',c:'认领码',ph:'也可以直接输入名称',
e1:'请填写 Wi‑Fi 名称',e2:'密码至少 8 位',t:'正在连接，约需 1 分钟。手机可能会短暂断开热点，请稍候…',bz:'网关正在通话或发短信，请稍后再保存。',ok:'连接成功，网关正在重启进入正常工作。可以断开这个热点了。',f:'连不上：请检查名称和密码，或确认是 2.4 GHz。'};
document.documentElement.lang='zh-CN';document.title='SimVoice 配网'}
document.querySelectorAll('[data-t]').forEach(function(e){e.textContent=T[e.getAttribute('data-t')]});$('s').placeholder=T.ph;
fetch('/scan').then(r=>r.json()).then(d=>{(d.list||[]).forEach(n=>{var o=document.createElement('option');o.value=n;o.textContent=n;$('l').appendChild(o)})}).catch(()=>{});
function go(){var s=$('s').value,p=$('p').value;if(!s){$('m').textContent=T.e1;return}
if(p&&(p.length<8)){$('m').textContent=T.e2;return}
$('m').textContent=T.t;
fetch('/connect',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ssid:s,pwd:p})}).then(r=>r.json()).then(d=>{if(d.state=='busy'){$('m').textContent=T.bz}else poll()}).catch(()=>poll())}
function poll(){setTimeout(()=>fetch('/status').then(r=>r.json()).then(d=>{
if(d.state=='ok'||d.state=='unbound'){$('m').textContent=T.ok}
else if(d.state=='failed'){$('m').textContent=T.f}
else if(d.state=='busy'){$('m').textContent=T.bz}
else poll()}).catch(()=>poll()),3000)}
</script></body></html>]]

local function page()
    local claim = fskv.get("claim_code")
    local text = PAGE:gsub("__IMEI__", html_escape(imei()))
    text = text:gsub("__CLAIM__", html_escape(type(claim) == "string" and claim or "shown in the app after connecting"))
    return text
end

local function json_reply(value)
    return 200, {["Content-Type"] = "application/json"}, json.encode(value)
end

local function handle(fd, method, uri, headers, body)
    if uri == "/" or uri == "/index.html" then
        return 200, {["Content-Type"] = "text/html; charset=utf-8"}, page()
    elseif uri == "/scan" then
        pcall(wlan.scan)
        return json_reply({list = scan_list})
    elseif uri == "/status" then
        return json_reply({state = result.state})
    elseif uri == "/info" then
        -- App 配网向导连上热点后先核对是不是要配的那块板子。
        return json_reply({imei = imei(), version = _G.VERSION, app = 1})
    elseif uri == "/connect" and method == "POST" then
        local ok, data = pcall(json.decode, body or "")
        if not ok or type(data) ~= "table" or type(data.ssid) ~= "string" then return 400, {}, "bad request" end
        local ssid, pwd = data.ssid, type(data.pwd) == "string" and data.pwd or ""
        if #ssid < 1 or #ssid > 32 or (#pwd > 0 and (#pwd < 8 or #pwd > 63)) then return 400, {}, "bad request" end
        -- App 配网向导会带上一次性绑定凭证（主控发给登录的账户）；联网后随心跳交给主控，自动绑到那个账户。
        -- 浏览器配网不带，行为不变。凭证不写日志。
        local bind = data.bind
        if bind ~= nil and (type(bind) ~= "string" or not bind:match("^[%w_%-]+$") or #bind < 16 or #bind > 64) then
            return 400, {}, "bad request"
        end
        if result.state == "trying" then return json_reply({state = "trying"}) end
        -- 正在通话或发短信：不切网，提示稍后再试。
        if busy() then return json_reply({state = "busy"}) end
        result.state = "trying"
        info("PORTAL_SUBMIT", ssid)
        -- 回调里不能 yield：放进任务里试连。延迟一点，先把回应发回手机。
        sys.timerStart(function()
            sys.taskInit(function()
                local success, why = wifi_link.trial(ssid, pwd, "portal")
                if not success and wifi_link.last_trial_reason == "wifi_no_ip" then
                    -- 连上了但拿不到 IP：多半是热点和 STA 同开的问题。关热点重启后只用 STA 再试。
                    if fskv.set("wifi_after_reboot", {ssid = ssid, pwd = pwd, bind = bind}) then
                        info("PORTAL_RETRY_AFTER_REBOOT", ssid)
                        sys.wait(3000)
                        reboot_when_idle()
                        return
                    end
                end
                local unbound = false
                if success and bind then
                    -- 先存凭证再报结果：存不进去照常重启（Wi‑Fi 已经配好），但告诉 App「unbound」，
                    -- 让它直接改用验证码添加，不用白等。
                    if not fskv.set("bind_token", bind) then warn("BIND_TOKEN_SAVE_FAILED"); unbound = true end
                end
                result.state = success and (unbound and "unbound" or "ok") or (why == "busy" and "busy" or "failed")
                if success then
                    info("PORTAL_DONE", "rebooting into normal mode")
                    sys.wait(8000)   -- 让手机页面拿到「成功」
                    reboot_when_idle()
                end
            end)
        end, 500)
        return json_reply({state = "trying"})
    end
    return 404, {}, "not found"
end

local function on_scan_done()
    local ok, list = pcall(wlan.scanResult)
    if not ok or type(list) ~= "table" then return end
    local seen, names = {}, {}
    for _, item in pairs(list) do
        local name = item.ssid
        if type(name) == "string" and #name > 0 and not seen[name] then
            seen[name] = true
            names[#names + 1] = name
        end
    end
    scan_list = names
end

-- 开热点。minutes=nil 表示一直开到配好（首次配置）。
function M.open(reason, minutes)
    if active or closing then return end
    local id = imei()
    if #id < 8 then warn("NO_IMEI; cannot name hotspot"); return end
    active, mode, opened_at = true, reason, mcu.ticks()
    result.state = "idle"
    info("OPEN", reason, minutes or "until_configured")
    pcall(wlan.setMode, wlan.STATIONAP)
    local ok, created = pcall(wlan.createAP, "SimVoice-" .. id:sub(-4), "12345678")
    if not ok or created == false then warn("CREATE_AP_FAILED"); active = false; return end
    pcall(netdrv.ipv4, AP, AP_IP, "255.255.255.0", AP_IP)
    start_services()
    pcall(wlan.scan)
    -- 到点由下面的每分钟巡检关闭：正在试连就等试完再关，不会因为恰好在试连而一直开着。
    deadline = minutes and (mcu.ticks() + minutes * 60000) or nil
end

-- 热点上的 DHCP 和配网网页。只发地址，不给上网：不调用 dnsproxy，也不开 NAPT。
-- 按实际结果判断是否启动成功；失败的那个由每分钟巡检重试，
-- 不会出现「热点开着、手机连上却拿不到地址或打不开页面」一直到断电。
start_services = function()
    if not dhcp_started then
        local dhcp_ok, dhcpsrv = pcall(require, "dhcpsrv")
        if dhcp_ok then
            local ok_create, srv = pcall(dhcpsrv.create, {adapter = AP})
            dhcp_started = ok_create and type(srv) == "table" and srv.udp ~= nil
            if not dhcp_started then warn("DHCP_START_FAILED") end
        else
            warn("DHCPSRV_MISSING")
        end
    end
    if not srv_started then
        local ok_http, started = pcall(httpsrv.start, 80, handle, AP)
        srv_started = ok_http and started ~= false
        if not srv_started then warn("HTTP_START_FAILED") end
    end
end

-- 关热点：统一在业务空闲后重启回到正常模式（重启不丢已保存的 Wi‑Fi，也不丢已落盘的短信结果）。
-- 不用 wlan.stopAP：它返回值含义未经台架确认，关不干净时热点会继续开着；
-- 而且关掉后 DHCP / 网页服务的旧 socket 状态不明，同一次开机再开热点可能配不了网。重启最干净。
function M.close(reason)
    if not active or closing then return end
    info("CLOSE", reason)
    closing = true   -- 等重启期间不再开、不再关
    sys.taskInit(reboot_when_idle)
end

function M.active() return active end

-- 【2026-11-28】电脑配网（usb_setup）试连前调用：关掉热点、回到纯 STA。
-- 台架实测：热点开着（STATIONAP）时，板子能和路由器握手成功，却一直收不到路由器的 DHCP 回复，拿不到 IP。
-- 走 USB 配网用不到热点，所以先关。之后若离线满 30 分钟，兜底热点照常会再开。
function M.pause_for_usb()
    if not active or closing then return false end
    info("PAUSE_FOR_USB")
    pcall(wlan.stopAP)
    pcall(wlan.setMode, wlan.STATION)
    active, mode, deadline = false, nil, nil
    -- 热点关了，DHCP / 网页服务跟着失效：下次开热点要重新建，不能当成还在
    dhcp_started, srv_started = false, false
    return true
end

-- 快速断电 3 次：开机计数 +1，通电满 10 秒清零。
local function quick_boot_check()
    local count = (tonumber((fskv.get(QUICK_BOOT_KEY))) or 0) + 1   -- 外层括号：没存过时 fskv.get 什么都不返回，tonumber() 会报错
    fskv.set(QUICK_BOOT_KEY, count)
    sys.timerStart(function() fskv.set(QUICK_BOOT_KEY, 0) end, QUICK_BOOT_MS)
    if count >= QUICK_BOOT_COUNT then
        fskv.set(QUICK_BOOT_KEY, 0)
        info("QUICK_POWER_CYCLE", count)
        return true
    end
    return false
end

-- 按键长按 5 秒（默认不启用）。
local function setup_button()
    local pin = tonumber(cfg.WIFI_RESET_GPIO)
    if not pin then return end
    local pressed_at = nil
    gpio.setup(pin, function(level)
        if level == 0 then
            pressed_at = mcu.ticks()
        elseif pressed_at and mcu.ticks() - pressed_at >= 5000 then
            pressed_at = nil
            sys.publish("WIFI_SETUP_BUTTON")
        else
            pressed_at = nil
        end
    end, gpio.PULLUP, gpio.BOTH)
    sys.subscribe("WIFI_SETUP_BUTTON", function() M.open("button", PORTAL_MINUTES) end)
    info("BUTTON_ENABLED", pin)
end

function M.start()
    sys.subscribe("WLAN_SCAN_DONE", on_scan_done)
    setup_button()
    local reset = quick_boot_check()
    sys.taskInit(function()
        sys.wait(3000)   -- 等 wlan 初始化、IMEI 可读
        local net_manager = require "net_manager"
        -- 上次热点配网「连上了但没 IP」：这次热点不开，只用 STA 再试一次。
        local retry = fskv.get("wifi_after_reboot")
        if type(retry) == "table" then
            fskv.del("wifi_after_reboot")   -- 只试一次，失败不会反复重启
            local success = type(retry.ssid) == "string" and wifi_link.trial(retry.ssid, retry.pwd or "", "portal_sta")
            if success and type(retry.bind) == "string" then
                if not fskv.set("bind_token", retry.bind) then warn("BIND_TOKEN_SAVE_FAILED") end
            end
            info("PORTAL_STA_RETRY", success and "ok" or "failed")
            if not success and not wifi_link.saved() then M.open("first", nil) end
        -- 2.4.0：没配过 Wi‑Fi 就开热点（插着卡也开，方便手机按热点方式添加）。
        -- 没网时一直开到配好；4G 或桥接已经在线时开 30 分钟，到点关掉后记下来，以后在线时不再自动开
        -- （否则每 30 分钟重启一次）。要再开：快速断电 3 次，或断网 30 分钟自动兜底。
        elseif not wifi_link.saved() then
            for _ = 1, 15 do
                if net_manager.ready() then break end
                sys.wait(2000)
            end
            if fskv.get("wifi_first_portal_done") == true then
                -- 首次热点已经开过、到点关过：开机没网也不再开（否则只走 4G 的板子开机慢一点就会
                -- 「开热点 → 上线补 30 分钟 → 关掉重启 → 又开」每 30 分钟重启一次）。要配网：快速断电 3 次，
                -- 或离线满 30 分钟自动开兜底热点。
                if reset then M.open("reset", PORTAL_MINUTES) end
            elseif not net_manager.ready() then
                M.open("first", nil)
            else
                M.open("first", 30)
            end
        elseif reset then
            M.open("reset", PORTAL_MINUTES)
        end
        -- 自动兜底：离线满 30 分钟开一次；关掉后再离线满 30 分钟才再开（不会一直开着热点）。
        local offline_mark = 0
        while true do
            sys.wait(60000)
            -- 2.1.0：所有允许的线路都断了才算离线（只看 Wi‑Fi 会在走桥接 / 4G 时乱开热点）。
            local offline = net_manager.offline_seconds()
            if offline == 0 then offline_mark = 0 end
            if active and not (dhcp_started and srv_started) then
                start_services()   -- 上次 DHCP 或网页没起来：重试
            end
            if active then
                -- 自动兜底开的热点：旧 Wi‑Fi 先恢复就关掉。用户主动开的（首次/重置/按键）留到配好或超时。
                if mode == "fallback" and net_manager.ready() then
                    M.close("wifi_recovered")
                elseif mode == "first" and not deadline and net_manager.ready() then
                    -- 开机时没网开的首次热点，后来 4G / 桥接上线了：从现在起再开 30 分钟（只补设一次）
                    deadline = mcu.ticks() + 30 * 60000
                    info("FIRST_PORTAL_DEADLINE", 30)
                elseif deadline and mcu.ticks() - deadline >= 0 and result.state ~= "trying" and result.state ~= "ok" then
                    if mode == "first" then fskv.set("wifi_first_portal_done", true) end
                    M.close("timeout")
                end
                offline_mark = offline
            elseif offline - offline_mark >= FALLBACK_OFFLINE_S and not busy() then
                M.open("fallback", PORTAL_MINUTES)
            end
        end
    end)
end

return M
