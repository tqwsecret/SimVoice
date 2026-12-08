-- 2.4.0 起四种板子（加拿大 780 只走电脑 / 加拿大 780 / 国内 780 / 国内 8000）用同一套脚本，
-- 唯一不同的是 config.lua（板型 BOARD_PROFILE 见 board_profile.lua，加上各自的身份和凭据）。
-- Luatools 烧录时要在 main.lua 开头读到写死的 PROJECT 和 VERSION（否则报「合并失败」）；
-- 真正用的 PROJECT 在下面按板型覆盖（远程升级靠它区分 780 和 8000 的升级包）。
PROJECT = "simvoice_forwarder"
VERSION = "2.4.22"

-- 【业务出口守卫】必须最先安装：早于 sys、config 和任何可能缓存 socket/http 函数的模块（见 net_guard.lua）。
-- Wi‑Fi / 桥接 / 4G 由 net_manager 选一条当业务出口；4G 按卡策略放行（见 sim_policy.lua）。
local net_guard = require "net_guard"
net_guard.install()
local board = require "board_profile"
-- 远程升级的项目名：主控按它找对应的升级包（780 和 8000 不同）。
PROJECT = board.project

log.setLevel("DEBUG")
pcall(require, "log_tap")  -- 桥接程序的「串口日志」用；失败不能影响开机
log.info("main", PROJECT, VERSION, "板型", board.name, "开机原因", pm.lastReson())

sys = require "sys"
sysplus = require "sysplus"

wdt.init(9000)
sys.timerLoopStart(wdt.feed, 3000)
sys.timerLoopStart(function() collectgarbage("collect") end, 3600000)
net_guard.start()

-- SIM 掉卡/网络故障自动恢复（只管蜂窝驻网，不涉及上网）
mobile.setAuto(10000, 300000, 8, true, 120000)
log.info("main", "fskv.init", fskv.init())

config = require "config"
-- 没有 Wi‑Fi 的板子（780）沿用以前的全局 DNS；8000 用各网卡自己的 DNS，只有 config 明确配了才写全局。
if not board.wifi or config.DNS_PRIMARY then
    socket.setDNS(nil, 1, config.DNS_PRIMARY or "119.29.29.29")
    socket.setDNS(nil, 2, config.DNS_SECONDARY or "223.5.5.5")
end

-- 主控地址以 config.lua（随升级包更新）为准：服务器从不下发它，但老脚本把它当身份存进了 fskv，
-- 导致 2.4.11/2.4.12 换域名后板子仍连旧域名（2026-12-01 查出）。不一致就用升级包里的值覆盖 fskv。
do
    local saved = fskv.get("cfg_APP_API_URL")
    if type(config.APP_API_URL) == "string" and config.APP_API_URL:match("^https://[^/]+$")
            and saved ~= config.APP_API_URL then
        log.info("main", "API_URL_MIGRATE", tostring(saved), config.APP_API_URL)
        fskv.set("cfg_APP_API_URL", config.APP_API_URL)
    end
end

-- 【换共享设备密钥 2026-12-08】设备密钥也和 API_URL 一样：fskv 只在首次开机写入，之后永远以 fskv 为准，
-- 主控换了密钥、升级包带着新密钥也不生效（2.4.21 就这样没换成）。服务器从不改这一项，所以升级包里的值说了算。
do
    local saved = fskv.get("cfg_APP_DEVICE_TOKEN")
    if type(config.APP_DEVICE_TOKEN) == "string" and #config.APP_DEVICE_TOKEN >= 32
            and saved ~= config.APP_DEVICE_TOKEN then
        log.info("main", "DEVICE_TOKEN_MIGRATE")
        fskv.set("cfg_APP_DEVICE_TOKEN", config.APP_DEVICE_TOKEN)
    end
end

-- 设备身份以 fskv 为准：首次开机把 config.lua 里的出厂身份写进 fskv，之后服务器重新分配的凭据只改 fskv。
local IDENTITY_KEYS = {
    "APP_DEVICE_ID", "APP_DEVICE_TOKEN", "APP_API_URL",
    "SIP_SERVER", "SIP_USERNAME", "SIP_PASSWORD", "SIP_TARGET",
}
local from_fskv = 0
for _, key in ipairs(IDENTITY_KEYS) do
    local saved = fskv.get("cfg_" .. key)
    if type(saved) == "string" and saved ~= "" then
        config[key] = saved
        from_fskv = from_fskv + 1
    elseif type(config[key]) == "string" and config[key] ~= "" then
        fskv.set("cfg_" .. key, config[key])
    end
