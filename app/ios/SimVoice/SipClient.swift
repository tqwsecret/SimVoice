import Foundation
import CryptoKit

// SIP over WebSocket（RFC 7118）最小客户端：注册、呼出、来电、接听、拒接、取消、挂断、摘要认证。
// 只实现和 Asterisk 网页端点（webrtc=yes，timers=no）通话需要的部分，媒体由 WebRTC 负责。
// 和网页版 JsSIP 的行为对齐：Contact 用随机 .invalid 地址，服务器沿同一条 WebSocket 回送请求。

// MARK: - 报文

struct SipMessage {
    var isRequest: Bool
    var method: String          // 请求的方法；响应时取自 CSeq
    var uri: String             // 请求行里的 URI
    var status: Int
    var reason: String
    var headers: [(name: String, value: String)]
    var body: String

    private static let compact: [String: String] = [
        "i": "call-id", "f": "from", "t": "to", "v": "via", "m": "contact",
        "l": "content-length", "c": "content-type", "k": "supported", "s": "subject",
    ]

    private static func key(_ name: String) -> String {
        let lower = name.lowercased()
        return compact[lower] ?? lower
    }

    func header(_ name: String) -> String? {
        let wanted = Self.key(name)
        return headers.first { Self.key($0.name) == wanted }?.value
    }

    /// 同名头可能出现多行，也可能一行里用逗号分隔（Via、Record-Route）。
    func values(_ name: String) -> [String] {
        let wanted = Self.key(name)
        return headers.filter { Self.key($0.name) == wanted }.flatMap { SipText.splitList($0.value) }
    }

    var callID: String { header("call-id") ?? "" }
    var cseq: (number: Int, method: String) {
        let parts = (header("cseq") ?? "").split(separator: " ")
        return (Int(parts.first ?? "") ?? 0, parts.count > 1 ? String(parts[1]).uppercased() : "")
    }

    static func parse(_ text: String) -> SipMessage? {
        guard let split = text.range(of: "\r\n\r\n") else { return nil }
        let head = text[..<split.lowerBound]
        let body = String(text[split.upperBound...])
        var lines = head.components(separatedBy: "\r\n")
        guard !lines.isEmpty else { return nil }
        let start = lines.removeFirst()
        // 折行（以空白开头）并入上一行
        var headers: [(String, String)] = []
        for line in lines {
            if let first = line.first, first == " " || first == "\t", !headers.isEmpty {
                headers[headers.count - 1].1 += " " + line.trimmingCharacters(in: .whitespaces)
                continue
            }
            guard let colon = line.firstIndex(of: ":") else { continue }
            headers.append((String(line[..<colon]).trimmingCharacters(in: .whitespaces),
                            String(line[line.index(after: colon)...]).trimmingCharacters(in: .whitespaces)))
        }
        if start.hasPrefix("SIP/2.0 ") {
            let parts = start.split(separator: " ", maxSplits: 2).map(String.init)
            guard parts.count >= 2, let code = Int(parts[1]) else { return nil }
            var message = SipMessage(isRequest: false, method: "", uri: "", status: code,
                                     reason: parts.count > 2 ? parts[2] : "", headers: headers, body: body)
            message.method = message.cseq.method
            return message
        }
        let parts = start.split(separator: " ").map(String.init)
        guard parts.count == 3, parts[2] == "SIP/2.0" else { return nil }
        return SipMessage(isRequest: true, method: parts[0].uppercased(), uri: parts[1], status: 0, reason: "",
                          headers: headers, body: body)
    }

    func serialize() -> String {
        var out = isRequest ? "\(method) \(uri) SIP/2.0\r\n" : "SIP/2.0 \(status) \(reason)\r\n"
        for (name, value) in headers where Self.key(name) != "content-length" {
            out += "\(name): \(value)\r\n"
        }
        out += "Content-Length: \(body.utf8.count)\r\n\r\n"
        out += body
        return out
    }
}

enum SipText {
    static func random(_ count: Int = 10) -> String {
        let chars = Array("abcdefghijklmnopqrstuvwxyz0123456789")
        return String((0..<count).map { _ in chars.randomElement()! })
    }
    static func branch() -> String { "z9hG4bK" + random(16) }

    /// 按逗号拆列表，但不拆引号和尖括号里面的逗号。
    static func splitList(_ value: String) -> [String] {
        var parts: [String] = []
        var current = ""
        var quoted = false, angle = 0
        for ch in value {
            if ch == "\"" { quoted.toggle() }
            if !quoted { if ch == "<" { angle += 1 } else if ch == ">" { angle -= 1 } }
            if ch == ",", !quoted, angle == 0 {
                parts.append(current.trimmingCharacters(in: .whitespaces)); current = ""
            } else { current.append(ch) }
        }
        let tail = current.trimmingCharacters(in: .whitespaces)
        if !tail.isEmpty { parts.append(tail) }
        return parts
    }

