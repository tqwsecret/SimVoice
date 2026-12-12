import SwiftUI
import AVFoundation
import Security
import CallKit
import UIKit
import WebRTC
import Translation
import FoundationModels

/// 站点配置来自 vps/config.local.jsonc，经 Config.generated.xcconfig 写进 Info.plist。
enum SiteConfig {
    private static func value(_ key: String) -> String {
        Bundle.main.object(forInfoDictionaryKey: key) as? String ?? ""
    }
    static let serverHost = value("SimVoiceServerHost")
    static let routeSuffix = value("SimVoiceRouteSuffix")
    static let legacyHost = value("SimVoiceLegacyHost")
    static let privacyEmail = value("SimVoicePrivacyEmail")
    static let sipPort = Int(value("SimVoiceSipPort")) ?? 5080
    /// 是否允许后台静音音频保活。App Store 构建为 false（审核 2.5.4），这时后台来电只靠 VoIP 推送。
}

/// 通话凭据：账号的 WebRTC 端点（服务器 /v1/voice/account 的 web 字段）。
/// 只存 Keychain；TURN 是 1 小时的短期凭据，过期前由根视图重新领取。
struct WebVoice: Codable, Equatable {
    struct Server: Codable, Equatable { let host: String; let ws_path: String }
    let username: String
    let password: String
    let servers: [Server]
    var ice: IceSettings
    var fetchedAt: Date

    /// 同一身份（换的只是 TURN 短期凭据）时不用重连。
    func sameIdentity(_ other: WebVoice) -> Bool {
        username == other.username && password == other.password && servers == other.servers
    }

    /// 只接受自己站点的节点：主机名必须是主控或站点子域，路径只能是 /字母数字。
    var valid: Bool {
        // 分机号 = 账号编号 × 10000 + 1（5 位以上）；老的 4 位号也认，主控没迁移时也能打。
        guard (4...9).contains(username.count), username.allSatisfy(\.isNumber), password.count >= 32, !servers.isEmpty else { return false }
        return servers.allSatisfy { server in
            (server.host == SiteConfig.serverHost || server.host.hasSuffix(SiteConfig.routeSuffix))
                && server.ws_path.range(of: "^/[A-Za-z0-9_-]{1,32}$", options: .regularExpression) != nil
        }
    }
}

/// /v1/voice/account 的回包（只取 web）。
private struct VoiceAccountReply: Decodable {
    struct Web: Decodable {
        struct Turn: Decodable { let username: String; let credential: String; let urls: [String] }
        let username: String
        let password: String
        let host: String
        let ws_path: String?
        let servers: [WebVoice.Server]?
        let stun: [String]?
        let turn: Turn?
    }
    let web: Web?
}

private enum VoiceVault {
    static let query: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: "SimVoice.SIP", kSecAttrAccount as String: "webrtc"]
    /// 旧版 UDP 凭据的位置：升级后清掉。
    static let legacy: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: "SimVoice.SIP", kSecAttrAccount as String: "gateway"]
    static func load() -> WebVoice? {
        var q = query
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var value: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &value) == errSecSuccess,
              let data = value as? Data else { return nil }
        return try? JSONDecoder().decode(WebVoice.self, from: data)
    }
    static func save(_ credentials: WebVoice) throws {
        let data = try JSONEncoder().encode(credentials)
        let attrs: [String: Any] = [kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly]
        let status = SecItemUpdate(query as CFDictionary, attrs as CFDictionary)
        let result = status == errSecItemNotFound
            ? SecItemAdd(query.merging(attrs) { _, new in new } as CFDictionary, nil) : status
        guard result == errSecSuccess else { throw VoiceError.storage }
        SecItemDelete(legacy as CFDictionary)
    }
    /// 退出/换账号时必须把通话凭据从 Keychain 删掉，否则下一个账号会继续用它。
    static func delete() {
        SecItemDelete(query as CFDictionary)
        SecItemDelete(legacy as CFDictionary)
    }
}
private enum VoiceError: Error { case config, storage, setup, microphone }

enum DialPlan {
    struct Country { let zh: String; let en: String; let code: String }
    /// MCC → 国家。只列常用的；表里没有就按「未识别」处理。
    static let countries: [String: Country] = [
        "302": Country(zh: "加拿大", en: "Canada", code: "1"),
        "310": Country(zh: "美国", en: "United States", code: "1"),
        "311": Country(zh: "美国", en: "United States", code: "1"),
        "312": Country(zh: "美国", en: "United States", code: "1"),
        "313": Country(zh: "美国", en: "United States", code: "1"),
        "314": Country(zh: "美国", en: "United States", code: "1"),
        "315": Country(zh: "美国", en: "United States", code: "1"),
        "316": Country(zh: "美国", en: "United States", code: "1"),
        "460": Country(zh: "中国大陆", en: "Mainland China", code: "86"),
        "461": Country(zh: "中国大陆", en: "Mainland China", code: "86"),
        "454": Country(zh: "香港", en: "Hong Kong", code: "852"),
        "455": Country(zh: "香港", en: "Hong Kong", code: "852"),
        "466": Country(zh: "台湾", en: "Taiwan", code: "886"),
        "440": Country(zh: "日本", en: "Japan", code: "81"),
        "441": Country(zh: "日本", en: "Japan", code: "81"),
        "450": Country(zh: "韩国", en: "South Korea", code: "82"),
        "525": Country(zh: "新加坡", en: "Singapore", code: "65"),
        "502": Country(zh: "马来西亚", en: "Malaysia", code: "60"),
        "520": Country(zh: "泰国", en: "Thailand", code: "66"),
        "510": Country(zh: "印度尼西亚", en: "Indonesia", code: "62"),
        "515": Country(zh: "菲律宾", en: "Philippines", code: "63"),
        "452": Country(zh: "越南", en: "Vietnam", code: "84"),
        "404": Country(zh: "印度", en: "India", code: "91"),
        "405": Country(zh: "印度", en: "India", code: "91"),
        "208": Country(zh: "法国", en: "France", code: "33"),
        "262": Country(zh: "德国", en: "Germany", code: "49"),
        "234": Country(zh: "英国", en: "United Kingdom", code: "44"),
        "235": Country(zh: "英国", en: "United Kingdom", code: "44"),
        "505": Country(zh: "澳大利亚", en: "Australia", code: "61"),
        "530": Country(zh: "新西兰", en: "New Zealand", code: "64"),
    ]
    static func country(mcc: String?) -> Country? {
        guard let mcc, !mcc.isEmpty else { return nil }
        return countries[mcc]
    }
    /// 整理成必须带「+」的 E.164。认不出归属国、或整理后不是合法号码时返回 nil。
    static func normalize(_ raw: String, mcc: String?) -> String? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let hasPlus = trimmed.hasPrefix("+")
        let scanned = hasPlus ? String(trimmed.dropFirst()) : trimmed
        let allowed = Set("0123456789 -().")
        guard scanned.allSatisfy({ allowed.contains($0) }) else { return nil }
        let digits = scanned.filter { $0.isNumber }
        guard !digits.isEmpty else { return nil }
        if hasPlus { return e164("+" + digits) }
        guard let home = country(mcc: mcc) else { return nil }
        // ② 国际冠码：北美 011、澳洲 0011、其余 00。长的先试，否则 "0011…" 会被 "00" 多切一位。
        let idd = home.code == "1" ? ["011"] : (home.code == "61" ? ["0011", "00"] : ["00"])
        for prefix in idd where digits.hasPrefix(prefix) && digits.count > prefix.count + 6 {
            if let value = e164("+" + digits.dropFirst(prefix.count)) { return value }
        }
        // ③ 国内号码：去掉国内长途冠码，再补本卡国家码（加拿大 10 位直接补 +1 → +1REDACTEDXX）
        var national = digits
        if home.code == "1" {
            if national.count == 11, national.hasPrefix("1") { national = String(national.dropFirst()) }
        } else if national.hasPrefix("0") {
            national = String(national.dropFirst())
        }
        return e164("+" + home.code + national)
    }
    static func stripDevicePrefix(_ raw: String) -> String {
        guard let plus = raw.firstIndex(of: "+") else { return raw }
        let head = raw[raw.startIndex..<plus]
        guard !head.isEmpty, head.allSatisfy({ $0.isNumber }) else { return raw }
        return String(raw[plus...])
    }
    static func display(_ raw: String, mcc: String?) -> String {
        var value = stripDevicePrefix(raw).trimmingCharacters(in: .whitespacesAndNewlines)
        // 运营商/老网关上报的国际冠码：0019295550105 → +19295550105。
        if value.hasPrefix("00"), value.count > 9, value.allSatisfy({ $0.isNumber }) {
            value = "+" + value.dropFirst(2)
        }
        // 中国国内号码显示成运营商写法；国内号码不会以 0 开头又带 +86，不会误伤国际号码。
        if country(mcc: mcc)?.code == "86",
           value.range(of: "^\\+86[1-9][0-9]{4,14}$", options: .regularExpression) != nil {
            value = String(value.dropFirst(3))
        }
        return value
    }
    private static func e164(_ value: String) -> String? {
        value.range(of: "^\\+[1-9][0-9]{6,14}$", options: .regularExpression) != nil ? value : nil
    }
}

struct VoiceHistory: Codable, Identifiable {
    let id: UUID
    var number: String
    let incoming: Bool
    let started: Date
    var connected: Date?
    var ended: Date?
    var result: String
    var device: Int? = nil
    var duration: Int { max(0, Int((ended ?? Date()).timeIntervalSince(connected ?? ended ?? Date()))) }
}

@MainActor final class VoiceEngine: ObservableObject {
    /// 全 App 唯一的通话引擎：VoIP 推送可能在根视图建好之前就把 App 唤醒
    /// （甚至进程原本已被系统杀掉），推送处理必须能拿到「那个接了 CallKit 回调的」实例。
    static let shared = VoiceEngine()
    @Published private(set) var configured = false
    @Published private(set) var registered = false
    @Published private(set) var registrationText = "尚未启用通话"
    /// SIM 的 MCC（IMSI 前 3 位），由 App 从 /v1/status 的 sim_mcc 同步进来。
    /// 拨号不带「+」时用它查国家码（照手机规则）；nil = 还没识别出来，这时只接受带 + 的号码。
    var simMCC: String?
    var dialPrefix = ""
    var dialEndpoint: String? = "1001"
    var dialDevice: Int? = nil
    // 这张卡的语音线路服务器；和账号主服务器不同时，去电直接连它。
    var dialHost: String? = nil
    /// 把「这次用哪台」的拨号参数**立刻**写进通话模块。
    /// 根视图那 1 秒轮询也会做同样的事，但那是异步窗口：切完 SIM 立刻拨号可能仍用上一台的参数。
    /// - 传 nil（还没拿到设备列表）＝ 老路径：前缀空、端点 1001。
    /// - 那台没有语音能力时 `dialEndpoint = nil`，拨号会给出明确提示（不会静默拨错）。
    func applyDialGateway(device: DeviceInfo?) {
        simMCC = device?.mcc ?? simMCC
        guard let device else { dialPrefix = ""; dialEndpoint = "1001"; dialDevice = nil; dialHost = nil; return }
        dialDevice = device.id
        dialHost = device.sip_host.flatMap { $0.hasSuffix(SiteConfig.routeSuffix) ? $0 : nil }
        dialPrefix = device.dial_prefix ?? ""
        dialEndpoint = (device.capabilities ?? []).contains("voice") ? (device.sip_endpoint ?? "1001") : nil
    }
    @Published private(set) var sipAccount = ""
    // 切前后台时会瞬时断开重连，界面会闪一下「正在连接通话网关」。
    // 现在只在**持续 4 秒还没连上**时才显示这句，瞬间态不显示。
    private var connectingTask: Task<Void, Never>?
    @Published private(set) var callText = ""
    @Published private(set) var remoteNumber = ""
    @Published private(set) var hasCall = false
    var inCall: Bool { hasCall || pushWaiting || pushIncoming != nil || call != nil }
    @Published private(set) var incoming = false
    @Published private(set) var answered = false
    @Published private(set) var operationPending = false
    @Published private(set) var muted = false
    @Published private(set) var speaker = false
    /// 用户想不想开外放（拨号还没接通时就能点）。系统激活音频、接通时都按它重新设置。
    private var wantSpeaker = false
    @Published private(set) var history: [VoiceHistory] = []
    @Published var notice = ""
    @Published var digits = ""
    /// 接通时刻：通话界面靠它算通话时长（挂断时清空）。
    @Published private(set) var callStartedAt: Date?
    private var noticeClearTask: Task<Void, Never>?
    /// 每个语音节点一条 WebSocket 注册（key = SIP 域名）
    private var uas: [String: SipUA] = [:]
    private var mainHost = ""
    private var credentials: WebVoice?
    private var call: SipCall?
    private var media: CallMedia?
    /// 这通电话的音频是否由 CallKit 激活（否则要自己打开）。
    private var callKitAudio = false
    /// 通话中的音频看门狗：发现本机不再发语音包就重启本地音频（见 startAudioWatchdog）。
    private var audioWatchdog: Task<Void, Never>?
    private var record: VoiceHistory?
    private var foreground = true
    private var routeObserver: NSObjectProtocol?
    private var backgroundTask: UIBackgroundTaskIdentifier = .invalid
    /// 系统批准去电后要拨的号码（补好国家码后的真实号码 + 是否回声测试）。
    private var pendingDial: (number: String, echo: Bool)?
    private var pushIncoming: (number: String, id: String, device: Int?)?
    private var pushAnswered = false
    @Published private(set) var pushWaiting = false
    /// 推送弹出来电的兜底计时器：SIP 一直没来（多半已进语音信箱）就把系统界面收起来，别让它一直响。
    private var pushTimeout: Task<Void, Never>?
    private var pushAnswerWait: Task<Void, Never>?
    /// 「系统通话界面不可用」只提示一次，别每通电话都弹。
    private var callKitNoticeShown = false
    private var historyAccount = ""
    private var historyURL: URL {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        guard !historyAccount.isEmpty else { return base.appendingPathComponent("voice-history-none.json") }
        let safe = historyAccount.replacingOccurrences(of: "/", with: "_").replacingOccurrences(of: ":", with: "_")
        return base.appendingPathComponent("voice-history-\(safe).json")
    }
    /// 本机数据写盘代次：退出/注销时 +1，在途的录音下载写盘前比对，避免删掉后又写回来。
    private(set) var localWipeGeneration = 0

    /// TURN 短期凭据快过期（领取 45 分钟后）时，根视图会重新领取通话凭据。
    var credentialsStale: Bool {
        guard let credentials else { return false }
        return Date().timeIntervalSince(credentials.fetchedAt) > 45 * 60
    }