end
log.info("main", "IDENTITY_FROM_FSKV", from_fskv)

-- 板子和固件自检：烧错固件、板型不对，开机第一屏日志就能看出来（定稿第 2 节）。
do
    local function fn(t, k) return t ~= nil and type(t[k]) == "function" end
    local function val(f) local ok, v = pcall(f); return ok and tostring(v) or "?" end
    log.info("BOARD", "bsp", val(rtos.bsp), "model", val(function() return hmeta.model() end),
        "core", val(rtos.version), "imei", val(function() return mobile.imei() end))
    log.info("CAPS", "cc.PCM", cc ~= nil and cc.AUDIO_MODE_BRIDGE_PCM ~= nil,
        "cc.bridgePcmStats", fn(cc, "bridgePcmStats"), "cc.bridgeAudioStop", fn(cc, "bridgeAudioStop"),
        "cc.sendDtmf", fn(cc, "sendDtmf"),
        "voip.BRIDGE", voip ~= nil and voip.AUDIO_MODE_BRIDGE ~= nil,
        "voip.setAudioMode", fn(voip, "setAudioMode"), "voip.pcmIn", fn(voip, "pcmIn"),
        "voip.pcmOut", fn(voip, "pcmOut"), "voip.start", fn(voip, "start"),
        "wlan", wlan ~= nil, "wlan.stopAP", fn(wlan, "stopAP"), "httpsrv", httpsrv ~= nil,
        "USB_ETHERNET", mobile.CONF_USB_ETHERNET ~= nil)
end

-- 外置硬件看门狗（Air8783W 板上有，接 GPIO27）。是不是这块板、要不要喂，第一天台架确认后在 config.lua 填
-- EXT_WDT_GPIO；没填就不碰任何 GPIO（Air780 的网络灯脚 27 在这块板上可能是看门狗，不能乱动）。
if tonumber(config.EXT_WDT_GPIO) then
    local ok, ext_wdt = pcall(require, "exair153x_wdt")
    if ok then pcall(ext_wdt.init, {wdt_pin = tonumber(config.EXT_WDT_GPIO)}) end
end

voice_bridge = require "voice_bridge"
util_http = require "util_http"
util_netled = require "util_netled"
util_mobile = require "util_mobile"
local app_sms = require "app_sms"
local device_link = require "device_link"
-- Wi‑Fi 相关模块只在有 Wi‑Fi 的板子上加载（780 上这几个文件在，但不会用到）。
local wifi_link = board.wifi and require "wifi_link" or nil
local wifi_setup = board.wifi and require "wifi_setup" or nil
local net_manager = require "net_manager"
if wifi_link then wifi_link.start() end
require("sim_policy").start()
-- USB 虚拟串口：桥接（SimVoiceBridge）和电脑配网程序共用，由 usb_transport 分流。
require("usb_transport").start()
require("usb_bridge").start()
net_manager.start()
if wifi_setup then
    wifi_setup.start()
    require("usb_setup").start()
end

-- 通话期间跳过一切非必要的网络任务：单核设备上 HTTPS 会抢断蜂窝 PCM 上行。
local function call_busy()
    return voice_bridge.busy()
end

sms.setNewSmsCb(function(sender_number, sms_content, m)
    local time = string.format("%d/%02d/%02d %02d:%02d:%02d", m.year + 2000, m.mon, m.day, m.hour, m.min, m.sec)
    log.info("smsCallback", time, sender_number, sms_content)
    -- 先存本地队列再上报：断网时短信照样收，恢复后补传。
    if not pcall(app_sms.incoming, sender_number, sms_content, time) then
        log.error("APP_SMS", "INBOX_ERROR")
    end
end)

