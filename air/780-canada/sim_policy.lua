-- 上网策略：主用线路（每台设备一份）+ 这张卡的 4G（跟卡走，按 ICCID 记）。
-- 卡的 4G：allow / off / forbid。新卡默认 allow（2026-11-28 用户定）；off、forbid 都不会被任何自动逻辑打开。
-- 读不到 ICCID（没插卡、卡未就绪）时 4G 当作不能用，不落盘。
-- 只上报 ICCID 的指纹（sha256 前 32 位）和后 4 位，不上报完整 ICCID。
local M = {}

local board = require "board_profile"
local MODES = {auto = true, wifi = true, usb = true, cellular = true}
local CELLS = {allow = true, off = true, forbid = true}

local iccid, ref, tail = nil, nil, nil
local cell, source = "off", "default"   -- 当前卡
local mode, rev = "auto", 0             -- 当前设备

local function card_key() return ref and ("netpol_" .. ref:sub(1, 16)) or nil end

local function read_iccid()
    local ok, value = pcall(mobile.iccid)
    if ok and type(value) == "string" and value:match("^%x+$") and #value >= 18 and #value <= 22 then return value end
    return nil
end

local function load_card()
    if not ref then cell, source = "off", "default"; return end
    -- 加拿大只走电脑（cell_locked）：这张卡的 4G 永远禁止，不看本机记录、也不听主控和 App。
    if board.cell_locked then
        cell, source = "forbid", "local"
        local saved = fskv.get(card_key())
        if not (type(saved) == "table" and saved.cell == "forbid") then fskv.set(card_key(), {cell = "forbid"}) end
        return
    end
    local saved = fskv.get(card_key())
    if type(saved) == "table" and CELLS[saved.cell] then
        cell, source = saved.cell, "local"
    elseif CELLS[board.cell_default] then
        -- 出厂就要求这张卡不用 4G（加拿大只走电脑那块）：马上落盘成本机设置，
        -- 以后升级成普通脚本、或主控想还原别的值，都不会把它打开。
        cell, source = board.cell_default, "local"
        fskv.set(card_key(), {cell = cell})
    else
        cell, source = "allow", "default"
    end
end

local function load_device()
    local saved = fskv.get("net_mode")
    if type(saved) == "table" and MODES[saved.mode] then
        mode, rev = saved.mode, tonumber(saved.rev) or 0
    elseif MODES[board.mode_default] then
        mode = board.mode_default
        fskv.set("net_mode", {mode = mode, rev = rev})
    end
end

-- 换卡检测：开机、SIM 状态变化、每 30 秒巡检。返回 true = 卡变了。
function M.refresh()
    local now = read_iccid()
    if now == iccid then return false end
    iccid = now
    if now then
        ref = crypto.sha256(now):sub(1, 32):lower()
        tail = now:sub(-4)
    else
        ref, tail = nil, nil
    end
    load_card()
    log.info("SIM_POLICY", "CARD", tail or "none", "cell", cell, "source", source)
    sys.publish("SIM_POLICY_CHANGED")
    return true
end

function M.sim_ready() return ref ~= nil end
function M.ref() return ref end
function M.tail() return tail end
function M.source() return source end
function M.get() return {mode = mode, cell = cell, rev = rev} end

-- 事务提交：设备的主用线路 + 当前卡的 4G 一起落盘。写失败返回 false（调用方回退）。
-- fskv 没有多键原子写：先写 sim_txn 标记，两个键都写成功才删；断电/写失败时开机按标记补写。
function M.commit(new_mode, new_cell, new_rev)
    if board.cell_locked then new_cell = "forbid" end
    if not MODES[new_mode] or not CELLS[new_cell] then return false end
    local ck = ref and card_key() or nil
    local new_meta = {mode = new_mode, rev = new_rev or rev}
    local old_meta = {mode = mode, rev = rev}
    local old_card = ck and fskv.get(ck) or nil
    local marker = {mode = new_mode, cell = new_cell, rev = new_rev or rev, card_key = ck}
    if not fskv.set("sim_txn", marker) then return false end
    local ok_mode = fskv.set("net_mode", new_meta)
    local ok_card = (not ck) or fskv.set(ck, {cell = new_cell})
    if ok_mode and ok_card then
        fskv.del("sim_txn")
        mode, rev = new_mode, new_rev or rev
        if ref then cell, source = new_cell, "local" end
        log.info("SIM_POLICY", "COMMIT", "mode", mode, "cell", cell, "rev", rev)
        sys.publish("SIM_POLICY_CHANGED")
        return true
    end
    -- 失败：尽力把已写回旧值；回滚也失败时保留标记，下次开机按标记补写（至少不会一半新一半旧）。
    local rolled = fskv.set("net_mode", old_meta)
    if ck then
        if old_card ~= nil then
            local restored = fskv.set(ck, old_card)
            rolled = rolled and restored
        else
            -- 原来没有这张卡的记录：删掉新写的那条。删失败也算回滚失败，保留事务标记。
            local removed = fskv.del(ck)
            rolled = rolled and (removed ~= false)
        end
    end
    if rolled then
        fskv.del("sim_txn")
        log.warn("SIM_POLICY", "ROLLBACK", new_mode, new_cell)
    else
        -- 回滚也失败：保留标记，下次开机补写的是「新值」。服务器这次收到的是失败，
        -- 下一次心跳的 sim_policy 会按实际状态重新对齐，不会长期停在半新半旧。
        log.warn("SIM_POLICY", "TXN_PENDING", new_mode, new_cell)
    end
    return false
end

-- 主控把这张卡以前的设置还回来（板子存储被清、换回老卡）。
function M.apply_server(policy)
    if type(policy) ~= "table" or policy.iccid_ref ~= ref or not CELLS[policy.cell] then return end
    if source ~= "default" then return end
    if fskv.set(card_key(), {cell = policy.cell}) then
        cell, source = policy.cell, "server"
        log.info("SIM_POLICY", "RESTORED", "cell", cell)
        sys.publish("SIM_POLICY_CHANGED")
    end
end

function M.start()
    -- 上次提交中途断电：按标记把两个键补写完整，再加载。
    local txn = fskv.get("sim_txn")
    if type(txn) == "table" and MODES[txn.mode] and CELLS[txn.cell] then
        local ok_mode = fskv.set("net_mode", {mode = txn.mode, rev = tonumber(txn.rev) or 0})
        local ok_card = true
        if type(txn.card_key) == "string" then ok_card = fskv.set(txn.card_key, {cell = txn.cell}) end
        if ok_mode and ok_card then
            fskv.del("sim_txn")
            log.info("SIM_POLICY", "TXN_REPLAYED", txn.mode, txn.cell)
        else
            log.warn("SIM_POLICY", "TXN_REPLAY_FAILED")
        end
    end
    load_device()
    M.refresh()
    sys.subscribe("SIM_IND", function() sys.timerStart(M.refresh, 2000) end)
    sys.timerLoopStart(M.refresh, 30000)
end

return M
