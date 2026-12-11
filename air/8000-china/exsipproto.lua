--[[
@module exsipproto
@summary SIP 协议辅助库，提供报文解析、Digest 鉴权、SIP 请求/响应构造、SDP 与媒体协商工具。
@usage
本库主要给 exsipclient 等 SIP 信令模块复用，负责处理协议层字符串拼装与解析。
使用前需要确保固件启用了 crypto 库中的 MD5 能力。

基本用法：
local proto = require "exsipproto"

local headers = proto.parse_headers(packet_head)
local auth = proto.digest_auth({
    username = "1001",
    password = "123456",
    realm = "example.com",
    nonce = "abcdef",
    method = "REGISTER",
    uri = "sip:example.com"
})

]]
local crypto = assert(_G.crypto, "crypto is required (MD5). Please enable crypto in firmware")

local M = {}

local RTP_CODEC_PT = {
    PCMU = 0,
    PCMA = 8,
}

local RTP_PT_CODEC = {
    [0] = "PCMU",
    [8] = "PCMA",
}

local function log_info(...)
    if _G.log and type(log.info) == "function" then
        log.info(...)
    end
end

--[[
解析 SIP 头部字段。
@api exsipproto.parse_headers(resp)
@string resp SIP 报文头部字符串
@return table 解析后的头字段表，键名统一转为小写
]]
function M.parse_headers(resp)
    local headers = {}
    for line in resp:gmatch("([^\r\n]+)\r?\n") do
        if line == "" then break end
        local k, v = line:match("^([^:]+)%s*:%s*(.*)$")
        if k and v then
            headers[k:lower()] = v
        end
    end
    return headers
end

--[[
查找 SIP 头部结束位置。
@api exsipproto.sip_find_header_end(s)
@string s 待解析的 SIP 字符串
@return number 头部结束后的起始位置，未找到时返回 nil
]]
function M.sip_find_header_end(s)
    local p = s:find("\r\n\r\n", 1, true)
    if p then
        return p + 4
    end
    p = s:find("\n\n", 1, true)
    if p then
        return p + 2
    end
    return nil
end

--[[
从 TCP 流缓冲区中弹出一条完整的 SIP 报文。
@api exsipproto.pop_stream_message(stream)
@string stream TCP 流式接收缓冲区
@return string 完整的 SIP 头部，数据不足时返回 nil
@return string SIP 消息体，未携带消息体时返回空字符串
@return string 剩余未消费的流数据
]]
function M.pop_stream_message(stream)
    local header_end = M.sip_find_header_end(stream)
    if not header_end then
        return nil, nil, stream
    end

    local head = stream:sub(1, header_end - 1)
    local headers = M.parse_headers(head)
    local cl = tonumber(headers["content-length"] or "0") or 0
    local total = header_end + cl - 1
    if #stream < total then
        return nil, nil, stream
    end

    local body = ""
    if cl > 0 then
        body = stream:sub(header_end, header_end + cl - 1)
    end
    local rest = stream:sub(total + 1)
    return head, body, rest
end

-- 兼容别名，等价于 pop_stream_message。
M.sip_pop_stream_message = M.pop_stream_message

--[[
拆分单条 SIP 报文为头部和消息体。
@api exsipproto.split_message(msg)
@string msg 一条完整的 SIP 报文
@return string SIP 头部
@return string SIP 消息体，不存在时返回空字符串
]]
function M.split_message(msg)
    local p = msg:find("\r\n\r\n", 1, true)
    if p then
        return msg:sub(1, p + 3), msg:sub(p + 4)
    end
    p = msg:find("\n\n", 1, true)
    if p then
        return msg:sub(1, p + 1), msg:sub(p + 2)
    end
    return msg, ""
end

-- 兼容别名，等价于 split_message。
M.split_sip_message = M.split_message

--[[
解析 SIP 请求行。
@api exsipproto.parse_request_line(msg)
@string msg SIP 报文头部或整包字符串
@return string 请求方法，例如 INVITE、REGISTER
@return string 请求 URI，解析失败时返回 nil
]]
function M.parse_request_line(msg)
    local method, uri = msg:match("^([A-Z]+)%s+([^%s]+)%s+SIP/2%.0")
    if method and uri then
        return method, uri
    end
    return nil, nil
end