    /// `"名字" <sip:1001@host>;tag=abc` → `sip:1001@host`
    static func uri(_ value: String) -> String {
        if let open = value.firstIndex(of: "<"), let close = value[open...].firstIndex(of: ">") {
            return String(value[value.index(after: open)..<close])
        }
        return value.split(separator: ";").first.map(String.init)?.trimmingCharacters(in: .whitespaces) ?? value
    }

    /// `sip:+8613800138000@host;transport=ws` → `+8613800138000`
    static func user(_ uri: String) -> String {
        var body = uri
        for scheme in ["sips:", "sip:", "tel:"] where body.lowercased().hasPrefix(scheme) {
            body = String(body.dropFirst(scheme.count)); break
        }
        if let at = body.firstIndex(of: "@") { body = String(body[..<at]) }
        return body.split(separator: ";").first.map(String.init) ?? body
    }

    /// 取头参数，例如 tag；只看尖括号之外的部分。
    static func param(_ value: String, _ name: String) -> String? {
        // 有尖括号时，">" 后面全是参数（";tag=x" 拆开后第一项就是参数，不能丢）；
        // 没有尖括号时第一项是 URI 本身，要跳过。
        let items: [Substring]
        if let close = value.lastIndex(of: ">") {
            items = value[value.index(after: close)...].split(separator: ";")
        } else {
            items = Array(value.split(separator: ";").dropFirst())
        }
        for item in items {
            let pair = item.split(separator: "=", maxSplits: 1).map { $0.trimmingCharacters(in: .whitespaces) }
            if pair.first?.lowercased() == name.lowercased() { return pair.count > 1 ? pair[1] : "" }
        }
        return nil
    }

    static func md5(_ text: String) -> String {
        Insecure.MD5.hash(data: Data(text.utf8)).map { String(format: "%02x", $0) }.joined()
    }

    /// 解析 `Digest realm="asterisk",nonce="...",qop="auth",algorithm=MD5`
    static func challenge(_ value: String) -> [String: String] {
        var text = value.trimmingCharacters(in: .whitespaces)
        if text.lowercased().hasPrefix("digest") { text = String(text.dropFirst(6)) }
        var result: [String: String] = [:]
        for part in splitList(text) {
            let pair = part.split(separator: "=", maxSplits: 1).map { $0.trimmingCharacters(in: .whitespaces) }
            guard pair.count == 2 else { continue }
            result[pair[0].lowercased()] = pair[1].trimmingCharacters(in: CharacterSet(charactersIn: "\""))
        }
        return result
    }
}

// MARK: - 摘要认证

struct SipDigest {
    let username: String
    let password: String
    private var nc = 0

    init(username: String, password: String) { self.username = username; self.password = password }

    /// 根据 401/407 生成认证头；算法不是 MD5 时返回 nil（Asterisk 默认就是 MD5）。
    mutating func authorization(for response: SipMessage, method: String, uri: String) -> (name: String, value: String)? {
        let proxy = response.status == 407
        guard let raw = response.header(proxy ? "proxy-authenticate" : "www-authenticate") else { return nil }
        let c = SipText.challenge(raw)
        guard let realm = c["realm"], let nonce = c["nonce"] else { return nil }
        if let algorithm = c["algorithm"], algorithm.uppercased() != "MD5" { return nil }
        let ha1 = SipText.md5("\(username):\(realm):\(password)")
        let ha2 = SipText.md5("\(method):\(uri)")
        var value = "Digest username=\"\(username)\", realm=\"\(realm)\", nonce=\"\(nonce)\", uri=\"\(uri)\", algorithm=MD5"
        let qops = (c["qop"] ?? "").split(separator: ",").map { $0.trimmingCharacters(in: .whitespaces) }
        if qops.contains("auth") {
            nc += 1
            let count = String(format: "%08x", nc)
            let cnonce = SipText.random(16)
            let digest = SipText.md5("\(ha1):\(nonce):\(count):\(cnonce):auth:\(ha2)")
            value += ", response=\"\(digest)\", qop=auth, nc=\(count), cnonce=\"\(cnonce)\""
        } else {
            value += ", response=\"\(SipText.md5("\(ha1):\(nonce):\(ha2)"))\""
        }
        if let opaque = c["opaque"] { value += ", opaque=\"\(opaque)\"" }
        return (proxy ? "Proxy-Authorization" : "Authorization", value)
    }
}

// MARK: - 通话（一个 INVITE 对话）