    init() {
        routeObserver = NotificationCenter.default.addObserver(forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main) { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                self.syncAudioRoute()
                // 接通后输出被系统通话页 / 蓝牙改了：以实际为准，之后重新激活音频也不再强行切回。
                if self.hasCall && self.answered { self.wantSpeaker = self.speaker }
            }
        }
        let kit = CallKitManager.shared
        kit.onStart = { [weak self] _ in Task { @MainActor in await self?.dialAfterCallKitApproval() } }
        kit.onAnswer = { [weak self] in Task { @MainActor in await self?.systemAnswered() } }
        kit.onEnd = { [weak self] in Task { @MainActor in self?.hangup() } }
        kit.onMute = { [weak self] value in Task { @MainActor in self?.applyMuted(value) } }
        // 音频会话激活必须在回调里同步交给 WebRTC（不能异步切线程，否则系统可能已经收回）。
        kit.onAudio = { [weak self] active, session in
            CallMedia.audioSession(activated: active, session)
            if active { Task { @MainActor in self?.reapplySpeakerChoice() } }
        }
        kit.onEnabled = { [weak self] active in Task { @MainActor in self?.callKitAudio = active } }
        // 系统通话页上的数字键盘：把按键转发给 SIP（否则按了没反应）。
        kit.onDtmf = { [weak self] digits in Task { @MainActor in
            for character in digits { self?.dtmf(String(character)) }
        } }
        kit.onUnavailable = { [weak self] reason in Task { @MainActor in self?.reportCallKitUnavailable(reason) } }
    }

    // A push announces a call; SIP must arrive before it can connect.
    func handleVoIPPush(number: String, id: String, device: Int? = nil, reason: String = "") {
        // iOS 规定：每条 VoIP 推送都必须同步上报 CallKit，不报会被限流甚至杀进程。
        // 下面所有「不新开来电」的分支都先调 reportPushWithoutNewCall 再返回。
        if reason == "ended" {
            CallKitManager.shared.reportPushWithoutNewCall(number: number)
            handleVoIPCancel(id: id)
            return
        }
        CallDebug.log("voip push num=\(number) id=\(id) device=\(device.map(String.init) ?? "-") hasCall=\(hasCall) configured=\(configured)")
        if hasCall, incoming, let call, call.incoming, call.state == .early {
            pushIncoming = (number, id, device)
            remoteNumber = DialPlan.display(number, mcc: simMCC)
            if var record {
                record.number = number
                record.device = device ?? record.device
                self.record = record
            }
            CallDebug.log("voip push adopted by sip-first call num=\(number) device=\(device.map(String.init) ?? "-")")
            CallKitManager.shared.reportPushWithoutNewCall(number: number)
            return
        }
        // 同一通电话的推送重复到达：不再用新 UUID 上报（否则旧的系统来电界面会收不掉）。
        if !id.isEmpty, pushIncoming?.id == id {
            CallDebug.log("voip push duplicate id=\(id)")
            CallKitManager.shared.reportPushWithoutNewCall(number: number)
            return
        }
        guard !number.isEmpty, !hasCall else {
            CallDebug.log("voip push ignored (empty number or busy) id=\(id)")
            CallKitManager.shared.reportPushWithoutNewCall(number: number)
            return
        }
        pushIncoming = (number, id, device)
        pushAnswered = false
        prepareSIPForIncoming()
        refreshStaleCredentials()
        remoteNumber = DialPlan.display(number, mcc: simMCC)
        notice = ""
        CallKitManager.shared.reportIncoming(number: number)
        pushTimeout?.cancel()
        pushTimeout = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 30_000_000_000)
            guard let self, !Task.isCancelled, self.call == nil, self.pushIncoming != nil else { return }
            self.pushIncoming = nil; self.pushAnswered = false
            self.flash("这通来电没能转到本机，请检查通话网关")
            CallKitManager.shared.reportEnded()
        }
        startPushStatePoll(id: id)
    }

    /// 推送弹出的来电界面还在、本机却一直没收到 SIP 来电时（比如另一台手机先接了），
    /// 每 2 秒问服务器这通电话的状态：已接听/已挂断/未接就立刻收起，不用干等 30 秒兜底。
    /// 取消类 VoIP 推送已停用（会被 iOS 限流），只能这样主动查。
    private var pushStatePoll: Task<Void, Never>?
    private func startPushStatePoll(id: String) {
        pushStatePoll?.cancel()
        guard !id.isEmpty, let encoded = id.addingPercentEncoding(withAllowedCharacters: .alphanumerics.union(CharacterSet(charactersIn: ":_-"))) else { return }
        pushStatePoll = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 2_000_000_000)
                guard let self, !Task.isCancelled, self.call == nil, self.pushIncoming?.id == id else { return }
                guard let data = try? await Store.shared.requestData("calls/state?id=" + encoded),
                      let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let state = object["state"] as? String else { continue }
                guard !Task.isCancelled, self.call == nil, self.pushIncoming?.id == id else { return }
                if ["answered", "ended", "missed"].contains(state) {
                    CallDebug.log("push state \(state) id=\(id); dismiss CallKit")
                    self.handleVoIPCancel(id: id)
                    return
                }
            }
        }
    }

    private func handleVoIPCancel(id: String) {
        CallDebug.log("voip cancel id=\(id) pending=\(pushIncoming?.id ?? "nil") call=\(call != nil)")
        guard !id.isEmpty, let pending = pushIncoming, pending.id == id else { return }
        pushStatePoll?.cancel(); pushStatePoll = nil
        pushTimeout?.cancel(); pushTimeout = nil
        pushAnswerWait?.cancel(); pushAnswerWait = nil
        pushIncoming = nil; pushAnswered = false
        pushWaiting = false; incoming = false; callText = ""
        CallKitManager.shared.reportEnded()
    }

    // 冷启动时先恢复凭据，再让所有节点立刻重新注册：服务器在推送后等 App 注册上来才振铃。
    private func prepareSIPForIncoming() {
        if uas.isEmpty || credentials == nil {
            restoreOnFirstActive()
        }
        setRegistration(true)
        CallDebug.log("prep sip uas=\(uas.count) creds=\(credentials != nil) registered=\(registered)")
    }

    private func systemAnswered() async {
        if call == nil {
            guard pushIncoming != nil else { return }
            pushAnswered = true
            pushWaiting = true
            incoming = true
            callText = "正在接通"
            pushAnswerWait?.cancel()
            pushAnswerWait = Task { [weak self] in
                try? await Task.sleep(nanoseconds: 25_000_000_000)
                guard let self, !Task.isCancelled, self.call == nil, self.pushIncoming != nil else { return }
                self.pushIncoming = nil; self.pushAnswered = false
                self.pushWaiting = false; self.incoming = false; self.callText = ""
                self.pushTimeout?.cancel(); self.pushTimeout = nil
                self.flash("这通来电没能接通，请检查通话网关")
                CallKitManager.shared.reportEnded()
            }
            return
        }
        await performAnswer(fromSystem: true)
    }

    private func reportCallKitUnavailable(_ reason: String) {
        guard !callKitNoticeShown else { return }
        callKitNoticeShown = true
        if !reason.isEmpty { print("CallKit unavailable: \(reason)") }
        notice = "系统通话界面不可用（\(reason)），已改用 App 内通话界面"
    }

    /// 首帧之后再恢复上次保存的通话凭据（已配置过就什么都不做）。
    func restoreOnFirstActive() {
        guard !configured else { return }
        guard let saved = VoiceVault.load(), saved.valid else { return }
        connect(saved)
        warmUpMicrophonePermission()
    }

    /// 接听/拨号那一刻才要权限时，锁屏下系统授权弹窗出不来，
    /// requestRecordPermission 的回调一直不返回 → 接听卡住，对方听到的就是「一直响铃没人接」。
    /// 这里在「启用通话 / 启动恢复」这种必然前台的时机先把权限问掉，来电时直接拿到结果。
    private func warmUpMicrophonePermission() {
        Task { _ = await self.microphoneAllowed() }
    }

    /// 退出登录：把这一整套 SIP 身份彻底销毁。
    func shutdownForLogout() {
        teardownSIP()
        wipeLocalCallData()
        notice = ""
    }

    /// 会话过期（401）：只停 SIP / CallKit，不删本机通话记录和录音。
    /// 登录过期或别处改了密码不是用户主动退出，删了找不回；下次登录时 resetForAccount 再清。
    func stopForSessionExpiry() {
        teardownSIP()
        notice = ""
    }

    /// 换账号登录：先卸掉上一个账号的身份，随后由根视图重新领取新的。
    // 不在这里删本机数据：同账号重新登录（401 过期、改密）也会走这里，删了就找不回。
    func resetForAccount() { teardownSIP() }

    /// 清掉只属于这个账号的本机数据：通话记录、本机录音、服务器录音缓存。
    /// 退出登录一并删除：换账号不能看到上一个账号的号码和录音。
    func wipeLocalCallData() {
        localWipeGeneration += 1
        historyAccount = ""
        history = []
        UserDefaults.standard.removeObject(forKey: "voiceLastAccount")
        let fm = FileManager.default
        let support = fm.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        // 旧版本的无账号文件、各账号的历史、服务器录音缓存一起删干净。
        for name in (try? fm.contentsOfDirectory(atPath: support.path)) ?? []
            where name.hasPrefix("voice-history") || name.hasPrefix("server-recordings") {
            try? fm.removeItem(at: support.appendingPathComponent(name))
        }
        for folder in [localRecordFolder, serverRecordFolder] {
            try? fm.removeItem(at: folder)
        }
    }

    /// 只清录音（换账号时用）：通话记录按账号分文件，不用删别的账号的。
    private func wipeSharedRecordings() {
        localWipeGeneration += 1
        let fm = FileManager.default
        let support = fm.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        for name in (try? fm.contentsOfDirectory(atPath: support.path)) ?? []
            where name.hasPrefix("server-recordings") {
            try? fm.removeItem(at: support.appendingPathComponent(name))
        }
        for folder in [localRecordFolder, serverRecordFolder] {
            try? fm.removeItem(at: folder)
        }
    }

    private func teardownSIP() {
        connectingTask?.cancel(); connectingTask = nil
        pushTimeout?.cancel(); pushTimeout = nil
        pushAnswerWait?.cancel(); pushAnswerWait = nil
        noticeClearTask?.cancel(); noticeClearTask = nil
        pushIncoming = nil; pushAnswered = false; pushWaiting = false
        call?.onEvent = nil
        call?.hangup()
        media?.close()
        for ua in uas.values { ua.onIncoming = nil; ua.onRegistration = nil; ua.stop() }
        uas = [:]; mainHost = ""; call = nil; media = nil; credentials = nil
        registered = false; configured = false; sipAccount = ""
        hasCall = false; incoming = false; answered = false; operationPending = false
        callText = ""; remoteNumber = ""; callStartedAt = nil; record = nil
        muted = false; speaker = false; wantSpeaker = false
        registrationText = "通话未连接"
        CallKitManager.shared.reportEnded()
        // 通话凭据只随账号存在：退出/换号就等于作废。
        VoiceVault.delete()
    }

    func provision(using store: Store) async {
        guard !hasCall, !operationPending else { return }
        operationPending = true
        defer { operationPending = false }
        useAccount(store.email)
        let expectedToken = store.token
        let expectedEmail = store.email
        do {
            let reply: VoiceAccountReply = try await store.request("voice/account")
            try Task.checkCancellation()
            guard !expectedToken.isEmpty,
                  store.token == expectedToken, store.email == expectedEmail else { return }
            // 端点号由服务器按账号分配（账号编号 × 10000 + 1），只校验格式和节点是否属于本站。
            guard let value = Self.webVoice(from: reply) else { throw VoiceError.config }
            try VoiceVault.save(value)
            connect(value)
            // 启用通话成功 = 必然前台：顺手把麦克风权限问掉（见 warmUpMicrophonePermission 注释）。
            warmUpMicrophonePermission()
        } catch {
            if !configured { notice = "无法启用通话，请先连接短信服务并检查网络" }
        }
    }

    private static func webVoice(from reply: VoiceAccountReply) -> WebVoice? {
        guard let web = reply.web else { return nil }
        let servers = web.servers?.isEmpty == false ? web.servers! : [WebVoice.Server(host: web.host, ws_path: web.ws_path ?? "/ws")]
        let value = WebVoice(username: web.username, password: web.password, servers: servers,
                             ice: IceSettings(stun: web.stun ?? [], turnUsername: web.turn?.username,
                                              turnCredential: web.turn?.credential, turnURLs: web.turn?.urls),
                             fetchedAt: Date())
        return value.valid ? value : nil
    }

    /// 【2026-12-08】TURN 临时密码只有 1 小时。前台每 45 分钟由根视图重领，但来电推送把 App 冷启动 / 从后台唤醒时
    /// 用的是很久以前存的那份 —— 早就过期，TURN 拒绝，手机和节点之间走不了中转，接通了却听不到声音。
    /// 所以有电话（推送来电、接听、拨号）时凭据过期就马上重领一次；身份不变只换 TURN，不断开注册。
    private var iceRefresh: Task<Void, Never>?
    private func refreshStaleCredentials() {
        guard credentialsStale, iceRefresh == nil else { return }
        iceRefresh = Task { [weak self] in
            defer { self?.iceRefresh = nil }
            do {
                let reply: VoiceAccountReply = try await Store.shared.request("voice/account")
                guard let self, let value = Self.webVoice(from: reply) else { return }
                if let current = self.credentials, current.sameIdentity(value) {
                    self.credentials = value
                    try? VoiceVault.save(value)
                    CallDebug.log("ice refreshed for call")
                } else {
                    CallDebug.log("ice refresh skipped: identity changed")
                }
            } catch {
                CallDebug.log("ice refresh failed \(error)")
            }
        }
    }

    /// 建通话媒体前：凭据过期就重领，最多等 4 秒（领不到就用旧的，至少还能走直连）。
    private func freshIceForCall() async -> IceSettings? {
        refreshStaleCredentials()
        var waited = 0
        while iceRefresh != nil, waited < 40 {
            try? await Task.sleep(nanoseconds: 100_000_000)
            waited += 1
        }
        return credentials?.ice
    }

    private func connect(_ value: WebVoice) {
        // 只是 TURN 短期凭据更新：不断开注册，下一通电话用新的。
        if let credentials, credentials.sameIdentity(value), !uas.isEmpty {
            self.credentials = value
            return
        }
        guard !hasCall else { return }
        for ua in uas.values { ua.onIncoming = nil; ua.onRegistration = nil; ua.stop() }
        uas = [:]; registered = false
        credentials = value
        sipAccount = value.username
        mainHost = value.servers[0].host
        for server in value.servers {
            // 所有节点的 WSS 入口都在主控的 nginx 上（/ws 直达 US1，/ws-us2 隧道到 US2），和网页版一致。
            guard let url = URL(string: "wss://\(SiteConfig.serverHost)\(server.ws_path)") else { continue }
            let ua = SipUA(domain: server.host, socketURL: url, username: value.username, password: value.password)
            let host = server.host
            ua.onRegistration = { [weak self] ok, text in self?.registrationChanged(host: host, ok: ok, text: text) }
            ua.onIncoming = { [weak self] newCall in self?.incomingCall(newCall, host: host) ?? false }
            uas[host] = ua
        }
        configured = true
        registrationText = "正在连接通话网关"
        if foreground || pushIncoming != nil { setRegistration(true) }
    }

    /// 通话状态只看主节点：别的节点注册失败不影响拨号状态显示。
    private func registrationChanged(host: String, ok: Bool, text: String) {
        CallDebug.log("register host=\(host) ok=\(ok) \(text)")
        guard host == mainHost else { return }
        registered = ok
        if ok {
            connectingTask?.cancel(); connectingTask = nil
            registrationText = "通话已连接"
        } else if text.hasPrefix("注册失败") {
            connectingTask?.cancel(); connectingTask = nil
            registrationText = "注册失败，请检查网络或重新启用"
        } else if text == "通话未连接" {
            // 主动注销（退到后台、退出登录）：不是「正在连接」
            connectingTask?.cancel(); connectingTask = nil
            registrationText = text
        } else if connectingTask == nil {
            connectingTask = Task { @MainActor [weak self] in
                try? await Task.sleep(nanoseconds: 4_000_000_000)
                guard !Task.isCancelled, let self, !self.registered else { return }
                self.registrationText = self.uas.isEmpty ? "通话未连接" : "正在连接通话网关"
                self.connectingTask = nil
            }
        }
    }

    func sceneChanged(_ phase: ScenePhase) {
        guard phase != .inactive else { return }
        foreground = phase == .active
        if foreground {
            setRegistration(true)
            finishBackgroundTask()
        } else if pushIncoming != nil || hasCall {
            // 推送来电正在进来或通话中：保持连接。
            setRegistration(true)
        } else {
            // 空闲退到后台：注销（来电改由 VoIP 推送唤醒），给注销请求留 3 秒发出去。
            backgroundTask = UIApplication.shared.beginBackgroundTask(withName: "SIP unregister") { [weak self] in
                Task { @MainActor in self?.finishBackgroundTask() }
            }
            setRegistration(false)
            Task { @MainActor [weak self] in
                try? await Task.sleep(nanoseconds: 3_000_000_000)
                self?.finishBackgroundTask()
            }
        }
    }
    private func finishBackgroundTask() {
        if backgroundTask != .invalid { UIApplication.shared.endBackgroundTask(backgroundTask); backgroundTask = .invalid }
    }
    private func setRegistration(_ enabled: Bool) {
        for ua in uas.values { enabled ? ua.start() : ua.stop() }
        if !enabled { registered = false; registrationText = "通话未连接" }
    }
    private func microphoneAllowed(timeout: Double = 3) async -> Bool {
        let session = AVAudioSession.sharedInstance()
        switch session.recordPermission {
        case .granted: return true
        case .denied: return false
        case .undetermined: break
        @unknown default: break
        }
        let once = ResumeOnce()
        return await withCheckedContinuation { (continuation: CheckedContinuation<Bool, Never>) in
            session.requestRecordPermission { granted in once.resume(continuation, granted) }
            DispatchQueue.main.asyncAfter(deadline: .now() + timeout) { once.resume(continuation, false) }
        }
    }
    func dial(echo requestedEcho: Bool = false) async {
        guard !operationPending, !hasCall, registered, foreground else { return }
        // 拨号盘直接输入 600 = 回声测试（服务器上的分机，不经过 SIM 卡），用来单独检查 App 到服务器的通话。
        let echo = requestedEcho || digits.trimmingCharacters(in: .whitespaces) == "600"
        let number = echo ? "600" : (DialPlan.normalize(digits, mcc: simMCC) ?? "")
        guard echo || !number.isEmpty else {
            notice = DialPlan.country(mcc: simMCC) == nil
                ? "未识别本卡归属，请输入 +国家码和完整号码" : "请输入有效号码（+国家码和完整号码）"
            return
        }
        // 选中的网关没有语音端点（比如只有短信能力的网关）时不静默失败，直接说清楚。
        if !echo, dialEndpoint == nil {
            notice = "当前网关没有通话能力，请在设置 → 设备里选择带语音的网关"
            return
        }
        operationPending = true
        defer { operationPending = false }
        guard await microphoneAllowed() else { notice = "请在 iPhone 设置中允许麦克风"; return }
        CallDebug.log("dial number=\(number) echo=\(echo) registered=\(registered) uas=\(uas.count) fg=\(foreground)")
        guard !hasCall else { return }
        pendingDial = (number, echo)
        // 先让系统弹出「正在呼叫」，
        // 系统批准后（CXStartCallAction 回调）再真正发起 SIP 呼叫 —— 见 dialAfterCallKitApproval()。
        // 回声测试也走同一条路：CallKit 负责激活音频会话，直接拨会没有声音。
        CallKitManager.shared.startOutgoing(number: echo ? "600" : number)
    }

    /// CallKit 批准去电后，由系统回调到这里真正发起 SIP 呼叫。
    private func dialAfterCallKitApproval() async {
        guard let pending = pendingDial else { return }
        await beginDial(number: pending.number, echo: pending.echo)
    }

    private func beginDial(number: String, echo: Bool) async {
        // CallKit 批准后 App 可能已经被系统切到后台，所以这条路径不能强制要求前台。
        CallDebug.log("beginDial \(number) hasCall=\(hasCall) registered=\(registered)")
        guard !hasCall, let credentials else { CallKitManager.shared.reportEnded(); return }
        // 这张卡绑定了别的节点时，去电走那个节点；回声测试同样用所选 SIM 的节点。
        let host = dialHost.flatMap { uas[$0] != nil ? $0 : nil } ?? mainHost
        guard let ua = uas[host], ua.registered else {
            flash("语音节点 \(host) 未连接，请稍后再试")
            CallKitManager.shared.reportEnded()
            return
        }
        do {
            hasCall = true
            remoteNumber = echo ? "600 · 回声测试" : number
            callText = "正在拨号"
            notice = ""
            let ice = await freshIceForCall() ?? credentials.ice
            guard hasCall else { return }
            let media = try CallMedia(ice: ice)
            self.media = media
            let offer = try await media.makeOffer()
            guard self.media === media, hasCall else { media.close(); return }
            var headers: [(String, String)] = []
            if !echo, let dialDevice { headers.append(("X-SimVoice-Device", "\(dialDevice)")) }
            let outgoing = ua.call(number, offer: offer, extraHeaders: headers)
            adopt(outgoing, displayNumber: echo ? "600 · 回声测试" : number,
                  historyNumber: echo ? "600" : number, device: dialDevice)
        } catch {
            media?.close(); media = nil
            hasCall = false; callText = ""; remoteNumber = ""
            CallKitManager.shared.reportEnded()
            flash("无法发起通话，请检查网关连接")
        }
    }

    /// 新的 SIP 来电。返回 false 表示正忙（SIP 层回 486）。
    private func incomingCall(_ newCall: SipCall, host: String) -> Bool {
        CallDebug.log("incoming host=\(host) from=\(newCall.remoteUser) hasCall=\(hasCall) call=\(call != nil)")
        if call != nil { return false }
        refreshStaleCredentials()
        let pending = pushIncoming
        let number = (pending?.number.isEmpty == false) ? (pending?.number ?? "") : DialPlan.stripDevicePrefix(newCall.remoteUser)
        adopt(newCall, displayNumber: DialPlan.display(number, mcc: simMCC), historyNumber: number,
              device: pending?.device)
        callText = "来电"
        if pending != nil {
            pushTimeout?.cancel(); pushTimeout = nil
            pushAnswerWait?.cancel(); pushAnswerWait = nil
            pushWaiting = false
            let answerNow = pushAnswered
            pushIncoming = nil; pushAnswered = false
            if answerNow { Task { @MainActor in await self.answer() } }
        } else {
            // 把来电交给系统：锁屏/后台也显示系统来电界面，接听/拒绝走系统。
            CallKitManager.shared.reportIncoming(number: remoteNumber)
        }
        return true
    }

    /// 接管一通 SIP 通话：建通话记录、挂事件。
    private func adopt(_ value: SipCall, displayNumber: String, historyNumber: String, device: Int?) {
        call = value; hasCall = true
        incoming = value.incoming
        remoteNumber = displayNumber
        record = VoiceHistory(id: UUID(), number: historyNumber, incoming: incoming, started: Date(),
                              result: "未接通", device: device)
        muted = false; speaker = false; wantSpeaker = false; answered = false
        notice = ""; callStartedAt = nil
        value.onEvent = { [weak self, weak value] event in
            guard let self, let value, self.call === value else { return }
            self.callEvent(event, value)
        }
    }

    private func callEvent(_ event: SipCallEvent, _ value: SipCall) {
        switch event {
        case .trying:
            callText = "正在拨号"
        case .ringing:
            callText = "对方振铃中"
        case .earlyMedia(let sdp):
            callText = "等待接通"
            Task { try? await media?.applyAnswer(sdp, provisional: true) }
        case .answered(let sdp):
            Task { @MainActor in
                do { try await self.media?.applyAnswer(sdp, provisional: false) }
                catch { CallDebug.log("apply answer failed \(error)") }
                self.callConnected()
            }
        case .confirmed:
            break
        case .reinvite(let sdp, let reply):
            Task { @MainActor in reply(try? await self.media?.answer(offer: sdp)) }
        case .ended(let code, let reason, _):
            callEnded(code: code, reason: reason)
        }
    }

    private func callConnected() {
        guard hasCall, !answered || callStartedAt == nil else { return }
        answered = true; callText = "通话中"
        notice = ""
        let rtc = RTCAudioSession.sharedInstance()
        CallDebug.log("connected incoming=\(incoming) callKitAudio=\(callKitAudio) audioActive=\(CallMedia.audioActive) enabled=\(rtc.isAudioEnabled) category=\(AVAudioSession.sharedInstance().category.rawValue)")
        if !callKitAudio {
            CallMedia.enableAudioWithoutCallKit()
        } else if !CallMedia.audioActive {
            // 【2026-12-12】接来电时 CallKit 有时不回 didActivate（实测：DTLS 已通、手机一个语音包都没发、
            // 对方声音也放不出来）。等 1.5 秒还没激活就自己把音频打开，别让这通电话一直无声。
            let current = call
            Task { @MainActor [weak self] in
                try? await Task.sleep(nanoseconds: 1_500_000_000)
                guard let self, self.call === current, self.hasCall, !CallMedia.audioActive else { return }
                CallDebug.log("callkit never activated audio; enabling ourselves \(CallKitManager.shared.describeCalls())")
                CallMedia.enableAudioWithoutCallKit()
                self.reapplySpeakerChoice()
            }
        }
        CallKitManager.shared.reportConnected()
        startAudioWatchdog()
        if record?.connected == nil {
            record?.connected = Date()
            let outputs = AVAudioSession.sharedInstance().currentRoute.outputs
            if !outputs.contains(where: { $0.portType == .bluetoothHFP || $0.portType == .headphones }) {
                selectOutput(speaker: wantSpeaker)
            }
        }
        if callStartedAt == nil { callStartedAt = record?.connected ?? Date() }
        syncAudioRoute()
    }

    /// 【2026-12-12】接来电后音频引擎卡死（连接、加密都通了，手机却一个语音包都不发、对方声音也放不出来）
    /// 曾经连续几通都这样，只能重启 App 恢复。现在通话中每 2 秒看一次已发语音包数：连续 4 秒没涨就重启本地音频
    /// （不动网络连接，电话不断；正常通话每秒 50 个包，静音时也照样发，不会误触发）。每通最多重启 3 次。
    private func startAudioWatchdog() {
        audioWatchdog?.cancel()
        let current = call
        audioWatchdog = Task { @MainActor [weak self] in
            var last = -1, stalled = 0, restarts = 0
            try? await Task.sleep(nanoseconds: 2_000_000_000)
            while !Task.isCancelled {
                guard let self, self.call === current, self.hasCall, let media = self.media else { return }
                if let sent = await media.packetsSent() {
                    stalled = sent > last ? 0 : stalled + 1
                    last = max(last, sent)
                    if stalled >= 2 {
                        guard restarts < 3 else {
                            CallDebug.log("audio watchdog: still no packets after 3 restarts sent=\(sent)")
                            return
                        }
                        restarts += 1
                        CallDebug.log("audio watchdog: no packets for 4s sent=\(sent) restart #\(restarts)")
                        await CallMedia.restartAudio()
                        self.reapplySpeakerChoice()
                        stalled = 0
                    }
                }
                try? await Task.sleep(nanoseconds: 2_000_000_000)
            }
        }
    }

    private func callEnded(code: Int, reason: String) {
        CallDebug.log("call ended code=\(code) reason=\(reason) answered=\(answered) incoming=\(incoming)")
        // 本端主动挂断、对方挂断、来电被取消都算正常结束；只有去电没接通且是错误码才算失败。
        let failed = !answered && !incoming && code >= 400 && code != 487
        if var completed = record {
            completed.ended = Date()
            completed.result = failed ? "通话失败" : (answered ? "已结束" : (incoming ? "未接来电" : "未接通"))
            history.insert(completed, at: 0); history = Array(history.prefix(200)); persistHistory()
        }
        // 正常挂断不提示（原生也不提示）；只有真失败才提示，8 秒后自动消失。
        // 480 = 网关还没连上服务器：切换线路后要等约 2 分钟，常见于这段时间。
        if failed {
            switch code {
            case 480: flash("网关还没连上这条线路，请看设置里的线路状态，连上后再拨")
            case 486, 600: flash("对方忙")
            case 403: flash("这张卡不允许本账号拨打")
            default: flash("通话未成功，请检查号码、网关和网络")
            }
        } else { notice = "" }
        callStartedAt = nil
        audioWatchdog?.cancel(); audioWatchdog = nil
        media?.close(); media = nil
        if !callKitAudio { CallMedia.disableAudio() }
        CallKitManager.shared.reportEnded()
        call?.onEvent = nil
        call = nil; record = nil; hasCall = false; incoming = false; answered = false; muted = false; speaker = false; wantSpeaker = false
        pendingDial = nil; callText = ""
        // 顺手清掉推送那一路留下的状态（否则下一次来电会被误判成重复）。
        pushIncoming = nil; pushAnswered = false; pushTimeout?.cancel(); pushTimeout = nil
        pushAnswerWait?.cancel(); pushAnswerWait = nil; pushWaiting = false
        // 通话中退到了后台：结束后把注册也停掉（后台来电靠 VoIP 推送唤醒）。
        if !foreground { setRegistration(false) }
    }

    private func applyMuted(_ value: Bool) {
        guard let media else { return }
        media.muted = value
        muted = value
    }
    /// 提示只显示 8 秒就自动消失，避免「通话已结束」这类状态永远挂在界面上。
    private func flash(_ text: String) {
        notice = text
        noticeClearTask?.cancel()
        noticeClearTask = Task { [weak self, text] in
            try? await Task.sleep(nanoseconds: 8_000_000_000)
            guard let self, !Task.isCancelled, self.notice == text else { return }
            self.notice = ""
        }
    }

    func answer() async { await performAnswer(fromSystem: false) }

    /// - fromSystem=true 表示接听是系统来电界面点的，不用再回头通知系统。
    private func performAnswer(fromSystem: Bool) async {
        guard !operationPending, let current = call, current.incoming, incoming, !answered,
              current.state == .early, let credentials else { return }
        if !fromSystem { CallKitManager.shared.requestSystemAnswer() }
        operationPending = true
        defer { operationPending = false }
        guard await microphoneAllowed() else { flash("未获麦克风权限"); hangup(); return }
        let ice = await freshIceForCall() ?? credentials.ice
        guard call === current, current.state == .early else { return }
        do {
            let media = try CallMedia(ice: ice)
            self.media = media
            let sdp = try await media.answer(offer: current.remoteOffer)
            guard call === current, current.state == .early else { media.close(); return }
            current.accept(sdp: sdp)
            callConnected()
        } catch {
            flash("接听失败，请重试")
            CallDebug.log("answer failed \(error)")
            hangup()
        }
    }
    func hangup() {
        CallDebug.log("hangup call=\(call != nil) incoming=\(incoming) answered=\(answered) push=\(pushIncoming != nil)")
        guard let call else {
            if pushIncoming != nil {
                pushIncoming = nil; pushAnswered = false
                pushTimeout?.cancel(); pushTimeout = nil
                pushAnswerWait?.cancel(); pushAnswerWait = nil
                pushWaiting = false; incoming = false; callText = ""
                CallKitManager.shared.reportEnded()
            } else if hasCall {
                // 还在收集候选、INVITE 还没发出：直接收掉。
                media?.close(); media = nil
                hasCall = false; callText = ""; remoteNumber = ""; pendingDial = nil
                CallKitManager.shared.reportEnded()
            }
            return
        }
        callText = "正在结束"
        call.hangup()
    }
    func toggleMute() { applyMuted(!muted) }
    private func syncAudioRoute() {
        let onSpeaker = AVAudioSession.sharedInstance().currentRoute.outputs.contains { $0.portType == .builtInSpeaker }
        if hasCall && !answered && wantSpeaker && !onSpeaker {
            // 还在拨号、音频会话可能还没被系统激活：按钮先显示「已开」，激活 / 接通时再真正切过去。
            speaker = true
            return
        }
        speaker = onSpeaker
    }
    /// 系统激活通话音频后（CallKit didActivate 会把输出复位成听筒）按用户的选择重新设一次外放。
    func reapplySpeakerChoice() {
        guard hasCall, wantSpeaker else { syncAudioRoute(); return }
        selectOutput(speaker: true)
    }
    /// 听筒 / 扬声器切换（经 RTCAudioSession 加锁，避免和 WebRTC 抢音频会话）。
    private func selectOutput(speaker useSpeaker: Bool) {
        let rtc = RTCAudioSession.sharedInstance()
        rtc.lockForConfiguration()
        defer { rtc.unlockForConfiguration() }
        do {
            try rtc.setCategory(.playAndRecord, mode: .voiceChat, options: [.allowBluetoothHFP])
            if useSpeaker {
                try rtc.overrideOutputAudioPort(.speaker)
            } else {
                try rtc.overrideOutputAudioPort(.none)
                if let mic = AVAudioSession.sharedInstance().availableInputs?.first(where: { $0.portType == .builtInMic }) {
                    try rtc.setPreferredInput(mic)
                }
            }
            syncAudioRoute()
        } catch {
            // 拨号还没接通时系统可能还没激活音频，切换失败很正常：记住选择，激活 / 接通时再设。
            if answered { flash("音频输出切换失败，请重试") }
        }
    }
    func toggleSpeaker() {
        wantSpeaker = !speaker
        speaker = wantSpeaker
        selectOutput(speaker: wantSpeaker)
    }
    func useBluetooth() {
        guard hasCall, let device = AVAudioSession.sharedInstance().availableInputs?.first(where: {
            $0.portType == .bluetoothHFP
        }) else {
            notice = "请先连接支持通话的蓝牙耳机"; return
        }
        let rtc = RTCAudioSession.sharedInstance()
        rtc.lockForConfiguration()
        try? rtc.overrideOutputAudioPort(.none)
        try? rtc.setPreferredInput(device)
        rtc.unlockForConfiguration()
        syncAudioRoute()
    }
    func dtmf(_ digit: String) {
        guard answered, let media, !digit.isEmpty else { return }
        media.sendDtmf(digit)
    }
    /// 删除本机通话历史：按 id 精确删；合并行再按号码后 10 位 + 时间接近兜底。
    func removeHistory(id: String, number: String, date: Date?, device: Int?) {
        let digits = String(number.filter(\.isNumber).suffix(10))
        history.removeAll { item in
            if item.id.uuidString == id { return true }
            guard let date, abs(item.started.timeIntervalSince(date)) < 120 else { return false }
            guard String(item.number.filter(\.isNumber).suffix(10)) == digits else { return false }
            if let device, let itemDevice = item.device, itemDevice != device { return false }
            return true
        }
        persistHistory()
    }
    /// 切到某个账号：通话记录文件按账号分开，换账号先清内存再从对应的文件加载。
    /// 没登录时（空账号）不加载任何历史，避免上一个账号的号码留在本机。
    func useAccount(_ account: String) {
        let clean = account.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard clean != historyAccount else { return }
        // 冷启动时内存里没有上一个账号：用存下的邮箱判断，A 过期后重启再登 B 也要清共享录音。
        let last = UserDefaults.standard.string(forKey: "voiceLastAccount") ?? ""
        let previous = historyAccount.isEmpty ? last : historyAccount
        if !previous.isEmpty, !clean.isEmpty, previous != clean { wipeSharedRecordings() }
        historyAccount = clean
        UserDefaults.standard.set(clean, forKey: "voiceLastAccount")
        history = []
        guard !clean.isEmpty, let data = try? Data(contentsOf: historyURL),
              let rows = try? JSONDecoder().decode([VoiceHistory].self, from: data) else { return }
        history = rows
    }

    private func persistHistory() {
        guard !historyAccount.isEmpty else { return }
        do {
            try FileManager.default.createDirectory(at: historyURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            try JSONEncoder().encode(history).write(to: historyURL, options: [.atomic, .completeFileProtection])
        } catch { notice = "通话记录保存失败" }
    }
}

