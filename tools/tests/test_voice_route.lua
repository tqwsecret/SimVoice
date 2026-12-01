-- Verify route switches preserve the initialized cellular audio backend.
package.path = 'air/8000-china/?.lua;' .. package.path
local config={SIP_ENABLE=true,SIP_PASSWORD='dummy-password-for-test',SIP_USERNAME='1001',SIP_SERVER='us.example.com'}
package.loaded.config=config
package.loaded.sms_transport={busy=function() return false end}
local cc_inits, sip_starts, sip_stops, sip_config, callback = 0,0,0
local events={}
log={info=function() end,warn=function() end}
sys={taskInit=function() end,timerStart=function() return 1 end,
    subscribe=function(name,fn) events[name]=fn end,publish=function() end}
mcu={ticks=function() return 12345 end}
socket={LWIP_GP=1,dft=function() return 1 end,localIP=function() return '10.0.0.2' end}
voip={AUDIO_MODE_BRIDGE=1,setAudioMode=function() return true end}
cc={AUDIO_MODE_BRIDGE_PCM=2,init=function() cc_inits=cc_inits+1; return true end,
    accept=function() end,hangUp=function() end}
local stop_ok=true
package.loaded.exsip={on=function(fn) callback=fn end,
    init=function(c) sip_config=c; return true end,
    start=function() sip_starts=sip_starts+1; return true end,
    stop=function() sip_stops=sip_stops+1; return stop_ok end}
local bridge=require 'voice_bridge'
assert(bridge.init()); assert(cc_inits==1)
callback('register','ok',{}); assert(bridge.sip_up())
assert(bridge.switch_server('hk.example.com'))
assert(config.SIP_SERVER=='hk.example.com' and sip_config.sip_server_addr=='hk.example.com')
assert(not bridge.sip_up() and cc_inits==1 and sip_stops==1 and sip_starts==2)
assert(sip_config.rotate_local_port and sip_config.local_port>=20000)
assert(bridge.switch_server('us.example.com')); assert(cc_inits==1 and sip_starts==3)
stop_ok=false
assert(not bridge.switch_server('hk.example.com'))
assert(config.SIP_SERVER=='us.example.com' and sip_starts==3, 'failed stop must not start a second SIP client')
events.CC_IND('INCOMINGCALL')
assert(not bridge.switch_server('hk.example.com'), 'never switch while cellular call rings')
print('PASS: hot route switch, reverse switch, single CC initialization, failed-stop guard, busy-call guard')
