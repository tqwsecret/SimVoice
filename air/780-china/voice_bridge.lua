-- 蜂窝网关 <-> Asterisk 的通话桥接（V2054 纯 PCM 后端）：来电转 SIP、App 去电转蜂窝、按键、看门狗。
local M = {}
local cfg = require "config"
local sip
local initialized, registered, booting = false, false, false
local subscribed = false
local cc_ready, sip_handler_set = false, false
local cellular, signaling = "idle", "idle"
local closing_since
local direction
local generation = 0
local ring_timer, audio_timer
local audio_started = false
local last_stats
local tx_last_growth, tx_stalled
local STALL_SECONDS = tonumber(cfg.RTP_TX_STALL_SECONDS) or 3

local function info(...) log.info("VOICE", ...) end
local function warn(...) log.warn("VOICE", ...) end

-- 按键：Asterisk 以 SIP INFO 把 App 的按键送来，由模块按 VoLTE 标准发出（需 DTMF 补丁固件的 cc.sendDtmf）。
-- 没有补丁固件的板子（加拿大）走服务器带内音，这里只记日志。
local DTMF_PATCH = "2026-11-29-unified"
local dtmf_queue = {}
local function dtmf_send(digit)
    if cc ~= nil and type(cc.sendDtmf) == "function" then
        local called, ok = pcall(cc.sendDtmf, 0, digit, 300)
        info("DTMF_CC_SENT", digit, tostring(called), tostring(ok))
    else
        warn("DTMF_NO_API; firmware has no cc.sendDtmf")
    end