struct CallsView: View {
    @EnvironmentObject var store: Store
    @EnvironmentObject var voice: VoiceEngine
    @ObservedObject private var lang = LanguageManager.shared
    @State private var scope = 0                 // 0 = 所有通话，1 = 未接来电
    @State private var selected: CallLogRow?
    @State private var dialError: String?
    // 左滑删除一条通话记录时先弹确认。
    @State private var deleteRow: CallLogRow?

    struct CallLogRow: Identifiable, Hashable {
        let id: String
        // 服务端记录编号；本机历史行没有（nil）。删除时两者都要处理。
        let serverID: String?
        let number: String
        let incoming: Bool
        let missed: Bool
        let detail: String
        let date: Date?
        let device: Int?
    }
    private func shownNumber(_ raw: String, device: Int?) -> String {
        let mcc = device.flatMap { id in store.devices.first(where: { $0.id == id })?.mcc } ?? voice.simMCC
        return DialPlan.display(raw, mcc: mcc)
    }
    private var callLog: [CallLogRow] {
        let filter = store.activeDevice
        let local = voice.history.filter { filter == nil || ($0.device ?? 1) == filter }.map {
            CallLogRow(id: $0.id.uuidString, serverID: nil, number: shownNumber($0.number, device: $0.device), incoming: $0.incoming,
                       missed: $0.result == "未接来电",
                       detail: "\(L($0.result)) · \($0.duration)\(L("秒"))", date: $0.started, device: $0.device)
        }
        var rows = local
        var available = Set(local.indices)
        // 只吸收顶部筛选所选网关的通话事件（store.calls(device:) 已按设备过滤）。
        for call in store.calls(device: store.activeDevice) {
            guard let callDate = call.date else {
                // 网关事件没有可解析的时间时不再判重（与旧行为一致），照常显示。
                rows.append(CallLogRow(id: call.id, serverID: call.id, number: shownNumber(call.number, device: call.device_id),
                                       incoming: call.direction == "incoming",
                                       missed: call.state == "missed", detail: call.listText, date: call.date,
                                       device: call.device_id))
                continue
            }
            // 判重也用「显示后的号码」：本地行已是 display 形式，服务端原始串要先做同一套归一化，
            // 否则 "0019295550105" 和 "+19295550105" 会被当成两通不同的电话（列表里一条来电变两条）。
            let shown = shownNumber(call.number, device: call.device_id)
            let tail = shown.filter(\.isNumber).suffix(10)
            let callIncoming = call.direction == "incoming"
            let callMissed = call.state == "missed"
            // 候选：仍未被吸收、号码后 10 位相同、时间差 < 120 秒、且方向与结果都一致的本机行。
            let candidates = available.filter { index in
                let row = local[index]
                guard let rowDate = row.date else { return false }
                return row.number.filter(\.isNumber).suffix(10) == tail
                    && abs(rowDate.timeIntervalSince(callDate)) < 120
                    && row.incoming == callIncoming && row.missed == callMissed
            }
            // 多条候选时取时间最接近的那条（一对一，吸收后移除）。
            if let best = candidates.min(by: {
                abs((local[$0].date ?? callDate).timeIntervalSince(callDate))
                    < abs((local[$1].date ?? callDate).timeIntervalSince(callDate))
            }) {
                available.remove(best)
                if let device = call.device_id, local[best].device == nil {
                    let row = local[best]
                    rows[best] = CallLogRow(id: row.id, serverID: call.id, number: row.number, incoming: row.incoming,
                                            missed: row.missed, detail: row.detail, date: row.date, device: device)
                }
                continue
            }
            rows.append(CallLogRow(id: call.id, serverID: call.id, number: shown, incoming: callIncoming,
                                   missed: callMissed, detail: call.listText, date: call.date,
                                   device: call.device_id))
        }
        return rows.sorted { ($0.date ?? .distantPast) > ($1.date ?? .distantPast) }
    }
    private var shown: [CallLogRow] { scope == 0 ? callLog : callLog.filter { $0.missed } }
    var body: some View {
        NavigationStack {
            List {
                Picker(lang.t("范围"), selection: $scope) {
                    Text(lang.t("所有通话")).tag(0)
                    Text(lang.t("未接来电")).tag(1)
                }.pickerStyle(.segmented).listRowBackground(Color(.systemBackground))
                if shown.isEmpty {
                    EmptyState(icon: scope == 0 ? "phone" : "phone.arrow.down.left",
                               title: scope == 0 ? lang.t("尚无通话记录") : lang.t("没有未接来电"),
                               detail: scope == 0 ? lang.t("打出和接到的电话会显示在这里。") : "")
                }
                ForEach(shown) { row in
                    HStack(spacing: 12) {
                        Button { redial(row) } label: { line(row) }
                            .buttonStyle(.plain)
                        Button { selected = row } label: {
                            Image(systemName: "info.circle").foregroundStyle(Color("AccentColor"))
                        }.buttonStyle(.plain)
                    }
                    .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                        Button(role: .destructive) { deleteRow = row } label: {
                            Label(lang.t("删除"), systemImage: "trash")
                        }
                    }
                }
            }
            .scrollContentBackground(.hidden).background(Color(.systemBackground))
            .navigationTitle(lang.t("通话"))
            .refreshable { await store.refresh() }
            .settingsToolbar()
            .toolbar {
                ToolbarItem(placement: .principal) {
                    if !store.devices.isEmpty { DeviceFilterPicker(selection: $store.activeDevice) }
                }
            }
            .sheet(item: $selected) { row in
                CallDetailView(row: row).environmentObject(store).environmentObject(voice)
            }
            .alert(lang.t("删除这条通话记录？"), isPresented: Binding(
                get: { deleteRow != nil },
                set: { if !$0 { deleteRow = nil } }
            )) {
                Button(lang.t("取消"), role: .cancel) { deleteRow = nil }
                Button(lang.t("删除"), role: .destructive) {
                    guard let row = deleteRow else { return }
                    Task {
                        if let error = await store.deleteCall(serverID: row.serverID) {
                            dialError = error
                        } else {
                            voice.removeHistory(id: row.id, number: row.number,
                                                date: row.date, device: row.device)
                        }
                        deleteRow = nil
                    }
                }
            } message: {
                Text(lang.t("删除后无法恢复。"))
            }
            .alert(lang.t("无法拨号"), isPresented: Binding(get: { dialError != nil }, set: { if !$0 { dialError = nil } })) {
                Button(lang.t("关闭", "close"), role: .cancel) { dialError = nil }
            } message: {
                Text(lang.t(dialError ?? ""))
            }
        }
    }
    @ViewBuilder private func line(_ row: CallLogRow) -> some View {
        HStack(spacing: 12) {
            Image(systemName: row.incoming ? "phone.arrow.down.left" : "phone.arrow.up.right")
                .foregroundStyle(row.missed ? Color.red : Color.primary).frame(width: 22)
            VStack(alignment: .leading, spacing: 3) {
                Text(store.contactName(for: row.number) ?? row.number)
                    .font(.headline).foregroundStyle(row.missed ? Color.red : Color.primary)
                Text(row.detail).font(.caption).foregroundStyle(.secondary)
            }
            Spacer(minLength: 8)
            VStack(alignment: .trailing, spacing: 2) {
                Text(listStamp(row.date)).font(.caption).foregroundStyle(.secondary)
                SimBadge(device: row.device)
            }
        }
        .contentShape(Rectangle())
    }
    private func redial(_ row: CallLogRow) {
        guard voice.registered, !voice.hasCall, !voice.operationPending else { selected = row; return }
        voice.digits = DialPlan.stripDevicePrefix(row.number)
        Task {
            voice.notice = ""
            await voice.dial()
            if !voice.hasCall, !voice.notice.isEmpty { dialError = voice.notice }
        }
    }
}

