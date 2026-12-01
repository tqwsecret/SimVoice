-- Shared serialization for Telegram, App and legacy SMS control.
local M = {}
local locked = false
function M.busy() return locked end
function M.send(number, content)
    while locked do sys.wait(100) end
    locked = true
    local ok, result = pcall(function()
        if type(sms.sendLong) ~= "function" then return nil end
        return sms.sendLong(number, content, number:sub(1,1)=="+").wait()
    end)
    locked = false
    if ok and result == true then return true end
    return nil -- Includes partial multipart submissions; never auto-retry.
end
return M