end
sys.taskInit(function()
    while true do
        sys.wait(100)
        while #dtmf_queue > 0 do
            local digit = table.remove(dtmf_queue, 1)
            if M.busy() then dtmf_send(digit) end
            sys.wait(350) -- 300ms 按键 + 间隔，相邻按键不能重叠
        end
    end
end)
local function queue_dtmf(digit)
    if type(digit) ~= "string" or not digit:match("^[0-9A-D*#]$") or #dtmf_queue >= 32 then return end
    dtmf_queue[#dtmf_queue + 1] = digit
    info("DTMF_QUEUED", digit, #dtmf_queue)
end

local WATCHDOG_TICK_MS = 10000
-- 注册没成功时尽快软重建 SIP：重启后开机早期 DNS/网络常没就绪，
-- 首次注册会失败；原来等 300 秒才重试，App 就显示离线几分钟。
local WATCHDOG_RETRY_SECONDS = tonumber(cfg.SIP_WATCHDOG_RETRY_SECONDS) or 20
local WATCHDOG_REBOOT_SECONDS = tonumber(cfg.SIP_WATCHDOG_REBOOT_SECONDS) or 180
local WATCHDOG_REBOOT_INTERVAL = tonumber(cfg.SIP_WATCHDOG_REBOOT_INTERVAL) or 6 * 3600
local watchdog_timer, reg_lost_at, soft_recovered_at
local watchdog_running = false
local switching_server = false

local function stop_timers()
    if ring_timer then sys.timerStop(ring_timer); ring_timer = nil end
    if audio_timer then sys.timerStop(audio_timer); audio_timer = nil end
end
local function invoke(fn, ...)
    if type(fn) ~= "function" then return false end
    local ok, result = pcall(fn, ...)
    if not ok then warn("API exception", tostring(result)); return false end
    return result ~= false
end

local out_report
local function report_outbound(state)
    if not out_report then return end
    local id, number = out_report.id, out_report.number
    if state == "ended" then out_report = nil end
    local ok, app_sms = pcall(require, "app_sms")
    if ok and app_sms and type(app_sms.call) == "function" then
        app_sms.call(id, number, state, os.date("%Y-%m-%d %H:%M:%S"), "outgoing")
    end
end

local function ip_up()
    local ok, ip = pcall(socket.localIP, (_G.NET_ADAPTER and _G.NET_ADAPTER() or socket.dft()))
    return ok and type(ip) == "string" and ip ~= "" and ip ~= "0.0.0.0"
end

local function recovery_busy()
    if M.busy() then return true end
    local ok, transport = pcall(require, "sms_transport")
    return not ok or (type(transport.busy) == "function" and transport.busy())
end

local function clear_stuck_closing()
    if cellular == "closing" or signaling == "closing" then
        closing_since = closing_since or os.time()
        if os.time() - closing_since < 15 then return end
        warn("STUCK_CLOSING_RESET", cellular, signaling)
        cellular, signaling = "idle", "idle"
        closing_since = nil
        return
    end
    closing_since = nil
end

local function sip_watchdog()
    if not initialized or switching_server then return end
    clear_stuck_closing()
    if registered or recovery_busy() or not ip_up() then
        reg_lost_at, soft_recovered_at = nil, nil
        return
    end
    local now = os.time()
    if soft_recovered_at then
        if now - soft_recovered_at < WATCHDOG_REBOOT_SECONDS then return end
        local last = 0
        pcall(function()
            local value = fskv and fskv.get("sip_wd_reboot")
            if type(value) == "number" then last = value end
        end)
        if now - last < WATCHDOG_REBOOT_INTERVAL then
            warn("SIP_WATCHDOG", "reboot rate-limited; retry soft restart")
            soft_recovered_at = now
            if invoke(sip.stop) then invoke(sip.start) end
            return
        end
        pcall(function() if fskv then fskv.set("sip_wd_reboot", now) end end)
        warn("SIP_WATCHDOG", "soft recovery failed", now - soft_recovered_at, "s; rebooting")
        -- 重启也要先停领短信任务、等进行中的 poll 处理完（主控领出的任务不会重发）。
        sys.taskInit(function()
            sys.wait(3000)
            local ok, app_sms = pcall(require, "app_sms")
            if ok and type(app_sms) == "table" and type(app_sms.reboot_when_idle) == "function" then
                app_sms.reboot_when_idle("sip_watchdog")
            else
                rtos.reboot()
            end
        end)
        return false
    end
    reg_lost_at = reg_lost_at or now
    if now - reg_lost_at < WATCHDOG_RETRY_SECONDS then return end
    warn("SIP_WATCHDOG", "registered lost", now - reg_lost_at, "s with IP up; soft restart SIP")
    reg_lost_at, soft_recovered_at = nil, now
    if invoke(sip.stop) then invoke(sip.start) end
end

local function schedule_watchdog()
    if watchdog_timer or watchdog_running then return end
    watchdog_timer = sys.timerStart(function()
        watchdog_timer = nil
        watchdog_running = true
        -- exsip.stop() waits for its network task; timer callbacks cannot yield.
        sys.taskInit(function()
            local ok, keep_running = pcall(sip_watchdog)
            watchdog_running = false
            if not ok then warn("SIP_WATCHDOG_ERROR", tostring(keep_running)) end
            if not ok or keep_running ~= false then schedule_watchdog() end
        end)
    end, WATCHDOG_TICK_MS)
end
function M.busy()
    return cellular ~= "idle" or signaling ~= "idle"
end
function M.getState()
    return {initialized=initialized, registered=registered, cellular=cellular,
        sip=signaling, audio_started=audio_started}
end
local function hang_sip()
    if sip and signaling ~= "idle" and signaling ~= "closing" then
        signaling = "closing"
        invoke(sip.hangUp)
    end
end
local function hang_cellular()
    if cellular ~= "idle" and cellular ~= "closing" then
        cellular = "closing"
        invoke(cc and cc.hangUp, 0)
    end
end
local function release(reason)
    warn("RELEASE", reason)
    dtmf_queue = {}
    stop_timers()
    hang_sip()
    hang_cellular()
end
local function reset_stall_watch()
    last_stats = nil
    tx_last_growth = os.time()
    tx_stalled = false
end

local function normalize_number(number)
    if type(number) ~= "string" or not number:match("^%+?%d+$") then return nil end
    local digits = number:gsub("^%+", "")
    if #digits < 7 or #digits > 15 then return nil end
    -- Read the active SIM each time: do not use the visited network MCC.
    -- Unknown/non-NANP SIMs keep national numbers for the modem to dial.
    local imsi = ""
    if mobile and type(mobile.imsi) == "function" then
        local ok, value = pcall(function()
            return mobile.imsi(mobile.simid and mobile.simid() or 0)
        end)
        if ok and type(value) == "string" then imsi = value end
    end
    local mcc = imsi:sub(1, 3)
    local north_america = mcc == "302" or mcc == "310" or mcc == "311"
        or mcc == "312" or mcc == "313" or mcc == "314" or mcc == "315" or mcc == "316"
    if number:sub(1,1) ~= "+" and north_america then
        if digits:match("^[2-9]%d%d[2-9]%d%d%d%d%d%d$") then number = "+1" .. digits
        elseif digits:match("^1[2-9]%d%d[2-9]%d%d%d%d%d%d$") then number = "+" .. digits end
    end
    if number:sub(1,1) ~= "+" then
        local national = digits:match("^011(%d+)$") or digits:match("^00(%d+)$")
        if national and #national >= 7 then number = "+" .. national end
    end
    -- 中国（MCC 460）：国内号码带 "+86" 前缀时运营商常直接回 486 Busy，
    -- 尤其 10086 / 10000 这类短服务号必须按本地格式拨。这里去掉 +86 再交给模组拨号；
    -- 其它国家的 SIM 完全不受影响（+1 等仍原样拨出）。
    if mcc == "460" then
        local national = number:match("^%+86(%d+)$")
        if national then
            -- 固话：E.164 里去掉了长途区号的 0（+86 21 6179 1000），国内拨要补回 0，否则拨成 2161791000 打不通。
            -- 手机号 1xx、短服务号、400 / 800 号码都不加 0。
            if national:match("^[2-9]") and #national >= 9 and not national:match("^[48]00") then
                national = "0" .. national
            end
            number = national
        end
    end
    return number
end

-- Human-readable notification only; SIP and dialing keep canonical digits.
function M.formatNumber(raw)
    local number = normalize_number(raw) or tostring(raw or "")
    local area, exchange, line = number:match("^%+1([2-9]%d%d)([2-9]%d%d)(%d%d%d%d)$")
    if area then return "+1 (" .. area .. ") " .. exchange .. "-" .. line end
    return number
end

local function outbound_number(data)
    local uri = type(data) == "table" and data.uri
    if type(uri) ~= "string" then return nil end
    return normalize_number(uri:match("^sip:simvoice%-(%+?%d+)@"))
end

-- 通话记录只在桥接程序开了记录时才发给电脑（见 usb_bridge.record）。
local call_log
local function begin_call_log(dir, number)
    call_log = {dir=dir, num=tostring(number or ""), started=mcu.ticks()}
end
local function finish_call_log()
    local entry = call_log
    call_log = nil
    if not entry then return end
    local now = mcu.ticks()
    local ok, bridge = pcall(require, "usb_bridge")
    if ok and bridge then
        pcall(bridge.record, {k="call", dir=entry.dir, num=entry.num, ans=entry.answered ~= nil,
            age=math.floor((now - entry.started) / 1000),
            dur=entry.answered and math.floor((now - entry.answered) / 1000) or 0})
    end
end

local function watch_audio()
    if audio_started then return end
    local session = generation
    audio_timer = sys.timerStart(function()
        audio_timer = nil
        if generation == session and M.busy() and not audio_started then
            release("NO_CC_AUDIO_START; inspect audio backend logs")
        end
    end, cfg.SIP_AUDIO_TIMEOUT_MS or 10000)
end

-- 来电但没有走 SIP（未就绪 / 拨号失败）时的看门狗：DISCONNECTED 丢了也不能让 cellular 永久 ringing，
-- 否则 busy() 恒真，短信、poll、静音、切网全部停摆。运营商侧响铃超时一般不超过 60 秒。
local function start_ring_watchdog()
    local session = generation
    if ring_timer then sys.timerStop(ring_timer) end
    ring_timer = sys.timerStart(function()
        ring_timer = nil
        if generation == session and cellular == "ringing" then
            warn("RING_TIMEOUT; reset cellular state")
            finish_call_log()
            cellular = "idle"
        end
    end, 90000)
end

local function on_cc(status)
    info("CC_EVENT", status)
    if status == "INCOMINGCALL" then
        if cellular ~= "idle" then return end -- repeated ring indication
        generation = generation + 1
        audio_started = false
        reset_stall_watch()
        direction = "inbound"
        cellular = "ringing"
        local log_number = (cc.lastNum and cc.lastNum()) or ""
        begin_call_log("in", normalize_number(log_number) or log_number)
        if not initialized or not registered or signaling ~= "idle" then
            warn("SIP_NOT_READY; leave SIM call ringing/voicemail")
            start_ring_watchdog()
            return
        end
        signaling = "dialing"
        local raw_number = (cc.lastNum and cc.lastNum()) or ""
        local number = normalize_number(raw_number) or raw_number
        info("CALLER_NUMBER", "raw", raw_number, "normalized", number)
        info("CALL_GROUNDWIRE", cfg.SIP_TARGET, "caller", number)
        -- Display name only: the pinned library retains 1001 in the From URI.
        if not invoke(sip.dial, tostring(cfg.SIP_TARGET), number) then
            signaling = "idle"
            warn("DIAL_FAILED; leave SIM call ringing/voicemail")
            start_ring_watchdog()
            return
        end
        local session = generation
        ring_timer = sys.timerStart(function()
            ring_timer = nil
            if generation == session and cellular == "ringing" then
                release("Groundwire answer timeout")
            end
        end, cfg.SIP_RING_TIMEOUT_MS or 25000)
    elseif status == "DISCONNECTED" or status == "HANGUP_CALL_DONE" then
        finish_call_log()
        dtmf_queue = {}
        cellular = "idle"
        audio_started = false
        stop_timers()
        if direction == "outbound" then report_outbound("ended") end
        hang_sip()
    elseif status == "MAKE_CALL_FAILED" then
        finish_call_log()
        if direction == "outbound" and cellular == "dialing" then
            report_outbound("ended")
            cellular = "idle"
            stop_timers()
            hang_sip()
        end
    elseif status == "CONNECTED" or status == "CONNECTED_NUMBER" or status == "ANSWER_CALL_DONE" then
        if call_log and not call_log.answered then call_log.answered = mcu.ticks() end
        if direction == "outbound" and cellular == "dialing" and (status == "CONNECTED" or status == "CONNECTED_NUMBER") then
            stop_timers()
            cellular = "connected"
            signaling = "answering"
            report_outbound("answered")
            info("SIMVOICE_OUTBOUND_CONNECTED; answering Groundwire")
            if not invoke(sip.accept) then release("SIP answer failed"); return end
            watch_audio()
            local session = generation
            ring_timer = sys.timerStart(function()
                ring_timer = nil
                if generation == session and signaling == "answering" then release("SIP ACK timeout") end
            end, 12000)
            return
        end
        if cellular == "answering" then
            cellular = "connected"
            info("CELLULAR_CONNECTED; waiting for CC AUDIO_START")
        end
    elseif status == "AUDIO_START" then
        if direction == "outbound" and cellular == "dialing" then
            -- Cellular early audio does not mean the remote party answered.
            audio_started = true
            info("OUTBOUND_EARLY_AUDIO; waiting for CONNECTED/CONNECTED_NUMBER")
            return
        end
        if cellular == "answering" or cellular == "connected" then
            cellular = "connected"
            audio_started = true
            if audio_timer then sys.timerStop(audio_timer); audio_timer = nil end
            info("CC_AUDIO_START; both directions must be checked by speaking")
        end
    end
end

local function on_sip(event, action, data)
    info("SIP_EVENT", event, action)
    if event == "register" then
        if action == "ok" then
            -- 每 150 秒的续注册也会走到这里：状态没变就不上报，心跳本身也带 sip_up。
            local changed = registered ~= true
            registered = true
            info("SIP_REGISTERED", cfg.SIP_USERNAME)
            if changed then sys.publish("SIP_STATE_CHANGED") end
        elseif action ~= "challenge" then
            registered = false
            warn("SIP_REGISTER_FAILED", type(data) == "table" and data.code or "")
            sys.publish("SIP_STATE_CHANGED")
        end
    elseif event == "call" then
        if action == "incoming" then
            -- exsipclient rejects competing INVITEs before touching the current dialog.
            if M.busy() then invoke(sip.fail, 486, "Busy Here"); return end
            local number = outbound_number(data)
            if not number then invoke(sip.fail, 484, "Invalid SimVoice destination"); return end
            if not initialized or not registered or type(cc.dial) ~= "function" then
                invoke(sip.fail, 503, "Cellular unavailable"); return
            end
            generation = generation + 1
            direction = "outbound"
            audio_started = false
            reset_stall_watch()
            signaling = "ringing"
            cellular = "dialing"
            info("SIMVOICE_DIAL", number)
            begin_call_log("out", number)
            -- id 用 "out-" 前缀，避免和 main.lua 来电上报的纯时间戳 id 撞车（同一秒不同方向会被服务端判冲突）。
            out_report = { id = "out-" .. tostring(os.time()), number = number }
            if not invoke(cc.dial, 0, number) then
                call_log = nil
                out_report = nil
                cellular = "idle"
                signaling = "closing"
                invoke(sip.fail, 503, "Cellular dial failed")
                return
            end
            report_outbound("ringing")
            local session = generation
            ring_timer = sys.timerStart(function()
                ring_timer = nil
                if generation == session and cellular == "dialing" then
                    release("SimVoice outbound answer timeout")
                end
            end, cfg.SIP_OUTBOUND_TIMEOUT_MS or 60000)
        elseif action == "connected" or action == "established" then
            if direction == "outbound" and cellular == "connected" and signaling == "answering" then
                signaling = "connected"
                if ring_timer then sys.timerStop(ring_timer); ring_timer = nil end
                info("GROUNDWIRE_OUTBOUND_READY")
                return
            end
            if cellular == "answering" or cellular == "connected" then return end
            if cellular ~= "ringing" or signaling ~= "dialing" then
                -- The mobile caller can hang up while the SIP 200 OK is in flight.
                signaling = "connected"
                hang_sip()
                return
            end
            stop_timers()
            signaling = "connected"
            cellular = "answering"
            info("GROUNDWIRE_ANSWERED; cc.accept(0)")
            if not invoke(cc.accept, 0) then release("SIM answer failed"); return end
            local session = generation
            audio_timer = sys.timerStart(function()
                audio_timer = nil
                if generation == session and M.busy() and not audio_started then
                    release("NO_CC_AUDIO_START; inspect audio backend logs")
                end
            end, cfg.SIP_AUDIO_TIMEOUT_MS or 10000)
        elseif action == "ended" or action == "failed" then
            if signaling == "idle" then return end -- rejection of an unrelated SIP call
            signaling = "idle"
            stop_timers()
            hang_cellular()
        end
    elseif event == "dtmf" then
        if action == "rx" and M.busy() and type(data) == "table" then
            info("DTMF_RX", data.digit)
            queue_dtmf(data.digit)
        end
    elseif event == "media" and action == "ready" then
        reset_stall_watch()
        if type(data) == "table" then
            info("RTP_READY", data.remote_ip, data.remote_port, data.codec)
        end
    elseif event == "voip" and action == "stats" and type(data) == "table" then
        info("RTP_STATS tx/rx/lost", data.tx_packets, data.rx_packets, data.rx_lost)
        -- PCM 模式的 rx_lost 是桥接层缺帧数，并非 IP 网络丢包率。
        info("RTP_RX_DETAIL bytes/parse/bad/queue/order/frame", data.rx_bytes,
            data.rx_parse_fail, data.rx_bad_payload, data.rx_queue_dropped,
            data.rx_out_of_order, data.rx_frame_dropped)
        info("RTP_ENGINE_DETAIL txerr/events/frames/played/silence", data.tx_errors,
            data.event_send_failures, data.rx_frames, data.jb_played, data.jb_silence)
        if cc and type(cc.bridgePcmStats) == "function" then
            local pcm_ok, pcm = pcall(cc.bridgePcmStats)
            if pcm_ok and type(pcm) == "table" then
                info("CC_PCM_STATS codec", pcm.sdk_codec, "ul_queued", pcm.ul_queued,
                    "ul_underflows", pcm.ul_underflows, "ul_prebuffer_silence", pcm.ul_prebuffer_silence,
                    "ul_dropped", pcm.ul_dropped, "ul_lost", pcm.ul_lost,
                    "sdk_pending", pcm.sdk_pending, "tx_dropped", pcm.tx_dropped,
                    "dl_dropped", pcm.dl_dropped, "clock_skipped", pcm.clock_skipped)
                info("CC_PCM_RX_DETAIL pushed/popped/late/duplicate/highwater", pcm.ul_pushed,
                    pcm.ul_popped, pcm.ul_late, pcm.ul_duplicate, pcm.ul_high_water)
            end
        end
        local now = os.time()
        local tx, rx = tonumber(data.tx_packets), tonumber(data.rx_packets)
        local lost = tonumber(data.rx_lost) or 0
        if last_stats and tx and rx and tx >= last_stats.tx and rx >= last_stats.rx then
            local dt = now - last_stats.time
            if dt > 0 and dt < 15 then
                info("RTP_DELTA seconds/tx/rx/lost", dt, tx-last_stats.tx,
                    rx-last_stats.rx, lost-last_stats.lost)
            end
        end
        if tx and rx and audio_started and M.busy() and last_stats and not tx_stalled then
            if tx > last_stats.tx then
                tx_last_growth = now
            elseif tx_last_growth and (now - tx_last_growth) >= STALL_SECONDS then
                tx_stalled = true
                warn("RTP_TX_STALL tx frozen", now - tx_last_growth, "s; rx still", rx, "-> hang up dead call")
                release("RTP_TX_STALL; cellular PCM uplink stopped, tx frozen")
                return
            end
        end
        if tx and rx then last_stats = {time=now, tx=tx, rx=rx, lost=lost} end
    elseif event == "voip" and action == "error" then
        release("VoIP media engine error")
    elseif event == "lifecycle" and (action == "offline" or action == "stopped") then
        registered = false
        sys.publish("SIP_STATE_CHANGED")
        if M.busy() then release("SIP offline"); signaling = "idle" end
    elseif event == "error" and action == "network_changed" then
        registered = false
        if M.busy() then release("network changed") end
    end
end

local function guarded(fn)
    return function(...)
        local ok, err = pcall(fn, ...)
        if not ok then warn("EVENT_ERROR", tostring(err)); release("event handler error") end
    end
end

function M.init()
    if initialized then return true end
    info("PATCH_VERSION", DTMF_PATCH)
    info("DTMF_API_BOOT", "cc.sendDtmf=" .. ((cc ~= nil and type(cc.sendDtmf) == "function") and "function" or "nil"))
    if not cfg.SIP_ENABLE then info("SIP_DISABLED"); return false end
    if type(cfg.SIP_PASSWORD) ~= "string" or #cfg.SIP_PASSWORD < 12 then
        warn("SIP_PASSWORD_MISSING; SMS remains available"); return false
    end
    local supported = cc and type(cc.init) == "function" and type(cc.accept) == "function"
        and type(cc.hangUp) == "function" and voip
        and type(voip.setAudioMode) == "function" and voip.AUDIO_MODE_BRIDGE ~= nil
    info("CAPABILITIES cc/voip/audio_v2/bridge", type(cc), type(voip),
        type(audio_v2), voip and voip.AUDIO_MODE_BRIDGE)
    if not supported then warn("BRIDGE_UNSUPPORTED; use EHN V2050 13/113"); return false end
    local ok, lib = pcall(require, "exsip")
    if not ok then warn("EXSIP_LOAD_FAILED", tostring(lib)); return false end
    sip = lib
    if not invoke(voip.setAudioMode, voip.AUDIO_MODE_BRIDGE) then
        warn("BRIDGE_MODE_FAILED"); return false
    end
    -- Newer cores have a separate route switch. V2050 uses global VoIP mode.
    if type(cc.setBridge) == "function" and not invoke(cc.setBridge, true) then
        warn("CC_ROUTE_FAILED"); return false
    end
    -- V2054 pure PCM backend avoids the legacy local I2S/audio_v2 path.
    -- Select it on the first CC initialization; changing backend needs reboot.
    if cc.AUDIO_MODE_BRIDGE_PCM == nil then
        warn("PCM_BRIDGE_UNSUPPORTED; flash EHN V2054_13 core and reboot")
        return false
    end
    if not cc_ready then
        local cc_ok, cc_result, cc_reason = pcall(cc.init, 0, cc.AUDIO_MODE_BRIDGE_PCM)
        if not cc_ok or cc_result == false then
            warn("CC_INIT_FAILED", tostring(cc_reason or cc_result)); return false
        end
        cc_ready = true
        info("CC_BACKEND", "PURE_PCM")
    end
    if not sip_handler_set then sip.on(guarded(on_sip)); sip_handler_set = true end
    local port = tonumber(cfg.SIP_PORT) or 5080
    local configured = invoke(sip.init, {
        sip_server_addr = cfg.SIP_SERVER, sip_server_port = port,
        sip_domain = cfg.SIP_SERVER .. ":" .. port,
        sip_username = cfg.SIP_USERNAME, sip_password = cfg.SIP_PASSWORD,
        sip_transport = "udp", adapter = (_G.NET_ADAPTER and _G.NET_ADAPTER() or socket.dft()),  -- 2.1.0：信令和 RTP 跟当前业务出口（net_manager）
        local_port = 20000 + (mcu.ticks() % 20000), rotate_local_port = true,
        rtp_port = cfg.SIP_RTP_PORT or 40000,
        codecs = {"PCMU", "PCMA"}, ptime = 20, expires = 180,
        call_timeout = 25, auto_answer = false, early_media = false,
        debug_sip_response = false, cc_sip_bridge = true,
        audio_mode = voip.AUDIO_MODE_BRIDGE,
    })
    if not configured then warn("SIP_INIT_FAILED"); return false end
    if not subscribed then sys.subscribe("CC_IND", guarded(on_cc)); subscribed = true end
    initialized = true
    if not invoke(sip.start) then initialized = false; warn("SIP_START_FAILED"); return false end
    info("SIP_STARTED waiting for SIP_REGISTERED")
    schedule_watchdog()
    return true
end

-- 空闲时只重建 SIP 会话，不重启 modem/PCM 后端、不重新获取蜂窝出口。
-- 语音加密（DTLS-SRTP）：固件带不带（心跳上报给主控）、主控下发的开关（只管本机发起的 offer）。
function M.media_sec()
    local ok, exsip_mod = pcall(require, "exsip")
    if ok and exsip_mod and type(exsip_mod.dtls_capable) == "function" and exsip_mod.dtls_capable() then
        return "dtls"
    end
    return "none"
end

function M.set_dtls_offer(flag)
    local ok, exsip_mod = pcall(require, "exsip")
    if ok and exsip_mod and type(exsip_mod.set_dtls_offer) == "function" then exsip_mod.set_dtls_offer(flag == true) end
end

function M.switch_server(host)
    if switching_server or watchdog_running or recovery_busy() then return false end
    switching_server = true
    registered = false
    sys.publish("SIP_STATE_CHANGED")
    if sip and not invoke(sip.stop) then switching_server = false; return false end
    cfg.SIP_SERVER = host
    initialized = false
    reg_lost_at, soft_recovered_at = nil, nil
    info("SIP_SERVER_SWITCH_SOFT", host)
    local ok, result = pcall(M.init)
    switching_server = false
    return ok and result == true
end

-- 服务器下发的 SIP 凭据（新设备认领后自动分配）：更新内存配置并按需重建 SIP。
-- 返回 false 表示当前忙（通话/短信）或 SIP 停止失败，等下一轮心跳再试。
function M.apply_credentials(username, password)
    if type(username) ~= "string" or type(password) ~= "string"
        or #username == 0 or #username > 16 or #password < 12 or #password > 64 then
        return false
    end
    if cfg.SIP_USERNAME == username and cfg.SIP_PASSWORD == password and initialized then
        return true
    end
    if not initialized then
        cfg.SIP_USERNAME, cfg.SIP_PASSWORD = username, password
        local ok, result = pcall(M.init)
        return ok and result ~= false
    end
    -- 忙就先不动 cfg：否则上报的 sip_user 已是新的，主控停止下发，SIP 却一直用旧账号。
    if switching_server or watchdog_running or recovery_busy() then return false end
    switching_server = true
    registered = false
    sys.publish("SIP_STATE_CHANGED")
    if sip and not invoke(sip.stop) then switching_server = false; return false end
    cfg.SIP_USERNAME, cfg.SIP_PASSWORD = username, password
    initialized = false
    reg_lost_at, soft_recovered_at = nil, nil
    info("SIP_CREDENTIALS_SWITCH", username)
    local ok, result = pcall(M.init)
    switching_server = false
    return ok and result ~= false
end

-- 现在是否已注册到 SIP 服务器：上报给服务端，App 用它显示线路状态。
function M.sip_up() return registered == true end

function M.start()
    if booting then return end
    booting = true
    if not cfg.SIP_ENABLE then info("SIP_DISABLED"); return end
    -- 通话中当前业务出口断了或换了（net_manager 发 NET_DOWN）：SIP 一侧已经不通，两侧都挂断
    -- （包括手机那一侧，否则对方还在线上）。新出口上 SIP 自动重新注册，不自动重拨；备用线掉线不影响通话。
    sys.subscribe("NET_DOWN", function(reason)
        if M.busy() then release("net_down " .. tostring(reason)) end
    end)
    sys.taskInit(function()
        info("WAIT_IP_READY")
        while true do
            -- IP_READY may have occurred before this task started. Check current IP.
            local ok, ip = pcall(socket.localIP, (_G.NET_ADAPTER and _G.NET_ADAPTER() or socket.dft()))
            if ok and type(ip) == "string" and ip ~= "" and ip ~= "0.0.0.0" then break end
            sys.waitUntil("NET_UP", 3000)
        end
        info("IP_READY; initializing SIP")
        sys.wait(1000)
        -- 开机时 modem 还没完全就绪，cc.init / sip.init 会失败。
        -- 以前从 15 秒开始翻倍（15/30/60/120…），最坏要等几分钟才注册上；
        -- 现在 5 秒起步、最多 30 秒，通常第一次或第二次就能成功。
        local delay = 5
        local waited = 0
        while not initialized do
            local ok, ready = pcall(M.init)
            if ok and ready then break end
            if not ok then warn("SIP_INIT_EXCEPTION", tostring(ready)) end
            if not cfg.SIP_ENABLE then return end
            if type(cfg.SIP_PASSWORD) ~= "string" or #cfg.SIP_PASSWORD < 12 then return end
            waited = waited + delay
            warn("SIP_INIT_RETRY", "not ready after", waited, "s; retry in", delay, "s")
            sys.wait(delay * 1000)
            delay = math.min(delay * 2, 30)
        end
    end)
end
return M