struct CallDetailView: View {
    @EnvironmentObject var store: Store
    @EnvironmentObject var voice: VoiceEngine
    @ObservedObject private var lang = LanguageManager.shared
    @Environment(\.dismiss) private var dismiss
    let row: CallsView.CallLogRow
    @State private var compose = false
    private var display: String { store.contactName(for: row.number) ?? row.number }
    private var initial: String { String(display.prefix(1)) }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    HStack(spacing: 12) {
                        ZStack { Circle().fill(Color(.systemGray5)); Text(initial).font(.title2.bold()).foregroundStyle(Color("AccentColor")) }
                            .frame(width: 56, height: 56)
                        VStack(alignment: .leading, spacing: 3) {
                            Text(display).font(.headline).foregroundStyle(Color.primary)
                            if display != row.number {
                                Text(row.number).font(.footnote).foregroundStyle(.secondary)
                            }
                        }
                    }.padding(.vertical, 4)
                }
                Section {
                    HStack { Text(lang.t("状态")); Spacer(); Text(row.detail).foregroundStyle(.secondary) }
                    if let date = row.date {
                        HStack { Text(lang.t("时间")); Spacer(); Text(date.formatted(date: .abbreviated, time: .shortened)).foregroundStyle(.secondary) }
                    }
                }
                Section {
                    Button { dial() } label: { Label(lang.t("回拨"), systemImage: "phone.fill") }
                        .disabled(!voice.registered || voice.hasCall || voice.operationPending)
                    Button { store.draftNumber = row.number; store.draftChanged(); compose = true } label: { Label(lang.t("发送短信"), systemImage: "message.fill") }
                        .disabled(!store.connected || !store.smsEnabled)
                }
                if !voice.registered {
                    Section {
                        Text(lang.t("通话还没连接：请到「拨号」页点「启用通话」。")).font(.footnote).foregroundStyle(.secondary)
                    }
                }
            }
            .scrollContentBackground(.hidden).background(Color(.systemBackground))
            .navigationTitle(lang.t("通话详情"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button(lang.t("关闭", "close")) { dismiss() } } }
            .navigationDestination(isPresented: $compose) {
                ComposeView().padding().navigationTitle(lang.t("发送短信")).environmentObject(store)
            }
        }
    }
    private func dial() {
        voice.digits = DialPlan.stripDevicePrefix(row.number)
        dismiss()
        Task { await voice.dial() }
    }
}