-- 联网后（任意一条线）：网络灯、开机通知、对时。Wi‑Fi 网卡的 DNS 只有 config 里明确配了 WIFI_DNS 才写。
local function current_adapter() return _G.NET_ADAPTER and _G.NET_ADAPTER() or nil end
sys.taskInit(function()
    while not net_manager.ready() do sys.waitUntil("NET_UP", 5000) end
    if board.wifi and type(config.WIFI_DNS) == "string" and config.WIFI_DNS ~= "" then
        socket.setDNS(socket.LWIP_STA, 1, config.WIFI_DNS)
    end
    util_netled.init()
    if config.BOOT_NOTIFY then
        -- 回调里不能 yield，发包放进任务
        sys.timerStart(function() sys.taskInit(app_sms.notify_via_vps, "#BOOT_" .. pm.lastReson()) end, 5000)
    end
    if os.time() < 1714500000 then socket.sntp(nil, current_adapter()) end
    if type(config.SNTP_INTERVAL) == "number" and config.SNTP_INTERVAL >= 60000 then
        sys.timerLoopStart(function()
            if not call_busy() and net_manager.ready() then socket.sntp(nil, current_adapter()) end
        end, config.SNTP_INTERVAL)
    end
end)

-- SIM 设了 PIN：按 SIM 状态解锁，和联网无关（先经 Wi‑Fi / 桥接拿到 IP 不能让它跳过解锁）。
if type(config.PIN_CODE) == "string" and config.PIN_CODE ~= "" then
    -- 只在 SIM 明确报出「要 PIN」（SIM_IND 的 SIM_PIN）时提交，每次开机最多一次：
    -- PIN 填错时不重复提交，免得连错几次把卡锁成要 PUK；也不在 SIM 还没就绪时盲目提交。
    -- 这里在 main.lua 顶层、sys.run() 之前订阅；底层事件要等 sys.run() 开始调度才派发，不会错过。
    local pin_tried = false
    sys.subscribe("SIM_IND", function(status)
        if status == "SIM_PIN" and not pin_tried then
            pin_tried = true
            sys.taskInit(function() util_mobile.pinVerify(config.PIN_CODE) end)
        end
    end)
end

-- 蜂窝来电事件上报给服务端（App 通话记录 / 推送）；去电由 voice_bridge 自己上报。
local is_calling, call_answered = false, false
local call_id, call_number = 0, ""
local function report_call(state)
    if call_id ~= 0 then app_sms.call(call_id, call_number, state, os.date("%Y-%m-%d %H:%M:%S")) end
end
sys.subscribe("CC_IND", function(status)
    if cc == nil then return end
    if status == "INCOMINGCALL" then
        if is_calling then return end -- 振铃期间会重复触发
        is_calling, call_answered = true, false
        call_id, call_number = os.time(), cc.lastNum() or ""
        log.info("cc_status", "INCOMINGCALL", call_number)
        report_call("ringing")
    elseif status == "ANSWER_CALL_DONE" or status == "AUDIO_START" then
        if is_calling and not call_answered then
            call_answered = true
            report_call("answered")
        end
    elseif status == "DISCONNECTED" or status == "HANGUP_CALL_DONE" then
        if not is_calling then return end -- 两个事件可能都来，只报一次
        is_calling = false
        report_call(call_answered and "ended" or "missed")
    else
        log.info("cc_status", status)
    end
end)

voice_bridge.start()
app_sms.start()

-- 远程升级：每天北京时间 0 点检查一次，失败退避补查；下载完成后等通话/短信空闲再重启安装。
local function fota_busy()
    if call_busy() then return true end
    local ok, transport = pcall(require, "sms_transport")
    return ok and transport and type(transport.busy) == "function" and transport.busy()
end

local fota_ready_to_install = false
local fota_checking = false      -- 正在检查/下载：每日定时、失败补查、App 推送不能同时进 libfota2
local fota_gen = 0               -- 请求代次：过期回调只忽略，不影响新请求的状态
-- 上次停在「已下载 / 正在安装」就重启了：开机说明已经装完，别再报旧进度（App 会一直不让点更新）
do
    local ok, last = pcall(fskv.get, "fota_state")
    if ok and (last == "installing" or last == "downloaded") then pcall(fskv.set, "fota_state", "up_to_date") end
end

local function fota_set_state(state)
    pcall(fskv.set, "fota_state", state)
    -- 进度随 poll 上报：长连接下平时很少 poll，这里叫它马上报一次，App 才能看到进度。
    sys.publish(device_link.TOPIC, "ring")
