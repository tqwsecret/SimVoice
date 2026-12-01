-- USB 虚拟串口（uart.VUART_0）的唯一入口：桥接和电脑配网共用这一个口。
--   0xA5 开头：桥接二进制帧（A5 5A + 2 字节长度 + IP 包；A5 5C + 2 字节长度 + JSON 控制消息）→ usb_bridge；
--   { 开头、\n 结尾：电脑配网程序的一行 JSON → usb_setup。
-- 其他字节丢弃，直到下一个 0xA5 或 {。处理半包、粘包、超长。
local M = {}

local PORT = uart.VUART_0
local MAX_BUFFER = 16384
local MAX_LINE = 4096
local buffer = ""
local on_frame, on_line = nil, nil

function M.on_frame(fn) on_frame = fn end
function M.on_line(fn) on_line = fn end

function M.write(data)
    pcall(uart.write, PORT, data)
end

function M.frame(kind, payload)
    M.write(string.char(0xA5, kind, (#payload >> 8) & 255, #payload & 255) .. payload)
end

local function process()
    while #buffer > 0 do
        local first = buffer:byte(1)
        if first == 0xA5 then
            if #buffer < 4 then return end
            local kind = buffer:byte(2)
            if kind ~= 0x5A and kind ~= 0x5C then
                buffer = buffer:sub(2)
            else
                local length = buffer:byte(3) * 256 + buffer:byte(4)
                if #buffer < 4 + length then return end
                local payload = buffer:sub(5, 4 + length)
                buffer = buffer:sub(5 + length)
                if on_frame then on_frame(kind, payload) end
            end
        elseif first == 0x7B then   -- {
            local pos = buffer:find("\n", 1, true)
            if not pos then
                if #buffer > MAX_LINE then buffer = "" end
                return
            end
            local line = buffer:sub(1, pos - 1):gsub("\r", "")
            buffer = buffer:sub(pos + 1)
            if on_line and #line > 0 then on_line(line) end
        else
            local next_frame = buffer:find("[\165{]", 2)
            buffer = next_frame and buffer:sub(next_frame) or ""
        end
    end
end

function M.start()
    if not pcall(uart.setup, PORT, 115200, 8, 1, uart.NONE) then
        log.error("USB_TRANSPORT", "VUART_SETUP_FAILED")
        return false
    end
    uart.on(PORT, "receive", function(id)
        while true do
            local data = uart.read(id, 2048)
            if not data or #data == 0 then break end
            buffer = buffer .. data
            if #buffer > MAX_BUFFER then buffer = buffer:sub(-4096) end
        end
        local ok, err = pcall(process)
        if not ok then log.error("USB_TRANSPORT", "PROCESS_ERROR", err); buffer = "" end
    end)
    return true
end

return M
