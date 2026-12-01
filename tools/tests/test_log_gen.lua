-- 诊断日志换机主：上传请求挂起期间换代次，旧缓存不能被打上新代次传上去（Codex 第 3 轮复现过）。
package.path = 'air/8000-china/?.lua;' .. package.path
local clock = 0
log = {info=function() end, warn=function() end, error=function() end, debug=function() end}
mcu = {ticks=function() return clock end}
local store = {}
fskv = {get=function(k) return store[k] end, set=function(k, v) store[k] = v; return true end}
package.loaded.board_profile = {wifi = true}
local task, waiting_topic
sys = {}
function sys.taskInit(fn) task = coroutine.create(fn) end
function sys.waitUntil(topic) waiting_topic = topic; return coroutine.yield('wait') end
function sys.publish(topic) if task and waiting_topic == topic and coroutine.status(task) == 'suspended' then
    waiting_topic = nil; local ok, err = coroutine.resume(task); assert(ok, err) end end

local tap = require "log_tap"
local upload = require "log_upload"
for i = 1, 100 do log.info("OLD", "line" .. i) end

local sent_batches, pending = {}, nil
local function request(route, body)
    sent_batches[#sent_batches + 1] = body
    pending = true
    return coroutine.yield('http')
end
upload.start(request, function() return false end, function() return true end)
assert(coroutine.resume(task))                      -- 进入等待
upload.on_poll({secs = 600})                        -- 开关打开 → 开始传第一批（挂在 http 上）
assert(pending and #sent_batches == 1, "第一批应已发出")
-- 等回复期间：换机主（新代次），之后产生新日志
upload.on_poll({secs = 600, gen = 5})
for i = 1, 3 do log.info("NEW", "line" .. i) end
pending = nil
local ok, err = coroutine.resume(task, {keep = true})  -- 旧请求回来
assert(ok, err)
-- 之后再触发一轮，传的只能是新日志、带新代次
upload.on_poll({secs = 600, now = true})
while pending do pending = nil; assert(coroutine.resume(task, {keep = true})) end
for index = 2, #sent_batches do
    local body = sent_batches[index]
    assert(body.gen == 5, "换代次后的批次必须带新代次")
    for _, line in ipairs(body.lines) do
        assert(not line.m:find("OLD", 1, true), "旧机主的日志被打上新代次传了上去：" .. line.m)
    end
end
assert(sent_batches[1].gen == nil, "第一批属于旧代次")

-- 打码：通话统计行的计数不能被连成一串打掉；号码照样打码。
local before = tap.latest()
log.info("VOICE", "RTP_STATS tx/rx/lost", 2157, 2150, 3)
log.info("VOICE", "SIMVOICE_DIAL", "+86 138 0013 8000")
log.info("VOICE", "SIMVOICE_DIAL", 2157, 2150, 3)
local rows = tap.since(before, 10, 4096)
assert(rows[1].m == "VOICE RTP_STATS tx/rx/lost 2157 2150 3", "统计行被打码了：" .. rows[1].m)
assert(rows[2].m == "VOICE SIMVOICE_DIAL ***8000", "号码没打码：" .. rows[2].m)
assert(rows[3].m:find("***", 1, true), "非统计行的长数字串仍要打码：" .. rows[3].m)
print("ALL OK", #sent_batches)