end

local fota_done_day = nil
local function fota_cst_day()
    local now = os.time()
    if type(now) == "number" and now > 1700000000 then
        return math.floor((now + 8 * 3600) / 86400)
    end
    return nil
end

local fota_retry_delay = 3600
local fota_retry_pending = false
local check  -- 前置声明：补查定时器与回调都要引用它
local function fota_schedule_retry()
    local day = fota_cst_day()
    if day ~= nil and fota_done_day == day then return end  -- 今天已成功，不补查
    if fota_retry_pending then return end
    fota_retry_pending = true
    local delay = fota_retry_delay
    fota_retry_delay = math.min(fota_retry_delay * 4, 8 * 3600)
    log.info("FOTA", "本次未成功，", delay, "秒后补查一次")
    sys.timerStart(function()
        fota_retry_pending = false
        check()
    end, delay * 1000)
end
local function fota_mark_done()
    local day = fota_cst_day()
    if day ~= nil then fota_done_day = day end
    fota_retry_delay = 3600
end

local function fota_cb(ret)
    if ret == 0 then
        -- 升级包已写入升级分区，重启后由底层安装。通话/发短信期间一直等，每 10 分钟打一行日志。
        log.info("FOTA", "升级包下载完成，等通话/短信空闲后再重启安装（不打断进行中的通话）")
        fota_ready_to_install = true
        fota_set_state("downloaded")
        fota_mark_done()
        local waited = 0
        while fota_busy() do
            sys.wait(10000)
            waited = waited + 10
            if waited % 600 == 0 then
                log.info("FOTA", "仍在等待空闲，已等", waited, "秒")
            end
        end
        log.info("FOTA", "已空闲，重启安装升级包")
        fota_set_state("installing")
        app_sms.reboot_when_idle("fota")
    elseif ret == 4 then
        -- libfota2 对「服务端返回 >=300」统一报 4（常见就是「已是最新版本」），属正常情况。
        log.info("FOTA", "无需升级（已是最新版本或服务器暂无升级包）")
        fota_set_state("up_to_date")
        fota_mark_done()
    else
        log.warn("FOTA", "检查升级失败", ret)
        fota_set_state("failed:" .. tostring(ret))
        fota_schedule_retry()
    end
end

