-- Wi‑Fi 连接：连接、断线重连、App 下发新 Wi‑Fi 时「试连成功才保存，失败退回旧的」。
-- 替代 Air780 的 usb_bridge.lua，对外接口兼容（app_sms 原样调用）：
--   start() net() active() ready() host_system() report_http() record() rssi() apply() state() offline_seconds()
-- 网络变化时照 usb_bridge 的做法发 EXLIB_NETDRV_NETWORK_STATUS：长连接（device_link）和 SIP 都订阅它，断网立刻关旧连接。
-- 另发 WIFI_UP / WIFI_DOWN，通话桥接用它在断网时挂断两侧。
--
-- fskv（定稿第 3 节）：
--   wifi_good   确认能用的 {ssid=, pwd=, rev=}，开机连它。凭据和已生效的 App 版本号放在同一条记录里一次写入，
--               不会出现「新凭据存了、版本号没存」的中间状态；rev 随 poll 上报给主控；
--   wifi_failed 试过失败的版本号，同一版本不再试，收到更高版本再试；
--   wifi_trying 正在试的版本号：试连中途断电，重启后看 wifi_good.rev——等于它说明已提交（成功），否则算失败，
--               不会反复重启在坏配置上。
-- 首次入网：config.lua 的 WIFI_SSID/WIFI_PASSWORD（烧录预置），没有就由 wifi_setup 开热点配网。
-- 密码不写日志。
local M = {}
local cfg = require "config"

local STA = socket.LWIP_STA
local BACKOFF_S = {5, 10, 30, 60, 120}
local CONNECT_WAIT_MS = 40000

local ready = false
local started = false
local trial = false          -- 正在试新配置：主循环不插手
local offline_since = nil    -- 只比较差值
local fail_count = 0
local http_fails = 0
local pending = nil          -- App 下发、等空闲再试的 {ssid=, pwd=, rev=}
local given_up = {}          -- 本次开机已判失败的版本：失败记录万一没写进 fskv，也不会在这次开机里反复试
local last_state = "starting"

local function info(...) log.info("WIFI", ...) end
local function warn(...) log.warn("WIFI", ...) end

local function sta_ip()
    local ok, ip = pcall(socket.localIP, STA)
    if ok and type(ip) == "string" and ip ~= "" and ip ~= "0.0.0.0" then return ip end
    return nil
end

