-- api_route（直连主控不通自动走国内中转）的主机侧测试，不需要板子。
-- 运行：lua vps/scripts/lua_tests/test_api_route.lua（在项目根目录）
package.path = 'air/8000-china/?.lua;' .. package.path

local clock = 0
local published = {}
log = {info = function() end, warn = function() end}
mcu = {ticks = function() return clock end}
sys = {publish = function(topic, value) published[#published + 1] = {topic, value} end}
config = {APP_API_URL = "https://user.simvoice.top", APP_RELAY_URL = "https://203.0.113.50:13801"}

local failures = 0
local function check(name, cond)
    print((cond and "PASS " or "FAIL ") .. name)
    if not cond then failures = failures + 1 end
end

local route = require "api_route"
local DIRECT, RELAY = "https://user.simvoice.top", "https://203.0.113.50:13801"

check("starts direct", route.base() == DIRECT and not route.via_relay())
route.report(DIRECT, -8); route.report(DIRECT, -8)
check("2 timeouts stay direct", route.base() == DIRECT)
route.report(DIRECT, 401)
route.report(DIRECT, -8); route.report(DIRECT, -8)
check("server reply resets the count", route.base() == DIRECT)
route.report(DIRECT, -4)
check("3 network errors -> relay", route.base() == RELAY and route.via_relay())
check("route change published", published[#published][1] == "API_ROUTE_CHANGED" and published[#published][2] == true)

route.report(DIRECT, -8); route.report(DIRECT, -8); route.report(DIRECT, -8)
check("late results from the old route are ignored", route.base() == RELAY)

clock = 29 * 60 * 1000
check("stays on relay before 30 min", route.base() == RELAY)
clock = 31 * 60 * 1000
check("tries direct again after 30 min", route.base() == DIRECT)

route.report(DIRECT, "net"); route.report(DIRECT, "net"); route.report(DIRECT, "net")
check("long-link connect failures count too", route.base() == RELAY)
route.report(RELAY, -8); route.report(RELAY, -8); route.report(RELAY, -8)
check("relay broken -> back to direct", route.base() == DIRECT)

route.prefer(RELAY)
check("probe success on relay -> use relay", route.base() == RELAY)
route.prefer(DIRECT)
check("probe success on direct -> use direct", route.base() == DIRECT)

local h, p, hp = route.host_port(RELAY)
check("host_port with port", h == "203.0.113.50" and p == 13801 and hp == "203.0.113.50:13801")
h, p, hp = route.host_port(DIRECT)
check("host_port default 443", h == "user.simvoice.top" and p == 443 and hp == "user.simvoice.top")

check("relay (IP) uses relay CA", route.ca(RELAY) == require("relay_ca") and route.ca(RELAY):find("BEGIN CERTIFICATE", 1, true))
check("direct (domain) uses server CA", route.ca(DIRECT) == require("server_ca"))

config.APP_RELAY_URL = false
route.report(DIRECT, -8); route.report(DIRECT, -8); route.report(DIRECT, -8)
check("relay disabled -> never switches", route.base() == DIRECT and route.relay() == nil)

-- 国内板子：中转为主
package.loaded["api_route"] = nil
config = {APP_API_URL = DIRECT, APP_RELAY_URL = RELAY, APP_RELAY_FIRST = true}
clock = 0
route = require "api_route"
check("relay first: starts on relay", route.base() == RELAY and route.via_relay())
route.report(RELAY, -4); route.report(RELAY, -4); route.report(RELAY, -4)
check("relay first: relay broken -> direct as backup", route.base() == DIRECT)
clock = 29 * 60 * 1000
check("relay first: stays on backup before 30 min", route.base() == DIRECT)
clock = 31 * 60 * 1000
check("relay first: back to relay after 30 min", route.base() == RELAY)
route.report(RELAY, 200)
clock = 100 * 60 * 1000
check("relay first: no timed switch while on preferred", route.base() == RELAY)

print(failures == 0 and "ALL OK" or ("FAILED " .. failures))
os.exit(failures == 0 and 0 or 1)