struct KeypadView: View {
    @EnvironmentObject var voice: VoiceEngine
    @Environment(\.horizontalSizeClass) private var hSize
    // 拨号页要能选「用哪台网关打出」。选择写回 store.selectedDevice，
    // 根视图的 1 秒循环会把它的 dialPrefix/dialEndpoint 同步给通话模块（与设置里选的是同一个）。
    @EnvironmentObject var store: Store
    @ObservedObject private var lang = LanguageManager.shared
    /// 只列有语音能力的网关：纯短信网关选进来也拨不出去（dialEndpoint 会是 nil）。
    private var voiceGateways: [DeviceInfo] { store.devices.filter { ($0.capabilities ?? []).contains("voice") } }
    /// 这次**实际**会用哪台拨出去：选中项有语音能力就用它，
    /// 否则退回第一台可语音网关。**显示必须与实际一致** —— 否则会出现「标题写着 SIM1、实际却走别的」。
    private var dialGateway: DeviceInfo? {
        // 和根视图每秒同步的、通话记录回拨用的是同一个来源（store.voiceDeviceInfo），三处不会走不同的卡。
        store.voiceDeviceInfo
    }
    /// 按钮上显示的当前拨出网关名（= `dialGateway` 的名字，已与实际拨出一致）。
    private var currentDialGatewayName: String { dialGateway?.name ?? "" }
    private let pad: [(String, String)] = [
        ("1", ""), ("2", "ABC"), ("3", "DEF"),
        ("4", "GHI"), ("5", "JKL"), ("6", "MNO"),
        ("7", "PQRS"), ("8", "TUV"), ("9", "WXYZ"),
        ("*", ""), ("0", "+"), ("#", "")
    ]
    private var canDial: Bool { voice.registered && !voice.hasCall && !voice.operationPending && !voice.digits.isEmpty }
    var body: some View {
        NavigationStack {
            GeometryReader { proxy in
                let m = AdaptiveMetrics(size: proxy.size, horizontalSizeClass: hSize)
                // 键位尺寸全部从容器算出来：
                //   · 宽度：原生是 3×89pt + 2×23pt，小屏按比例缩，大屏不放大超过 89（再大就像玩具）；
                //   · 高度：先扣掉号码行/拨号键/底部留白，再按「4 行数字 + 1 行拨号键」分配；
                //     横屏或键盘顶起时自动缩到 48~56；仍然放不下就整页允许滚动，绝不硬塞到屏幕外。
                let gap = m.clamped(proxy.size.width * 0.055, 12, 23)
                let sideByWidth = (min(proxy.size.width - m.pageInset * 2, 3 * 89 + 2 * gap) - 2 * gap) / 3
                let reserved: CGFloat = m.clamped(proxy.size.height * 0.14, 96, 140)
                let sideByHeight = (proxy.size.height - reserved - 3 * gap * 0.82) / 5
                let side = m.clamped(min(sideByWidth, sideByHeight), 48, 89)
                let rowGap = max(10, side * 0.21)
                let topPad: CGFloat = m.isShort ? 8 : 24
                let needsScroll = m.isVeryShort
                    || (5 * side + 3 * rowGap + 25) > proxy.size.height - 24
                Group {
                    if needsScroll {
                        ScrollView(.vertical, showsIndicators: false) {
                            padLayout(side: side, gap: gap, rowGap: rowGap, topPad: topPad,
                                      minHeight: proxy.size.height - 16, metrics: m)
                        }
                    } else {
                        padLayout(side: side, gap: gap, rowGap: rowGap, topPad: topPad,
                                  minHeight: proxy.size.height, metrics: m)
                    }
                }
                // 宽屏（Pro Max 竖屏 / 横屏）上把整块键盘夹在中间，避免三个键摊到屏幕两端。
                .frame(maxWidth: min(proxy.size.width, 3 * 89 + 2 * 23 + m.pageInset * 2))
                .frame(maxWidth: .infinity)
            }
            .background(Color(.systemBackground))
            // 苹果原生拨号页没有任何标题文字；
            // 保留一个 inline 薄导航栏只为放左上角设置齿轮，标题留空。
            .navigationTitle("")
            .navigationBarTitleDisplayMode(.inline)
            .settingsToolbar()
            .toolbar {
                ToolbarItem(placement: .principal) {
                    if !voiceGateways.isEmpty {
                        Menu {
                            ForEach(voiceGateways) { d in
                                // 选中即**立刻**把拨号参数推给通话模块，不等根视图的 1 秒轮询（P2 竞态）。
                                // 这里选的也是全局那一个（其它页面立刻跟着变）。
                                Button { store.activeDevice = d.id; voice.applyDialGateway(device: d) } label: {
                                    if d.id == store.activeDevice { Label(d.name, systemImage: "checkmark") } else { Text(d.name) }
                                }
                            }
                        } label: {
                            DeviceChipLabel(icon: "phone.arrow.up.right", title: currentDialGatewayName,
                                            problem: deviceStatusProblem(store, selection: dialGateway?.id, voice: true))
                        }
                    }
                }
            }
        }
    }

    /// 拨号盘本体。尺寸全部由外面的 GeometryReader 传进来，这里只做排布。
    @ViewBuilder private func padLayout(side: CGFloat, gap: CGFloat, rowGap: CGFloat,
                                       topPad: CGFloat, minHeight: CGFloat,
                                       metrics: AdaptiveMetrics) -> some View {
        VStack(spacing: 0) {
            // 通话网关状态与重连按钮都在设置页。
            Spacer(minLength: 0)
            // 号码显示：苹果在没输入时什么都不显示，所以不留占位文字。
            Text(voice.digits)
                .font(.system(size: metrics.clamped(metrics.width * 0.10, 30, 40), weight: .regular))
                .foregroundStyle(Color.primary)
                .lineLimit(1).minimumScaleFactor(0.35)
                .frame(height: metrics.clamped(metrics.height * 0.06, 40, 56))
                .padding(.horizontal, 24)
            LazyVGrid(columns: Array(repeating: GridItem(.fixed(side), spacing: gap), count: 3), spacing: rowGap) {
                ForEach(pad, id: \.0) { key in keypadButton(key.0, key.1, side: side) }
            }.padding(.top, topPad)
            ZStack {
                // 拨号键：原生是满色圆、**没输号码时依然满色**（只是点了没反应），
                // 所以这里不用 `.disabled()`——那会把按键压成淡色。改成点进 action 里自己 guard。
                Button {
                    guard canDial else { return }
                    // 拨之前再确认一次参数，且用的是「实际会拨出的那台」（= 按钮显示的那台）。
                    voice.applyDialGateway(device: dialGateway)
                    Task { await voice.dial() }
                } label: {
                    Image(systemName: "phone.fill")
                        .font(.system(size: metrics.clamped(side * 0.36, 22, 32)))
                        .foregroundStyle(.white)
                        .frame(width: side, height: side)
                        .background(Color("AccentColor"), in: Circle())
                }.buttonStyle(.plain)
                HStack {
                    Spacer()
                    Button { if !voice.digits.isEmpty { voice.digits.removeLast() } } label: {
                        Image(systemName: "delete.left")
                            .font(.system(size: metrics.clamped(side * 0.27, 18, 24)))
                            .foregroundStyle(Color.primary)
                    }.buttonStyle(.plain).opacity(voice.digits.isEmpty ? 0 : 1)
                        .padding(.trailing, max(18, side * 0.38))
                }
            }.padding(.top, max(16, topPad))
            if !voice.notice.isEmpty {
                Text(lang.t(voice.notice)).font(.footnote).foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 24).padding(.top, 10)
            }
            Spacer(minLength: 0).frame(maxHeight: 72)
        }
        .frame(maxWidth: .infinity, minHeight: minHeight)
    }

    @ViewBuilder private func keypadButton(_ digit: String, _ letters: String, side: CGFloat) -> some View {
        VStack(spacing: 0) {
            Text(digit)
                .font(.system(size: min(40, max(24, side * 0.45)), weight: .regular))
                .foregroundStyle(Color.primary)
            // 字母在 89pt 圆里是 12pt；小屏跟着缩，最小 8pt。
            Text(letters)
                .font(.system(size: min(12, max(8, side * 0.135)), weight: .semibold))
                .tracking(2)
                .foregroundStyle(Color.primary)
                .frame(height: min(14, max(10, side * 0.16)))
        }
        .frame(width: side, height: side)
        // 原生圆键内部是**纯白 #FFFFFF**（不是灰底！），
        // 只有一圈约 2px 的浅灰描边（≈#AFAFAF），而且**没有任何阴影**。
        .background(
            Circle().fill(Color(.systemBackground))
                .overlay(Circle().strokeBorder(Color(.systemGray2), lineWidth: 1))
        )
        .contentShape(Circle())
        .onTapGesture { voice.digits.append(digit) }
        // 长按 0 输入「+」：走网关必须带 +国家码
        .onLongPressGesture(minimumDuration: 0.4) { if digit == "0" { voice.digits.append("+") } }
    }
}