enum SipCallEvent {
    case trying
    case ringing
    case earlyMedia(sdp: String)
    case answered(sdp: String)        // 去电：对方 200 OK
    case confirmed                    // 来电：收到 ACK
    case reinvite(sdp: String, reply: (String?) -> Void)
    case ended(code: Int, reason: String, byRemote: Bool)
}

@MainActor final class SipCall {
    let incoming: Bool
    let callID: String
    let localTag: String
    private(set) var remoteTag: String?
    /// 对方号码（来电取 From，去电取请求 URI 的用户部分）
    let remoteUser: String
    fileprivate(set) var state: State = .idle
    var onEvent: ((SipCallEvent) -> Void)?

    enum State { case idle, calling, early, confirmed, ended }

    fileprivate weak var ua: SipUA?
    fileprivate var localURI: String       // From（去电）/ To（来电）的完整头值，不含 tag
    fileprivate var remoteURI: String      // 对端头值，不含 tag
    fileprivate var remoteTarget: String   // Contact 或请求 URI
    fileprivate var routeSet: [String] = []
    fileprivate var localCSeq: Int
    fileprivate var invite: SipMessage?           // 去电：最后一次发出的 INVITE；来电：收到的 INVITE
    fileprivate var inviteBranch = ""
    fileprivate var gotProvisional = false
    fileprivate var cancelPending = false
    /// 已经发过 CANCEL：之后若对方的 200 OK 才到（挂断与接听交叉），要 ACK 后立刻 BYE，不能当接通。
    fileprivate var cancelSent = false
    /// 本地已经结束、但还在等迟到的 200（最多 32 秒）：这期间不能从 UA 里忘掉，否则收不到 200、也发不出 BYE。
    fileprivate var lateResponseWindow = false
    /// 等最终响应 / 迟到的 200：到点才真正从 UA 里忘掉这通电话。
    fileprivate var closeTask: Task<Void, Never>?
    fileprivate var authTried = false
    fileprivate var ackSeen = false
    fileprivate var extraHeaders: [(String, String)] = []
    fileprivate var offer = ""

    fileprivate init(ua: SipUA, incoming: Bool, callID: String, localTag: String, remoteTag: String?,
                     localURI: String, remoteURI: String, remoteTarget: String, remoteUser: String, cseq: Int) {
        self.ua = ua; self.incoming = incoming; self.callID = callID
        self.localTag = localTag; self.remoteTag = remoteTag
        self.localURI = localURI; self.remoteURI = remoteURI
        self.remoteTarget = remoteTarget; self.remoteUser = remoteUser; self.localCSeq = cseq
    }

    // MARK: 来电操作

    /// 接听：回 200 OK 带本地 SDP。
    func accept(sdp: String) {
        guard incoming, state == .early || state == .calling, let invite, let ua else { return }
        state = .confirmed   // 收到 ACK 前就当接通，媒体由 ICE 决定
        var headers = ua.responseHeaders(for: invite, toTag: localTag)
        headers.append(("Contact", ua.contactHeader))
        headers.append(("Allow", SipUA.allow))
        headers.append(("Supported", "outbound"))
        headers.append(("Content-Type", "application/sdp"))
        ua.send(SipMessage(isRequest: false, method: "INVITE", uri: "", status: 200, reason: "OK",
                           headers: headers, body: sdp))
    }

    /// 拒接：486 忙 / 603 拒绝。
    func reject(code: Int = 603) {
        guard incoming, state != .confirmed, state != .ended, let invite, let ua else { return }
        ua.reply(invite, code, code == 486 ? "Busy Here" : "Decline", toTag: localTag)
        finish(code: code, reason: "rejected", byRemote: false)
    }

    // MARK: 去电操作

    /// 未接通前取消（CANCEL），已接通就 BYE。
    func hangup() {
        switch state {
        case .ended: return
        case .confirmed: sendBye()
        case .idle, .calling, .early:
            if incoming { reject(code: 603); return }
            if gotProvisional { sendCancel() } else { cancelPending = true }
            // 一定给自己留个兜底：对方/服务器不回最终响应时，最多 16 秒也要从「正在结束」里出来。
            scheduleClose(after: 16)
        }
    }

