-- 短信/来电事件上报服务端、拉取 App 下发的短信任务、心跳（每台设备独立凭据 + 认领码）。
local M = {}
local cfg = require "config"
local transport = require "sms_transport"
local device_link = require "device_link"
local api_route = require "api_route"   -- 直连主控不通时自动走国内中转
local board = require "board_profile"
-- 没有 Wi‑Fi 的板子（780）用空壳：上报的 Wi‑Fi 版本、信号为空，Wi‑Fi 下发一律忽略。
local wifi_link = board.wifi and require "wifi_link" or {
    report_http = function() end, rev = function() return nil end, rssi = function() return nil end,
    apply = function() end, switching = function() return false end,
}
local cell_guard = require "net_guard"
local net = require "net_manager"
local usb_bridge = require "usb_bridge"
local log_upload_ok, log_upload = pcall(require, "log_upload")
if not log_upload_ok or type(log_upload) ~= "table" then log_upload = nil end
local enabled = false
local started = false
local pending_key = "app_sms_pending"
local POLL_WAIT = 55          -- 长轮询：服务器没有任务时最多挂住 55 秒（App 判离线是 90 秒，nginx 上限 75 秒）
local POLL_TIMEOUT_MS = 70000 -- 必须大于 POLL_WAIT
local EVENT_TOPIC = "APP_SMS_EVENT"
-- 线路慢时 TLS 握手要重传，超时太短会反复放弃重来。
local DELIVER_TIMEOUT_MS = 25000
local EVENT_RETRY_MIN_MS, EVENT_RETRY_MAX_MS = 5000, 30000
-- 按实际使用的网络上报，节奏由服务器决定。
local function device_model()
    local model = "air780"
    pcall(function() model = tostring(hmeta.model() or model) end)
    return (model:gsub("[^%w%._-]", ""):sub(1, 32))
end
local LINK_RETRY_MIN_S, LINK_RETRY_MAX_S = 30, 600
local link_poll_ms = 1800000
local link_retry_s = LINK_RETRY_MIN_S
local link_last_try = nil
local SIP_DOWN_POLL_MS = 60000
local handled_command = false
local polling, holding = false, false   -- 一轮 poll 正在进行；准备重启，不再领新任务
local paused = 0                        -- 切 Wi‑Fi 期间暂停领任务（可叠加）
local function fault(reason) log.error("APP_SMS", reason) end
local function info(...) log.info("APP_SMS", ...) end
local function sim_mcc() return (mobile.imsi() or ""):sub(1,3) end
-- 北美（NANP）判定：302 加拿大 / 310~316 美国及其属地 —— 短信与来电的号码归一化都用它。
local function sim_region()
    local mcc = sim_mcc()
    return (mcc=="302" or (tonumber(mcc) and tonumber(mcc)>=310 and tonumber(mcc)<=316)) and "NANP" or "unknown"
end
local function sim_mnc()
    local imsi = mobile.imsi() or ""
    if sim_region() == "NANP" then return imsi:sub(4, 6) end
    return imsi:sub(4, 5)
end
local function device_own()
    if type(mobile.number) == "function" then return tostring(mobile.number() or "") end
    return ""
end
local function device_imei()
    if type(mobile.imei) == "function" then return tostring(mobile.imei() or "") end
    return ""
end
-- App 配网时板子收到的一次性绑定凭证（见 wifi_setup），心跳带给主控；主控回 bind_result 后删掉。
local function bind_token()
    local token = fskv.get("bind_token")
    if type(token) == "string" and #token >= 16 and #token <= 64 and token:match("^[%w_%-]+$") then return token end
    return nil
end
local function claim_code()
    local code = fskv.get("claim_code")
    if type(code) == "string" and #code == 6 then return code end
    -- crypto.trng 是真随机数（openluat 文档）；pack.unpack "I" 取 4 字节无符号整数（官方示例写法）。
    local _, n = pack.unpack(crypto.trng(4), "I")
    code = string.format("%06d", n % 1000000)
    fskv.set("claim_code", code)
    return code
end
-- 短信事件 id 的「本地存储代次」：清除 KV（重烧勾清除 KV）后序号从 1 重来，
-- 主控按设备 + id 去重，旧 id 会被判 409 冲突而丢掉新短信。代次随 KV 一起清掉、重新随机，
-- 新旧 id 就不会撞。生成后先落盘再用；写不进去就不收这条（和序号写失败同样处理）。
local function sms_epoch()
    local epoch = fskv.get("app_sms_epoch")
    if type(epoch) == "string" and epoch:match("^%x%x%x%x%x%x%x%x$") then return epoch end
    local ok, raw = pcall(crypto.trng, 4)
    if not ok or type(raw) ~= "string" or #raw ~= 4 then return nil end
    epoch = raw:toHex():lower()
    if not fskv.set("app_sms_epoch", epoch) then return nil end
    return epoch
