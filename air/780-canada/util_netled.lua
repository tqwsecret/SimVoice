-- 网络指示灯。灯脚按板型（board_profile.lua）：780 是 GPIO27 闪烁、PWM4 开机呼吸灯；
-- 8000 板上 GPIO27 可能是外置看门狗，默认不碰任何 GPIO。config.lua 填 NET_LED_GPIO 可以覆盖闪烁灯脚。
local util_netled = {}

local board = require "board_profile"

local netled_default_duration = 200
local netled_default_interval = 3000
local netled_duration = netled_default_duration
local netled_interval = netled_default_interval
local netled_inited = false

local function led_pin()
    local ok, cfg = pcall(require, "config")
    return (ok and tonumber(cfg.NET_LED_GPIO)) or board.led_gpio
end

-- 开机到联网之前的呼吸灯（只有板型配置了 led_pwm 才有）。
if board.led_pwm and pwm then
    sys.taskInit(function()
        local nums = { 0, 1, 2, 4, 6, 12, 16, 21, 27, 34, 42, 51, 61, 72, 85, 100, 100 }
        local len = #nums
        while true do
            for i = 1, len, 1 do
                pwm.open(board.led_pwm, 1000, nums[i])
                if sys.waitUntil("NET_LED_INIT", 25) then pwm.close(board.led_pwm); return end
            end
            for i = len, 1, -1 do
                pwm.open(board.led_pwm, 1000, nums[i])
                if sys.waitUntil("NET_LED_INIT", 25) then pwm.close(board.led_pwm); return end
            end
        end
    end)
end

-- 联网后开始闪烁
function util_netled.init()
    if netled_inited then return end
    netled_inited = true
    sys.publish("NET_LED_INIT")
    local pin = led_pin()
    if not pin then return end
    sys.taskInit(function()
        local netled = gpio.setup(pin, 0, gpio.PULLUP)
        while true do
            netled(1)
            sys.waitUntil("NET_LED_UPDATE", netled_duration)
            netled(0)
            sys.waitUntil("NET_LED_UPDATE", netled_interval)
        end
    end)
end

function util_netled.blink(duration, interval, restore)
    if duration == netled_duration and interval == netled_interval then return end
    netled_duration = duration or netled_default_duration
    netled_interval = interval or netled_default_interval
    sys.publish("NET_LED_UPDATE")
    if restore then sys.timerStart(util_netled.blink, restore) end
end

return util_netled
