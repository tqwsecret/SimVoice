-- Shared serialization for Telegram, App and legacy SMS control.
-- 2.4.24：发送时向运营商要「送达报告」，并记下每一段的消息编号（TP-MR），之后靠它把 SMS_REPORT 对回这条短信。
local M = {}
local locked = false
local sent_refs = nil
-- 底层在 modem 回复后发布 SMS_SENT(result, rp_cause, rp_cause_str, msg_ref, error_code, msg_refs)；
-- 老底层没有 msg_refs 时退回单个 msg_ref。
sys.subscribe("SMS_SENT", function(result, _, _, msg_ref, _, msg_refs)
    if not locked then return end
    local refs = {}
    if type(msg_refs) == "table" then
        for _, ref in ipairs(msg_refs) do
            if type(ref) == "number" then refs[#refs + 1] = math.floor(ref) end
        end
    end
    if #refs == 0 and type(msg_ref) == "number" then refs[1] = math.floor(msg_ref) end
    if result and #refs > 0 then sent_refs = refs end
    sys.publish("SMS_REFS_READY")
end)
function M.busy() return locked end
-- 返回 true, refs（refs 可能为 nil：底层没给编号，就只是收不到送达状态）。
function M.send(number, content)
    while locked do sys.wait(100) end
    locked = true
    sent_refs = nil
    local ok, result = pcall(function()
        if type(sms.sendLong) ~= "function" then return nil end
        -- 第 4 个参数 true = 要送达报告；第 5 个参数 0 = 不设有效期，交给运营商默认（几天）。
        -- 不传有效期时底层会给要回执的短信设 30 分钟，对方关机半小时短信就作废。
        return sms.sendLong(number, content, number:sub(1,1)=="+", true, 0).wait()
    end)
    -- wait() 返回和 SMS_SENT 订阅回调谁先到不确定：等一下编号。
    if ok and result == true and not sent_refs then sys.waitUntil("SMS_REFS_READY", 3000) end
    local refs = sent_refs
    sent_refs = nil
    locked = false
    if ok and result == true then return true, refs end
    return nil -- Includes partial multipart submissions; never auto-retry.
end
return M