struct ActiveCallView: View {
    @EnvironmentObject var voice: VoiceEngine
    @Environment(\.horizontalSizeClass) private var hSize
    @ObservedObject private var lang = LanguageManager.shared
    /// 键盘是否展开（原生默认收起）。
    @State private var showKeypad = false
    /// 通话中按过的数字（显示在键盘上方；挂断/收起键盘时清空）。
    @State private var enteredDigits = ""
    private let keys = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "*", "0", "#"]

    /// 通讯录里的备注名（没有就 nil）。用单例读，不给 present 出来的页面添新的 environmentObject 依赖。
    private var contactName: String? { Store.shared.contactName(for: voice.remoteNumber) }

    /// 圆底图标 + 下方小字（原生那一排的样式）。圆底是品牌浅蓝的低透明度玻璃感，不是苹果的系统灰。
    /// 圆的大小由外面按可用宽高算出来（小屏 52、Pro Max 可到 74）。
    /// `active` = 正在生效的开关（录音中、外放中）：图标与文字变成红/亮色，一眼能看出状态。
    @ViewBuilder private func control(_ title: String, _ symbol: String, size: CGFloat,
                                      active: Bool = false, selected: Bool = false,
                                      _ action: @escaping () -> Void) -> some View {
        // selected：和系统电话一样，打开的开关（扬声器、静音）整个圆变成实心白、图标变深色。
        Button(action: action) {
            VStack(spacing: 7) {
                Image(systemName: symbol).font(.system(size: size * 0.33, weight: .medium))
                    .foregroundStyle(active ? Color.red : (selected ? Color.black.opacity(0.85) : Color("BrandWash")))
                    .frame(width: size, height: size)
                    .background(Circle().fill(active ? Color.red.opacity(0.22)
                                              : (selected ? Color.white : Color("BrandWash").opacity(0.20))))
                Text(title).font(.caption2)
                    .foregroundStyle(active ? Color.red : Color("BrandWash").opacity(0.88))
                    .lineLimit(2).multilineTextAlignment(.center).minimumScaleFactor(0.8)
            }
        }.buttonStyle(.plain)
    }
    /// 实心大圆键：挂断（红）、接听（品牌蓝）—— 原生就是实心圆。
    @ViewBuilder private func solidControl(_ title: String, _ symbol: String, _ fill: Color,
                                           size: CGFloat, _ action: @escaping () -> Void) -> some View {
        Button(action: action) {
            VStack(spacing: 7) {
                Image(systemName: symbol).font(.system(size: size * 0.40, weight: .medium))
                    .foregroundStyle(Color("BrandWash"))
                    .frame(width: size, height: size)
                    .background(Circle().fill(fill))
                Text(title).font(.caption2).foregroundStyle(Color("BrandWash").opacity(0.88))
                    .lineLimit(2).multilineTextAlignment(.center).minimumScaleFactor(0.8)
            }
        }.buttonStyle(.plain)
    }
    @ViewBuilder private func keypad(size: CGFloat) -> some View {
        VStack(spacing: 10) {
            Text(enteredDigits.isEmpty ? " " : enteredDigits)
                .font(.system(size: 24, weight: .semibold, design: .monospaced))
                .foregroundStyle(Color("BrandWash"))
                .lineLimit(1).minimumScaleFactor(0.6)
                .padding(.horizontal, 16)
                .frame(height: 30)
            LazyVGrid(columns: Array(repeating: GridItem(.flexible()), count: 3), spacing: 12) {
                ForEach(keys, id: \.self) { key in
                    Button {
                        voice.dtmf(key)
                        if enteredDigits.count < 40 { enteredDigits.append(key) }
                    } label: {
                        Text(key).font(.system(size: size * 0.41, weight: .regular))
                            .foregroundStyle(Color("BrandWash"))
                            .frame(width: size, height: size)
                            .background(Circle().fill(Color("BrandWash").opacity(0.16)))
                    }.buttonStyle(.plain)
                }
            }.padding(.horizontal, 16)
        }
    }
    var body: some View {
        ZStack {
            Color("BrandInk").ignoresSafeArea()
            LinearGradient(colors: [Color("AccentColor").opacity(0.55), Color.clear],
                           startPoint: .top, endPoint: .bottom).ignoresSafeArea()
            GeometryReader { proxy in
                let m = AdaptiveMetrics(size: proxy.size, horizontalSizeClass: hSize)
                // 通话界面在横屏/小屏/大字号下不再硬塞：
                //  · 名字字号按宽度算（26~38），长名字自动缩小；
                //  · 控制键圆直径按「3 列放得下 + 垂直站得下」取小值（52~74）；
                //  · 整个内容放进 ScrollView，键盘展开或高度不够时可以上下滚，挂断键永远够得着。
                let controlSize = m.clamped(
                    min((proxy.size.width - 48 - 36) / 3, (proxy.size.height - 230) / 4),
                    52, 74)
                let keypadSize = m.clamped((proxy.size.width - 48 - 24) / 3, 44, 68)
                let nameSize = m.clamped(proxy.size.width * 0.085, 26, 38)
                ScrollView(.vertical, showsIndicators: false) {
                    VStack(spacing: 0) {
                        Spacer(minLength: m.isShort ? 8 : 18)
                        VStack(spacing: 6) {
                            if voice.answered, let start = voice.callStartedAt {
                                TimelineView(.periodic(from: .now, by: 1)) { context in
                                    let secs = max(0, Int(context.date.timeIntervalSince(start)))
                                    Text(secs >= 3600
                                         ? String(format: "%d:%02d:%02d", secs / 3600, secs % 3600 / 60, secs % 60)
                                         : String(format: "%02d:%02d", secs / 60, secs % 60))
                                        .font(.subheadline).monospacedDigit()
                                        .foregroundStyle(Color("BrandWash").opacity(0.80))
                                }
                            } else {
                                Text(lang.t(voice.callText)).font(.subheadline)
                                    .foregroundStyle(Color("BrandWash").opacity(0.80))
                            }
                            Text(contactName ?? voice.remoteNumber)
                                .font(.system(size: nameSize, weight: .semibold))
                                .foregroundStyle(Color("BrandWash"))
                                .lineLimit(1).minimumScaleFactor(0.5).padding(.horizontal, 22)
                            // 有备注名时，把号码作为第二行小字（原生就是「名字在上、号码在下」）。
                            if contactName != nil {
                                Text(voice.remoteNumber)
                                    .font(.system(size: m.clamped(proxy.size.width * 0.050, 15, 21)))
                                    .foregroundStyle(Color("BrandWash").opacity(0.72))
                                    .lineLimit(1).minimumScaleFactor(0.6).padding(.horizontal, 22)
                            }
                        }
                        Spacer(minLength: 10)
                        if voice.answered && showKeypad { keypad(size: keypadSize) }
                        Spacer(minLength: 10)
                        if !voice.notice.isEmpty {
                            Text(lang.t(voice.notice)).font(.footnote)
                                .foregroundStyle(Color("BrandWash").opacity(0.80))
                                .multilineTextAlignment(.center).padding(.horizontal, 22).padding(.bottom, 10)
                        }
                        if voice.incoming && !voice.answered && !voice.pushWaiting {
                            // 来电还没接：原生就是两个键 —— 拒接（红）/ 接听（品牌蓝）。
                            HStack(spacing: m.clamped(proxy.size.width * 0.13, 28, 60)) {
                                solidControl(lang.t("拒接"), "phone.down.fill", .red, size: controlSize) {
                                    voice.hangup()
                                }
                                solidControl(lang.t("接听"), "phone.fill", Color("AccentColor"), size: controlSize) {
                                    Task { await voice.answer() }
                                }.disabled(voice.operationPending)
                            }.padding(.bottom, m.isShort ? 20 : 44)
                        } else {
                            // 已接通（以及正在拨出）：第一排 静音/扬声器/蓝牙，第二排 空位/挂断/键盘。
                            LazyVGrid(columns: Array(repeating: GridItem(.flexible()), count: 3), spacing: 18) {
                                // 文字固定不变，开没开看按钮是不是实心白（系统电话的做法）；文字跟着状态变反而看不懂。
                                control(lang.t("静音"), "mic.slash.fill", size: controlSize,
                                        selected: voice.muted) { voice.toggleMute() }
                                control(lang.t("扬声器"), "speaker.wave.3.fill", size: controlSize,
                                        selected: voice.speaker) { voice.toggleSpeaker() }
                                control(lang.t("蓝牙"), "headphones", size: controlSize) { voice.useBluetooth() }
                                // 本机录音随 Linphone 一起去掉了（WebRTC 没有现成的录音接口）；
                                // 通话录音由服务器按「录音」设置完成。这里留空位，保持挂断键在中间。
                                Color.clear.frame(height: 1)
                                solidControl(lang.t("挂断"), "phone.down.fill", .red, size: controlSize) { voice.hangup() }
                                control(lang.t(showKeypad ? "隐藏键盘" : "键盘"), "circle.grid.3x3.fill", size: controlSize) {
                                    showKeypad.toggle()
                                    if !showKeypad { enteredDigits = "" }
                                }
                            }
                            .padding(.horizontal, m.pageInset).padding(.bottom, m.isShort ? 16 : 34)
                        }
                    }
                    .frame(maxWidth: min(proxy.size.width, 480))
                    .frame(maxWidth: .infinity)
                    .frame(minHeight: proxy.size.height, alignment: .bottom)
                }
            }
        }
        .environment(\.colorScheme, .light)
        .interactiveDismissDisabled()
    }
}

private let localRecordFolder = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
    .appendingPathComponent("Recordings/local", isDirectory: true)
private let serverRecordFolder = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
    .appendingPathComponent("Recordings/server", isDirectory: true)

private struct VoiceRow: Identifiable, Hashable {
    let id: String
    let isLocal: Bool
    let number: String
    let kind: String
    let date: Date
    let duration: Double
    let transcript: String?
    let status: String?
    let url: URL?          // 已经落在沙盒里的音频文件；nil = 还没下载到本机
    /// 这段服务器录音属于哪台网关（本机录音没有这个概念，恒为 nil）。
    let device_id: Int?
}


// Codable：拉取成功后要把这些行落盘，
// 冷启动/离线时先读回来展示，否则 App 重启后列表为空、缓存过的 WAV 也没有行可选。
private struct ServerRecording: Codable, Identifiable, Equatable {
    let transcript_status: String?
    let transcript: String?
    let id: String
    let number: String
    let direction: String
    let kind: String
    let created_at: Double
    let duration: Double
    /// 这段录音是哪台网关的通话；老服务端/老缓存没有这个键时为 nil，一律当设备 1。
    let device_id: Int?
}
private struct RecordingDeleteReply: Decodable { let ok: Bool }

private enum RecordAction: Identifiable {
    case translate(id: String, text: String)
    case summarize(id: String, text: String)
    var id: String {
        switch self {
        case .translate(let id, _): return "translate-" + id
        case .summarize(let id, _): return "summarize-" + id
        }
    }
}

private struct OnDeviceNotice: View {
    let title: String
    let detail: String
    var body: some View {
        NavigationStack {
            VStack(spacing: 12) {
                Image(systemName: "exclamationmark.triangle").font(.largeTitle).foregroundStyle(.secondary)
                Text(title).font(.headline)
                Text(detail).font(.footnote).foregroundStyle(.secondary).multilineTextAlignment(.center)
            }.padding()
        }
    }
}

private struct TranslationSheet: View {
    let text: String
    let onResult: (String) -> Void
    var body: some View {
        if #available(iOS 18.0, *) {
            OnDeviceTranslation(text: text, onResult: onResult)
        } else {
            OnDeviceNotice(title: L("端上翻译需要 iOS 18"), detail: L("请升级系统后再使用；翻译在本机完成，录音不会上传。"))
        }
    }
}

@available(iOS 18.0, *)
private struct OnDeviceTranslation: View {
    let text: String
    let onResult: (String) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var configuration: TranslationSession.Configuration?
    @State private var output = ""
    @State private var status = "正在准备翻译…"
    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    Text(L("原文")).font(.caption).foregroundStyle(.secondary)
                    Text(text).textSelection(.enabled)
                    Divider()
                    Text(L("简体中文")).font(.caption).foregroundStyle(.secondary)
                    Text(output.isEmpty ? L(status) : output).textSelection(.enabled)
                }.padding().frame(maxWidth: .infinity, alignment: .leading)
            }
            .navigationTitle(L("端上翻译"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button(L("关闭", "close")) { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button(L("使用译文")) { if !output.isEmpty { onResult(output) }; dismiss() }.disabled(output.isEmpty)
                }
            }
        }
        .task {
            configuration = TranslationSession.Configuration(source: nil, target: Locale.Language(identifier: "zh-Hans"))
        }
        .translationTask(configuration) { session in
            do {
                output = try await session.translate(text).targetText
                status = "翻译完成"
            } catch {
                status = "翻译未完成。请在 设置 > 通用 > 语言与地区 下载简体中文语言包后重试。"
            }
        }
    }
}

private struct SummarySheet: View {
    let text: String
    let onResult: (String) -> Void
    var body: some View {
        if #available(iOS 26.0, *) {
            OnDeviceSummary(text: text, onResult: onResult)
        } else {
            OnDeviceNotice(title: L("端上摘要需要 iOS 26"), detail: L("该功能使用设备端模型，当前系统版本不支持。"))
        }
    }
}

@available(iOS 26.0, *)
private struct OnDeviceSummary: View {
    let text: String
    let onResult: (String) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var output = ""
    @State private var status = "正在生成摘要…"
    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    Text(output.isEmpty ? L(status) : output).textSelection(.enabled)
                }.padding().frame(maxWidth: .infinity, alignment: .leading)
            }
            .navigationTitle(L("端上摘要", "summarizeTitle"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button(L("关闭", "close")) { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button(L("保存摘要")) { if !output.isEmpty { onResult(output) }; dismiss() }.disabled(output.isEmpty)
                }
            }
        }
        .task { await generate() }
    }
    private func generate() async {
        switch SystemLanguageModel.default.availability {
        case .available:
            do {
                let session = LanguageModelSession()
                let prompt = L("请用简体中文把下面这段电话转写总结成两三句话，只保留关键信息：\n\n") + text
                output = try await session.respond(to: prompt).content
                status = "摘要完成"
            } catch { status = "摘要生成失败，请稍后重试。" }
        case .unavailable:
            status = "本机端上模型当前不可用（可能未开启 Apple Intelligence，或所在地区暂不支持）。"
        @unknown default:
            status = "本机端上模型当前不可用。"
        }
    }
}