    /// 到点后本地结束并让 UA 忘掉这通电话，避免「正在结束」永久卡住。
    private func scheduleClose(after seconds: Double, code: Int = 487) {
        closeTask?.cancel()
        closeTask = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
            guard let self, !Task.isCancelled else { return }
            self.finish(code: code, reason: "close timeout", byRemote: false)
        }
    }

    fileprivate func sendCancel() {
        guard let invite, let ua else { return }
        cancelSent = true
        var headers: [(String, String)] = []
        for (name, value) in invite.headers {
            let lower = name.lowercased()
            if ["via", "v", "from", "f", "to", "t", "call-id", "i", "route", "max-forwards"].contains(lower) {
                headers.append((name, value))
            }
        }
        headers.append(("CSeq", "\(invite.cseq.number) CANCEL"))
        headers.append(("User-Agent", SipUA.userAgent))
        ua.send(SipMessage(isRequest: true, method: "CANCEL", uri: invite.uri, status: 0, reason: "",
                           headers: headers, body: ""))
        // 服务器回 487 后结束；万一收不到，hangup() 里已经安排了 16 秒兜底。
    }

    fileprivate func sendBye() {
        guard let ua else { return }
        localCSeq += 1
        ua.send(dialogRequest("BYE"))
        finish(code: 200, reason: "local bye", byRemote: false)
    }

    /// 对话内请求（BYE、ACK）：Request-URI 用对方 Contact，带 Route。
    fileprivate func dialogRequest(_ method: String, cseq: Int? = nil, body: String = "",
                                   contentType: String? = nil) -> SipMessage {
        let ua = self.ua!
        var headers: [(String, String)] = [
            ("Via", "SIP/2.0/WSS \(ua.viaHost);branch=\(SipText.branch())"),
            ("Max-Forwards", "69"),
        ]
        for route in routeSet { headers.append(("Route", route)) }
        let fromTag = localTag
        let toTag = remoteTag.map { ";tag=\($0)" } ?? ""
        headers.append(("To", remoteURI + toTag))
        headers.append(("From", localURI + ";tag=\(fromTag)"))
        headers.append(("Call-ID", callID))
        headers.append(("CSeq", "\(cseq ?? localCSeq) \(method)"))
        headers.append(("User-Agent", SipUA.userAgent))
        if let contentType { headers.append(("Content-Type", contentType)) }
        return SipMessage(isRequest: true, method: method, uri: remoteTarget, status: 0, reason: "",
                          headers: headers, body: body)
    }

    fileprivate func finish(code: Int, reason: String, byRemote: Bool) {
        guard state != .ended else { return }
        let waitLate = cancelPending || cancelSent || lateResponseWindow
        state = .ended
        closeTask?.cancel(); closeTask = nil
        if waitLate {
            // 已发 CANCEL：保留 32 秒处理迟到的 200（ACK + BYE），到点再忘掉。
            lateResponseWindow = true
            Task { @MainActor [weak self] in
                try? await Task.sleep(nanoseconds: 32_000_000_000)
                guard let self, self.lateResponseWindow else { return }
                self.lateResponseWindow = false
                self.ua?.forget(self)
            }
        } else {
            ua?.forget(self)
        }
        onEvent?(.ended(code: code, reason: reason, byRemote: byRemote))
    }

    // MARK: 去电收到响应

    fileprivate func handleResponse(_ response: SipMessage) {
        guard let ua else { return }
        let (number, method) = response.cseq
        // 本地已经结束，但还在等迟到的 200：ACK 后立刻 BYE，然后才真正忘掉。
        if state == .ended {
            guard lateResponseWindow, method == "INVITE", (200..<300).contains(response.status) else { return }
            remoteTag = response.header("to").flatMap { SipText.param($0, "tag") }
            if let contact = response.values("contact").first { remoteTarget = SipText.uri(contact) }
            routeSet = Array(response.values("record-route").reversed())
            ua.send(dialogRequest("ACK", cseq: number))
            sendBye()
            lateResponseWindow = false
            ua.forget(self)
            return
        }
        if method == "CANCEL" || method == "BYE" { return }
        guard method == "INVITE", let invite, number == invite.cseq.number else { return }
        let code = response.status
        if code < 200 {
            gotProvisional = true
            if cancelPending { cancelPending = false; sendCancel(); return }
            if code == 100 { onEvent?(.trying); return }
            if let tag = response.header("to").flatMap({ SipText.param($0, "tag") }) { remoteTag = tag }
            state = .early
            if !response.body.isEmpty, (response.header("content-type") ?? "").contains("sdp") {
                onEvent?(.earlyMedia(sdp: response.body))
            } else if code == 180 || code == 183 {
                onEvent?(.ringing)
            }
            return
        }
        if code < 300 {
            closeTask?.cancel(); closeTask = nil
            let alreadyConfirmed = state == .confirmed
            remoteTag = response.header("to").flatMap { SipText.param($0, "tag") }
            if let contact = response.values("contact").first { remoteTarget = SipText.uri(contact) }
            routeSet = Array(response.values("record-route").reversed())
            state = .confirmed
            ua.send(dialogRequest("ACK", cseq: number))
            // 用户已挂断（还没发出或已发出 CANCEL）：这通 200 是交叉到达的，挂掉它，不报告接通。
            if cancelPending || cancelSent {
                cancelPending = false
                cancelSent = false
                sendBye()
                lateResponseWindow = false
                ua.forget(self)
                return
            }
            if !alreadyConfirmed { onEvent?(.answered(sdp: response.body)) }
            return
        }
        // 失败响应：先 ACK（非 2xx 的 ACK 沿用 INVITE 的分支）
        ua.send(failureAck(for: response))
        if (code == 401 || code == 407), !authTried,
           let auth = ua.digest.authorization(for: response, method: "INVITE", uri: invite.uri) {
            authTried = true
            sendInvite(auth: auth)
            return
        }
        finish(code: code, reason: response.reason, byRemote: true)
    }

    private func failureAck(for response: SipMessage) -> SipMessage {
        let invite = self.invite!
        var headers: [(String, String)] = []
        if let via = invite.header("via") { headers.append(("Via", via)) }
        headers.append(("Max-Forwards", "69"))
        for (name, value) in invite.headers where name.lowercased() == "route" { headers.append((name, value)) }
        headers.append(("To", response.header("to") ?? remoteURI))
        headers.append(("From", invite.header("from") ?? localURI))
        headers.append(("Call-ID", callID))
        headers.append(("CSeq", "\(invite.cseq.number) ACK"))
        return SipMessage(isRequest: true, method: "ACK", uri: invite.uri, status: 0, reason: "",
                          headers: headers, body: "")
    }

    fileprivate func sendInvite(auth: (name: String, value: String)? = nil) {
        guard let ua else { return }
        localCSeq += 1
        inviteBranch = SipText.branch()
        gotProvisional = false
        var headers: [(String, String)] = [
            ("Via", "SIP/2.0/WSS \(ua.viaHost);branch=\(inviteBranch)"),
            ("Max-Forwards", "69"),
            ("To", remoteURI),
            ("From", localURI + ";tag=\(localTag)"),
            ("Call-ID", callID),
            ("CSeq", "\(localCSeq) INVITE"),
            ("Contact", ua.contactHeader),
            ("Allow", SipUA.allow),
            ("Supported", "outbound"),
            ("User-Agent", SipUA.userAgent),
        ]
        if let auth { headers.append((auth.name, auth.value)) }
        headers.append(contentsOf: extraHeaders)
        headers.append(("Content-Type", "application/sdp"))
        let message = SipMessage(isRequest: true, method: "INVITE", uri: remoteTarget, status: 0, reason: "",
                                 headers: headers, body: offer)
        invite = message
        state = .calling
        ua.send(message)
        // 去电总超时：60 秒还没接通就主动挂断，再留 15 秒等迟到的 200（ACK 后 BYE）。
        closeTask?.cancel()
        closeTask = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: 60_000_000_000)
            guard let self, !Task.isCancelled, self.state == .calling || self.state == .early else { return }
            self.hangup()
            self.scheduleClose(after: 15, code: 408)
        }
    }

    // MARK: 对话内收到请求

    fileprivate func handleRequest(_ request: SipMessage) {
        guard let ua else { return }
        switch request.method {
        case "ACK":
            // 只报第一次：对方重发的 ACK 不再重复通知「已接通」。
            if incoming, state == .confirmed, !ackSeen { ackSeen = true; onEvent?(.confirmed) }
        case "BYE":
            ua.reply(request, 200, "OK")
            finish(code: 200, reason: "remote bye", byRemote: true)
        case "CANCEL":
            ua.reply(request, 200, "OK")
            if incoming, state != .confirmed, let invite {
                ua.reply(invite, 487, "Request Terminated", toTag: localTag)
                finish(code: 487, reason: "caller cancelled", byRemote: true)
            }
        case "INVITE":
            // 对话内重新协商（保持、刷新媒体）
            if let contact = request.values("contact").first { remoteTarget = SipText.uri(contact) }
            let reply: (String?) -> Void = { [weak self, weak ua] sdp in
                guard let ua else { return }
                guard let sdp else { ua.reply(request, 488, "Not Acceptable Here"); return }
                var headers = ua.responseHeaders(for: request, toTag: self?.localTag)
                headers.append(("Contact", ua.contactHeader))
                headers.append(("Content-Type", "application/sdp"))
                ua.send(SipMessage(isRequest: false, method: "INVITE", uri: "", status: 200, reason: "OK",
                                   headers: headers, body: sdp))
            }
            onEvent?(.reinvite(sdp: request.body, reply: reply))
        default:
            ua.reply(request, 200, "OK")
        }
    }
}