--[[
解析 SIP 状态行。
@api exsipproto.parse_status(resp)
@string resp SIP 响应报文头部或整包字符串
@return number 状态码，解析失败时返回 nil
@return string 原因短语，解析失败时返回 nil
]]
function M.parse_status(resp)
    local code, reason = resp:match("^SIP/2%.0%s+(%d%d%d)%s+([^\r\n]+)")
    if code then
        return tonumber(code), reason
    end
    return nil, nil
end

--[[
解析 WWW-Authenticate 或 Proxy-Authenticate 头中的 Digest 参数。
@api exsipproto.parse_www_authenticate(www)
@string www Authenticate 头内容
@return table 解析后的参数表，常见字段包括 realm、nonce、opaque、algorithm、qop
]]
function M.parse_www_authenticate(www)
    if not www then return nil end
    if not www:lower():find("digest", 1, true) then return nil end

    local t = {}
    t.realm = www:match('realm="(.-)"')
    t.nonce = www:match('nonce="(.-)"')
    t.opaque = www:match('opaque="(.-)"')
    t.algorithm = (www:match('algorithm=([^,]+)') or "MD5"):gsub("%s+", "")

    local qop = www:match('qop="(.-)"') or www:match('qop=([^,]+)')
    if qop then
        t.qop = qop
    end

    return t
end

--[[
从 qop 字段中选择当前支持的认证模式。
@api exsipproto.pick_qop(qop)
@string qop 服务端返回的 qop 字段
@return string 当前支持的 qop 值，目前仅返回 auth，未命中时返回 nil
]]
function M.pick_qop(qop)
    if not qop then return nil end
    qop = qop:gsub('"', ''):lower()
    for token in qop:gmatch("[^,%s]+") do
        if token == "auth" then
            return "auth"
        end
    end
    return nil
end

--[[
计算 Digest 鉴权参数。
@api exsipproto.digest_auth(params)
@table params Digest 参数表，至少需要 username、password、realm、nonce、method、uri
@return table 计算后的 Digest 参数表，可直接交给 build_auth_header 使用
@return string 失败原因，仅在不支持的算法等异常情况下返回
]]
function M.digest_auth(params)
    local username = assert(params.username)
    local password = assert(params.password)
    local realm = assert(params.realm)
    local nonce = assert(params.nonce)
    local method = assert(params.method)
    local uri = assert(params.uri)

    local algorithm = (params.algorithm or "MD5"):gsub("%s+", ""):upper()
    if algorithm ~= "MD5" then
        return nil, "unsupported algorithm: " .. algorithm
    end

    local ha1 = crypto.md5(username .. ":" .. realm .. ":" .. password):lower()
    local ha2 = crypto.md5(method .. ":" .. uri):lower()

    local qop = M.pick_qop(params.qop)
    local cnonce = params.cnonce
    local nc = params.nc

    local response
    if qop and cnonce and nc then
        response = crypto.md5(ha1 .. ":" .. nonce .. ":" .. nc .. ":" .. cnonce .. ":" .. qop .. ":" .. ha2):lower()
    else
        response = crypto.md5(ha1 .. ":" .. nonce .. ":" .. ha2):lower()
    end

    return {
        username = username,
        realm = realm,
        nonce = nonce,
        uri = uri,
        response = response,
        algorithm = algorithm,
        qop = qop,
        cnonce = cnonce,
        nc = nc,
        opaque = params.opaque,
    }
end

-- 兼容别名，等价于 digest_auth。
M.sip_digest_auth = M.digest_auth

--[[
构造 application/dtmf-relay 消息体。
@api exsipproto.build_dtmf_relay_body(digit, duration)
@string digit DTMF 数字
@number duration 持续时间（毫秒）
@return string SIP INFO 消息体
]]
function M.build_dtmf_relay_body(digit, duration)
    return string.format("Signal=%s\r\nDuration=%d\r\n", tostring(digit), tonumber(duration) or 160)
end

