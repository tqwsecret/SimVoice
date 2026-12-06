-- 连主控走哪条路（2026-12-07）：直连优先；连续几次「连不上 / 超时」就自动改走国内中转，过一阵再试直连。
--
-- 背景：家用移动宽带晚上到美国主控丢包很重（国际骨干丢包八九成），板子的 HTTPS 握手一直超时，
-- 连「试连 Wi‑Fi 时验证主控」都过不了；同一时间阿里云（国内）到主控很稳。
-- 中转是阿里云上的纯 TCP 端口转发（13801 → 主控 18443），TLS 仍在板子和主控之间端到端，
-- 中转看不到内容，也冒充不了主控。阿里云会拦带未备案域名（SNI）的握手，所以中转按 IP 连（不带域名），
-- 证书按 relay_ca.lua（私有 CA 签的 IP 证书）校验；直连照旧按 server_ca.lua（M.ca）。
--
-- 只按网络错误切换（连不上、超时、断开、收不到）；主控明确回了状态码（200/401/403…）都算这条路是通的。
-- config.APP_RELAY_URL = "https://中转机IP:13801" 开启中转（不配或设成 false 都是不走中转）。
-- config.APP_RELAY_FIRST = true（国内板子）：阿里云中转是主线路，直连是备用；不设则直连为主。
-- 不管哪条为主，备用用了 30 分钟都会回头再试主线路。
local M = {}
-- 和 net_manager 同一口径：用 main.lua 设好的全局 config（就是 require "config" 那张表）。
local function cfg() return config or require "config" end

-- 中转地址只放在 config.lua（APP_RELAY_URL，不进公开仓库）；没配就不走中转。
local SWITCH_AFTER = 3                    -- 当前这条路连续几次网络错误就换另一条
local RETRY_PREFERRED_MS = 30 * 60 * 1000 -- 走备用线路 30 分钟后回头再试主线路

local via_relay = nil     -- nil = 还没定（第一次用时按 APP_RELAY_FIRST 定）
local fails = 0
local backup_since = nil  -- 开始走备用线路的时间；只比较差值（ticks 会回绕）

local function info(...) log.info("API_ROUTE", ...) end

function M.direct() return cfg().APP_API_URL end

function M.relay()
    local value = cfg().APP_RELAY_URL
    if value == false then return nil end
    if type(value) == "string" and value:match("^https://[^/]+$") then return value end
    return nil
end

-- 主线路是不是中转。
local function relay_first() return cfg().APP_RELAY_FIRST == true and M.relay() ~= nil end

local function use(relay, why)
    if relay and not M.relay() then return end
    if via_relay == relay then fails = 0; return end
    via_relay = relay
    fails = 0
    backup_since = (relay ~= relay_first()) and mcu.ticks() or nil
    info(relay and "USE_RELAY" or "USE_DIRECT", why or "")
    sys.publish("API_ROUTE_CHANGED", relay)
end

-- 现在该用的主控地址（https://主机[:端口]，结尾不带 /）。
function M.base()
    if via_relay == nil then
        via_relay = relay_first()
        if via_relay then info("USE_RELAY", "relay_first") end
    end
    if backup_since and mcu.ticks() - backup_since > RETRY_PREFERRED_MS then
        use(relay_first(), "retry_preferred")
    end
    if via_relay then return M.relay() or cfg().APP_API_URL end
    return cfg().APP_API_URL
end

-- 另一条路（试连 Wi‑Fi、探测时当前这条不通就试它）；没配中转返回 nil。
function M.other(base)
    if base == M.relay() then return cfg().APP_API_URL end
    return M.relay()
end

function M.via_relay() M.base(); return via_relay end

-- 网络层失败：连不上 / 断开 / 收不到 / 超时（LuatOS http 的 -4 -5 -6 -8；socket 层统一传 "net"）。
local function network_error(code)
    return code == -4 or code == -5 or code == -6 or code == -8 or code == "net"
end

-- 每次请求结束调用。base 是这次请求用的地址：路已经切过了，旧请求的结果不再算。
function M.report(base, code)
    if base ~= M.base() then return end
    if type(code) == "number" and code > 0 then fails = 0; return end
    if not network_error(code) then return end
    fails = fails + 1
    if fails >= SWITCH_AFTER and M.other(base) then
        use(base ~= M.relay(), "fails=" .. SWITCH_AFTER)
    end
end

-- 明确知道某条路能用（探测成功）：直接改用它。
function M.prefer(base)
    if base == M.relay() then use(true, "probe") elseif base == cfg().APP_API_URL then use(false, "probe") end
end

-- 拆出主机和端口（长连接用）："https://a.b:13801" → "a.b", 13801, "a.b:13801"
function M.host_port(base)
    local hostport = (base or M.base() or ""):match("^https://([^/]+)$")
    if not hostport then return nil end
    local host, port = hostport:match("^([%w%.%-]+):(%d+)$")
    if host then return host, tonumber(port), hostport end
    return hostport, 443, hostport
end

-- 模块名必须写死在 require("...") 里：Luatools 打包时按字面扫描 require，
-- 用变量名加载的模块（pcall(require, name)）会被漏掉，板子上就没有这个文件。
local function load_relay_ca()
    return require("relay_ca")
end
local function load_server_ca()
    return require("server_ca")
end

-- 这个地址该用哪张根证书校验：连 IP（国内中转）用 relay_ca，连域名用 server_ca。没有证书文件返回 nil。
-- 参数可以是 base 或带路径的完整 URL。（调用处别把带引号的模式串和 require 写在一行：Luatools 查依赖会看错。）
function M.ca(url)
    local host = M.host_port((url or ""):match("^https://[^/]+"))
    local ok, pem
    if host and host:match("^%d+%.%d+%.%d+%.%d+$") then
        ok, pem = pcall(load_relay_ca)
    else
        ok, pem = pcall(load_server_ca)
    end
    if ok and type(pem) == "string" then return pem end
    return nil
end

return M
