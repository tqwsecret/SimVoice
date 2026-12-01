-- 板型配置。四个脚本文件夹共用这一份代码，板型只看 config.lua 的 BOARD_PROFILE（每个文件夹唯一不同的文件就是 config.lua）：
--   air8000          Air8000W：Wi‑Fi + 桥接 + 4G，自动顺序 Wi‑Fi > 桥接 > 4G
--   air780           Air780EHV / EHN：桥接 + 4G（没有 Wi‑Fi），自动顺序 桥接 > 4G
--   air780_usb_only  加拿大只走电脑：只走 USB 桥接；这张卡的 4G 永远禁止（App 也改不了），桥接断了就离线
-- config.lua 没写 BOARD_PROFILE 时按硬件型号判断（型号含 8000 = air8000，否则 air780）。
-- 注意不能按「有没有 wlan 库」判断：780 的 13 号固件里也带 wlan 库。
-- 字段：wifi 有没有 Wi‑Fi；project 远程升级用的项目名（主控按它区分升级包）；platform 升级检查带的平台参数；
--      led_gpio / led_pwm 网络灯脚（config.lua 的 NET_LED_GPIO 可覆盖）；cell_default 新卡的 4G；
--      cell_locked 4G 锁死为禁止；mode_default 主用线路出厂值。
local PROFILES = {
    air8000 = {name = "air8000", wifi = true, project = "air8000w_forwarder", platform = "air8000"},
    air780 = {name = "air780", wifi = false, project = "air780e_forwarder", led_gpio = 27, led_pwm = 4},
    air780_usb_only = {name = "air780_usb_only", wifi = false, project = "air780e_forwarder", led_gpio = 27, led_pwm = 4,
                       cell_default = "forbid", cell_locked = true, mode_default = "usb"},
}

local ok, cfg = pcall(require, "config")
local name = ok and type(cfg) == "table" and cfg.BOARD_PROFILE or nil
if not PROFILES[name] then
    local model = ""
    pcall(function() model = tostring(hmeta.model() or "") end)
    name = model:find("8000", 1, true) and "air8000" or "air780"
end
return PROFILES[name]