struct VoicemailView: View {
    @EnvironmentObject var store: Store
    @EnvironmentObject var voice: VoiceEngine
    @ObservedObject private var lang = LanguageManager.shared
    @Environment(\.horizontalSizeClass) private var hSize
    /// 内屏两栏时右侧选中的那条录音。
    @State private var selectedRow: VoiceRow?
    /// 与短信页一致：按窗口宽度 45% 分配侧栏，夹在 300~440。
    @State private var containerWidth: CGFloat = 0
    private var sidebarIdealWidth: CGFloat {
        min(440, max(300, (containerWidth > 0 ? containerWidth : 700) * 0.45))
    }
    @State private var rows: [ServerRecording] = []
    @State private var localRows: [VoiceRow] = []
    @State private var notice = ""
    @State private var busy = false
    @State private var caching = false
    @State private var player: AVAudioPlayer?
    /// 正在播放的那条录音 id（详情页靠它决定按钮显示「播放」还是「停止」）。
    @State private var playingID: String?
    @State private var cached: [String: URL] = [:]
    @State private var pendingDelete: VoiceRow?
    @State private var translated: [String: String] = [:]
    @State private var summaries: [String: String] = [:]
    @State private var action: RecordAction?
    @State private var summaryCapable = false
    @State private var path: [VoiceRow] = []
    /// 播放进度 0…1，驱动详情页进度条；`scrubbing` 为真时暂停自动刷新，免得和手指拖动打架。
    @State private var progress: Double = 0
    @State private var scrubbing = false
    private var items: [VoiceRow] {
        let servers = rows.filter { store.activeDevice == nil || $0.device_id == nil || $0.device_id == store.activeDevice }.map {
            VoiceRow(id: $0.id, isLocal: false, number: $0.number, kind: $0.kind,
                     date: Date(timeIntervalSince1970: $0.created_at), duration: $0.duration,
                     transcript: $0.transcript, status: $0.transcript_status, url: cached[$0.id],
                     device_id: $0.device_id)
        }
        // 本机录音同上：已知设备号时跟随顶部筛选，unknown（匹配不到通话历史）仍然豁免。
        let locals = localRows.filter { store.activeDevice == nil || $0.device_id == nil || $0.device_id == store.activeDevice }
        return (servers + locals).sorted { $0.date > $1.date }
    }
    /// 详情页按 id 取「当前」这一行：下载完成 / 转写回来都会立刻反映，不会停在推入时的旧快照上。
    private func live(_ row: VoiceRow) -> VoiceRow { items.first { $0.id == row.id } ?? row }
    private var translationCapable: Bool { if #available(iOS 18.0, *) { return true } else { return false } }
    private static func summaryAvailable() -> Bool {
        if #available(iOS 26.0, *) { if case .available = SystemLanguageModel.default.availability { return true } }
        return false
    }

    var body: some View {
        Group {
            if hSize == .regular {
                NavigationSplitView {
                    voiceList(selection: $selectedRow)
                        .navigationTitle(lang.t("语音"))
                        .navigationSplitViewColumnWidth(min: 300, ideal: sidebarIdealWidth, max: 460)
                        .settingsToolbar()
                        .toolbar {
                            ToolbarItem(placement: .principal) {
                                if !store.devices.isEmpty { DeviceFilterPicker(selection: $store.activeDevice) }
                            }
                        }
                } detail: {
                    if let row = selectedRow {
                        detail(row)
                    } else {
                        VStack(spacing: 12) {
                            Image(systemName: "recordingtape").font(.system(size: 34, weight: .light))
                                .foregroundStyle(Color("AccentColor"))
                            Text(lang.t("选择一条语音", "select a voicemail")).font(.headline)
                            Text(lang.t("左侧点一条，会在这里显示录音与转写。", "Pick one on the left to see the recording and transcript here."))
                                .font(.footnote).foregroundStyle(.secondary).multilineTextAlignment(.center)
                        }.frame(maxWidth: .infinity, maxHeight: .infinity)
                    }
                }
                .onContainerWidthChange { containerWidth = $0 }
            } else {
                NavigationStack(path: $path) {
                    voiceList(selection: nil)
                        .navigationTitle(lang.t("语音"))
                        .settingsToolbar()
                        .toolbar {
                            ToolbarItem(placement: .principal) {
                                if !store.devices.isEmpty { DeviceFilterPicker(selection: $store.activeDevice) }
                            }
                        }
                        .navigationDestination(for: VoiceRow.self) { row in detail(row) }
                }
            }
        }
        .task {
            summaryCapable = Self.summaryAvailable()
            loadCachedServerRows()
            await loadLocal()          // 再把本机录音读出来，离线也能看到
            while !Task.isCancelled {
                await refresh(silent: true)
                do { try await Task.sleep(nanoseconds: 10_000_000_000) } catch { break }
            }
        }
        .onChange(of: voice.hasCall) { active in if active { finishPlayback() } }
        // 两栏时若选中的录音被删/被筛掉，右侧回到占位页。
        .onChange(of: items) { list in
            if let current = selectedRow, !list.contains(where: { $0.id == current.id }) { selectedRow = nil }
        }
    }
    /// 语音列表本体：compact 走 path 推入详情；regular 用 selection 交给右侧分栏。
    @ViewBuilder private func voiceList(selection: Binding<VoiceRow?>?) -> some View {
        Group {
            if let selection {
                List(selection: selection) {
                    voiceRows(selectable: true)
                }
            } else {
                List {
                    voiceRows(selectable: false)
                }
            }
        }
        .listStyle(.plain)
        .disabled(busy || voice.hasCall)
        .scrollContentBackground(.hidden).background(Color(.systemBackground))
        .refreshable { await refresh() }
    }
    @ViewBuilder private func voiceRows(selectable: Bool) -> some View {
        if !notice.isEmpty {
            Label(lang.t(notice), systemImage: "exclamationmark.circle")
                .font(.footnote).foregroundStyle(.secondary).listRowSeparator(.hidden)
        }
        if items.isEmpty {
            EmptyState(icon: "recordingtape", title: lang.t("尚无语音留言"), detail: lang.t("没接到的来电留言会显示在这里。"))
        }
        ForEach(items) { row in
            if selectable {
                rowLabel(row).tag(row)
            } else {
                Button { path.append(row) } label: { rowLabel(row) }
                    .buttonStyle(.plain)
            }
        }
    }
    private func shownNumber(_ raw: String, device: Int?) -> String {
        let mcc = device.flatMap { id in store.devices.first(where: { $0.id == id })?.mcc } ?? voice.simMCC
        return DialPlan.display(raw, mcc: mcc)
    }
    @ViewBuilder private func rowLabel(_ row: VoiceRow) -> some View {
        let raw = shownNumber(row.number, device: row.device_id)
        let name = store.contactName(for: raw) ?? ((raw.isEmpty || raw == "未知号码") ? lang.t("未知号码") : raw)
        let text = row.transcript ?? ""
        HStack(spacing: 12) {
            avatar(row, size: 44)
            VStack(alignment: .leading, spacing: 2) {
                Text(name).font(.headline).foregroundStyle(Color.primary)
                    .lineLimit(2).minimumScaleFactor(0.85)
                if text.isEmpty {
                    if !row.isLocal, let status = emptyStatus(row) {
                        Text(lang.t(status)).font(.footnote).foregroundStyle(.secondary).lineLimit(2)
                    }
                } else {
                    Text(text).font(.footnote).foregroundStyle(.secondary).lineLimit(2)
                }
            }
            // 转写/号码优先拿宽度，右侧日期时间不被压缩。
            .layoutPriority(1)
            Spacer(minLength: 8)
            VStack(alignment: .trailing, spacing: 3) {
                Text(listStamp(row.date)).font(.footnote).foregroundStyle(.secondary)
                SimBadge(device: row.device_id)
            }.fixedSize(horizontal: true, vertical: false)
        }
        .contentShape(Rectangle())
    }
    @ViewBuilder private func avatar(_ row: VoiceRow, size: CGFloat) -> some View {
        Image(systemName: "person.fill")
            .font(.system(size: size * 0.44))
            .foregroundStyle(Color("AccentColor"))
            .frame(width: size, height: size)
            .background(Color(.systemGray5), in: Circle())
    }
    @ViewBuilder private func detail(_ stale: VoiceRow) -> some View {
        let row = live(stale)
        let raw = shownNumber(row.number, device: row.device_id)
        let name = store.contactName(for: raw) ?? ((raw.isEmpty || raw == "未知号码") ? lang.t("未知号码") : raw)
        let text = row.transcript ?? ""
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                VStack(spacing: 10) {
                    avatar(row, size: 92)
                    VStack(spacing: 4) {
                        Text(name).font(.title3.weight(.semibold)).foregroundStyle(Color.primary)
                        Text("\(lang.t(sourceName(row))) · \(row.date.formatted(date: .abbreviated, time: .shortened))")
                            .font(.footnote).foregroundStyle(.secondary)
                        // 和列表一致：详情页也标出这段录音属于哪张卡。
                        SimBadge(device: row.device_id)
                    }
                }.frame(maxWidth: .infinity)
                playerCard(row)
                if !notice.isEmpty { Text(lang.t(notice)).font(.footnote).foregroundStyle(.secondary) }
                VStack(alignment: .leading, spacing: 8) {
                    if text.isEmpty {
                        if row.isLocal {
                            Text(lang.t("本机通话录音没有转写")).font(.body).foregroundStyle(.secondary)
                        } else if row.status == "failed" {
                            Button(lang.t("重试转写")) { Task { await retry(row.id) } }.buttonStyle(.borderless).font(.subheadline)
                        } else {
                            Text(lang.t(emptyStatus(row) ?? "转写还没生成")).font(.body).foregroundStyle(.secondary)
                        }
                    } else {
                        Text(text).font(.body).foregroundStyle(Color.primary).textSelection(.enabled)
                        if let value = translated[row.id] {
                            Text(value).font(.body).textSelection(.enabled).foregroundStyle(Color.primary)
                        }
                        if let value = summaries[row.id] {
                            Text(value).font(.callout).textSelection(.enabled).foregroundStyle(.secondary)
                        }
                        HStack(spacing: 16) {
                            // 已经是中文就不用翻译成中文。
                            if store.settings.translate && translationCapable && !mostlyChinese(text) {
                                Button(lang.t("端上翻译为中文")) { action = .translate(id: row.id, text: text) }.buttonStyle(.borderless)
                            }
                            if summaryCapable {
                                Button(lang.t("端上摘要")) { action = .summarize(id: row.id, text: text) }.buttonStyle(.borderless)
                            }
                        }.font(.subheadline)
                    }
                }
            }
            .padding(.horizontal, 20).padding(.bottom, 40)
        }
        .background(Color(.systemBackground))
        .navigationBarTitleDisplayMode(.inline)
        .toolbar(.hidden, for: .tabBar)
        .task(id: playingID) {
            while !Task.isCancelled, playingID != nil {
                if let player, player.isPlaying {
                    if !scrubbing, player.duration > 0 { progress = min(1, max(0, player.currentTime / player.duration)) }
                } else { finishPlayback(); break }
                do { try await Task.sleep(nanoseconds: 200_000_000) } catch { break }
            }
        }
        .onDisappear { finishPlayback() }
        .sheet(item: $action) { act in
            switch act {
            case .translate(let id, let text):
                TranslationSheet(text: text) { translated[id] = $0 }
            case .summarize(let id, let text):
                SummarySheet(text: text) { summaries[id] = $0 }
            }
        }
        .confirmationDialog(lang.t("删除这条录音？"), isPresented: Binding(get: { pendingDelete != nil }, set: { if !$0 { pendingDelete = nil } })) {
            Button(lang.t("删除录音"), role: .destructive) {
                if let row = pendingDelete { Task { await remove(row) } }
                pendingDelete = nil
            }
        } message: { Text(lang.t("删除后无法恢复。已分享至其他位置的副本不会删除。")) }
    }
    @ViewBuilder private func playerCard(_ row: VoiceRow) -> some View {
        let total = playbackTotal(row)
        let elapsed = progress * total
        VStack(spacing: 16) {
            HStack(spacing: 10) {
                Text(clock(elapsed)).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                    .frame(width: 44, alignment: .leading)
                Slider(value: Binding(get: { progress }, set: { progress = $0 }), in: 0...1) { editing in
                    scrubbing = editing
                    if !editing, let player, player.duration > 0 { player.currentTime = min(player.duration, progress * player.duration) }
                }
                Text("-" + clock(max(0, total - elapsed))).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                    .frame(width: 44, alignment: .trailing)
            }
            HStack(spacing: 0) {
                if let url = row.url {
                    ShareLink(item: url) { roundIcon("square.and.arrow.up") }.buttonStyle(.plain)
                } else {
                    Button { Task { await download(row) } } label: { roundIcon("square.and.arrow.down") }.buttonStyle(.plain)
                }
                Spacer(minLength: 0)
                Button { Task { await toggle(row) } } label: {
                    Image(systemName: playingID == row.id ? "pause.fill" : "play.fill")
                        .font(.system(size: 28)).foregroundStyle(Color("AccentColor"))
                        .frame(width: 44, height: 44)
                }.buttonStyle(.plain).accessibilityLabel(lang.t(playingID == row.id ? "停止" : "播放"))
                Spacer(minLength: 0)
                Button { pendingDelete = row } label: { roundIcon("trash", tint: .red) }.buttonStyle(.plain)
            }
            .frame(maxWidth: .infinity)
        }
        .padding(16)
        .background(Color(.secondarySystemBackground), in: RoundedRectangle(cornerRadius: 18))
    }
    /// 插图标的点击区（44pt）：形状沿用苹果那样的纯图形，不套圆底。
    private func roundIcon(_ symbol: String, tint: Color = Color("AccentColor")) -> some View {
        Image(systemName: symbol).font(.system(size: 19)).foregroundStyle(tint).frame(width: 44, height: 44)
    }
    /// 播放总时长：正在播的这条以解码器实测时长为准（服务器给的 duration 偶尔为 0），其余用行里的时长。
    private func playbackTotal(_ row: VoiceRow) -> Double {
        if playingID == row.id, let player, player.duration > 0 { return player.duration }
        return row.duration
    }
    private func clock(_ seconds: Double) -> String {
        let value = max(0, Int(seconds.rounded()))
        return String(format: "%02d:%02d", value / 60, value % 60)
    }
    /// 来源名字：本机录音 / 服务器留言 / 通话录音。
    private func sourceName(_ row: VoiceRow) -> String {
        if row.isLocal { return "本机录音" }
        return row.kind == "automatic" ? "服务器留言" : "通话录音"
    }
    /// 没有转写文字时的简短状态（只给服务器录音用；本机录音没有转写就完全不显示）。
    private func emptyStatus(_ row: VoiceRow) -> String? {
        switch row.status {
        case "queued": return "转写排队中"
        case "processing": return "正在转写"
        case "done": return "未识别到文字"
        default: return nil
        }
    }
    /// 停止播放并复位进度条（离开页面、开始通话、播完都会调用）。
    private func finishPlayback() {
        player?.stop(); player = nil; playingID = nil; progress = 0; scrubbing = false
    }
    // 播放/停止切换：正在播放的这条点一下就是停
    private func toggle(_ row: VoiceRow) async {
        if playingID == row.id { finishPlayback(); return }
        await play(row)
    }
    private var serverRowsCacheURL: URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("server-recordings.json")
    }
    private func loadCachedServerRows() {
        guard let data = try? Data(contentsOf: serverRowsCacheURL),
              let saved = try? JSONDecoder().decode([ServerRecording].self, from: data) else { return }
        rows = saved
    }
    private func saveCachedServerRows() {
        do {
            try FileManager.default.createDirectory(at: serverRowsCacheURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            try JSONEncoder().encode(rows).write(to: serverRowsCacheURL, options: [.atomic, .completeFileProtection])
        } catch { /* 缓存写失败不影响界面显示，下次刷新还会再写 */ }
    }
    private func loadLocal() async {
        let files = (try? FileManager.default.contentsOfDirectory(at: localRecordFolder, includingPropertiesForKeys: nil)) ?? []
        var built: [VoiceRow] = []
        for url in files where url.pathExtension == "wav" {
            let name = url.deletingPathExtension().lastPathComponent
            let parts = name.split(separator: "_", maxSplits: 1).map(String.init)
            guard parts.count == 2, let stamp = Double(parts[0]) else { continue }
            let seconds = (try? AVAudioPlayer(contentsOf: url))?.duration ?? 0
            let key = DialPlan.display(parts[1], mcc: voice.simMCC).filter(\.isNumber).suffix(10)
            let device = voice.history.first {
                abs($0.started.timeIntervalSince1970 - stamp) < 300
                    && DialPlan.display($0.number, mcc: voice.simMCC).filter(\.isNumber).suffix(10) == key
            }?.device
            built.append(VoiceRow(id: "local:" + name, isLocal: true, number: parts[1], kind: "manual",
                                  date: Date(timeIntervalSince1970: stamp), duration: seconds,
                                  transcript: nil, status: nil, url: url, device_id: device))
        }
        localRows = built
    }
    private func refresh(silent: Bool = false) async {
        guard !busy else { return }
        if !silent { busy = true }
        // defer 必须放在函数作用域里：写在 if 花括号内会在「if 块结束时」立刻执行，
        // 等于 busy 刚置 true 就被清掉（Swift 编译器也会警告 "always executes immediately"）。
        defer { if !silent { busy = false } }
        let generation = voice.localWipeGeneration
        do {
            let fresh: [ServerRecording] = try await store.request("recordings")
            // 退出/注销已经清过本机数据：迟到的响应不能再把旧账号的号码、转写写回缓存。
            guard generation == voice.localWipeGeneration else { return }
            if fresh != rows {
                rows = fresh
                saveCachedServerRows()
            }
            store.noteTranscripts(fresh.map { ($0.id, $0.transcript_status, $0.number, $0.transcript) })
            if !notice.isEmpty { notice = "" }
            await cacheServerAudio()   // 顺手把还没落到沙盒的服务器录音下到本机
        }
        catch {
            guard generation == voice.localWipeGeneration else { return }
            // 刷新失败时先回落到本地缓存这份列表，离线也能看到之前拉到的条目。
            loadCachedServerRows()
            notice = "无法读取录音，请先在设置中连接服务"
        }
    }
    private func cacheServerAudio() async {
        let todo = rows.filter { cached[$0.id] == nil }
        guard !todo.isEmpty, !caching else { return }
        let generation = voice.localWipeGeneration
        caching = true; defer { caching = false }
        try? FileManager.default.createDirectory(at: serverRecordFolder, withIntermediateDirectories: true)
        for row in todo {
            if cached[row.id] != nil { continue }
            if voice.hasCall { return }          // 通话中不抢网络和音频会话
            let url = serverRecordFolder.appendingPathComponent(row.id + ".wav")
            if FileManager.default.fileExists(atPath: url.path) { cached[row.id] = url; continue }
            guard let data = try? await store.requestData("recordings/\(row.id)/audio") else { continue }
            guard generation == voice.localWipeGeneration else { return }   // 期间退出了：不要再写回本机
            do {
                try data.write(to: url, options: [.atomic, .completeFileProtection])
                cached[row.id] = url
            } catch { continue }
        }
    }
    private func play(_ row: VoiceRow) async {
        guard !busy, !voice.hasCall else { return }; busy = true; defer { busy = false }
        var url = row.url
        if url == nil {
            // 还没落到沙盒就先抓一份，顺手缓存下来
            let generation = voice.localWipeGeneration
            guard let data = try? await store.requestData("recordings/\(row.id)/audio") else {
                notice = "录音还没下载到本机，请稍后重试"; return
            }
            guard generation == voice.localWipeGeneration else { return }
            try? FileManager.default.createDirectory(at: serverRecordFolder, withIntermediateDirectories: true)
            let target = serverRecordFolder.appendingPathComponent(row.id + ".wav")
            try? data.write(to: target, options: [.atomic, .completeFileProtection])
            cached[row.id] = target; url = target
        }
        guard let url, !voice.hasCall else { return }
        do {
            player?.stop()
            try AVAudioSession.sharedInstance().setCategory(.playback, mode: .default)
            try AVAudioSession.sharedInstance().setActive(true)
            player = try AVAudioPlayer(contentsOf: url)
            guard player?.play() == true else { throw VoiceError.setup }
            playingID = row.id; progress = 0; notice = ""
        } catch { notice = "录音播放失败，请刷新后重试" }
    }
    private func download(_ row: VoiceRow) async {
        guard !busy else { return }; busy = true; defer { busy = false }
        do {
            let generation = voice.localWipeGeneration
            let data = try await store.requestData("recordings/\(row.id)/audio")
            guard generation == voice.localWipeGeneration else { return }   // 下载途中退出/换号：不写回
            try FileManager.default.createDirectory(at: serverRecordFolder, withIntermediateDirectories: true)
            let url = serverRecordFolder.appendingPathComponent(row.id + ".wav")
            try data.write(to: url, options: [.atomic, .completeFileProtection])
            cached[row.id] = url; notice = ""
        } catch { notice = "下载失败，请重试" }
    }
    private func retry(_ id: String) async {
        guard !busy else { return }; busy = true
        do {
            let _: RecordingDeleteReply = try await store.request("recordings/\(id)/retry", data: Data("{}".utf8))
            notice = "已安排重试；请确保设置中已启用本地转写"
        } catch { notice = "重试请求失败" }
        busy = false; await refresh()
    }
    /// 删除：本机录音直接删沙盒文件；服务器录音要删服务器上的，同时删掉本机缓存。
    /// 删的正好是正在看的那条就自动退回列表（否则详情页会停在一个已不存在的行上）。
    private func remove(_ row: VoiceRow) async {
        guard !busy else { return }; busy = true; defer { busy = false }
        if playingID == row.id { finishPlayback() }
        translated[row.id] = nil; summaries[row.id] = nil
        path.removeAll { $0.id == row.id }
        if row.isLocal {
            if let url = row.url { try? FileManager.default.removeItem(at: url) }
            localRows.removeAll { $0.id == row.id }
            notice = ""
            return
        }
        do {
            let _: RecordingDeleteReply = try await store.request("recordings/\(row.id)/delete", data: Data("{}".utf8))
            if let url = cached.removeValue(forKey: row.id) { try? FileManager.default.removeItem(at: url) }
            rows.removeAll { $0.id == row.id }; notice = ""
        } catch { notice = "删除失败，请重试" }
    }
}