// MARK: - 用户代理（一条 WebSocket + 一个注册）

@MainActor final class SipUA: NSObject, URLSessionWebSocketDelegate {
    static let userAgent = "SimVoice iOS"
    static let allow = "INVITE,ACK,CANCEL,BYE,OPTIONS,INFO,NOTIFY,UPDATE"

    /// SIP 域（也是这条线路的节点名），例如 voip.example.test / node2.example.test
    let domain: String
    let socketURL: URL
    fileprivate var digest: SipDigest
    let username: String

    private(set) var registered = false
    var onRegistration: ((Bool, String) -> Void)?
    /// 新来电（INVITE）：返回 false 表示正忙，UA 会回 486。
    var onIncoming: ((SipCall) -> Bool)?

    let viaHost = SipText.random(12) + ".invalid"
    private let contactUser = SipText.random(8)
    var contactHeader: String { "<sip:\(contactUser)@\(viaHost);transport=ws>;expires=\(expires)" }

    private var session: URLSession?
    private var socket: URLSessionWebSocketTask?
    private var socketOpen = false
    private var outbox: [String] = []
    private var wantRegistered = false
    private let expires = 60
    private let registerCallID = SipText.random(20)
    private var registerCSeq = 0
    private var registerAuthTried = false
    /// 最近一次发出的 REGISTER 的有效期；0 表示那是注销请求。
    private var lastRegisterExpires = 60
    private var registerTimer: Task<Void, Never>?
    private var reconnectTask: Task<Void, Never>?
    private var stopTask: Task<Void, Never>?
    private var reconnectDelay: UInt64 = 2
    private var registerRetryDelay: UInt64 = 5
    private var calls: [String: SipCall] = [:]
    /// 续租/注册发出后等最终响应的看门狗：超时没回就断开重连（否则会「显示已连接、服务器上已过期」）。
    private var registerWatchdog: Task<Void, Never>?