local function valid(ssid, pwd)
    return type(ssid) == "string" and #ssid >= 1 and #ssid <= 32
        and type(pwd) == "string" and (#pwd == 0 or (#pwd >= 8 and #pwd <= 63))
end

-- 当前应该连的 Wi‑Fi：fskv 里确认能用的；没有就用烧录预置的。
function M.saved()
    local good = fskv.get("wifi_good")
    if type(good) == "table" and valid(good.ssid, good.pwd or "") then
        return good.ssid, good.pwd or ""
    end
    if fskv.get("wifi_cleared") ~= true and valid(cfg.WIFI_SSID, cfg.WIFI_PASSWORD or "") then
        return cfg.WIFI_SSID, cfg.WIFI_PASSWORD or ""
    end
    return nil
end

function M.net() return "wifi" end
function M.active() return ready end
function M.ready() return ready and sta_ip() ~= nil end
function M.has_ip() return sta_ip() ~= nil end
-- 最近一次试连失败的原因（给 App 显示）：wifi_auth_failed（没握手上）/ wifi_no_ip（握手了没拿到 IP）/ no_server（有 IP 到不了主控）
local assoc_seen = false
M.last_trial_reason = nil
function M.host_system() return nil end
function M.record() end
function M.state() return last_state end
function M.rev()
    local good = fskv.get("wifi_good")
    return type(good) == "table" and type(good.rev) == "number" and good.rev or nil
end
function M.offline_seconds()
    if ready or not offline_since then return 0 end
    return math.floor((mcu.ticks() - offline_since) / 1000)
end
function M.rssi()
    if wlan and type(wlan.getInfo) == "function" then
        local ok, value = pcall(wlan.getInfo)
        if ok and type(value) == "table" and type(value.rssi) == "number" then return value.rssi end
    end
    return nil
end

-- app_sms 每次 HTTPS 结束后调用：只记日志，判断「有 IP 但上不了外网」。Wi‑Fi 只有这一条路，不切别的网络。
function M.report_http(ok)
    if ok then http_fails = 0; return end
    http_fails = http_fails + 1
    if http_fails == 3 then warn("POOR_LINK", "3 requests failed; staying on Wi-Fi") end
end

local function set_ready(value, reason)
    if ready == value then return end
    ready = value
    if value then
        offline_since = nil
        fail_count = 0
        last_state = "up"
        info("UP", sta_ip())
        -- 2.1.0 起：用不用 Wi‑Fi 由 net_manager 决定，这里只报告 Wi‑Fi 自己的状态。
        sys.publish("STA_UP")
        sys.publish("NET_LINK_CHANGED", "wifi")
    else
        offline_since = mcu.ticks()
        last_state = "down"
        warn("DOWN", reason)
        sys.publish("STA_DOWN", reason)
        sys.publish("NET_LINK_CHANGED", "wifi")
    end
end

-- 断开后等 STA 的 IP 真正释放（最多 timeout_ms）。返回 true = 已释放。
-- 之后看到的 IP 才一定来自新发起的连接，不会把旧连接残留的 IP 当成「连上了」。
local function wait_ip_released(timeout_ms)
    local released_ms = mcu.ticks()
    while sta_ip() and mcu.ticks() - released_ms < timeout_ms do
        sys.waitUntil("IP_LOSE", 1000)
    end
    return not sta_ip()
end

-- 连一次：发起连接，等 STA 拿到 IP。返回 true = 连上。
-- owner="loop" 时，一旦开始试连新配置就让出，不和试连抢着连旧 Wi‑Fi。
local function connect_once(ssid, pwd, wait_ms, owner)
    -- 开放网络（密码留空）按文档的可选参数写法不传密码，不传空字符串。需台架用开放热点确认一次。
    -- 先确认没有残留 IP（上一次连接的）：之后看到的 IP 一定来自这一次 connect，不会「假在线」。
    -- 15 秒还释放不掉就判这次失败，由调用方按失败处理（主循环会退避后再来）。
    if sta_ip() then
        pcall(wlan.disconnect)
        if not wait_ip_released(15000) then return false end
    end
    -- 上面等释放时会让出执行权：主循环在这期间若开始了试连，就不再去连旧 Wi‑Fi，同一时刻只有一方操作 STA。
    if owner == "loop" and trial then return false end
    local called, accepted
    if pwd == nil or pwd == "" then
        called, accepted = pcall(wlan.connect, ssid)
    else
        called, accepted = pcall(wlan.connect, ssid, pwd)
    end
    -- 接口直接报失败（抛异常或返回 false）：这次没发起连接，不去等 IP。
    if not called or accepted == false then return false end
    local started_ms = mcu.ticks()
    while mcu.ticks() - started_ms < wait_ms do
        if owner == "loop" and trial then return false end
        if sta_ip() and (not socket.adapter or socket.adapter(STA)) then return true end
        sys.waitUntil("IP_READY", 1000)
    end
    return false
end

-- 当前关联的 SSID（固件的 wlan.getInfo 有 ssid 字段才有值；需台架确认字段名）。
local function associated_ssid()
    if not (wlan and type(wlan.getInfo) == "function") then return nil end
    local ok, value = pcall(wlan.getInfo)
    if ok and type(value) == "table" and type(value.ssid) == "string" and #value.ssid > 0 then return value.ssid end
    return nil
end

-- 新连接能到主控：由 app_sms 提供一次「经鉴权的主控请求」（新建 HTTPS，不复用旧长连接），
-- 主控回 200 才算。酒店那种登录页 Wi‑Fi 会拦下这个请求，不会被当成能用。
local verifier = nil
function M.set_verifier(fn) verifier = fn end
local function verify_server()
    if not sta_ip() then return false end
    if not verifier then return true end
    -- 刚拿到 IP 时 DNS、路由可能还没就绪（台架：拿到 IP 0.2 秒后验证就报 -4）。
    -- 先等 2 秒，失败隔 3 秒重试，最多 4 次；中途 IP 丢了就判失败。
    sys.wait(2000)
    for attempt = 1, 4 do
        if not sta_ip() then return false end
        local ok, result = pcall(verifier)
        if ok and result == true then return true end
        if attempt < 4 then sys.wait(3000) end
    end
    return false
end

-- 主循环：一直保持连着已保存的 Wi‑Fi。没有配置就等配网（wifi_setup 负责开热点）。
local function loop()
    while true do
        if trial then
            sys.wait(1000)
        elseif ready then
            -- IP_LOSE / 断开事件会唤醒；再加 10 秒巡检兜底。
            sys.waitUntil("WIFI_CHECK", 10000)
            if not trial and not sta_ip() then set_ready(false, "ip_lost") end
        else
            local ssid, pwd = M.saved()
            if not ssid then
                last_state = "unconfigured"
                offline_since = offline_since or mcu.ticks()
                sys.waitUntil("WIFI_CONFIG_CHANGED", 30000)
            else
                -- 看门狗：15 分钟一直连不上、也不是试连/配网中，主动断开一次再重新关联。
                -- 只重置 STA，不重启整板（重启会打断正在跑的其他业务）。
                if offline_since and not trial and mcu.ticks() - offline_since > 15 * 60 * 1000
                        and not M.switching() then
                    warn("WIFI_WATCHDOG", "15min no link; reset STA")
                    pcall(wlan.disconnect)
                    offline_since = mcu.ticks()
                    fail_count = 0
                end
                last_state = "connecting"
                if connect_once(ssid, pwd, CONNECT_WAIT_MS, "loop") and not trial then
                    set_ready(true)
                    -- 烧录预置的 Wi‑Fi 连上了就存进 wifi_good：以后 config.lua 被远程升级包换掉
                    -- （升级包是通用配置，不带家里 Wi‑Fi），板子照样连它，不会掉回「没配置」。
                    local good = fskv.get("wifi_good")
                    if not (type(good) == "table" and valid(good.ssid, good.pwd or "")) then
                        if fskv.set("wifi_good", {ssid = ssid, pwd = pwd}) then
                            info("PRESET_SAVED", ssid)
                        else
                            warn("PRESET_SAVE_FAILED", ssid)
                        end
                    end
                elseif not trial then
                    offline_since = offline_since or mcu.ticks()
                    fail_count = fail_count + 1
                    local delay = BACKOFF_S[math.min(fail_count, #BACKOFF_S)]
                    -- 抖动：避免路由器重启后一批设备同时重连
                    delay = delay + (mcu.ticks() % 5)
                    warn("RETRY", "attempt", fail_count, "next in", delay, "s")
                    sys.waitUntil("WIFI_CONFIG_CHANGED", delay * 1000)
                end
            end
        end
    end
end

-- 业务忙：通话中、正在发短信。
-- with_pending=true 时，「短信任务结果已落盘、还没报给主控」也算忙：只给 App 改 Wi‑Fi 用
-- （App 的指令是经 poll 来的，说明此刻在线，结果马上能报完）。
-- 热点配网和兜底热点不等这一项：结果在 fskv 里，切网、重启都不丢，联网后照样补报；
-- 旧 Wi‑Fi 永久失效时结果根本报不出去，如果也等它，就永远配不了新 Wi‑Fi（死锁）。
local function busy(with_pending)
    if voice_bridge and voice_bridge.busy and voice_bridge.busy() then return true end
    local ok, transport = pcall(require, "sms_transport")
    if ok and transport.busy() then return true end
    return with_pending == true and fskv.get("app_sms_pending") ~= nil
end
M.busy = busy

-- 试连一组新凭据。成功：和版本号一起一次写入 wifi_good 并返回 true；失败或写入失败：连回旧的，返回 false。
-- source 只用于日志："app" / "portal" / "usb"（电脑配网）。rev：App 下发的版本号；热点配网传 nil，保留原来的版本号。
local function trial_inner(ssid, pwd, source, rev)
    -- 忙判断和占用试连状态之间没有让出执行权：检查完立刻占住，不会有电话或短信插进来。
    -- 这里只看通话和正在发短信；「待报结果」由 App 那条路的 apply_worker 事先等（最多 5 分钟）。
    if trial or busy(false) then return false, "busy" end
    if not valid(ssid, pwd) then return false, "invalid" end
    trial = true
    last_state = "trying"
    local old_ssid, old_pwd = M.saved()
    info("TRIAL_START", source, ssid)
    assoc_seen = false
    M.last_trial_reason = nil
    -- 按连接代次断开旧连接：长连接和 SIP 收到网络变化后关掉旧 socket，避免旧会话让错密码「通过」验证。
    set_ready(false, "trial")
    pcall(wlan.disconnect)
    -- 必须等旧连接的 IP 真正释放，之后看到的 IP 才一定来自新连接；
    -- 否则错密码也可能借旧连接的 IP 和旧 Wi‑Fi 通过验证，被当成好的保存下来。
    local ok = false
    if not wait_ip_released(15000) then
        warn("OLD_IP_NOT_RELEASED", source)   -- 判失败，下面连回旧的
    else
        sys.wait(1000)
        ok = connect_once(ssid, pwd, CONNECT_WAIT_MS)
        if not ok then M.last_trial_reason = assoc_seen and "wifi_no_ip" or "wifi_auth_failed" end
        -- 固件能报出当前关联的 SSID 时再核对一次：连上的必须是新填的那个，不是自动连回的旧的。
        -- 热点配网、电脑配网时可能是 STATIONAP 模式，getInfo 可能报的是热点自己的名字，不核对，只靠「等旧 IP 释放 + 主控验证」。
        local now_ssid = ok and source ~= "portal" and source ~= "usb" and associated_ssid()
        if now_ssid and now_ssid ~= ssid then
            warn("ASSOCIATED_OTHER_SSID", now_ssid)
            ok = false
        end
        -- 连上 Wi‑Fi（拿到 IP、SSID 对）就保存，主控验证不过也不回滚（2026-12-07 起）：
        -- 家里网络到主控偶尔不通（晚上国际线路丢包、主控换地址），不该因此退回旧 Wi‑Fi、甚至没网。
        -- 主控连不上由 api_route 自动改走另一条线路。代价：登录页 Wi‑Fi 也会被保存，需要时在 App/辅助工具里改。
        if ok and not verify_server() then
            warn("SERVER_UNVERIFIED", source, ssid, "keep wifi")
            M.last_trial_reason = "no_server"
        end
    end
    if ok then
        local record = {ssid = ssid, pwd = pwd, rev = rev or M.rev()}
        if not fskv.set("wifi_good", record) then
            warn("SAVE_FAILED", source)
            ok = false
        end
    end
    if ok then
        fskv.del("wifi_cleared")
        info("TRIAL_OK", source, ssid)
        trial = false
        set_ready(true)
        sys.publish("WIFI_CONFIG_CHANGED")
        return true
    end
    warn("TRIAL_FAILED", source, ssid)
    pcall(wlan.disconnect)
    -- 回滚也要等新连接的 IP 释放：否则 connect_once 看到残留 IP 就以为连回了旧 Wi‑Fi（假在线）。
    -- 15 秒还没释放就不在这里回连（会把残留 IP 当成连上），交给主循环：它在 ready=false 时会重新连已保存的 Wi‑Fi。
    local released = wait_ip_released(15000)
    sys.wait(1000)
    if old_ssid and not released then
        warn("ROLLBACK_DEFERRED", "ip not released")
    elseif old_ssid then
        info("ROLLBACK", old_ssid)
        if connect_once(old_ssid, old_pwd, CONNECT_WAIT_MS) then
            trial = false
            set_ready(true)
            return false, "failed"
        end
    end
    trial = false
    sys.publish("WIFI_CONFIG_CHANGED")
    return false, "failed"
end

-- 切网期间暂停领短信任务：先等进行中的 poll 处理完再断开旧 Wi‑Fi，
-- 否则主控可能已经把短信任务领给这台设备，回应却因为断网收不到（主控不会重发）。试完恢复。
local entering = 0   -- 已进入 M.trial、正在等 poll 结束（trial 还没置位）：重启也要等
function M.trial(ssid, pwd, source, rev)
    if trial then return false, "busy" end
    entering = entering + 1
    local ok_req, app_sms = pcall(require, "app_sms")
    local can_pause = ok_req and type(app_sms) == "table" and type(app_sms.pause_polls) == "function"
    if can_pause then app_sms.pause_polls() end
    local ok, a, b = pcall(trial_inner, ssid, pwd, source, rev)
    entering = entering - 1
    if can_pause then app_sms.resume_polls() end
    if not ok then
        warn("TRIAL_ERROR", tostring(a))
        trial = false
        sys.publish("WIFI_CONFIG_CHANGED")
        return false, "failed"
    end
    return a, b
end

-- App 改 Wi‑Fi（主控 poll 下发 wifi={ssid,password,rev}）：记下来，空闲时再试。
function M.apply(ssid, pwd, rev)
    if type(rev) ~= "number" then return end
    if rev == M.rev() or rev == fskv.get("wifi_failed") or given_up[rev] then return end
    local trying = fskv.get("wifi_trying")
    if trying == rev then return end   -- 恢复标记还留着：这一版判过失败但没写进去，不再试
    if pending and pending.rev == rev then return end
    if ssid == "" then
        -- 远程清除先不开放（定稿第 3 节）：等台架验证了本地恢复路径再开。不报 rev，App 继续显示待应用。
        warn("REMOTE_CLEAR_DISABLED", rev)
        fskv.set("wifi_failed", rev)
        return
    end
    if not valid(ssid, pwd or "") then
        warn("APP_CONFIG_INVALID", rev)
        fskv.set("wifi_failed", rev)
        return
    end
    pending = {ssid = ssid, pwd = pwd or "", rev = rev}
    info("APP_CONFIG_QUEUED", rev, ssid)
    sys.publish("WIFI_APPLY_PENDING")
end

-- app_sms 已开始「空闲后重启」：不再开始新的试连。
local function rebooting()
    local ok, app_sms = pcall(require, "app_sms")
    return ok and type(app_sms) == "table" and type(app_sms.rebooting) == "function" and app_sms.rebooting()
end

local applying = false   -- App 改 Wi‑Fi 的这一版正在处理（写了 wifi_trying 到试完）
-- 正在切 Wi‑Fi：试连中或 App 那一版正在处理。重启要等它结束，否则断电恢复会把没试完的这一版误记失败。
function M.switching() return trial or applying or entering > 0 end

local function apply_worker()
    while true do
        sys.waitUntil("WIFI_APPLY_PENDING", 60000)
        if pending then
            -- 等通话、发短信、待报的短信结果都结束再切；等完再取最新的一版（等待期间可能来了更新的）。
            -- 待报结果最多等 5 分钟：旧 Wi‑Fi 正好坏了时它报不出去，超时后只等通话和正在发短信
            -- （结果在 fskv 里，切网后照样补报），App 改的 Wi‑Fi 不会一直卡住。
            local waited_ms = mcu.ticks()
            while busy(mcu.ticks() - waited_ms < 300000) do sys.wait(2000) end
        end
        local job = pending
        if job then
            pending = nil
            -- 同一份配置（同名同密码）不用重连，直接确认生效。
            local cur_ssid, cur_pwd = M.saved()
            if cur_ssid == job.ssid and cur_pwd == job.pwd and M.ready() then
                if fskv.set("wifi_good", {ssid = job.ssid, pwd = job.pwd, rev = job.rev}) then
                    info("APP_CONFIG_SAME", job.rev)
                end
            elseif rebooting() then
                -- 准备重启：不开始新的试连（重启后主控会重新下发这一版）。
                pending = pending or job
            elseif not fskv.set("wifi_trying", job.rev) then
                -- 断电恢复标记写不进去就不切网：否则试连中途断电，重启后不知道这一版试过。稍后再试。
                warn("TRYING_MARK_SAVE_FAILED", job.rev)
                pending = pending or job
                sys.timerStart(sys.publish, 60000, "WIFI_APPLY_PENDING")
            else
                applying = true
                local ok, why = M.trial(job.ssid, job.pwd, "app", job.rev)
                if why == "busy" then
                    -- 热点那边正在试连：这一版根本没试，放回去稍后再试，不能记成失败。
                    pending = pending or job
                    fskv.del("wifi_trying")
                    sys.timerStart(sys.publish, 10000, "WIFI_APPLY_PENDING")
                else
                    if not ok then given_up[job.rev] = true end
                    if ok or fskv.set("wifi_failed", job.rev) then
                        fskv.del("wifi_trying")
                    else
                        warn("FAILED_MARK_SAVE_FAILED", job.rev)  -- 保留 wifi_trying，重启后照样判失败
                    end
                end
                applying = false
            end
        end
    end
end

function M.start()
    if started then return end
    started = true
    -- 上次试连中途断电：那一版算失败，不再试。
    local trying = fskv.get("wifi_trying")
    if type(trying) == "number" then
        if M.rev() == trying then
            info("TRIAL_COMMITTED_BEFORE_RESTART", trying)
            fskv.del("wifi_trying")
        else
            warn("TRIAL_INTERRUPTED", trying)
            given_up[trying] = true
            -- 失败记录写成功才删恢复标记；写不进去就留着，下次开机再判。
            if fskv.set("wifi_failed", trying) then fskv.del("wifi_trying") end
        end
    end
    -- 路由器里显示的设备名：默认是 LuatOS_<MAC>，改成 SimVoice + MAC 后 4 位（例如 SimVoice7E61），方便在路由器里认出来。
    -- 要在 wlan.init 之前设。不同固件 wlan.hostname 的参数形式不一样（带不带适配器序号），两种都试，读回来对上为准。
    if wlan and type(wlan.hostname) == "function" then
        local ok_mac, mac = pcall(wlan.getMac)
        local tail = (ok_mac and type(mac) == "string") and mac:gsub("[^%x]", ""):sub(-4):upper() or ""
        local name = "SimVoice" .. tail
        -- 适配器序号用 socket.LWIP_STA（不一定是 0），再试 0，最后试不带序号的写法。
        local now, used
        for _, id in ipairs({socket and socket.LWIP_STA, 0}) do
            if now ~= name and id ~= nil then
                pcall(wlan.hostname, id, name)
                local _, got = pcall(wlan.hostname, id)
                now, used = got, id
            end
        end
        if now ~= name then
            pcall(wlan.hostname, name)
            _, now = pcall(wlan.hostname)
            used = "-"
        end
        info("HOSTNAME", name, tostring(now), "id", tostring(used))
    end
    if wlan and type(wlan.init) == "function" then pcall(wlan.init) end
    sys.subscribe("IP_LOSE", function(adapter)
        if adapter == STA then sys.publish("WIFI_CHECK") end
    end)
    sys.subscribe("WLAN_STA_INC", function(evt, data)
        if evt == "DISCONNECTED" then
            info("STA_DISCONNECTED", data)
            sys.publish("WIFI_CHECK")
        elseif evt == "CONNECTED" then
            assoc_seen = true
            info("STA_CONNECTED")
        end
    end)
    sys.taskInit(function()
        while true do
            local ok, err = pcall(loop)
            if not ok then
                warn("WIFI_LOOP_ERROR", tostring(err))
                sys.wait(5000)
            end
        end
    end)
    sys.taskInit(function()
        while true do
            local ok, err = pcall(apply_worker)
            if not ok then
                warn("WIFI_APPLY_ERROR", tostring(err))
                sys.wait(5000)
                sys.publish("WIFI_APPLY_PENDING")
            end
        end
    end)
end

return M