end
local function tohex(raw)
    return (raw:gsub(".", function(c) return string.format("%02x", c:byte()) end))
end
local function device_key()
    local key = fskv.get("device_key")
    if type(key) == "string" and #key == 64 then return key end
    key = tohex(crypto.trng(32))   -- 与认领码同源：crypto.trng 真随机数（openluat 文档）
    fskv.set("device_key", key)
    return key
end
-- 远程升级请求也要带上它（主控核对是不是这台设备，见 main.lua 的 X-Device-Key）。
M.device_key = device_key
local last_shown_code, last_shown_at = nil, 0
local function tg_flag() return 0 end
local function telemetry()
    local own, up, oper, sig = device_own(), "", "", ""
    if type(mcu) == "table" and type(mcu.ticks) == "function" then
        local seconds = math.max(0, math.floor(mcu.ticks() / 1000))
        up = string.format("%02d:%02d:%02d", math.floor(seconds/3600), math.floor(seconds/60)%60, seconds%60)
    end
    if type(util_mobile) == "table" and type(util_mobile.getOper) == "function" then
        oper = tostring(util_mobile.getOper(true) or "")
    end
    if type(mobile.rsrp) == "function" then
        local value = mobile.rsrp()
        if value ~= nil then sig = tostring(value) .. "dBm" end
    end
    return own, up, oper, sig
end
-- 返回 decoded, code 两个值：code 用于区分「服务端明确拒绝这条内容」与「临时故障」。
local function request(route, value, timeout)
    value.device_key = device_key()
    local base = api_route.base()
    local code, _, body = util_http.fetch(timeout or 15000, "POST", base .. "/v1/device/" .. route,
        {["Content-Type"]="application/json", ["Authorization"]="Bearer " .. cfg.APP_DEVICE_TOKEN}, json.encode(value))
    api_route.report(base, code)
    wifi_link.report_http(type(code) == "number" and code > 0)
    net.note_http(code == 200)
    if code ~= 200 then return nil, code end
    local ok, decoded = pcall(json.decode, body)
    if ok and type(decoded)=="table" then return decoded end
    return nil, code
end
function M.notify_via_vps(tag)
    local own, up, oper, sig = telemetry()
    local response = request("notify", {id="keepalive:" .. tostring(os.time()), tag=tag, imei=device_imei(),
                                        own=own, up=up, oper=oper, sig=sig, tg=tg_flag()})
    if not response then fault("KEEPALIVE_RELAY_FAILED " .. tostring(tag)) end
    return response
end
-- 按 UTF-8 边界裁剪，别把多字节字符切成半个（服务器会当乱码）。
local function utf8_cut(s, limit)
    if #s <= limit then return s end
    local n = limit
    while n > 0 do
        local b = s:byte(n + 1)
        if not b or b < 0x80 or b >= 0xC0 then break end
        n = n - 1
    end
    return s:sub(1, n)