    init(domain: String, socketURL: URL, username: String, password: String) {
        self.domain = domain; self.socketURL = socketURL; self.username = username
        digest = SipDigest(username: username, password: password)
        super.init()
    }

    // MARK: 连接与注册

    /// 打开注册（必要时先连 WebSocket）。
    func start() {
        wantRegistered = true
        stopTask?.cancel(); stopTask = nil
        registerRetryDelay = 5
        reconnectTask?.cancel(); reconnectTask = nil
        if socket == nil { openSocket() } else if socketOpen { sendRegister(expires: expires) }
    }

    /// 注销并断开（退到后台、退出登录）。有通话时不调用。
    func stop() {
        wantRegistered = false
        registerTimer?.cancel(); registerTimer = nil
        registerWatchdog?.cancel(); registerWatchdog = nil
        reconnectTask?.cancel(); reconnectTask = nil
        let closing = socket
        if socketOpen, registered {
            // 真的把 expires=0 发出去并等最终响应（401 挑战也要能收到），最多等 3 秒；
            // 以前发完立刻把 socket 置空，401 挑战被丢掉，注销实际没完成。
            sendRegister(expires: 0)
            stopTask?.cancel()
            stopTask = Task { @MainActor [weak self] in
                try? await Task.sleep(nanoseconds: 3_000_000_000)
                guard let self, !Task.isCancelled, self.socket === closing else { return }
                if !self.calls.isEmpty { return }   // 注销等待期间来了通话：保持连接，通话结束再停
                self.closeSocket()
            }
            return
        }
        closeSocket()
    }

    private func closeSocket() {
        stopTask?.cancel(); stopTask = nil
        let closing = socket
        socket = nil; socketOpen = false; outbox.removeAll()
        session?.finishTasksAndInvalidate(); session = nil
        closing?.cancel(with: .goingAway, reason: nil)
        setRegistered(false, "通话未连接")
    }

    private func openSocket() {
        let config = URLSessionConfiguration.default
        config.waitsForConnectivity = false
        let session = URLSession(configuration: config, delegate: self, delegateQueue: .main)
        self.session = session
        let task = session.webSocketTask(with: socketURL, protocols: ["sip"])
        socket = task
        socketOpen = false
        task.resume()
        receive(on: task)
    }