final class CallKitManager: NSObject {
    static let shared = CallKitManager()

    /// VoiceEngine 注入的回调（实现里都会切回主线程）。
    var onStart: ((String) -> Void)?
    var onAnswer: (() -> Void)?
    var onEnd: (() -> Void)?
    var onMute: ((Bool) -> Void)?
    var onAudio: ((Bool, AVAudioSession) -> Void)?
    /// 系统通话页上的数字键盘（例如拨打分机号）。
    var onDtmf: ((String) -> Void)?
    /// CallKit 是否真的接管了这一通：接管时由 didActivate 打开 WebRTC 音频，
    /// 否则 App 自己打开（不然没人激活音频会话 —— 会没声音）。
    var onEnabled: ((Bool) -> Void)?
    /// 系统不允许 CallKit（例如中国大陆地区被系统禁用）时通知 VoiceEngine 显示一次提示。
    var onUnavailable: ((String) -> Void)?

    private let provider: CXProvider
    private let controller = CXCallController()
    private var audioObservers: [NSObjectProtocol] = []
    private var callID = UUID()
    private var isIncoming = false
    private var systemAnswered = false
    private var suppressNextAnswer = false
    /// 这一通是否真的登记进了 CallKit（没登记就不能 reportCall/reportOutgoing，否则是空调用）。
    private var reported = false

    private override init() {
        // 来电界面显示的名字取 App 的显示名（CFBundleDisplayName = SimVoice）；带名字的初始化 iOS 14 起已过时。
        let config = CXProviderConfiguration()
        config.supportsVideo = false
        config.maximumCallGroups = 1
        config.maximumCallsPerCallGroup = 1
        config.supportedHandleTypes = [.phoneNumber, .generic]
        config.includesCallsInRecents = true
        provider = CXProvider(configuration: config)
        super.init()
        provider.setDelegate(self, queue: .main)
        observeAudioSession()
    }

    /// 【排查】接来电整通无声时 CallKit 没回 didActivate：记下系统打断、路由变化、媒体服务重置，
    /// 以及 CallKit 当时登记的通话状态，下次出现能看出是谁占了音频 / CallKit 认不认这通。
    private func observeAudioSession() {
        let center = NotificationCenter.default
        let session = AVAudioSession.sharedInstance()
        audioObservers.append(center.addObserver(forName: AVAudioSession.interruptionNotification, object: session, queue: .main) { note in
            let type = (note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt).flatMap(AVAudioSession.InterruptionType.init(rawValue:))
            let reason = note.userInfo?[AVAudioSessionInterruptionReasonKey] as? UInt
            CallDebug.log("audio interruption \(type == .began ? "began" : type == .ended ? "ended" : "?") reason=\(reason.map(String.init) ?? "-")")
        })
        audioObservers.append(center.addObserver(forName: AVAudioSession.routeChangeNotification, object: session, queue: .main) { note in
            let reason = note.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt
            let outputs = session.currentRoute.outputs.map { $0.portType.rawValue }.joined(separator: ",")
            CallDebug.log("audio route change reason=\(reason.map(String.init) ?? "-") outputs=\(outputs) category=\(session.category.rawValue)")
        })
        audioObservers.append(center.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification, object: session, queue: .main) { _ in
            CallDebug.log("audio media services were reset")
        })
    }

    /// 【排查】CallKit 当前登记的通话：数量、是不是这一通、接通 / 挂断状态。
    func describeCalls() -> String {
        let calls = controller.callObserver.calls
        if calls.isEmpty { return "callkit calls=0 reported=\(reported)" }
        return "callkit calls=\(calls.count) reported=\(reported) " + calls.map {
            "[mine=\($0.uuid == callID) out=\($0.isOutgoing) connected=\($0.hasConnected) ended=\($0.hasEnded) hold=\($0.isOnHold)]"
        }.joined(separator: " ")
    }

    func provider(_ provider: CXProvider, timedOutPerforming action: CXAction) {
        CallDebug.log("callkit action timed out \(type(of: action))")
    }

    /// 去电：先让系统显示「正在呼叫」；系统批准后回调 onStart，由 VoiceEngine 真正发起 SIP 呼叫。
    func startOutgoing(number: String) {
        callID = UUID(); isIncoming = false; systemAnswered = false; reported = false
        let action = CXStartCallAction(call: callID, handle: CXHandle(type: .phoneNumber, value: number))
        action.isVideo = false
        controller.request(CXTransaction(action: action)) { [weak self] error in
            guard let self else { return }
            CallDebug.log("callkit start error=\(error.map { "\($0)" } ?? "none")")
            if error != nil {
                // 系统拒绝（地区禁用 / 已有另一通系统通话）：退回 App 内直接拨号，并关掉 callkitEnabled。
                self.onEnabled?(false)
                Task { @MainActor in self.onUnavailable?(error!.localizedDescription) }
                Task { @MainActor in self.onStart?(number) }
            } else {
                self.reported = true
                self.onEnabled?(true)
            }
        }
    }

    /// 来电：让系统弹出接听/拒绝界面（锁屏可见）。
    func reportIncoming(number: String) {
        callID = UUID(); isIncoming = true; systemAnswered = false; reported = false
        let update = CXCallUpdate()
        // 放货提醒这类非电话号码的主叫（如「Apple Store」）必须用 generic 句柄，
        // 用 phoneNumber 会被 CallKit 判为非法句柄直接拒绝，锁屏永远不弹来电界面。
        let digits = number.filter { $0.isNumber || $0 == "+" }
        let looksNumeric = digits.count >= 5 && digits.count == number.filter { !$0.isWhitespace && $0 != "-" && $0 != "(" && $0 != ")" }.count
        update.remoteHandle = CXHandle(type: looksNumeric ? .phoneNumber : .generic, value: number)
        update.localizedCallerName = number
        update.supportsHolding = false
        update.supportsGrouping = false
        update.supportsUngrouping = false
        update.supportsDTMF = true
        update.hasVideo = false
        CallMedia.prepareForCallKit()
        provider.reportNewIncomingCall(with: callID, update: update) { [weak self] error in
            guard let self else { return }
            CallDebug.log("callkit incoming error=\(error.map { "\($0)" } ?? "none")")
            if error != nil {
                // 系统不接管（地区禁用等）：保持 App 内来电界面；callkitEnabled 必须关掉，音频才正常。
                self.onEnabled?(false)
                Task { @MainActor in self.onUnavailable?(error!.localizedDescription) }
            } else {
                self.reported = true
                self.onEnabled?(true)
            }
        }
    }

    func requestSystemAnswer() {
        guard reported, isIncoming, !systemAnswered else { return }
        systemAnswered = true
        suppressNextAnswer = true
        controller.request(CXTransaction(action: CXAnswerCallAction(call: callID))) { _ in }
    }

    /// 接通后通知系统（去电：把「正在呼叫」变成通话中）。
    func reportConnected() {
        guard reported, !isIncoming else { return }
        provider.reportOutgoingCall(with: callID, connectedAt: Date())
    }

    /// 结束：收起系统通话界面，并交还音频会话控制权。
    /// 收到了不该新开来电的 VoIP 推送（重复、号码为空、正在通话、取消类）时，满足「每条推送都要上报」的规定：
    /// - 已有一通在 CallKit 里：用同一个 UUID 再报一次（系统回 callUUIDAlreadyExists，不改界面）；
    /// - 没有：用临时 UUID 上报后立刻结束，不动当前通话的状态。
    func reportPushWithoutNewCall(number: String) {
        let update = CXCallUpdate()
        update.remoteHandle = CXHandle(type: .generic, value: number.isEmpty ? "未知号码" : number)
        update.hasVideo = false
        if reported || isIncoming {
            provider.reportNewIncomingCall(with: callID, update: update) { error in
                CallDebug.log("callkit duplicate report error=\(error.map { "\($0)" } ?? "none")")
            }
            return
        }
        let temp = UUID()
        provider.reportNewIncomingCall(with: temp, update: update) { [weak self] error in
            CallDebug.log("callkit placeholder report error=\(error.map { "\($0)" } ?? "none")")
            if error == nil { self?.provider.reportCall(with: temp, endedAt: Date(), reason: .remoteEnded) }
        }
    }

    func reportEnded() {
        if reported {
            provider.reportCall(with: callID, endedAt: Date(), reason: .remoteEnded)
        }
        reported = false
        callID = UUID(); isIncoming = false
        onEnabled?(false)
    }
}

extension CallKitManager: CXProviderDelegate {
    func providerDidReset(_ provider: CXProvider) {
        reported = false
        callID = UUID(); isIncoming = false
        onEnabled?(false)
        Task { @MainActor in self.onEnd?() }
    }

    func provider(_ provider: CXProvider, perform action: CXStartCallAction) {
        CallMedia.prepareForCallKit()
        provider.reportOutgoingCall(with: action.callUUID, startedConnectingAt: Date())
        action.fulfill()
        onStart?(action.handle.value)
    }

    func provider(_ provider: CXProvider, perform action: CXAnswerCallAction) {
        // fulfill 之前先把类别设成通话（苹果建议的顺序）。
        CallMedia.prepareForCallKit()
        let session = AVAudioSession.sharedInstance()
        CallDebug.log("callkit answer action mine=\(action.callUUID == callID) otherAudio=\(session.isOtherAudioPlaying) appState=\(UIApplication.shared.applicationState.rawValue) protected=\(UIApplication.shared.isProtectedDataAvailable)")
        action.fulfill()
        systemAnswered = true
        if suppressNextAnswer { suppressNextAnswer = false; return }
        onAnswer?()
    }

    func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
        action.fulfill()
        onEnd?()
    }

    func provider(_ provider: CXProvider, perform action: CXSetMutedCallAction) {
        action.fulfill()
        onMute?(action.isMuted)
    }

    /// 系统键盘按下的数字 → 转发给 SIP。
    func provider(_ provider: CXProvider, perform action: CXPlayDTMFCallAction) {
        action.fulfill()
        CallDebug.log("callkit dtmf \(action.digits)")
        onDtmf?(action.digits)
    }

    func provider(_ provider: CXProvider, didActivate audioSession: AVAudioSession) {
        // CallKit 激活音频会话时，App 这边必须把 category 设成通话录音（否则没有声音输出）。
        try? audioSession.setCategory(.playAndRecord, mode: .voiceChat, options: [.allowBluetoothHFP])
        try? audioSession.overrideOutputAudioPort(.none)
        onAudio?(true, audioSession)
    }

    func provider(_ provider: CXProvider, didDeactivate audioSession: AVAudioSession) {
        onAudio?(false, audioSession)
    }
}

enum CallDebug {
    static var url: URL {
        FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("call-debug.log")
    }
    static func log(_ text: String) {
        let line = "\(Date().formatted(date: .numeric, time: .standard)) \(text)\n"
        let data = Data(line.utf8)
        // 调试日志超过 1MB 就从头写，避免无限增长占用手机空间
        if let size = try? FileManager.default.attributesOfItem(atPath: url.path)[.size] as? Int, size > 1_000_000 {
            try? FileManager.default.removeItem(at: url)
        }
        if let handle = try? FileHandle(forWritingTo: url) {
            handle.seekToEndOfFile()
            handle.write(data)
            try? handle.close()
        } else {
            try? data.write(to: url, options: .atomic)
        }
    }
}

/// 只允许 resume 一次：系统权限回调与 3 秒超时定时器可能同时到达，重复 resume 会崩。
final class ResumeOnce: @unchecked Sendable {
    private let lock = NSLock()
    private var done = false
    func resume(_ continuation: CheckedContinuation<Bool, Never>, _ value: Bool) {
        lock.lock()
        if done { lock.unlock(); return }
        done = true
        lock.unlock()
        continuation.resume(returning: value)
    }
}

/// 文字里汉字占一半以上（按非空白字符算）。
func mostlyChinese(_ text: String) -> Bool {
    var han = 0, total = 0
    for scalar in text.unicodeScalars where !CharacterSet.whitespacesAndNewlines.contains(scalar) && !CharacterSet.punctuationCharacters.contains(scalar) {
        total += 1
        if (0x4E00...0x9FFF).contains(scalar.value) { han += 1 }
    }
    return total > 0 && han * 2 >= total
}
