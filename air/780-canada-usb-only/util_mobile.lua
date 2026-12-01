local util_mobile = {}

-- SIM 设了 PIN 时开机自动解锁
function util_mobile.pinVerify(pin_code)
    local sim_id = mobile.simid()
    pin_code = tostring(pin_code or "")
    if #pin_code < 4 or #pin_code > 8 then
        log.warn("util_mobile.pinVerify", "pin 码长度不正确")
        return
    end
    if mobile.simPin(sim_id) then return end
    local ok = mobile.simPin(sim_id, mobile.PIN_VERIFY, pin_code)
    log.info("util_mobile.pinVerify", "验证 pin 码" .. (ok and "成功" or "失败"))
end

-- MCC+MNC → 运营商中文名（上报给服务端显示用）；未知的直接返回 MCC+MNC
local oper_names = {
    ["46000"] = "中国移动", ["46002"] = "中国移动", ["46004"] = "中国移动", ["46007"] = "中国移动", ["46008"] = "中国移动",
    ["46001"] = "中国联通", ["46006"] = "中国联通", ["46009"] = "中国联通", ["46010"] = "中国联通",
    ["46003"] = "中国电信", ["46005"] = "中国电信", ["46011"] = "中国电信", ["46012"] = "中国电信",
    ["46015"] = "中国广电",
}
function util_mobile.getOper()
    local mcc_mnc = string.sub(mobile.imsi(mobile.simid()) or "", 1, 5)
    return oper_names[mcc_mnc] or mcc_mnc
end

return util_mobile