    nonisolated func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                                didOpenWithProtocol protocol: String?) {
        Task { @MainActor in
            guard webSocketTask === self.socket else { return }
            self.socketOpen = true
            let pending = self.outbox; self.outbox.removeAll()
            for text in pending { webSocketTask.send(.string(text)) { _ in } }
            if self.wantRegistered { self.sendRegister(expires: self.expires) }
        }
    }

    nonisolated func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                                didCloseWith closeCode: URLSessionWebSocketTask.CloseCode, reason: Data?) {
        Task { @MainActor in self.socketClosed(webSocketTask) }
    }

    private func receive(on task: URLSessionWebSocketTask) {
        task.receive { [weak self] result in
            Task { @MainActor in
                guard let self, task === self.socket else { return }
                switch result {
                case .success(let message):
                    switch message {
                    case .string(let text): self.handle(text)
                    case .data(let data): if let text = String(data: data, encoding: .utf8) { self.handle(text) }
                    @unknown default: break
                    }
                    self.receive(on: task)
                case .failure:
                    self.socketClosed(task)
                }
            }
        }
    }

    private func socketClosed(_ task: URLSessionWebSocketTask) {
        guard task === socket else { return }
        socket = nil; socketOpen = false
        session?.invalidateAndCancel(); session = nil
        registerTimer?.cancel(); registerTimer = nil
        registerWatchdog?.cancel(); registerWatchdog = nil
        setRegistered(false, "通话网关连接中断")
        // 连接断了，进行中的通话也无法再收发信令
        for call in calls.values { call.finish(code: 503, reason: "transport closed", byRemote: true) }
        guard wantRegistered else { return }
        let delay = reconnectDelay
        reconnectDelay = min(reconnectDelay * 2, 30)
        reconnectTask?.cancel()
        reconnectTask = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: delay * 1_000_000_000)
            guard let self, !Task.isCancelled, self.wantRegistered, self.socket == nil else { return }
            self.openSocket()
        }
    }

    private func setRegistered(_ value: Bool, _ text: String) {
        let changed = value != registered
        registered = value
        if changed || !value { onRegistration?(value, text) }
    }

    private func sendRegister(expires: Int, auth: (name: String, value: String)? = nil) {
        if auth == nil { registerAuthTried = false }
        lastRegisterExpires = expires
        registerCSeq += 1
        let uri = "sip:\(domain)"
        var headers: [(String, String)] = [
            ("Via", "SIP/2.0/WSS \(viaHost);branch=\(SipText.branch())"),
            ("Max-Forwards", "69"),
            ("To", "<sip:\(username)@\(domain)>"),
            ("From", "<sip:\(username)@\(domain)>;tag=\(SipText.random(10))"),
            ("Call-ID", registerCallID),
            ("CSeq", "\(registerCSeq) REGISTER"),
            ("Contact", "<sip:\(contactUser)@\(viaHost);transport=ws>;expires=\(expires)"),
            ("Expires", "\(expires)"),
            ("Allow", Self.allow),
            ("Supported", "path,outbound"),
            ("User-Agent", Self.userAgent),
        ]
        if let auth { headers.append((auth.name, auth.value)) }
        if expires > 0 { armRegisterWatchdog() }
        send(SipMessage(isRequest: true, method: "REGISTER", uri: uri, status: 0, reason: "",
                        headers: headers, body: ""))
    }

    /// REGISTER 发出后 10 秒没收到最终响应：WebSocket 可能已半死，主动断开走重连。
    /// 有通话时不打断（通话信令还在用这条连接），过 10 秒再看。
    private func armRegisterWatchdog() {
        registerWatchdog?.cancel()
        let task = socket
        registerWatchdog = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: 10_000_000_000)
            guard let self, !Task.isCancelled, self.wantRegistered, let task, task === self.socket else { return }
            if !self.calls.isEmpty { self.armRegisterWatchdog(); return }
            task.cancel(with: .goingAway, reason: nil)
            self.socketClosed(task)
        }
    }

    private func handleRegisterResponse(_ response: SipMessage) {
        let unregistering = lastRegisterExpires == 0
        let code = response.status
        if code < 200 { return }
        registerWatchdog?.cancel(); registerWatchdog = nil
        if code < 300 {
            // 注销请求的 200 也会到这里：真正断开 socket。
            if !wantRegistered || unregistering {
                // 注销的 200 回来时如果刚好有来电：先别断，保住通话信令，通话结束再关（见 forget）。
                if !calls.isEmpty { return }
                closeSocket()
                return
            }
            reconnectDelay = 2
            registerRetryDelay = 5
            setRegistered(true, "通话已连接")
            registerTimer?.cancel()
            let refresh = UInt64(max(10, expires * 4 / 5))
            registerTimer = Task { @MainActor [weak self] in
                try? await Task.sleep(nanoseconds: refresh * 1_000_000_000)
                guard let self, !Task.isCancelled, self.wantRegistered, self.socketOpen else { return }
                self.sendRegister(expires: self.expires)
            }
            return
        }
        if (code == 401 || code == 407), !registerAuthTried,
           let auth = digest.authorization(for: response, method: "REGISTER", uri: "sip:\(domain)") {
            registerAuthTried = true
            sendRegister(expires: lastRegisterExpires, auth: auth)
            return
        }
        // 403：凭据不对（换主 / 改密后旧密码）。不要每 15 秒无限重试，等下次重新领取凭据再 start()。
        if code == 403 {
            setRegistered(false, "注册被拒绝（403）")
            return
        }
        setRegistered(false, "注册失败（\(code)）")
        // 指数退避：5→10→30→60 秒封顶，别把 fail2ban 招来。
        let delay = registerRetryDelay
        registerRetryDelay = min(registerRetryDelay * 2, 60)
        registerTimer?.cancel()
        registerTimer = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: delay * 1_000_000_000)
            guard let self, !Task.isCancelled, self.wantRegistered, self.socketOpen else { return }
            self.sendRegister(expires: self.expires)
        }
    }

    // MARK: 去电

    /// 发起呼叫。target 是号码或分机（例如 +86138… / 600）。
    func call(_ target: String, offer: String, extraHeaders: [(String, String)] = []) -> SipCall {
        let remote = "<sip:\(target)@\(domain)>"
        let call = SipCall(ua: self, incoming: false, callID: SipText.random(24), localTag: SipText.random(10),
                           remoteTag: nil, localURI: "<sip:\(username)@\(domain)>", remoteURI: remote,
                           remoteTarget: "sip:\(target)@\(domain)", remoteUser: target, cseq: 0)
        call.offer = offer
        call.extraHeaders = extraHeaders
        calls[call.callID] = call
        call.sendInvite()
        return call
    }

    // MARK: 收发

    func send(_ message: SipMessage) {
        let text = message.serialize()
        guard let socket, socketOpen else {
            outbox.append(text)
            if socket == nil, wantRegistered || !calls.isEmpty { openSocket() }
            return
        }
        socket.send(.string(text)) { _ in }
    }

    fileprivate func forget(_ call: SipCall) {
        calls[call.callID] = nil
        // 注销等待期间来了通话时 socket 被保留；最后一通结束才真正断开。
        if !wantRegistered, calls.isEmpty, socketOpen { closeSocket() }
    }

    /// 响应头：照抄 Via/From/To/Call-ID/CSeq/Record-Route，To 上补 tag。
    fileprivate func responseHeaders(for request: SipMessage, toTag: String?) -> [(String, String)] {
        var headers: [(String, String)] = []
        for (name, value) in request.headers {
            switch name.lowercased() {
            case "via", "v", "from", "f", "call-id", "i", "cseq", "record-route":
                headers.append((name, value))
            case "to", "t":
                if let toTag, SipText.param(value, "tag") == nil { headers.append((name, value + ";tag=\(toTag)")) }
                else { headers.append((name, value)) }
            default: break
            }
        }
        headers.append(("User-Agent", Self.userAgent))
        return headers
    }

    fileprivate func reply(_ request: SipMessage, _ code: Int, _ reason: String, toTag: String? = nil) {
        send(SipMessage(isRequest: false, method: request.method, uri: "", status: code, reason: reason,
                        headers: responseHeaders(for: request, toTag: toTag), body: ""))
    }

    private func handle(_ text: String) {
        // RFC 7118 心跳是空行，忽略
        guard let message = SipMessage.parse(text) else { return }
        if !message.isRequest {
            if message.method == "REGISTER", message.callID == registerCallID {
                handleRegisterResponse(message)
            } else if let call = calls[message.callID] {
                call.handleResponse(message)
            }
            return
        }
        if let call = calls[message.callID] {
            if message.method == "INVITE", call.incoming, call.state != .confirmed {
                return   // 初始 INVITE 的重发
            }
            call.handleRequest(message)
            return
        }
        switch message.method {
        case "INVITE":
            handleNewInvite(message)
        case "ACK":
            break
        case "OPTIONS", "NOTIFY", "INFO", "MESSAGE", "UPDATE":
            reply(message, 200, "OK")
        case "BYE", "CANCEL":
            reply(message, 481, "Call/Transaction Does Not Exist")
        default:
            reply(message, 405, "Method Not Allowed")
        }
    }

    private func handleNewInvite(_ invite: SipMessage) {
        let from = invite.header("from") ?? ""
        let to = invite.header("to") ?? ""
        let fromURI = SipText.uri(from)
        let localTag = SipText.random(10)
        let call = SipCall(ua: self, incoming: true, callID: invite.callID, localTag: localTag,
                           remoteTag: SipText.param(from, "tag"),
                           localURI: to.components(separatedBy: ";tag=").first ?? to,
                           remoteURI: from.components(separatedBy: ";tag=").first ?? from,
                           remoteTarget: invite.values("contact").first.map(SipText.uri) ?? fromURI,
                           remoteUser: SipText.user(fromURI), cseq: Int.random(in: 1000...9000))
        call.invite = invite
        call.routeSet = invite.values("record-route")
        call.offer = invite.body
        call.state = .early
        reply(invite, 100, "Trying")
        guard onIncoming?(call) == true else {
            reply(invite, 486, "Busy Here", toTag: localTag)
            return
        }
        calls[call.callID] = call
        reply(invite, 180, "Ringing", toTag: localTag)
    }
}

extension SipCall {
    /// 来电的远端 SDP（对方的 offer）
    var remoteOffer: String { offer }
}