sys.taskInit(function()
    -- 没配 App 接口/设备 token 的机器不查升级（与短信上报同一套凭据要求）。
    if type(config.APP_API_URL) ~= "string" or not config.APP_API_URL:match("^https://[^/]+$")
        or type(config.APP_DEVICE_TOKEN) ~= "string" or #config.APP_DEVICE_TOKEN < 32 then
        log.info("FOTA", "未配置设备接口，跳过远程升级")
        return
    end
    -- 远程升级默认打开；config.lua 写 FOTA_ENABLE=false 才关闭。
    -- 主控只给按 IMEI 登记了升级包的设备下发（vps/scripts/release_fota.py），没登记就是「无需升级」。
    -- 台架上可设 FOTA_PROBE_ONCE=true：只发一次「检查」请求、不下载，日志看它走哪条线。
    local waited = 0
    while waited < 5 * 60 * 1000 and not net_manager.ready() do
        sys.waitUntil("NET_UP", 3000)
        waited = waited + 3000
    end
    local model = ""
    pcall(function() model = tostring(hmeta.model() or "") end)
    model = model:gsub("[^%w%._-]", ""):sub(1, 40)
    -- 8000 带 platform=air8000；780 带 dtmf=1（本机是 DTMF 补丁底层时），主控据此只给配套的升级包。
    -- 主控地址每次检查时现取（api_route：直连不通会改走国内中转）。
    local api_route = require "api_route"
    local check_path = "/v1/fota/check?model=" .. model
        .. (board.platform and ("&platform=" .. board.platform)
            or ((cc ~= nil and type(cc.sendDtmf) == "function") and "&dtmf=1" or "")) .. "&"
    if config.FOTA_PROBE_ONCE == true then
        -- probe=1：主控只回「有没有新版本」，不发升级包正文。
        local url = api_route.base() .. check_path .. "probe=1&imei=" .. tostring(mobile.imei() or "") .. "&project_key=simvoice"
            .. "&firmware_name=" .. PROJECT .. "_LuatOS-SoC_" .. rtos.bsp() .. "&version=" .. VERSION
        local code = http.request("GET", url, {["Authorization"] = "Bearer " .. config.APP_DEVICE_TOKEN}, nil,
            {adapter = current_adapter(), timeout = 30000}).wait()
        log.info("FOTA", "PROBE_ONLY", "code", code, "net", net_manager.active(), "（只检查，不下载）")
    end
    if config.FOTA_ENABLE == false then
        log.info("FOTA", "远程升级已关闭（config.lua 的 FOTA_ENABLE），请用 Luatools 烧录")
        return
    end
    local ok, libfota2 = pcall(require, "libfota2")
    if not ok then
        log.warn("FOTA", "当前固件没有 libfota2，跳过远程升级")
        return
    end
    -- 开机 5 分钟后做第一次检查；App 点了更新就不用等。
    sys.waitUntil("FOTA_CHECK_NOW", 5 * 60 * 1000)
    local opts = {
        -- 末尾的 & 是必须的：libfota2 会把 imei / project_key / firmware_name / version 拼在后面。
        url = api_route.base() .. check_path,
        -- 自己传 IMEI：不走 libfota2 默认的「按型号查设备标识」，老底包更稳。
        imei = tostring(mobile.imei() or ""),
        -- 自建服务器不用合宙项目 key，但 libfota2 要求这个字段非空。
        project_key = "simvoice",
        version = VERSION,
        firmware_name = PROJECT .. "_LuatOS-SoC_" .. rtos.bsp(),
        -- 设备 token 放请求头（不放 URL），避免密钥出现在任何访问日志里。
        -- X-Device-Key：这台设备自己的凭据，主控核对后才给它的升级包（共享密钥不够）。
        headers = {["Authorization"] = "Bearer " .. config.APP_DEVICE_TOKEN, ["X-Device-Key"] = app_sms.device_key()},
        -- 升级包也走校验过证书的 HTTPS（libfota2 把它传给 http.request）。
        server_cert = require("server_ca"),
        timeout = 120000,
    }
    check = function()
        if fota_ready_to_install or fota_checking then return end
        if fota_busy() then
            log.info("FOTA", "通话/发短信中，本次升级检查延后补查")
            fota_set_state("busy")
            fota_schedule_retry()
            return
        end
        log.info("FOTA", "检查远程升级，当前版本", VERSION)
        -- libfota2 只在 url_done 为空时把 imei/version 拼到 URL 后面；每次换地址都要清掉，否则第二次起的检查不带 IMEI。
        opts.url = api_route.base() .. check_path
        opts.url_done = nil
        opts.server_cert = api_route.ca(opts.url) or require("server_ca")
        fota_set_state("checking")
        fota_checking = true
        fota_gen = fota_gen + 1
        local generation = fota_gen
        -- 看门狗：libfota2 一直不回调时释放本次锁（只释放自己那一代，不碰新请求）。
        sys.timerStart(function()
            if fota_gen == generation and fota_checking then
                log.warn("FOTA", "检查超时，释放锁")
                fota_checking = false
            end
        end, 10 * 60 * 1000)
        -- 用 pcall 兜住库内部的异常：升级本身出问题也绝不能让主任务挂掉（其他功能照常跑）。
        local ok, err = pcall(libfota2.request, function(ret)
            if fota_gen ~= generation then
                log.warn("FOTA", "忽略过期回调", tostring(ret))
                return
            end
            fota_checking = false
            fota_cb(ret)
        end, opts)
        if not ok then
            log.warn("FOTA", "发起检查失败", tostring(err))
            fota_checking = false
            fota_set_state("failed")
            fota_schedule_retry()
        end
    end
    check()
    sys.subscribe("FOTA_CHECK_NOW", function()
        log.info("FOTA", "收到 App 的更新指令")
        check()
    end)
    local function schedule_next()
        local now = os.time()
        local delay_sec
        if type(now) == "number" and now > 1700000000 then
            local cst = now + 8 * 3600
            delay_sec = 86400 - (cst % 86400)
        else
            delay_sec = 4 * 3600
        end
        sys.timerStart(function()
            check()
            schedule_next()
        end, delay_sec * 1000)
    end
    schedule_next()
end)

sys.run()