--[[
构造 Authorization 或 Proxy-Authorization 头。
@api exsipproto.build_auth_header(auth)
@table auth Digest 参数表，通常由 digest_auth 返回
@return string 拼装好的认证头字符串，auth 为空时返回 nil
]]
function M.build_auth_header(auth)
    if not auth then return nil end

    local parts = {}
    parts[#parts + 1] = string.format('Digest username="%s"', auth.username)
    parts[#parts + 1] = string.format('realm="%s"', auth.realm)
    parts[#parts + 1] = string.format('nonce="%s"', auth.nonce)
    parts[#parts + 1] = string.format('uri="%s"', auth.uri)
    if auth.algorithm then
        parts[#parts + 1] = string.format('algorithm=%s', auth.algorithm)
    end
    if auth.opaque then
        parts[#parts + 1] = string.format('opaque="%s"', auth.opaque)
    end
    if auth.qop and auth.nc and auth.cnonce then
        parts[#parts + 1] = string.format('qop=%s', auth.qop)
        parts[#parts + 1] = string.format('nc=%s', auth.nc)
        parts[#parts + 1] = string.format('cnonce="%s"', auth.cnonce)
    end
    parts[#parts + 1] = string.format('response="%s"', auth.response)

    return string.format("%s: %s\r\n", auth.header_name or "Authorization", table.concat(parts, ", "))
end

local function append_header_line(lines, header)
    if not header then return end
    if type(header) == "string" then
        if header:find("\r\n", 1, true) then
            lines[#lines + 1] = header
        else
            lines[#lines + 1] = header .. "\r\n"
        end
        return
    end

    local name = header.name or header[1]
    local value = header.value or header[2]
    if name and value ~= nil then
        lines[#lines + 1] = string.format("%s: %s\r\n", name, tostring(value))
    end
end

--[[
构造 Via 头字段值。
@api exsipproto.build_via(params)
@table params Via 参数表，常见字段包括 transport、local_ip、local_port、branch
@return string Via 头字段值
]]
function M.build_via(params)
    local transport = tostring(params.transport or "UDP"):upper()
    local suffix = (transport == "TCP") and "" or ";rport"
    return string.format(
        "SIP/2.0/%s %s:%d;branch=z9hG4bK%s%s",
        transport,
        params.local_ip or "0.0.0.0",
        tonumber(params.local_port) or 0,
        params.branch or "",
        suffix
    )
end

--[[
构造 Contact 头字段值。
@api exsipproto.build_contact(params)
@table params Contact 参数表，常见字段包括 user、local_ip、local_port、transport、uri_params、header_params
@return string Contact 头字段值
]]
function M.build_contact(params)
    local uri_params = {}
    local header_params = {}

    if tostring(params.transport or "UDP"):upper() == "TCP" then
        uri_params[#uri_params + 1] = "transport=tcp"
    end
    for _, value in ipairs(params.uri_params or {}) do
        uri_params[#uri_params + 1] = value
    end
    for _, value in ipairs(params.header_params or {}) do
        header_params[#header_params + 1] = value
    end

    local uri_suffix = (#uri_params > 0) and (";" .. table.concat(uri_params, ";")) or ""
    local header_suffix = (#header_params > 0) and (";" .. table.concat(header_params, ";")) or ""

    return string.format(
        "<sip:%s@%s:%d%s>%s",
        tostring(params.user or ""),
        params.local_ip or "0.0.0.0",
        tonumber(params.local_port) or 0,
        uri_suffix,
        header_suffix
    )
end

--[[
构造 SIP 请求报文。
@api exsipproto.build_request(ctx)
@table ctx 请求上下文，至少需要 method 和 uri，其余字段按需传入
@return string 完整的 SIP 请求字符串
]]
function M.build_request(ctx)
    local body = ctx.body or ""
    local lines = {}

    lines[#lines + 1] = string.format("%s %s SIP/2.0\r\n", ctx.method, ctx.uri)
    if ctx.via_ctx then
        append_header_line(lines, { "Via", M.build_via(ctx.via_ctx) })
    elseif ctx.via then
        append_header_line(lines, { "Via", ctx.via })
    end

    if ctx.max_forwards ~= false then
        append_header_line(lines, { "Max-Forwards", tostring(ctx.max_forwards or 70) })
    end

    for _, header in ipairs(ctx.headers or {}) do
        append_header_line(lines, header)
    end

    if ctx.contact_ctx then
        append_header_line(lines, { "Contact", M.build_contact(ctx.contact_ctx) })
    elseif ctx.contact then
        append_header_line(lines, { "Contact", ctx.contact })
    end

    if ctx.user_agent then
        append_header_line(lines, { "User-Agent", ctx.user_agent })
    end

    append_header_line(lines, ctx.auth_header)

    if #body > 0 and ctx.content_type then
        append_header_line(lines, { "Content-Type", ctx.content_type })
    end
    append_header_line(lines, { "Content-Length", tostring(#body) })
    lines[#lines + 1] = "\r\n"
    lines[#lines + 1] = body
    return table.concat(lines)
end

--[[
构造 SIP 响应报文。
@api exsipproto.build_response(ctx)
@table ctx 响应上下文，至少需要 code 和 headers，其余字段按需传入
@return string 完整的 SIP 响应字符串
]]
function M.build_response(ctx)
    local body = ctx.body or ""
    local lines = {}

    lines[#lines + 1] = string.format("SIP/2.0 %d %s\r\n", ctx.code, ctx.reason or "")
    for _, header in ipairs(ctx.headers or {}) do
        append_header_line(lines, header)
    end

    if ctx.contact_ctx then
        append_header_line(lines, { "Contact", M.build_contact(ctx.contact_ctx) })
    elseif ctx.contact then
        append_header_line(lines, { "Contact", ctx.contact })
    end

    for _, header in ipairs(ctx.extra_headers or {}) do
        append_header_line(lines, header)
    end

    if #body > 0 and ctx.content_type then
        append_header_line(lines, { "Content-Type", ctx.content_type })
    end
    append_header_line(lines, { "Content-Length", tostring(#body) })
    lines[#lines + 1] = "\r\n"
    lines[#lines + 1] = body
    return table.concat(lines)
end

--[[
规范化单个编解码器名称。
@api exsipproto.normalize_codec_name(name)
@string name 编解码器名称
@return string 规范化后的名称，例如 PCMU、PCMA；不支持时返回 nil
]]
function M.normalize_codec_name(name)
    local key = tostring(name or ""):upper()
    if RTP_CODEC_PT[key] then
        return key
    end
    return nil
end

--[[
规范化编解码器列表并去重。
@api exsipproto.normalize_codec_list(codecs)
@table codecs 编解码器名称列表
@return table 规范化后的编解码器列表，输入为空或无有效值时返回默认值
]]
function M.normalize_codec_list(codecs)
    local out = {}
    local seen = {}
    for _, name in ipairs(codecs or {}) do
        local key = M.normalize_codec_name(name)
        if key and not seen[key] then
            seen[key] = true
            out[#out + 1] = key
        end
    end
    if #out == 0 then
        out = { "PCMU", "PCMA" }
    end
    return out
end

--[[
在本地和远端编解码器列表中选择一个共同支持的编码。
@api exsipproto.pick_common_codec(local_codecs, remote_codecs)
@table local_codecs 本地支持的编解码器列表
@table remote_codecs 远端支持的编解码器列表
@return string 匹配到的编解码器名称，未命中时返回 nil
]]
function M.pick_common_codec(local_codecs, remote_codecs)
    local remote_set = {}
    for _, name in ipairs(remote_codecs or {}) do
        local key = M.normalize_codec_name(name)
        if key then
            remote_set[key] = true
        end
    end
    for _, name in ipairs(local_codecs or {}) do
        local key = M.normalize_codec_name(name)
        if key and remote_set[key] then
            return key
        end
    end
    return nil
end

--[[
获取编解码器对应的静态 payload type。
@api exsipproto.codec_payload_type(codec)
@string codec 编解码器名称
@return number 对应的 payload type，不支持时返回 nil
]]
function M.codec_payload_type(codec)
    local key = M.normalize_codec_name(codec)
    if not key then
        return nil
    end
    return RTP_CODEC_PT[key]
end

--[[
根据本地和远端 SDP 信息整理媒体会话参数。
@api exsipproto.build_media_session(params)
@table params 媒体参数表，常见字段包括 call_id、remote_ip、remote_sdp、local_rtp_port、local_codecs、ptime、source
@return table 媒体会话参数表
@return string 失败原因，例如 no_common_codec 或 invalid_remote_port
]]
function M.build_media_session(params)
    local remote_sdp = params.remote_sdp or {}
    local selected_codec = params.codec or M.pick_common_codec(params.local_codecs, remote_sdp.codecs)
    if not selected_codec then
        return nil, "no_common_codec"
    end

    local remote_port = tonumber(params.remote_port or remote_sdp.audio_port)
    if not remote_port or remote_port <= 0 then
        return nil, "invalid_remote_port"
    end

    return {
        call_id = params.call_id,
        remote_ip = params.remote_ip or remote_sdp.conn_ip,
        remote_port = remote_port,
        remote_direction = remote_sdp.direction,
        remote_codecs = remote_sdp.codecs,
        local_rtp_port = params.local_rtp_port,
        local_codecs = params.local_codecs,
        codec = selected_codec,
        payload_type = M.codec_payload_type(selected_codec),
        sample_rate = 8000,
        channels = 1,
        bits = 16,
        ptime = tonumber(params.ptime or remote_sdp.ptime),
        local_sdp = params.local_sdp,
        remote_sdp = params.remote_sdp_raw,
        source = params.source,
    }
end

-- ---------------------------------------------------------------- 语音加密（DTLS-SRTP，2026-12-12）
-- 密钥在语音通道里用 DTLS 握手协商，SDP 里只带证书指纹：信令被旁听也拿不到密钥。
-- 只有固件带 SRTP（voip.securityCreate 存在，Air8000）才用；780 固件没有，永远明文。
M.SECURE_TRANSPORT = "UDP/TLS/RTP/SAVP"
local dtls_identity

-- LuatOS 的内置库是 rotable，type(voip) 不是 "table"：直接取函数判断。
local function voip_fn(name)
    local ok, fn = pcall(function() return voip[name] end)
    return ok and type(fn) == "function" and fn or nil
end

function M.dtls_capable()
    return voip_fn("securityCreate") ~= nil and voip_fn("securitySetRemote") ~= nil and voip_fn("securityInfo") ~= nil
end

local capable_logged
function M.log_capability()
    if capable_logged then return end
    capable_logged = true
    log_info("sec", "voip type", type(voip), "create", tostring(voip_fn("securityCreate") ~= nil),
        "remote", tostring(voip_fn("securitySetRemote") ~= nil), "info", tostring(voip_fn("securityInfo") ~= nil),
        "identity", tostring(voip_fn("securityIdentity") ~= nil))
end

-- 每通电话一份本地 DTLS 句柄（证书整机复用）；同一 call_id 重发 SDP 时沿用。
function M.local_security(state, call_id)
    local media = state.media or {}
    state.media = media
    local sec = media.sec
    if sec and sec.call_id == call_id then return sec end
    media.sec = nil
    if not M.dtls_capable() then return nil end
    if not dtls_identity and voip_fn("securityIdentity") then
        local ok, identity = pcall(voip.securityIdentity)
        if ok and identity then dtls_identity = identity end
    end
    local ok, handle, err = pcall(voip.securityCreate, "dtls-srtp", dtls_identity)
    if not ok or not handle then
        log_info("sec", "create failed", tostring(handle), tostring(err))
        return nil
    end
    local ok2, info = pcall(voip.securityInfo, handle)
    if not ok2 or type(info) ~= "table" or type(info.fingerprint) ~= "string" then
        log_info("sec", "info failed")
        return nil
    end
    sec = { call_id = call_id, handle = handle, fingerprint = info.fingerprint:upper() }
    media.sec = sec
    return sec
end

-- 这份 SDP 要不要加密：应答时照对方 offer（对方带指纹才加密）；自己发 offer 时看主控下发的开关。
-- 返回 sec（本地句柄）和 a=setup 的值；不加密返回 nil。
local function sdp_security(state, dialog)
    local remote = dialog and dialog.remote_sdp
    local answering = dialog and dialog.direction == "in" and remote ~= nil
    local secure
    if answering then
        secure = remote.secure == true
    else
        secure = state.media and state.media.dtls_offer == true
    end
    if not secure or not dialog or not dialog.call_id then return nil end
    local sec = M.local_security(state, dialog.call_id)
    if not sec then return nil end
    if answering then
        -- 对方 actpass / passive → 我们当 DTLS 客户端（active）；对方 active → 我们 passive。
        return sec, (remote.setup == "active") and "passive" or "active"
    end
    return sec, "actpass"
end

--[[
构造本地 SDP 描述。
@api exsipproto.build_sdp(state, direction)
@table state SIP 状态表，需要包含 local_ip 以及 media 相关配置
@string direction 媒体方向，例如 sendrecv、sendonly、recvonly
@return string SDP 字符串
]]
function M.build_sdp(state, direction, dialog)
    local ip = state.local_ip or "0.0.0.0"
    local sec, setup = sdp_security(state, dialog)
    log_info("test ip", ip)
    local media = state.media or {}
    local rtp_port = tonumber(media.local_rtp_port) or 0
    local ptime = tonumber(media.ptime) or 20
    local codecs = M.normalize_codec_list(media.codecs or { "PCMU", "PCMA" })
    local payloads = {}

    for _, cname in ipairs(codecs) do
        local pt = RTP_CODEC_PT[tostring(cname):upper()]
        if pt then
            payloads[#payloads + 1] = pt
        end
    end
    if #payloads == 0 then
        payloads = { 0, 8 }
    end

    local sdp = {}
    sdp[#sdp + 1] = "v=0\r\n"
    sdp[#sdp + 1] = string.format("o=luatos 0 0 IN IP4 %s\r\n", ip)
    sdp[#sdp + 1] = "s=LuatOS\r\n"
    sdp[#sdp + 1] = string.format("c=IN IP4 %s\r\n", ip)
    sdp[#sdp + 1] = "t=0 0\r\n"
    sdp[#sdp + 1] = string.format("m=audio %d %s %s\r\n", rtp_port, sec and M.SECURE_TRANSPORT or "RTP/AVP",
        table.concat(payloads, " "))
    for _, pt in ipairs(payloads) do
        if pt == 0 then
            sdp[#sdp + 1] = "a=rtpmap:0 PCMU/8000\r\n"
        elseif pt == 8 then
            sdp[#sdp + 1] = "a=rtpmap:8 PCMA/8000\r\n"
        end
    end
    sdp[#sdp + 1] = string.format("a=ptime:%d\r\n", ptime)
    sdp[#sdp + 1] = string.format("a=%s\r\n", direction or "sendrecv")
    if sec then
        sdp[#sdp + 1] = string.format("a=setup:%s\r\n", setup)
        sdp[#sdp + 1] = string.format("a=fingerprint:sha-256 %s\r\n", sec.fingerprint)
        if dialog then dialog.dtls_setup = setup end
    end
    return table.concat(sdp)
end

--[[
解析远端 SDP 描述。
@api exsipproto.parse_sdp(sdp)
@string sdp SDP 字符串
@return table 解析结果，常见字段包括 conn_ip、audio_port、payloads、codecs、direction、ptime
]]
function M.parse_sdp(sdp)
    if type(sdp) ~= "string" or #sdp == 0 then return nil end
    log_info("sip", "parsing remote SDP", sdp)
    local out = {
        conn_ip = nil,
        audio_port = nil,
        payloads = {},
        codecs = {},
        direction = "sendrecv",
        ptime = nil,
    }

    for line in sdp:gmatch("([^\r\n]+)") do
        local c_ip = line:match("^c=IN%s+IP4%s+([^%s]+)")
        if c_ip then
            out.conn_ip = c_ip
        end

        local m_port, m_proto, m_payloads = line:match("^m=audio%s+(%d+)%s+([%u/]+)%s+(.+)$")
        if m_port then
            out.audio_port = tonumber(m_port)
            out.transport = m_proto
            for pt in tostring(m_payloads):gmatch("(%d+)") do
                local ptn = tonumber(pt)
                out.payloads[#out.payloads + 1] = ptn
                local known = RTP_PT_CODEC[ptn]
                if known then
                    out.codecs[#out.codecs + 1] = known
                end
            end
        end

        local map_pt, map_codec = line:match("^a=rtpmap:(%d+)%s+([^/]+)/")
        if map_pt and map_codec then
            local c = M.normalize_codec_name(map_codec)
            if c then
                out.codecs[#out.codecs + 1] = c
            end
        end

        local fp_hash, fp_value = line:match("^a=fingerprint:(%S+)%s+([%x:]+)")
        if fp_hash then
            out.fingerprint_hash = fp_hash:lower()
            out.fingerprint = fp_value:upper()
        end
        local setup = line:match("^a=setup:(%a+)")
        if setup then
            out.setup = setup:lower()
        end

        local ptime = line:match("^a=ptime:(%d+)")
        if ptime then
            out.ptime = tonumber(ptime)
        end

        if line == "a=sendonly" then
            out.direction = "sendonly"
        elseif line == "a=recvonly" then
            out.direction = "recvonly"
        elseif line == "a=inactive" then
            out.direction = "inactive"
        elseif line == "a=sendrecv" then
            out.direction = "sendrecv"
        end
    end

    out.codecs = M.normalize_codec_list(out.codecs)
    -- 对方要求 DTLS-SRTP：传输是 UDP/TLS/RTP/SAVP（或 RTP/SAVP）并带 sha-256 指纹。
    out.secure = out.transport ~= nil and out.transport:find("SAVP", 1, true) ~= nil
        and out.fingerprint ~= nil and out.fingerprint_hash == "sha-256"

    return out
end

return M