end
-- Each event is persisted separately; never hold all SMS in one 4095-byte fskv value.
function M.incoming(number, body, source_time)
    pcall(usb_bridge.record, {k="sms", dir="in", num=number, body=body, time=source_time})
    if not enabled then return end
    local slot
    for i=1,32 do if not fskv.get("app_in_"..i) then slot=i; break end end
    if not slot then fault("INBOX_FULL; Telegram continues"); return end
    local epoch = sms_epoch()
    if not epoch then fault("EPOCH_SAVE_FAILED"); return end
    local seq = (tonumber(fskv.get("app_sms_seq") or 0) or 0)+1
    if not fskv.set("app_sms_seq", seq) then fault("SEQUENCE_SAVE_FAILED"); return end
    local own, up, oper, sig = telemetry()
    local item = {region=sim_region(), seq=seq, imei=device_imei(), id=cfg.APP_DEVICE_ID..":"..epoch..":"..seq,
                  own=own, up=up, oper=oper, sig=sig,
                  tg=tg_flag(), number=number, body=body, source_time=source_time}
    if #json.encode(item) > 3900 then
        -- 超长短信：主项只放第一段，其余分片另存（fskv 单值上限 4095 字节）。
        -- 回滚到 2.4.8 时它只认 body，至少还能发出第一段，不会整条丢。
        local cut = utf8_cut
        -- 服务器单条正文上限 10000 字节、请求体 16 KB：总长压到 9000 字节以内，
        -- 超过的部分标 truncated，避免拼回去后被 400 拒收、整条丢掉。
        local source = body
        local body_truncated = false
        if #source > 9000 then
            source = cut(source, 9000)
            body_truncated = true
        end
        local first = cut(source, 3500)
        item.body = first
        -- JSON 转义（引号、反斜杠、换行）会让主项超过 fskv 单值 4095：
        -- 按编码后的实际长度再收，超出部分从 first 后面接着分片，不会丢字。
        while #json.encode(item) > 4000 and #first > 200 do
            first = cut(first, #first - 200)
            item.body = first
        end
        local rest = source:sub(#first + 1)
        local chunks = {first}
        while #rest > 0 and #chunks < 8 do
            local part = cut(rest, 1800)
            chunks[#chunks + 1] = part
            rest = rest:sub(#part + 1)
        end
        item.body_parts = #chunks
        if body_truncated or #rest > 0 then item.truncated = true end
        for k = 2, 8 do fskv.del("app_body_" .. slot .. "_" .. k) end
        local saved = true
        for k = 2, #chunks do
            if not fskv.set("app_body_" .. slot .. "_" .. k, chunks[k]) then saved = false; break end
        end
        if not saved then
            -- 分片写失败：退回只发第一段，别让整条短信消失。
            item.body_parts = 1
            item.truncated = true
            fault("INBOX_PARTIAL")
            for k = 2, 8 do fskv.del("app_body_" .. slot .. "_" .. k) end
        elseif #chunks > 1 then
            info("INBOX_SPLIT", #chunks, "parts")
        end
    end
    if not fskv.set("app_in_" .. slot, item) then
        fault("INBOX_PERSIST_FAILED")
        -- 主项没写进去：把刚写过的分片清掉，别留下无主数据。
        for k = 2, 8 do fskv.del("app_body_" .. slot .. "_" .. k) end
    end
    sys.publish(EVENT_TOPIC)
end
local function busy()
    return transport.busy() or (voice_bridge and voice_bridge.busy and voice_bridge.busy())
end
local function drop_item(key)
    -- 超长短信的正文分片跟着主项一起删，避免留下无主分片占 fskv。
    local slot = key:match("^app_in_(%d+)$")
    if slot then
        for k = 2, 8 do fskv.del("app_body_" .. slot .. "_" .. k) end
    end
    fskv.del(key)
end

local function deliver(route, key, item)
    if type(item) ~= "table" then
        -- 键在读之前被删/读失败：丢掉这一项继续，别拿 nil 去请求（会一直重试同一队首）。
        fskv.del(key)
        return true
    end
    local response, code = request(route, item, DELIVER_TIMEOUT_MS)
    if response then drop_item(key); return true end
    if code == 400 or code == 404 or code == 409 then
        fault(route .. " REJECTED_" .. tostring(code) .. "; dropped one bad item, queue continues")
        drop_item(key); return true
    end
    return false
end

-- 还原超长短信：主项存第一段，其余在 app_body_<slot>_<k>。缺片就整条丢掉，不半截上报。
local function load_item(key)
    local item = fskv.get(key)
    if type(item) ~= "table" then return nil end
    local parts = tonumber(item.body_parts)
    if not parts or parts <= 1 then return item end
    local slot = key:match("^app_in_(%d+)$")
    if not slot then return item end
    local buf = {item.body or ""}
    for k = 2, parts do
        local chunk = fskv.get("app_body_" .. slot .. "_" .. k)
        if type(chunk) ~= "string" then
            fault("INBOX_PART_MISSING " .. tostring(k))
            drop_item(key)
            return nil
        end
        buf[#buf + 1] = chunk
    end
    item.body = table.concat(buf)
    item.body_parts = nil
    -- 9000 字节原文转义后可能超过服务器 16 KB 请求体：按编码后的比例收短。
    local encoded = json.encode(item)
    if #encoded > 15000 then
        local keep = math.floor(#item.body * 14000 / #encoded)
        item.body = utf8_cut(item.body, math.max(1000, keep))
        item.truncated = true
    end
    return item
end
local function oldest_slot(prefix, count)
    local best, best_seq
    for i = 1, count do
        local item = fskv.get(prefix .. i)
        if item then
            local s = item.seq or 0
            if not best_seq or s < best_seq then
                best, best_seq = i, s
            end
        end
    end
    return best
end
function M.call(id, number, state, source_time, direction)
    if not enabled then return end
    local slot
    for i=1,8 do if not fskv.get("app_call_"..i) then slot=i; break end end
    if not slot then fault("CALLBOX_FULL; Telegram continues"); return end
    local seq = (tonumber(fskv.get("app_call_seq") or 0) or 0)+1
    if not fskv.set("app_call_seq", seq) then fault("CALL_SEQUENCE_SAVE_FAILED"); return end
    local own, up, oper, sig = telemetry()
    local item = {region=sim_region(), seq=seq, imei=device_imei(), tg=tg_flag(), own=own, up=up, oper=oper, sig=sig,
                  id=cfg.APP_DEVICE_ID..":call:"..tostring(id), number=number, state=state, source_time=source_time}
    if direction and direction ~= "incoming" then item.direction = direction end
    if not fskv.set("app_call_"..slot, item) then fault("CALL_PERSIST_FAILED") end
    sys.publish(EVENT_TOPIC)
end
-- 2.1.0：Wi‑Fi / 桥接 / 4G 任意一条是当前出口且在线（由 net_manager 选）。
local function ip_ready()
    return net.ready()
end
-- 事件上报：来电事件随时发（响铃时已处于通话忙状态），短信在空闲时发；有新事件立即被唤醒。
-- SIP 注册状态：心跳和状态上报都要用，必须定义在它们前面。
local function sip_state()
    local up = voice_bridge and voice_bridge.sip_up and voice_bridge.sip_up() or false
    return up, tostring(cfg.SIP_SERVER or "")
end
-- 返回 false 表示有事件没送达，要尽快重试。
local function flush_events()
    if not ip_ready() then return true end
    for _ = 1, 8 do
        local slot = oldest_slot("app_call_", 8)
        if not slot then break end
        local key = "app_call_" .. slot
        local item = load_item(key)
        if item == nil then
            drop_item(key)
        elseif not deliver("call", key, item) then
            return false
        end
    end
    -- 运营商送达报告：很小，随时发（只用来更新 App 里的「已送达」）。
    for _ = 1, 16 do
        local slot = oldest_slot("app_rpt_", 16)
        if not slot then break end
        local key = "app_rpt_" .. slot
        if not deliver("report", key, fskv.get(key)) then return false end
    end
    for _ = 1, 32 do
        if busy() then return true end
        local slot = oldest_slot("app_in_", 32)
        if not slot then break end
        local key = "app_in_" .. slot
        local item = load_item(key)
        if item == nil then
            drop_item(key)
        elseif not deliver("incoming", key, item) then
            return false
        end
    end
    return true
end
-- 上一条短信任务的结果没报成功前，不领新任务。返回 true = 可以继续轮询。
local function report_pending()
    local pending = fskv.get(pending_key)
    if not pending then return true end
    local result = {id=pending.id, status=pending.status=="attempting" and "unknown" or pending.status,
                    imei=device_imei(), refs=type(pending.refs)=="table" and pending.refs or nil}
    local response, code = request("result", result)
    if response or code == 400 or code == 404 or code == 409 then
        if not response then fault("RESULT_REJECTED_" .. tostring(code) .. "; dropped stale pending") end
        fskv.del(pending_key)
        return true
    end
    return false
end
-- 只比较差值：ticks 长时间运行后会回绕。
local function link_retry_due()
    return not link_last_try or mcu.ticks() - link_last_try >= link_retry_s * 1000
end
-- App 点「测速」：测 10 秒（50 个包，每 200 ms 一个），比自动测速更准；结果照常经 SIP_PROBE_DONE 上报。
-- 通话中、没注册上、正在测时 exsipclient 会跳过，App 那边超时提示没测成。
local function manual_probe()
    info("ROUTE_TEST", "manual")
    sys.publish("SIP_CMD", "probe", {count = 50, interval = 200})
end
-- 服务器指定新的 SIP 地址：持久化后空闲时重建 SIP，不重启蜂窝网络。返回 true = 已开始切换。
-- 只在没有短信任务、没有通话时切换：领出的任务不会重发，重启也不能打断通话。
-- 地址有两个来源：poll 的回应，和长连接直接推送（见 device_link）；两边重复给同一个地址不会重复切。
local function apply_sip_server(sip_server)
    if type(sip_server)~="string" or #sip_server>64 or not sip_server:match("^[%w%-]+%.[%w%.%-]*%w$")
        or sip_server==fskv.get("cfg_SIP_SERVER") or busy() then
        return false
    end
    if not fskv.set("cfg_SIP_SERVER", sip_server) then fault("SIP_SERVER_SAVE_FAILED"); return false end
    info("SIP_SERVER_SWITCH", sip_server)
    local bridge = require "voice_bridge"
    if not bridge.switch_server(sip_server) then
        -- 停止失败时不强行开第二个 SIP 实例；等业务空闲再回退重启。
        sys.taskInit(function()
            sys.wait(3000)
            M.reboot_when_idle("sip_switch_failed")
        end)
    end
    return true
end
-- App 改了 Wi‑Fi（主控下发 {ssid,password,rev}）：交给 wifi_link 空闲时试连，成功才保存、失败退回旧的。
-- 同一轮回应里还有短信任务时，先把短信落盘、发完、报完结果，再交 Wi‑Fi 变更（定稿第 3 节）。
local function queue_wifi(response)
    local wifi = response.wifi
    if type(wifi) == "table" and type(wifi.ssid) == "string" and type(wifi.rev) == "number" then
        wifi_link.apply(wifi.ssid, type(wifi.password) == "string" and wifi.password or "", wifi.rev)
    end
end
-- 心跳 + 领取短信任务。通话中不发起（HTTPS 会抢断蜂窝 PCM 上行）。
-- 有长连接时马上返回；要票据时也不等，否则票据要 55 秒后才到；其余情况长轮询。
local function poll_once()
    handled_command = false
    -- 准备重启或正在切 Wi‑Fi：不再领短信任务（领出的任务主控不会重发，回应收不到就丢了）
    if holding or paused > 0 then return false end
    if not ip_ready() or busy() then return false end
    if not report_pending() then return false end
    local sip_up, sip_host = sip_state()
    local want_link = not device_link.up() and not device_link.running() and link_retry_due()
    -- 不管拿不拿得到票据都要退避：未认领或服务器没开长连接时，不能每 2 秒 poll 一次。
    if want_link then
        link_last_try = mcu.ticks()
    end
    -- 硬件支持的线路（780 没有 Wi‑Fi）、桥接电脑的系统、已生效的 Wi‑Fi 版本和信号、4G 是否放行。
    local payload = {sip_up=sip_up, sip_host=sip_host, ready=type(sms.sendLong)=="function" and not busy(),
                     wait=(device_link.up() or want_link) and 0 or POLL_WAIT,
                     net=net.net_name(), net_caps=board.wifi and {"wifi","usb","cellular"} or {"usb","cellular"}, bridge_os=usb_bridge.host_system(), sim_type=cfg.SIM_TYPE=="esim" and "esim" or "physical", model=device_model(), link=want_link and 2 or nil,
                     mcc=sim_mcc(), mnc=sim_mnc(), own=device_own(), imei=device_imei(), tg=tg_flag(),
                     version=_G.VERSION, sip_user=(sip_up and cfg.SIP_USERNAME) or "",
                     ota_state=fskv.get("fota_state"),
                     wifi_rev=wifi_link.rev(), wifi_rssi=wifi_link.rssi(), cell_data=cell_guard.cell_allowed() and "on" or "off",
                     claim_code_hash=crypto.sha256(claim_code()), bind_token=bind_token(),
                     media_sec=require("voice_bridge").media_sec()}
    for key, value in pairs(cell_guard.traffic()) do payload[key] = value end
    for key, value in pairs(net.report_fields()) do payload[key] = value end
    local response = request("poll", payload, POLL_TIMEOUT_MS)
    if not response then return false end
    -- 上网方式命令（apply / scan / precheck）和卡策略：交给 net_manager 在自己的任务里做。
    net.on_poll_response(response)
    if response.fota_check == true then sys.publish("FOTA_CHECK_NOW") end
    -- 绑定凭证用过一次就作废（成没成都一样），删掉免得一直带着。
    if response.bind_result == "ok" or response.bind_result == "invalid" then
        info("BIND", response.bind_result)
        fskv.del("bind_token")
    end
    -- App 点了「测速」、长连接没送到时由 poll 带上。
    if response.route_test == true then manual_probe() end
    -- 诊断日志开关（2.3.0 起）：开着时每次都带剩余秒数，「立即上传」只带一次。
    if log_upload and type(response.log) == "table" then log_upload.on_poll(response.log) end
    -- 服务器给这台设备分配的 SIP 凭据（认领后自动下发）：写进 fskv 并重建 SIP。
    -- 密码不走日志；失败就等下一轮心跳再下发。
    local auth = response.sip_auth
    if type(auth) == "table" and type(auth.username) == "string" and type(auth.password) == "string"
        and auth.username:match("^%d%d%d%d$") and #auth.password >= 12 and #auth.password <= 64 then
        -- sip_user 只在 SIP 真正注册上时才上报（见 payload）：初始化失败、两项凭据只写进去一项
        -- 等情况下主控都会继续下发，直到用新账号注册成功。重复下发时内容相同就不重写 fskv，免得磨损。
        local function save(key, value) return fskv.get(key) == value or fskv.set(key, value) end
        if save("cfg_SIP_USERNAME", auth.username) and save("cfg_SIP_PASSWORD", auth.password) then
            -- 不在这里改 cfg：voice_bridge 和这里共用同一个 cfg 表，先改了它会以为「凭据没变」而不重建 SIP。
            -- 由 apply_credentials 自己更新；暂时没切成时 cfg 保持旧值，上报的 sip_user 还是旧的，主控下一轮会再下发。
            info("SIP_CREDENTIALS", "server assigned", auth.username)
            local bridge = require "voice_bridge"
            if not bridge.apply_credentials(auth.username, auth.password) then
                info("SIP_CREDENTIALS", "deferred until idle")
            end
        else
            fault("SIP_CREDENTIALS_SAVE_FAILED")
        end
    end
    -- 服务器要求重启：等 3 秒让日志落盘，业务空闲后重启；重启请求只会下发一次。
    if response.reboot == true then
        info("REBOOT", "server request")
        handled_command = true
        holding = true   -- 从现在起不再领新短信任务
        sys.taskInit(function()
            sys.wait(3000)
            -- 统一走 reboot_when_idle：等这一轮 poll（若同时带了短信任务，等它落盘、发送、报完结果）、
            -- 等通话和发短信结束、等 Wi‑Fi 切换（试连、App 那一版）结束，再重启。
            M.reboot_when_idle("server_request")
        end)
        -- 同一回应里带了短信任务：照常往下处理（领出的任务主控不会重发），处理完再重启。
        if type(response.command) ~= "table" then return true end
    end
    local link = response.link
    if type(link) == "table" then
        device_link.set_heartbeat(link.hb)
        if type(link.poll) == "number" and link.poll >= 60 then link_poll_ms = link.poll * 1000 end
        -- 这一轮带了短信任务：先处理短信（服务器领出的任务不会重发，不能先挂在 45 秒的长连接握手上），
        -- 长连接留到下一轮马上再开。
        if want_link and type(response.command) == "table" then
            link_last_try = nil
        elseif want_link and type(link.ticket) == "string" and #link.ticket > 0 and #link.ticket <= 128 then
            device_link.open(api_route.base(), link.ticket)
            -- 等连接结果，免得马上又开一轮长轮询
            sys.waitUntil(device_link.TOPIC, 45000)
        end
        if want_link and not device_link.up() then
            link_retry_s = math.min(link_retry_s * 2, LINK_RETRY_MAX_S)
        end
    end
    local shown = response.claim_code
    if type(shown) == "string" and #shown == 6 then
        if shown ~= fskv.get("claim_code") then fskv.set("claim_code", shown) end
        local now = os.time()
        if shown ~= last_shown_code or now - last_shown_at >= 60 then
            info("[CLAIM_CODE]", shown)
            last_shown_code, last_shown_at = shown, now
        end
    end
    -- 语音加密开关（主控按能力和节点配置决定）；老主控不带这个字段就不动。
    if response.media_dtls ~= nil then require("voice_bridge").set_dtls_offer(response.media_dtls == true) end
    local command = response.command
    if type(command)~="table" then
        queue_wifi(response)
        if apply_sip_server(response.sip_server) then return false end
        return true
    end
    -- 号码：国际号码 +8～16 位；或服务号 / 短号 3～20 位纯数字（主控 2026-12-02 起把 95533、10010 原样下发，
    -- 不再补成 +86…）。老版本只认 + 开头，短号任务被默默丢掉、也不回报，App 一直停在「发送中」。
    local number = type(command.number)=="string" and command.number or ""
    local number_ok = (number:match("^%+%d+$") and #number>=8 and #number<=16)
        or (number:match("^%d+$") and #number>=3 and #number<=20)
    if type(command.id)~="string" or not number_ok or type(command.body)~="string" or #command.body>1500 then
        -- 发不了的任务也要回报失败，否则 App 那边一直转圈、最后只显示「未知」。
        if type(command.id)=="string" and #command.id<=64 then
            fault("BAD_COMMAND " .. tostring(#number))
            if fskv.set(pending_key, {id=command.id, status="failed"}) then report_pending() end
        end
        queue_wifi(response)
        return true
    end
    -- 服务端领出的任务不会重发：先落盘再动 modem。挂起期间若来了电话，等挂断再发。
    if not fskv.set(pending_key, {id=command.id, status="attempting"}) then fault("SEND_JOURNAL_FAILED"); return true end
    while busy() do sys.wait(1000) end
    local result, refs = transport.send(command.number, command.body)
    pcall(usb_bridge.record, {k="sms", dir="out", num=command.number, body=command.body, ok=result==true})
    if not fskv.set(pending_key, {id=command.id, status=result==true and "submitted" or "unknown", refs=refs}) then
        fault("RESULT_SAVE_FAILED")
    end
    report_pending()
    queue_wifi(response)
    handled_command = true
    return true
end
-- 注册状态变化时立刻上报，App 才能马上显示“已连接”；通话中不发 HTTPS，靠下一轮心跳补上。
-- 必须带 IMEI：共享密钥的设备靠它认身份。
local probe_key, probe_at = nil, nil   -- 上次测速的线路和时间（开机计时）
local function report_sip_state()
    for _=1,3 do
        if busy() or not ip_ready() then return end
        local up, host = sip_state()
        local fields = net.report_fields()
        fields.sip_up, fields.sip_host, fields.imei, fields.net = up, host, device_imei(), net.net_name()
        fields.bridge_os = usb_bridge.host_system()
        if request("sip-state", fields, 15000) then return end
        sys.wait(3000)
    end
end
-- 切 Wi‑Fi（或其它出口）前暂停领短信任务，并等正在进行的这一轮 poll 处理完；切完调 resume_polls 恢复。
-- 否则主控可能已把短信任务领给这台设备，回应却因为断网收不到，这条短信就丢了。
function M.pause_polls()
    paused = paused + 1
    while polling do sys.wait(500) end
end
function M.resume_polls()
    if paused > 0 then paused = paused - 1 end
end
-- 所有自动重启都走这里：停领任务、等当前 poll 处理完、等通话和发短信结束，再重启。
-- 还要等 Wi‑Fi 切换（试连、App 那一版）结束：试到一半重启，断电恢复会把这一版误记成失败。
function M.reboot_when_idle(reason)
    info("REBOOT_WHEN_IDLE", tostring(reason))
    M.hold_for_reboot()
    while busy() or (type(wifi_link.switching) == "function" and wifi_link.switching()) do sys.wait(1000) end
    rtos.reboot()
end
function M.rebooting() return holding end
-- 准备重启（热点配网成功、关热点）：先停止领新短信任务，等正在进行的这一轮 poll 结束
-- （它领到的短信要先落盘、发出、报结果），再由调用方等业务空闲后重启。
function M.hold_for_reboot()
    holding = true
    while polling do sys.wait(500) end
end
function M.start()
    if started or cfg.APP_SMS_ENABLE ~= true then return end
    if type(cfg.APP_API_URL)~="string" or not cfg.APP_API_URL:match("^https://[^/]+$")
        or type(cfg.APP_DEVICE_TOKEN)~="string" or #cfg.APP_DEVICE_TOKEN<32
        or type(cfg.APP_DEVICE_ID)~="string" or not cfg.APP_DEVICE_ID:match("^[%w_-]+$") then
        enabled=false; fault("CONFIG_INVALID"); return
    end
    started=true; enabled=true
    -- 运营商送达报告（发送时要了回执）：先落盘再上报，断网也不丢；满了丢最旧的（只是少一个「已送达」）。
    sys.subscribe("SMS_REPORT", function(msg_ref, status, status_str, phone)
        if type(msg_ref) ~= "number" or type(status) ~= "number" then return end
        local slot
        for i = 1, 16 do if not fskv.get("app_rpt_" .. i) then slot = i; break end end
        slot = slot or oldest_slot("app_rpt_", 16)
        local seq = (tonumber(fskv.get("app_rpt_seq") or 0) or 0) + 1
        fskv.set("app_rpt_seq", seq)
        info("SMS_REPORT", msg_ref, status, tostring(status_str))
        if not fskv.set("app_rpt_" .. slot, {seq=seq, imei=device_imei(), ref=math.floor(msg_ref), st=math.floor(status),
                                            st_str=type(status_str)=="string" and status_str:sub(1, 40) or nil,
                                            phone=type(phone)=="string" and phone:sub(1, 40) or nil}) then
            fault("REPORT_PERSIST_FAILED")
        end
        sys.publish(EVENT_TOPIC)
    end)
    sys.subscribe("SIP_STATE_CHANGED", function() sys.taskInit(report_sip_state) end)
    -- 【2026-11-17】线路测速：SIP 新注册上（开机、换网络、换线路）5 秒后自动测一次
    -- 「板子 → 当前网络（电脑或 4G）→ 所选服务器」，结果报给服务器，App 显示绿到红的测速条。
    -- 同一条线路（服务器 + 网络）10 分钟内只测一次，注册来回跳时不会反复测。
    sys.subscribe("SIP_STATE_CHANGED", function()
        if not sip_state() then return end
        local key = tostring(cfg.SIP_SERVER or "") .. "|" .. net.net_name()
        if probe_key == key and probe_at and mcu.ticks() - probe_at < 600000 then return end
        probe_key, probe_at = key, mcu.ticks()
        sys.timerStart(function()
            if busy() or not sip_state() then probe_key = nil; return end
            sys.publish("SIP_CMD", "probe", {count = 20, interval = 200})
        end, 5000)
    end)
    sys.subscribe("SIP_PROBE_DONE", function(result)
        if type(result) ~= "table" then return end
        local current_net = net.net_name()
        sys.taskInit(function()
            for _ = 1, 3 do
                if busy() or not ip_ready() then return end
                if request("route-test", {imei=device_imei(), sip_host=tostring(cfg.SIP_SERVER or ""), net=current_net,
                                          sent=result.sent, received=result.received, avg=result.avg, max=result.max}, 15000) then
                    return
                end
                sys.wait(5000)
            end
        end)
    end)
    -- 网络切换后长连接要马上重连，不等退避时间；SIP 重新注册时会顺带上报新网络。
    sys.subscribe("EXLIB_NETDRV_NETWORK_STATUS", function()
        link_last_try = nil
        link_retry_s = LINK_RETRY_MIN_S
        sys.publish(device_link.TOPIC, "ring")
    end)
    info("PATCH_VERSION", "2026-11-28-net-mode")
    -- 上网方式命令的进度上报、候选线路探测都要用设备身份：交给 net_manager。
    -- 试连新 Wi‑Fi 的验证也由 net_manager 做（经 Wi‑Fi 网卡调无副作用的 net-probe）。
    net.set_requester(function(route, body)
        body.imei = device_imei()
        return request(route, body, 20000) ~= nil
    end, device_imei, device_key)
    -- 诊断日志上传：带设备身份走同一个 request；通话、发短信时不传。
    if log_upload then
        log_upload.start(function(route, body, timeout)
            body.imei = device_imei()
            return request(route, body, timeout)
        end, busy, ip_ready)
    end
    sys.taskInit(function()
        local retry_ms = EVENT_RETRY_MIN_MS
        while true do
            local called, delivered = pcall(flush_events)
            if not called then fault("EVENT_TASK_ERROR") end
            if called and delivered then
                retry_ms = EVENT_RETRY_MIN_MS
                sys.waitUntil(EVENT_TOPIC, EVENT_RETRY_MAX_MS)
            else
                sys.waitUntil(EVENT_TOPIC, retry_ms)
                retry_ms = math.min(retry_ms * 2, EVENT_RETRY_MAX_MS)
            end
        end
    end)
    -- 长连接稳定一段时间后，下次掉线从最短的重试间隔开始。
    sys.subscribe(device_link.TOPIC, function(event, host)
        if event == "up" then link_retry_s = LINK_RETRY_MIN_S end
        if event == "probe" then manual_probe() end
        -- 服务器经长连接直接推来的线路：不用再走 HTTPS poll，马上切。通话或发短信时等它结束（最多 30 分钟）。
        if event == "route" and host ~= fskv.get("cfg_SIP_SERVER") then
            sys.taskInit(function()
                for _ = 1, 1800 do
                    if not busy() then break end
                    sys.wait(1000)
                end
                apply_sip_server(host)
            end)
        end
    end)
    sys.taskInit(function()
        while true do
            local started_ms = mcu.ticks()
            polling = true
            local ok, continued = pcall(poll_once)
            polling = false
            if not ok then fault("POLL_TASK_ERROR") end
            -- 有长连接：等敲门或到兜底时间。刚发完一条任务要马上再取一次，队列里可能还有。
            while device_link.up() and not handled_command do
                -- SIP 没注册上时要勤快 poll：服务器靠 poll 判断切线路失败并自动切回。
                local sip_up = sip_state()
                local received, event = sys.waitUntil(device_link.TOPIC, sip_up and link_poll_ms or SIP_DOWN_POLL_MS)
                if not received or event == "ring" or event == "down" then break end
            end
            if device_link.up() or handled_command then goto continue end
            -- 失败/忙/没网时等 3 秒；服务端秒回（有任务或旧服务端不支持长轮询）时至少间隔 2 秒，防止空转
            if not (ok and continued) then sys.wait(3000)
            elseif mcu.ticks() - started_ms < 2000 then sys.wait(2000)
            else sys.wait(100) end
            ::continue::
        end
    end)
end
return M
