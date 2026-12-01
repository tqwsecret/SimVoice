-- Host-side Lua 5.3 regression tests; no modem or credentials required.
package.path = 'air/8000-china/?.lua;' .. package.path
local clock, tasks, timers, subscribers, sockets, ready = 0, {}, {}, {}, {}, {}
local serial = 0
log = {info=function() end, warn=function() end, error=function() end}
mcu = {ticks=function() return clock end}
crypto = {md5=function() serial=serial+1; return string.format('%032x', serial) end}
zbuff = {create=function() return {del=function() end} end}
sys = {}
function sys.taskInit(fn) local co=coroutine.create(fn); tasks[co]={}; ready[#ready+1]={co} end
function sys.wait(ms) return coroutine.yield(nil, ms) end
function sys.waitUntil(topic, ms) return coroutine.yield(topic, ms) end
function sys.subscribe(topic, fn) subscribers[topic]=subscribers[topic] or {}; subscribers[topic][fn]=true end
function sys.unsubscribe(topic, fn) if subscribers[topic] then subscribers[topic][fn]=nil end end
function sys.publish(topic, ...)
    for fn in pairs(subscribers[topic] or {}) do fn(...) end
    for co, wait in pairs(tasks) do
        if wait.topic==topic then wait.topic=nil; wait.deadline=nil; ready[#ready+1]={co,true,...} end
    end
end
function sys.timerStart(fn, ms) local t={fn=fn, due=clock+ms}; timers[t]=true; return t end
function sys.timerStop(t) timers[t]=nil end
local function pump()
    while #ready>0 do
        local item=table.remove(ready,1); local co=table.remove(item,1)
        local ok, topic, delay=coroutine.resume(co, table.unpack(item)); assert(ok, topic)
        if coroutine.status(co)=='dead' then tasks[co]=nil
        else tasks[co]={topic=topic,deadline=delay and clock+delay} end
    end
end
local function advance(ms)
    clock=clock+ms
    local expired={}
    for t in pairs(timers) do if t.due<=clock then expired[#expired+1]=t end end
    for _,t in ipairs(expired) do timers[t]=nil; t.fn() end
    for co,w in pairs(tasks) do
        if w.deadline and w.deadline<=clock then w.deadline=nil; w.topic=nil; ready[#ready+1]={co,false} end
    end
    pump()
end
socket={LWIP_GP=1, ON_LINE=1, CLOSED=2, EVENT=3, LINK=4, TX_OK=5}
function socket.dft() return 1 end
function socket.adapter(n) return n==1 end
function socket.localIP() return '10.0.0.2' end
-- 真机上回调收到的 socket 对象不等于 socket.create 的返回值（1.3.15 因此发不出 REGISTER），这里照样模拟。
function socket.create(_,cb)
    local s={}
    s.cb=function(_,event,param) return cb(s,event,param) end
    sockets[#sockets+1]=s
    return setmetatable({},{__index=s,__newindex=s})
end
function socket.config(s,port,udp) s.port=port; s.udp=udp end
function socket.connect() return true end
function socket.close(s) s.closed=true; s.cb(s,socket.CLOSED,0) end
function socket.release(s) s.released=true end
function socket.tx() return true end
function socket.wait() return true end
local sip=require 'exsipclient'
local opts={sip_server_addr='example.com',sip_server_port=5080,sip_domain='example.com',
    sip_username='1001',sip_password='dummy-not-a-secret',sip_transport='udp',rotate_local_port=true}
local sent=0
function socket.tx() sent=sent+1; return true end
assert(sip.start(opts)); pump()
local first=sockets[#sockets]; first.cb(first,socket.ON_LINE,0)
assert(sent>0, 'ON_LINE must send REGISTER even if callback object differs from socket.create result')
advance(8000) -- REGISTER timeout -> socket disposed
assert(first.released, 'REGISTER timeout must release socket')
-- Stopping during the 3-second reconnect backoff used to lose the stop event.
sip.stop(); advance(3000)
assert(not sip.isRunning(), 'stop during backoff must terminate task')
assert(next(subscribers.SIP_CMD)==nil, 'old command subscription leaked')
assert(sip.start(opts)); pump()
local second=sockets[#sockets]; second.cb(second,socket.ON_LINE,0)
advance(8000); advance(3000)
local third=sockets[#sockets]
assert(third~=second and third.port~=second.port, 'UDP recovery must rotate source port')
second.cb(second,socket.CLOSED,0); pump()
assert(not third.closed, 'late old-socket callback must not kill new socket')
sip.stop(); pump(); assert(not sip.isRunning())
-- DNS/connect never produces ON_LINE: finite reconnect timeout still applies.
assert(sip.start(opts)); pump(); local stalled=sockets[#sockets]
advance(60000); assert(stalled.released, 'connect must have a finite timeout')
sip.stop(); advance(3000); assert(not sip.isRunning())
assert(next(subscribers.SIP_CMD)==nil)
print('PASS: REGISTER timeout, source-port rotation, stale callbacks, stop during backoff, connect timeout, subscription cleanup')
-- INFO retransmission must acknowledge twice but emit only one modem keypress.
zbuff.create=function()
    return {del=function(self) self.data='' end, used=function(self) return #(self.data or '') end,
        toStr=function(self) return self.data or '' end}
end
function socket.rx(s,b)
    if not s.packet then return true,0 end
    b.data=s.packet; s.packet=nil
    return true,#b.data,string.char(0,1,2,3,4),5080
end
local digits=0
opts.sip_server_addr='1.2.3.4'; opts.early_media=false
local offline=0
opts.event_callback=function(event,action)
    if event=='dtmf' and action=='rx' then digits=digits+1 end
    if event=='lifecycle' and action=='offline' then offline=offline+1 end
end
assert(sip.start(opts)); pump(); local active=sockets[#sockets]
local function receive(method,seq,body)
    body=body or ''
    active.packet=method..' sip:1001@example.com SIP/2.0\r\nVia: SIP/2.0/UDP 1.2.3.4:5080;branch=z9hG4bKtest\r\n'..
        'From: <sip:server@example.com>;tag=test\r\nTo: <sip:1001@example.com>\r\nCall-ID: test-call\r\n'..
        'CSeq: '..seq..' '..method..'\r\nContact: <sip:server@1.2.3.4:5080>\r\nContent-Length: '..#body..'\r\n\r\n'..body
    active.cb(active,socket.EVENT,0)
end
receive('INVITE',1,'v=0\r\no=- 1 1 IN IP4 1.2.3.4\r\ns=test\r\nc=IN IP4 1.2.3.4\r\nt=0 0\r\nm=audio 10000 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n')
sip.answer()
receive('INFO',2,'Signal=1\r\nDuration=300\r\n')
receive('INFO',2,'Signal=1\r\nDuration=300\r\n')
assert(digits==1, 'duplicate INFO must not duplicate DTMF')
receive('INFO',3,'Signal=1\r\nDuration=300\r\n')
assert(digits==2, 'a new press of same digit must still work')
-- Losing signaling during a call (e.g. 3 missed OPTIONS) must not hang up: keep the dialog and port.
local in_call=active
sys.publish('SIP_REG_DISCONNECT'); pump(); advance(3000)
active=sockets[#sockets]
assert(active~=in_call and in_call.released, 'call reconnect must open a new signaling socket')
assert(active.port==in_call.port, 'call reconnect must keep source port for the dialog')
assert(offline==0, 'call reconnect must not report offline (bridge would hang up)')
receive('INFO',4,'Signal=2\r\nDuration=300\r\n')
assert(digits==3, 'dialog must survive signaling reconnect')
sip.stop(); pump()
assert(not sip.isRunning(), 'stop during a call must terminate task')
print('PASS: retransmitted INFO is idempotent, new CSeq sends repeated digit')
print('PASS: signaling reconnect during a call keeps dialog, source port and no offline event')
