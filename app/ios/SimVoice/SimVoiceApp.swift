import SwiftUI
import Security
import CryptoKit
import UserNotifications
import UIKit
import AVFoundation
import BackgroundTasks
import PushKit
import NetworkExtension

private let backgroundRefreshTaskID = (Bundle.main.bundleIdentifier ?? "") + ".refresh"

final class AppDelegate: NSObject, UIApplicationDelegate {
    func application(_ application: UIApplication,
                     didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        // 越早注册越好：被 VoIP 推送从「已杀掉」状态唤醒时，
        // 系统正是靠这个注册把推送交给 App，晚注册就可能错过唤醒它的那一条。
        VoIPPushRegistrar.shared.request()
        return true
    }
    func application(_ application: UIApplication,
                     didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data) {
        // APNs token 是 32 字节 → 64 位十六进制字符串。
        PushRegistrar.shared.set(deviceToken.map { String(format: "%02x", $0) }.joined())
    }
    func application(_ application: UIApplication,
                     didFailToRegisterForRemoteNotificationsWithError error: Error) {
        // 模拟器、或系统暂时不给 token 时会走到这里：静默忽略，本地轮询通知仍然工作。
    }
}

/// 系统推送 token 的唯一持有者：AppDelegate 拿到 → 存在这里 → 由 Store 在下次轮询时上传。
@MainActor final class PushRegistrar {
    static let shared = PushRegistrar()
    private(set) var token = ""
    private init() {}
    func set(_ value: String) { token = value.lowercased() }
    /// 向系统申请设备 token（已授权通知后才调用；重复调用无副作用）。
    func request() { UIApplication.shared.registerForRemoteNotifications() }
}

final class VoIPPushRegistrar: NSObject, PKPushRegistryDelegate {
    static let shared = VoIPPushRegistrar()
    private var registry: PKPushRegistry?
    /// 服务器登记用的 VoIP token（和普通通知 token 是两回事，必须单独上传）。
    private(set) var token = ""
    private override init() { super.init() }

    func request() {
        guard registry == nil else { return }
        let registry = PKPushRegistry(queue: .main)
        registry.delegate = self
        registry.desiredPushTypes = [.voIP]
        self.registry = registry
    }

    func pushRegistry(_ registry: PKPushRegistry, didUpdate credentials: PKPushCredentials, for type: PKPushType) {
        token = credentials.token.map { String(format: "%02x", $0) }.joined()
        CallDebug.log("voip token updated")
        // 下轮轮询会把它交给服务器；这里也主动试一次（App 刚被推送唤醒时轮询还没跑起来）。
        Task { @MainActor in await Store.shared.uploadVoipToken() }
    }

    func pushRegistry(_ registry: PKPushRegistry, didInvalidatePushTokenFor type: PKPushType) {
        token = ""
        CallDebug.log("voip token invalidated")
    }

    func pushRegistry(_ registry: PKPushRegistry, didReceiveIncomingPushWith payload: PKPushPayload,
                      for type: PKPushType, completion: @escaping () -> Void) {
        let number = (payload.dictionaryPayload["number"] as? String) ?? ""
        let ident = (payload.dictionaryPayload["id"] as? String) ?? ""
        let device = (payload.dictionaryPayload["device"] as? NSNumber)?.intValue
            ?? (payload.dictionaryPayload["device"] as? Int)
        // 带 reason=ended 的是「这通电话已有结局」的取消推送，不是新来电。
        let reason = (payload.dictionaryPayload["reason"] as? String) ?? ""
        CallDebug.log("voip push number=\(number) id=\(ident) device=\(device.map(String.init) ?? "-") reason=\(reason)")
        // 这个回调就在主队列上，必须**同步**报告来电（不能等下一轮 RunLoop，否则系统可能判为没处理）。
        MainActor.assumeIsolated {
            VoiceEngine.shared.handleVoIPPush(number: number, id: ident, device: device, reason: reason)
        }
        completion()
    }
}

// =============================================================================
// 整个 App 的界面语言切换（中/英），和设置页里的「识别语言」（Whisper 用）互不相干。
// 做法：运行时词典（中文原文 → 英文）+ 全局取词函数 L()。切换时 @Published 触发整棵视图树重绘，
// 所以立即生效、不用重启；也不用往老式 pbxproj 里加 .lproj 资源（手改工程文件极易弄坏）。
// 词典里没有的键原样返回中文，保证漏译不会变成空白。
// 视图里统一用 `@ObservedObject private var lang = LanguageManager.shared`：不能依赖
// @EnvironmentObject —— 被 present 出来的页面（.fullScreenCover 里的 ActiveCallView 等）取不到它，
// 而 @EnvironmentObject 取不到是**直接 fatalError**（不是返回 nil），整个 App 当场死掉。
// 非视图代码（VoiceEngine / Store / SMS 等）继续用全局 `L("中文")`。
// =============================================================================
@MainActor final class LanguageManager: ObservableObject {
    static let shared = LanguageManager()
    @Published var choice: String
    private init() {
        let saved = UserDefaults.standard.string(forKey: "uiLanguage") ?? "auto"
        choice = saved
        L10n.code = LanguageManager.resolve(saved)
    }
    /// auto/zh/en → 实际语言代码；auto 跟随手机系统，只做中英两种，其它语言按英文算。
    static func resolve(_ saved: String) -> String {
        if saved == "auto" { return (Locale.preferredLanguages.first ?? "en").lowercased().hasPrefix("zh") ? "zh" : "en" }
        return saved
    }
    var resolved: String { LanguageManager.resolve(choice) }
    func select(_ value: String) {
        choice = value
        UserDefaults.standard.set(value, forKey: "uiLanguage")
        L10n.code = resolved          // 立刻生效：之后所有 L()/t() 都按新语言取词
    }
    /// 视图里用的取词入口（读一下 choice 才能让视图在切换时重绘）。
    func t(_ zh: String, _ key: String? = nil) -> String {
        _ = choice
        guard L10n.code == "en" else { return zh }
        return L10n.dict[key ?? zh] ?? L10n.dict[zh] ?? zh
    }
}
/// 非视图代码用的取词入口（中文原文 → 当前界面语言）。
func L(_ zh: String, _ key: String? = nil) -> String {
    guard L10n.code == "en" else { return zh }
    return L10n.dict[key ?? zh] ?? L10n.dict[zh] ?? zh
}
enum L10n {
    /// 当前界面语言代码（zh/en）；由 LanguageManager 维护，非隔离，任何地方都能读。
    static var code = (Locale.preferredLanguages.first ?? "en").lowercased().hasPrefix("zh") ? "zh" : "en"
    /// 中文原文 → 英文。个别「同一句中文在不同位置含义不同」的用 key 区分（见 L()/t() 的第二个参数）。
    static let dict: [String: String] = [
        // —— tab 与通用动作
        "短信": "Messages", "通话": "Calls", "拨号": "Keypad", "通讯录": "Contacts", "语音": "Voicemail",
        "设置": "Settings", "取消": "Cancel", "保存": "Save",
        "close": "Close", "off": "Off",
        "短信|messagePlaceholder": "Message",
        // —— 短信
        "你的短信，随时相连": "Your messages, always connected", "还没有短信": "No messages yet", "回拨": "Call back", "解除和机主的绑定，机主的短信、通话、录音仍留在机主账户里。": "Unbinds it from the owner. Their texts, calls and recordings stay in their account.", "没检测到桥接": "No bridge detected", "这张卡禁止 4G 上网": "4G data is blocked for this SIM", "只支持 2.4 GHz": "2.4 GHz only", "逗号分隔，留空全部转发；/内容/ 为正则。": "Comma-separated; empty forwards everything; /text/ is a regex.", "结束（次日）": "End (next day)", "不响铃、不推送，结束时推一条汇总。": "No ringing or alerts; a summary when it ends.", "对方听到「已关机」，短信开机后补收。": "Callers hear \"switched off\"; texts arrive after it's back on.",
        "连接服务后，这里会显示 SimVoice SIM 收到的短信。": "Once connected, messages received by the SimVoice SIM appear here.",
        "新短信": "New message",
        "发送短信": "Send Message",
        "将通过 SimVoice SIM 发送真实短信。结果不确定时请先核实；不会自动重发。设备离线时排队最多10分钟。": "Sends a real SMS through the SimVoice SIM. If the result is uncertain, verify before resending; it never retries on its own. It queues for up to 10 minutes while the device is offline.",
        "已收到": "Received",
        "排队等待设备（10分钟内有效）": "Queued for device (valid 10 min)",
        "设备已领取，等待结果": "Device picked up, awaiting result",
        "已提交运营商 · 未确认送达": "Submitted to carrier · delivery unconfirmed",
        "已送达": "Delivered",
        "未送达 · 运营商报告投递失败": "Not delivered · carrier reported failure",
        "结果不确定 · 请核实后再决定重发": "Uncertain · verify before resending",
        "发送失败": "Failed",
        "已过期，未发送": "Expired, not sent",
        "旧测试记录 · 未发送": "Old test record · not sent",
        // —— 通话列表 / 详情
        "范围": "Scope", "所有通话": "All calls", "未接来电": "Missed calls",
        "尚无通话记录": "No call history", "没有未接来电": "No missed calls", "打出和接到的电话会显示在这里。": "Calls you make and receive will appear here.", "没接到的来电留言会显示在这里。": "Voicemail from missed calls will appear here.", "秒": "s",
        "状态": "Status", "时间": "Time",
        "通过 SIM 回拨": "Call back via SIM",
        "通话详情": "Call Details",
        "来电响铃中": "Incoming · ringing", "正在呼出": "Dialing out",
        "已接听": "Answered", "已挂断": "Ended", "通话事件": "Call event",
        // —— 通话引擎状态与提示
        "尚未启用通话": "Calling not enabled",
        "通话初始化失败，请重新启用": "Call setup failed; please enable again",
        "无法启用通话，请先连接短信服务并检查网络": "Couldn't enable calling; connect the SMS service and check your network",
        "通话已连接": "Calling connected",
        "注册失败，请检查网络或重新启用": "Registration failed; check your network or enable again",
        "通话未连接": "Call not connected",
        "这个设备不在线": "This device is offline",
        "全部 SIM 都不在线": "All SIMs are offline",
        "App 没连上服务器": "App not connected to server",
        "请输入有效号码（+国家码和完整号码）": "Enter a valid number (+country code and full number)",
        "未识别本卡归属，请输入 +国家码和完整号码": "SIM country unknown; enter the number with a +country code",
        "无法拨号": "Can't place the call",
        "请在 iPhone 设置中允许麦克风": "Allow microphone access in iPhone Settings",
        "未获麦克风权限": "Microphone permission denied",
        "接听失败，请重试": "Couldn't answer; please try again",
        "正在结束": "Ending",
        "挂断未确认，请检查网络": "Hang-up unconfirmed; check your network",
        "未找到内置麦克风，无法切换听筒": "Built-in mic not found; can't switch to earpiece",
        "音频输出切换失败，请重试": "Couldn't switch audio output; please try again",
        "请先连接支持通话的蓝牙耳机": "Connect a Bluetooth headset that supports calls first",
        "按键发送失败": "Key tone failed",
        "未知号码": "Unknown",
        "600 · 回声测试": "600 · Echo test",
        "来电": "Incoming call", "正在拨号": "Dialing", "对方振铃中": "Ringing",
        "等待接通": "Connecting", "通话中": "In call", "通话已保持": "On hold",
        "正在接通": "Connecting",
        "通话失败": "Call failed", "已结束": "Ended", "未接通": "Not connected",
        "接通后才能录音": "Recording is available only once the call connects",
        "录音已保存到 App 本地": "Recording saved to this app",
        "录音路径未准备好，请重新拨打": "Recording path not ready; please redial",
        "正在录音…": "Recording…",
        "通话记录保存失败": "Couldn't save call history",
        "取消静音": "Unmute", "经中转": "Via relay", "通话先到中转机再转给所选节点，国内网络更稳": "Calls go through the relay to the chosen node; steadier on China networks", "中转机暂时停了，已直连所选节点，恢复后自动切回": "Relay is down; connected directly to the node. Will switch back automatically", "直连连不上，已自动经中转；一小时后再试直连": "Direct connection failed, so calls go through the relay for now; direct is retried in an hour", "静音": "Mute", "听筒": "Earpiece", "扬声器": "Speaker", "蓝牙": "Bluetooth",
        "停止录音": "Stop recording", "录音": "Record",
        "拒接": "Decline", "挂断": "Hang up", "接听": "Accept",
        // 键盘默认收起，用这个按钮切换。
        "键盘": "Keypad", "隐藏键盘": "Hide keypad",
        // —— 通讯录（左滑删除一条）
        // —— 语音留言
        "尚无语音留言": "No voicemail",
        "本机通话录音 · 未经服务器识别，所以没有文字": "On-device call recording · not transcribed by the server, so there's no text",
        "由服务器本地 Whisper 模型识别 · 请核对录音": "Transcribed by the server's local Whisper model · please verify against the audio",
        "本机通话录音没有转写": "On-device call recordings have no transcript",
        "重试转写": "Retry transcription", "转写还没生成": "Transcript not ready",
        "端上翻译为中文": "Translate on device", "端上摘要": "Summarize on device",
        "删除这条录音？": "Delete this recording?", "删除录音": "Delete recording",
        "删除后无法恢复。已分享至其他位置的副本不会删除。": "This can't be undone. Copies you already shared elsewhere are not deleted.",
        "停止": "Stop", "播放": "Play",
        "本机录音": "On-device recording", "服务器留言": "Server voicemail", "通话录音": "Call recording",
        "转写排队中": "Transcription queued", "正在转写": "Transcribing", "未识别到文字": "No speech detected",
        "无法读取录音，请先在设置中连接服务": "Couldn't load recordings; connect the service in Settings first",
        "录音还没下载到本机，请稍后重试": "Recording not downloaded yet; please try again in a moment",
        "录音播放失败，请刷新后重试": "Playback failed; please refresh and try again",
        "下载失败，请重试": "Download failed; please try again",
        "已安排重试；请确保设置中已启用本地转写": "Retry scheduled; make sure local transcription is enabled in Settings",
        "重试请求失败": "Retry request failed", "删除失败，请重试": "Delete failed; please try again",
        "已删除": "Deleted", "删除": "Delete",
        "删除这段短信？": "Delete this conversation?",
        "选择": "Select", "完成": "Done", "全选": "Select All", "取消全选": "Deselect All",
        "已选 %d": "%d selected",
        "删除 %d 段会话？": "Delete %d conversations?", "删除 %d 条短信？": "Delete %d messages?",
        "会移到回收站，30 天内可以恢复。正在发送的短信不会删。": "They'll move to Trash and can be restored within 30 days. Messages still sending aren't deleted.",
        "已移到回收站": "Moved to Trash", "已移到回收站；正在发送的短信没删": "Moved to Trash; messages still sending were kept",
        "短信回收站": "Message Trash", "已恢复": "Restored", "清空回收站": "Empty Trash",
        "回收站里的短信 30 天后自动永久删除。": "Messages in Trash are permanently deleted after 30 days.",
        "永久删除选中的 %d 条短信？": "Permanently delete %d selected messages?",
        "清空回收站里的全部短信？": "Delete all messages in Trash permanently?",
        "永久删除后无法恢复。": "This can't be undone.",
        "删除于 %@": "Deleted %@",
        "拷贝": "Copy",
        "这段会话里的短信会从服务器和本机删除，无法恢复。": "All messages in this conversation will be deleted from the server and this device. This can't be undone.",
        "删除这条通话记录？": "Delete this call record?",
        "删除后无法恢复。": "This can't be undone.",
        // —— 端上翻译 / 摘要
        "端上翻译需要 iOS 18": "On-device translation requires iOS 18",
        "请升级系统后再使用；翻译在本机完成，录音不会上传。": "Please update iOS first. Translation runs on this device; recordings are never uploaded.",
        "原文": "Original", "简体中文": "Simplified Chinese", "正在准备翻译…": "Preparing translation…",
        "端上翻译": "On-device Translation", "使用译文": "Use Translation", "翻译完成": "Translation complete",
        "翻译未完成。请在 设置 > 通用 > 语言与地区 下载简体中文语言包后重试。": "Translation incomplete. Download the Simplified Chinese language pack in Settings > General > Language & Region, then try again.",
        "端上摘要需要 iOS 26": "On-device summary requires iOS 26",
        "该功能使用设备端模型，当前系统版本不支持。": "This feature uses the on-device model, which your iOS version doesn't support.",
        "正在生成摘要…": "Generating summary…", "summarizeTitle": "On-device Summary",
        "保存摘要": "Save Summary", "摘要完成": "Summary complete",
        "摘要生成失败，请稍后重试。": "Summary failed; please try again later.",
        "本机端上模型当前不可用（可能未开启 Apple Intelligence，或所在地区暂不支持）。": "The on-device model is unavailable (Apple Intelligence may be off, or your region isn't supported).",
        "本机端上模型当前不可用。": "The on-device model is currently unavailable.",
        "请用简体中文把下面这段电话转写总结成两三句话，只保留关键信息：\n\n": "Summarize the following phone-call transcript in two or three sentences in English, keeping only the key points:\n\n",
        // —— 通知与 Store 状态
        "尚未连接服务端": "Not connected to the server yet",
        "（无转写内容）": "(no transcript)", "（空短信）": "(empty message)",
        "通话转写完成 · ": "Call transcribed · ", "新短信 · ": "New message · ",
        "未接来电 · ": "Missed call · ", "来电 · ": "Incoming call · ",
        "这通电话没人接": "No one answered this call",
        "SimVoice SIM 收到来电，正在响铃": "The SimVoice SIM has an incoming call, ringing now",
        "本地保存失败，请勿关闭未确认的发送请求": "Couldn't save locally; don't close an unconfirmed send request",
        "设备在线": "Device online",
        "接口已连接 · 设备离线；显示已同步短信": "API connected · device offline; showing synced messages",
        " · 密钥保存失败": " · failed to save key",
        "连接失败，请检查服务地址和访问密钥": "Connection failed; check the server address and access key",
        "偏好已保存，对下一通电话生效": "Preferences saved; they take effect on the next call",
        "保存失败，请重试": "Save failed; please try again",
        "提交未确认；请保持内容不变重试，避免重复短信": "Submission unconfirmed; retry with the same content to avoid duplicate messages",
        // —— 设置页
        "在线": "Online", "离线": "Offline",
        "未识别": "Unknown",
        // —— 多设备
        "未上报": "Not reported", "尚未读到设备列表": "No device list yet",
        "未知": "Unknown", "名称": "Name", "添加": "Add",
        "重命名这台 SIM": "Rename this SIM",
        "已保存": "Saved",
        // 两个保存按钮的弹框文案
        "好": "OK", "保存失败": "Save failed",
        "服务器已确认：这台 SIM 的设置已生效": "Server confirmed: this SIM's settings are saved",
        "服务器已确认：App 设置已生效": "Server confirmed: app settings are saved",
        "未连接服务器，请先连接": "Not connected to the server; connect first",
        "正在处理上一项，请稍后再试": "Another action is still running; try again in a moment",
        "服务器没有保存成功，请重试": "The server did not keep the change; try again",
        "服务器没有返回设置确认，请重试": "The server returned no confirmation; try again",
        "保存失败，请检查网络后重试": "Save failed; check the network and try again",
        // 按网关分区的接听设置 + App 设置
        "接听设置": "Answering", "移除": "Remove", "转让": "Transfer", "重命名": "Rename", "通话连接": "Call connection", "保存这台 SIM 的设置": "Save this SIM's settings",
        "App 设置": "App settings",
        // 账户（App↔服务器）与设备（网关↔VPS）分开后的新词条。
        "账户": "Account", "手机号": "Phone number", "IMEI": "IMEI",
        "永久": "Forever", "（1 个月）": " (1 month)", "（6 个月）": " (6 months)",
        // 收件人 / 发件人（发件人 = 用哪台网关发）。
        "收件人": "To", "发件人": "From",
        "已改名": "Renamed",
        "改名失败，请重试": "Could not rename, please retry.",
        "通知权限": "Notification permission", "已允许": "Allowed", "未设置": "Not set",
        "未允许": "Not allowed",
        "后台刷新": "Background refresh",
        "自动接听": "Auto answer",
        "服务器立即接听": "Answer immediately on server", "无人接听后接管": "Take over after no answer",
        "响铃": "Ring", "录音范围": "Recording scope",
        "自动接听的电话": "Auto-answered calls only", "全部 SIM 通话": "All SIM calls",
        "识别语言": "Transcription language", "跟随系统": "Follow system", "中文": "中文", "English": "English",
        // 默认应是「以语音本身为准」的自动识别（whisper 支持中英夹杂），
        // 不是「跟随系统/跟随界面语言」——界面语言只是 App 操作界面，跟录音内容无关。
        "自动识别": "Auto detect",
        "新短信与转写完成时通知 App": "Notify the app for new messages and finished transcripts",
        "转写完成时通知 Telegram": "Notify Telegram when a transcript is ready",
        "天": "days", "保存偏好": "Save preferences",
        "服务器录音保留时长": "Server recording retention",
        "界面语言": "Interface language",
        "SIM": "SIM", "已添加": "Added",
        "服务器地址": "Server address", 
        "服务器": "Server", "无 SIM": "No SIM", "APP⇄服务器": "App ⇄ server",
        "登录": "Sign in", "密码": "Password",
        "记住密码": "Remember password",
        "确定退出登录？": "Log out?",
        // 邮箱 + 密码登录 / 注册。忘记密码不发邮件、不用验证码，由管理员在服务器上重置。
        "邮箱": "Email", "注册": "Sign up", "创建账户": "Create account",
        "确认密码": "Confirm password", "旧访问密钥": "Legacy access key", "退出登录": "Sign out",
        "修改密码": "Change password", "原密码": "Current password", "新密码": "New password",
        "注销账户": "Delete account", "隐私政策": "Privacy policy",
        "Telegram 设置": "Telegram settings",
        "第三方通知": "Third-party notifications",
        "App 版本": "App version",
        "固件版本": "Firmware version",
        "关于": "About", "开源许可": "Open source licenses",
        "本机分机号": "This phone's extension",
        "本机与服务器": "This phone and server",
        "SIM 绑定": "SIM binding",
        "本机分机号是服务器把来电转到这台手机时用的号码，由服务器按账户分配。它不是手机号，也不是 SIM。": "The extension is the number the server uses to send calls to this phone. It's assigned to your account by the server, and it isn't a phone number or a SIM.",
        "账户将于以下时间删除：": "Your account will be deleted on:",
        "撤销注销": "Cancel deletion",
        "撤销失败": "Couldn't cancel",
        "撤销失败，请稍后再试": "Couldn't cancel; please try again later",
        "申请后有 7 天等待期，可随时撤销；期满后账户和数据会被永久删除。": "After you request deletion, there's a 7-day waiting period and you can cancel at any time. After that, your account and data are permanently deleted.",
        "确定要注销这个账户吗？": "Delete this account?",
        "账户、设备绑定、短信、通话记录、录音、转写、通讯录备注、Telegram 和其他转发配置都会被删除。": "Your account, device bindings, messages, call history, recordings, transcripts, contact notes, and Telegram and other forwarding settings will be deleted.",
        "注销有 7 天等待期": "There's a 7-day waiting period",
        "这 7 天内账户照常可用，通知也会继续发送，你可以在设置最底部撤销。期满后数据会被永久删除，无法恢复。": "For 7 days your account keeps working and notifications continue. You can cancel at the bottom of Settings. After that, your data is permanently deleted and can't be recovered.",
        "输入密码完成确认": "Enter your password to confirm",
        "确认": "Confirmation",
        "继续注销": "Continue",
        "确认注销": "Delete account",
        "服务器只保留一条不含邮箱、号码或内容的审计记录，以及未绑定的网关硬件记录。": "The server keeps only an audit entry with no email, phone number, or content, and an unbound gateway hardware record.",
        "剪贴板是空的": "The clipboard is empty",
        "Bot Token 已复制，2 分钟后自动清除": "Bot token copied. It clears automatically in 2 minutes.",
        "复制失败，请稍后再试": "Couldn't copy it; please try again later",
        "粘贴": "Paste",
        "复制": "Copy",
        "数字，群组为负数": "Numbers; negative for groups",
        "Chat ID 已复制": "Chat ID copied",
        "粘贴新的 Token 可替换": "Paste a new token to replace it",
        "粘贴 Bot Token": "Paste bot token",
        "服务器按你的账户把短信、来电和转写转发到这里。Token 只在你点复制时才会从服务器取回。": "The server forwards your messages, calls, and transcripts here. The token is fetched from the server only when you tap Copy.",
        "请输入当前密码": "Enter your current password",
        "账户已删除": "Account deleted", "删除失败，请稍后再试": "Couldn't delete it; please try again later",
        "请先确认要删除账户和全部数据": "Confirm that you want to delete your account and all data first",
        "修改失败，请稍后再试": "Couldn't change it; please try again later",
        "请先登录": "Please sign in first", "请稍后再试": "Please try again in a moment",
        "原密码不正确": "Your current password is incorrect",
        "通话结束后才能修改密码": "You can change the password only after the call ends",
        "请先用邮箱和密码登录": "Sign in with your email and password first",
        "忘记密码？请联系开通账号的管理员重置。": "Forgot your password? Ask the administrator who issued your account to reset it.",
        "两次输入的密码不一致": "The passwords don't match",
        "登录已过期，请重新登录": "Your session expired; please sign in again",
        "请填写正确的服务器地址、邮箱和密码": "Enter a valid server address, email, and password",
        "连接失败，请检查服务地址和网络": "Couldn't connect; check the server address and network",
        "登录失败，请检查邮箱和密码": "Sign-in failed; check your email and password",
        // 服务端返回的校验/登录错误（中文原文 → 英文），登录页统一走 lang.t(error) 翻译。
        "邮箱或密码不正确": "Incorrect email or password",
        "请输入邮箱": "Enter your email", "邮箱格式不正确": "That email address looks invalid",
        "请输入密码": "Enter your password", "密码至少 8 位": "Use at least 8 characters",
        "密码太长": "That password is too long", "密码不能全是空格": "The password can't be all spaces",
        "这个邮箱已经注册": "That email is already registered",
        "注册人数已满，请联系管理员": "Registration is full; please contact the administrator",
        "注册过于频繁，请稍后再试": "Too many sign-ups; please try again later",
        "尝试次数过多，请稍后再试": "Too many attempts; please try again later",
        "通话还没连接：请到「拨号」页点「启用通话」。": "Calling isn't connected yet: open the “Dial” tab and tap “Enable calling”.",
        "全部 SIM": "All SIMs",
        "添加 SIM": "Add SIM",
        "语音线路": "Voice route",
        "正在切换线路，连上后可拨打": "Changing route. You can call once it connects.",
        "正在连接，已等": "Connecting,",
        "正在重启，已等": "Restarting,",
        "连不上，已切回": " unreachable, switched back",
        "连不上，已切回，正在连接": " unreachable, switched back, connecting",
        "切换线路失败，请重试": "Could not change route. Try again.",
        "线路测速": "Route quality",
        "还没测过，板子上线后会自动测": "Not tested yet. The board tests when it comes online.",
        "丢包": "loss",
        "平均": "avg",
        "最慢": "max",
        "线路好": "Good",
        "线路一般": "Fair",
        "线路差": "Poor",
        "测速结果不是当前线路，换线路后会重新测": "This result is for another route. It retests after the switch.",
        "正在测速，已等": "Testing,", "连上新线路后自动测速，已等": "Tests after connecting,",
        "测速": "Test", "正在测速，还剩": "Testing,", "测完了，正在等结果，已等": "Done, waiting for the result,",
        "这次没测成：板子可能在通话、没连上，或网络太差": "Test failed: the gateway may be in a call, offline, or on a very poor network.",
        "板子升级到 1.3.35 后可以手动测速": "Update the gateway to 1.3.35 to test manually.",
        "板子连上后才能测速": "The gateway must be connected to test.",
        "板子网络慢，测速结果可能要几分钟才到": "The gateway's network is slow; results may take a few minutes.",
        "设备状态": "Device status",
        "SIM 卡归属地": "SIM country",
        "已连接": "Connected", "未连接": "Not connected",
        "已绑定到本账户": "Bound to this account", "未绑定": "Not bound",
        "手机号（含 + 国家码）": "Phone number (with + country code)",
        "认领码（6 位数字）": "Claim code (6 digits)",
        "输入 IMEI、设备上的手机号，以及设备串口日志里的 6 位认领码（[CLAIM_CODE] xxxxxx）": "Enter the IMEI, the phone number on the device, and the 6-digit claim code from the device's serial log ([CLAIM_CODE] xxxxxx).",
        "请输入 6 位数字认领码": "Enter the 6-digit claim code",
        "拿不到绑定凭证，请检查网络后重试": "Couldn't get a binding token. Check your network and try again.",
        "Wi‑Fi 名称": "Wi‑Fi name",
        "附近的 Wi‑Fi": "Nearby Wi‑Fi",
        "密码（开放网络留空）": "Password (leave empty for an open network)",
        "板子要连的 Wi‑Fi": "Wi‑Fi for the gateway",
        "只支持 2.4 GHz。板子会先试连，成功才保存；失败原来的设置不受影响。": "2.4 GHz only. The gateway tries it first and saves it only if it works; otherwise its old settings stay.",
        "板子热点": "Gateway hotspot",
        "正在向主控申请绑定凭证…": "Getting a binding token…",
        "正在连接板子热点…": "Joining the gateway hotspot…",
        "正在和板子通信…": "Talking to the gateway…",
        "连上的不是这块板子（IMEI 不一致）": "That's a different gateway (IMEI doesn't match).",
        "板子正在通话或发短信，请稍后再试": "The gateway is on a call or sending SMS. Try again later.",
        "等不到板子的结果：看板子是否还在开热点，再试一次": "No result from the gateway. Check its hotspot is still on and try again.",
        "Wi‑Fi 已配好，板子正在重启并加入你的账户…": "Wi‑Fi is set. The gateway is restarting and joining your account…",
        "添加设备": "Add device",
        "上一步": "Back",
        "选择你的设备型号": "Choose your device model",
        "型号印在模组上（Air780E / Air780EG / Air8000 等）。": "The model is printed on the module (Air780E / Air780EG / Air8000, etc.).",
        "只有 4G：用 SIM 卡的流量上网，不支持 Wi‑Fi": "4G only: uses the SIM's data, no Wi‑Fi",
        "支持 Wi‑Fi：只用 Wi‑Fi 上网，不用 4G 流量。添加时会帮板子连上 Wi‑Fi": "Supports Wi‑Fi: uses Wi‑Fi only, no 4G data. We'll connect it to Wi‑Fi while adding it.",
        "或手动输入 15 位 IMEI": "Or type the 15-digit IMEI",
        "下一步": "Next",
        "板子要开机并连上主控（30 分钟内）。手机号可以不填。": "The gateway must be on and have reached the server in the last 30 minutes. The phone number is optional.",
        "新板第一次开机会自动开热点；已配过的板子快速断电 3 次（每次通电不到 10 秒）重新打开。": "A new gateway opens its hotspot on first boot. For one that's already set up, power-cycle it 3 times quickly (under 10 seconds each) to reopen it.",
        "我已连上": "I'm connected",
        "连接板子热点": "Join gateway hotspot",
        "板子已经联网了？改用验证码添加": "Already online? Add it with the code instead",
        "连接": "Connect",
        "再等等": "Keep waiting",
        "改用验证码添加": "Add with the code instead",
        "还没看到板子加入账户：可能 Wi‑Fi 没连上，或还在重启。点「再等等」，或重新配网，也可以改用验证码添加": "The gateway hasn't joined your account yet. Its Wi‑Fi may not have connected, or it's still restarting. Tap Keep waiting, set up Wi‑Fi again, or add it with the code.",
        "重新配网": "Set up Wi‑Fi again",
        "板子已连上 Wi‑Fi，但没存下绑定凭证：请用验证码（IMEI 后 4 位）添加": "The gateway is on Wi‑Fi but couldn't save the binding token. Add it with the code (last 4 digits of the IMEI).",
        "验证码错太多次，请 30 分钟后再试": "Too many wrong codes. Try again in 30 minutes.",
        "想把设备转让给你": "wants to transfer a device to you",
        "接收": "Accept",
        "拒绝": "Decline",
        "收到的设备转让": "Incoming device transfers",
        "接收后设备归你；对方以前的短信、通话、录音仍留在对方账户里。": "Once you accept, the device is yours. The sender's earlier messages, calls and recordings stay in their account.",
        "管理": "Admin",
        "管理员：查看全部设备的状态、手机号和内容（只读），收回设备，管理回收站。": "Admin: view every device's status, number and content (read-only), take devices back, and manage the trash.",
        "等待对方确认": "Waiting for the other person",
        "取消转让": "Cancel transfer",
        "转让给别人": "Transfer to someone",
        "移除这台设备": "Remove this device",
        "只移除绑定": "Remove binding only",
        "移除并删除全部信息": "Remove and delete all data",
        "只移除绑定：设备离开你的账户，以前的短信、通话、录音还留在你这里。\n移除并删除全部信息：这台设备在你名下的短信、通话、录音一起删除（服务器上进回收站，30 天内可由管理员恢复）。": "Remove binding only: the device leaves your account; your earlier messages, calls and recordings stay with you.\nRemove and delete all data: this device's messages, calls and recordings in your account are deleted too (kept in the server trash for 30 days, restorable only by an admin).",
        "确定删除这台设备的全部信息？": "Delete all of this device's data?",
        "移除并删除": "Remove and delete",
        "短信、通话记录、录音会从本机和服务器删除；服务器上保留 30 天，期间只有管理员能恢复。": "Messages, call history and recordings are deleted from this phone and the server. The server keeps them for 30 days, and only an admin can restore them.",
        "对方的登录邮箱": "Their sign-in email",
        "发出": "Send",
        "对方在 App 里确认后，设备就归对方；你以前的短信、通话、录音仍留在你的账户里。": "Once they confirm in the app, the device is theirs. Your earlier messages, calls and recordings stay in your account.",
        "已移除并删除这台设备的信息": "Device removed and its data deleted",
        "已移除这台设备": "Device removed",
        "已发出转让，等待对方确认": "Transfer sent; waiting for confirmation",
        "已接收这台设备": "Device accepted",
        "回收站": "Trash",
        "读取失败，请下拉重试": "Couldn't load; pull to retry",
        "无主（设备池）": "Unowned (device pool)",
        "全部设备": "All devices",
        "搜索 IMEI / 手机号 / 邮箱": "Search IMEI / number / email",
        "机主": "Owner",
        "版本": "Version",
        "型号": "Model",
        "网络": "Network",
        "最后心跳": "Last seen",
        "有一个转让等待对方确认": "A transfer is waiting for confirmation",
        "收回到设备池": "Take back to device pool",
        "收回 = 解除这台设备和机主的绑定；机主以前的短信、通话、录音仍留在机主账户里。": "Taking it back unbinds the device from its owner. The owner's earlier messages, calls and recordings stay in their account.",
        "没有记录": "No records",
        "收到": "Received",
        "内容（只读）": "Content (read-only)",
        "管理员只能查看，不能用别人的设备打电话、收发短信；录音只显示记录，不能播放。": "Admins can only view: they can't call or text with someone else's device, and recordings are listed but can't be played.",
        "收回这台设备？": "Take this device back?",
        "彻底删除设备": "Delete device",
        "彻底删除这台设备？": "Delete this device?",
        "设备从后台消失，重新烧录后再认领。机主的短信、通话、录音仍留在机主账户里。": "The device disappears from the admin list; reflash it to claim it again. The owner's messages, calls and recordings stay in their account.",
        "收回": "Take back",
        "回收站是空的": "Trash is empty",
        "加载失败，下拉重试": "Couldn't load. Pull down to retry.",
        "只显示最近删除的 1000 条": "Showing the 1,000 most recently deleted",
        "删除于": "Deleted",
        "到期": "Expires",
        "恢复": "Restore",
        "永久删除": "Delete permanently",
        "永久删除？": "Delete permanently?",
        "已发出": "Sent",
        "手机号（选填，含 + 国家码）": "Phone number (optional, with + country code)",
        "验证码（IMEI 后 4 位）": "Verification code (last 4 digits of IMEI)",
        "扫描设备标签上的 IMEI 条码，或手动输入。验证码是 IMEI 最后 4 位；手机号可以不填，没插卡也能添加。": "Scan the IMEI barcode on the device label, or type it in. The verification code is the last 4 digits of the IMEI. The phone number is optional; a device without a SIM can be added too.",
        "请输入 15 位 IMEI": "Enter the 15-digit IMEI",
        "验证码不对：应为 IMEI 最后 4 位": "Wrong code: it should be the last 4 digits of the IMEI",
        "扫描 IMEI": "Scan IMEI",
        "对准设备标签上的 IMEI 条码或二维码": "Point at the IMEI barcode or QR code on the device label",
        "没有相机权限：请在系统设置里允许，或手动输入 IMEI": "No camera access. Allow it in Settings, or type the IMEI in.",
        "这台设备不能扫码，请手动输入 IMEI": "Scanning isn't available on this device. Type the IMEI in.",
        "设备型号": "Device model",
        "微信（Server酱）": "WeChat (ServerChan)",
        "企业微信": "WeCom",
        "飞书": "Feishu",
        "钉钉": "DingTalk",
        "启用转发": "Enable forwarding",
        "Webhook 地址": "Webhook URL",
        "签名密钥（可选）": "Signing secret (optional)",
        "SMTP 服务器": "SMTP server",
        "SMTP 端口（465 或 587）": "SMTP port (465 or 587)",
        "邮箱账号": "Email account",
        "授权码": "App password",
        "发件邮箱": "From address",
        "收件邮箱": "To address",
        "关键词": "Keywords",
        "用逗号分隔。留空表示全部转发。写成 /内容/ 就是正则，例如 /验证码.*[0-9]{6}/。": "Separate with commas. Leave blank to forward everything. Write /pattern/ for a regular expression, such as /code.*[0-9]{6}/.",
        "自定义 POST": "Custom POST",
        "HTTPS 地址": "HTTPS URL",
        "内容模板（可选）": "Body template (optional)",
        "把消息发到你自己的 HTTPS 地址。内容模板是 JSON，{msg} 会换成消息；留空时发 message 字段。": "Sends messages to your own HTTPS URL. The template is JSON and {msg} becomes the message. If blank, a message field is sent.",
        "转发设置": "Forwarding settings",
        "发送测试消息": "Send test message",
        "删除这个渠道": "Remove this channel",
        "已发送，请到对应应用查看。": "Sent. Check the app you forward to.",
        "操作失败，请重试": "Something went wrong. Try again.",
        "在企业微信群里添加群机器人，复制它的 Webhook 地址。": "Add a group bot in a WeCom group and copy its webhook URL.",
        "在 Server酱 网站用微信登录，复制 SendKey。消息会经过 Server酱 的服务器，再发到你的微信。": "Sign in to ServerChan with WeChat and copy your SendKey. Messages pass through ServerChan's servers before reaching your WeChat.",
        "在飞书群里添加自定义机器人，复制 Webhook。开启了签名校验才需要填密钥。": "Add a custom bot in a Feishu group and copy its webhook. Enter the secret only if signature verification is on.",
        "在钉钉群里添加自定义机器人，复制 Webhook。安全设置选“加签”时才需要填密钥。": "Add a custom bot in a DingTalk group and copy its webhook. Enter the secret only if you chose signing as the security setting.",
        "QQ、163 等邮箱要填“授权码”，不是登录密码。": "Providers such as QQ and 163 need an app password, not your sign-in password.",
        "SIM 类型": "SIM type",
        "硬件 SIM": "Physical SIM",
        "PC 桥接": "PC bridge",
        "群晖": "Synology",
        "飞牛": "fnOS",
        "WiFi 名称": "WiFi name",
        "WiFi 密码": "WiFi password",
        "WiFi 信号": "WiFi signal",
        "蜂窝数据": "Cellular data",
        "已关闭（只走 WiFi）": "Off (WiFi only)",
        "4G 用量（本次开机）": "Cellular usage (this boot)",
        "设备自己报告的用量，不是运营商账单；应当一直为 0。": "Reported by the device, not your carrier bill. It should stay at 0.",
        "已设置，留空不修改": "Set. Leave blank to keep it.",
        "开放网络可留空": "Leave blank for an open network",
        "保存 WiFi": "Save WiFi",
        "已保存，等设备应用": "Saved. Waiting for the device to apply it.",
        "这台设备没有 WiFi。": "This device doesn't have WiFi.",
        "WiFi 保存失败，请重试": "Couldn't save WiFi. Try again.",
        "WiFi 名称最长 32 字节，密码要 8 到 63 位": "WiFi name can be up to 32 bytes; the password must be 8 to 63 characters",
        "当前网络": "Network",
        "网线": "Ethernet",
        "更新脚本": "Update device script",
        "更新设备脚本？": "Update device script?",
        "将把 %@ 从 %@ 更新到 %@。更新时设备会重启，期间这张卡暂时不能打电话和收发短信。":
            "This updates %@ from %@ to %@. The device restarts during the update, so this SIM can't make calls or send and receive messages for a while.",
        "继续": "Continue",
        "再次确认": "Confirm again",
        "一键更新可能会失败。失败后设备可能无法联网，只能联系管理员用电脑重新烧录才能恢复。确定要更新吗？":
            "The update may fail. If it does, the device may lose its connection and can only be recovered by an administrator using a computer. Update anyway?",
        "仍要更新": "Update anyway",
        "更新失败，请重试": "Update failed. Try again.",
        "已发送更新指令": "Update request sent",
        "已是最新版本": "Up to date",
        "暂无可用更新": "No update available",
        "这台设备的脚本太旧，需要联系管理员用电脑更新。": "This device's script is too old. An administrator needs to update it using a computer.",
        "设备不在线，暂时不能更新。": "The device is offline and can't be updated right now.",
        "等待设备响应…": "Waiting for the device…",
        "正在检查更新…": "Checking for updates…",
        "设备正在通话或发短信，稍后再更新。": "The device is busy with a call or message and will update later.",
        "已下载，等设备空闲后重启安装。": "Downloaded. It will restart and install when idle.",
        "正在重启安装…": "Restarting to install…",
        "上次更新失败。": "The last update failed.",
        // —— 一键重启
        "一键重启": "Restart device",
        "确认重启这台 SIM？": "Restart this SIM?",
        "重启": "Restart",
        "重启期间这张卡暂时不能打电话和收发短信。": "This SIM can't make calls or send and receive messages while it restarts.",
        "已发送重启请求，设备空闲后会重启": "Restart request sent; the device will restart when idle",
        "重启请求发送失败，请重试": "Couldn't send the restart request. Try again.",
        "已请求重启，等设备空闲后执行": "Restart requested; waiting for the device to be idle",
        "这台设备的脚本太旧，先更新脚本再重启。": "This device's script is too old; update it before restarting.",
        "设备不在线，暂时不能重启。": "The device is offline and can't be restarted right now.",
        "有脚本更新，先更新脚本；设备装好后会自动重启。": "A script update is available. Update first; the device restarts by itself.",
        "出口网络": "Egress network",
        // —— 诊断日志
        "诊断日志": "Diagnostic logs", "上传日志": "Log upload", "上传中": "Uploading", "已关": "Off",
        "30 分钟": "30 min", "2 小时": "2 hours", "24 小时": "24 hours",
        "关闭上传": "Stop uploading", "立即上传最近日志": "Upload recent logs now",
        "开着时板子每分钟把脚本日志传到服务器，到点自动关。通话中不传，结束后补上。电话号码只留后 4 位，短信内容和密码不会上传。日志保留 7 天。":
            "While on, the board sends its script logs to the server every minute and stops automatically when time is up. Nothing is sent during a call; it catches up afterwards. Phone numbers keep only the last 4 digits; message text and passwords are never uploaded. Logs are kept for 7 days.",
        "已请求，板子在线时马上上传": "Requested; the board uploads as soon as it's online",
        "只看警告和错误": "Warnings and errors only", "日志": "Logs", "还没有日志": "No logs yet",
        "加载更早的": "Load earlier", "删除已上传的日志": "Delete uploaded logs",
        "删除这台设备已上传的全部日志？": "Delete all uploaded logs for this device?",
        "到 %@ 自动关": "Stops at %@",
        "添加失败，请检查 IMEI 与手机号后重试": "Couldn't add it; check the IMEI and phone number and try again.",
        "添加失败，请检查 IMEI 与验证码后重试": "Couldn't add it; check the IMEI and verification code and try again.",
        "每台 SIM 的接听设置只对这台生效；短信 / 通话 / 语音列表可在各页顶部按 SIM 筛选（也可选「全部 SIM」）。发出的短信走上面选中的这张。": "These answering settings apply to this SIM only. The SMS / call / voicemail lists can be filtered by SIM at the top of each page (or show all). Outgoing messages go through the SIM selected above.",
        // —— 通讯录
        "还没有联系人": "No contacts yet",
        "点右上角「+」把号码存成联系人，或先收发一条短信。": "Tap “+” in the top-right to save a number as a contact, or send or receive a message first.",
        "通过 SIM 拨打": "Call via SIM", "删除联系人": "Delete contact",
        "联系人": "Contact", "新建联系人": "New Contact",
        "备注名": "Name", "号码": "Number", "号码（含 + 国家码）": "Number (with + country code)",
    ]
}

struct SMS: Codable, Identifiable {
    let id: String
    let number: String
    let body: String
    let direction: String
    let status: String
    let created_at: String
    /// 这条短信属于哪台网关。老服务端 / 老缓存没有这个键时为 nil，一律当作设备 1。
    let device_id: Int?
    /// 进回收站的时间（秒）；没删为 nil。同步带回来的已删除短信只用来从列表里拿掉。
    var deleted_at: Double? = nil
    /// 在定时静音 / 关机时段里收到的（mute / poweroff）；平时为 nil。
    var quiet: String? = nil
}

extension SMS {
    var statusText: String {
        switch status {
        case "received": return L("已收到")
        case "queued": return L("排队等待设备（10分钟内有效）")
        case "dispatching": return L("设备已领取，等待结果")
        case "submitted": return L("已提交运营商 · 未确认送达")
        case "delivered": return L("已送达")
        case "undelivered": return L("未送达 · 运营商报告投递失败")
        case "unknown": return L("结果不确定 · 请核实后再决定重发")
        case "failed": return L("发送失败")
        case "expired": return L("已过期，未发送")
        default: return L("旧测试记录 · 未发送")
        }
    }
    /// 服务端时间（UTC ISO8601 微秒）。与 CallRecord.date 同一套解析口径。
    var date: Date? {
        guard created_at.count >= 19 else { return nil }
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime]
        return parser.date(from: String(created_at.prefix(19)) + "+00:00")
    }
}

struct CallRecord: Codable, Identifiable {
    let id: String
    let number: String
    let direction: String
    let state: String
    let source_time: String?
    let created_at: String
    /// 这条通话事件属于哪台网关。缺省（老服务端 / 老缓存）一律当作设备 1。
    let device_id: Int?
    /// 在定时静音时段里的来电（mute）；平时为 nil。
    var quiet: String? = nil
}

extension CallRecord {
    var stateText: String {
        switch state {
        case "ringing": return direction == "incoming" ? L("来电响铃中") : L("正在呼出")
        case "answered": return L("已接听")
        case "ended": return L("已挂断")
        case "missed": return L("未接来电")
        default: return L("通话事件")
        }
    }
    /// 列表里显示的状态：静音时段的来电后面标一句。
    var listText: String { quiet == nil ? stateText : stateText + " · " + L("静音期间") }
    /// 事件时间（服务端是 UTC 的 ISO8601 微秒格式）。截到秒再补 +00:00 再解析；解析不出来就不显示时间。
    var date: Date? {
        guard created_at.count >= 19 else { return nil }
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime]
        return parser.date(from: String(created_at.prefix(19)) + "+00:00")
    }
    var timeText: String {
        date.map { $0.formatted(date: .abbreviated, time: .shortened) } ?? created_at
    }
}

private enum Credentials {
    /// API 会话 token 用的 Keychain 服务名。
    static let apiService = "SimVoice.API"
    /// 「记住密码」用的 Keychain 服务名：和会话 token 分开存，互不影响。
    static let loginService = "SimVoice.Login"
    static func query(_ account: String, service: String = apiService) -> [String: Any] {
        [kSecClass as String:kSecClassGenericPassword, kSecAttrService as String:service, kSecAttrAccount as String:account]
    }
    /// 上一次读取是否因为手机锁着（Keychain 不可读）而失败。
    /// 锁屏时被 VoIP 推送 / 后台刷新唤起的进程读不到 token，不能当成「没登录」。
    private(set) static var lastReadLocked = false
    static func read(_ account: String, service: String = apiService) -> String {
        var q = query(account, service: service)
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(q as CFDictionary, &result)
        lastReadLocked = status == errSecInteractionNotAllowed
        guard status == errSecSuccess, let data = result as? Data else { return "" }
        return String(data:data, encoding:.utf8) ?? ""
    }
    /// 旧版本存成「仅解锁时可读」：锁屏被唤起时读不到，App 回前台就显示登录页。
    /// 改成「首次解锁后可读」（和语音凭据一致），旧条目读到时顺手迁移。
    static func migrateAccessibility(_ account: String, service: String = apiService) {
        let attrs: [String:Any] = [kSecAttrAccessible as String:kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly]
        SecItemUpdate(query(account, service: service) as CFDictionary, attrs as CFDictionary)
    }
    static func save(_ token: String, account: String, service: String = apiService) -> Bool {
        let q = query(account, service: service)
        let attrs: [String:Any] = [kSecValueData as String:Data(token.utf8), kSecAttrAccessible as String:kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly]
        let update = SecItemUpdate(q as CFDictionary, attrs as CFDictionary)
        if update == errSecItemNotFound { return SecItemAdd(q.merging(attrs) { _, new in new } as CFDictionary, nil) == errSecSuccess }
        return update == errSecSuccess
    }
    /// 退出登录/会话过期时删掉 Keychain 里的 token。
    static func delete(_ account: String, service: String = apiService) {
        SecItemDelete(query(account, service: service) as CFDictionary)
    }
}

/// 「记住密码」要保存的内容：邮箱 + 密码（只存 Keychain，不写 UserDefaults）。
private struct SavedLogin: Codable {
    let email: String
    let password: String
}

private enum SavedLoginStore {
    private static let account = "primary"
    static func load() -> SavedLogin? {
        let raw = Credentials.read(account, service: Credentials.loginService)
        guard !raw.isEmpty, let data = raw.data(using: .utf8) else { return nil }
        Credentials.migrateAccessibility(account, service: Credentials.loginService)
        return try? JSONDecoder().decode(SavedLogin.self, from: data)
    }
    static func save(_ login: SavedLogin) {
        guard let data = try? JSONEncoder().encode(login), let raw = String(data: data, encoding: .utf8) else { return }
        _ = Credentials.save(raw, account: account, service: Credentials.loginService)
    }
    static func clear() {
        Credentials.delete(account, service: Credentials.loginService)
    }
}
private struct SyncPage: Decodable { let items: [SMS]; let cursor: Int; let more: Bool }
private struct MessageTrashReply: Decodable { let deleted: Int; let skipped: Int }
private struct MessageTrashPage: Decodable { let items: [SMS]; let keep_days: Int? }
private struct CallPage: Decodable { let items: [CallRecord]; let cursor: Int; let more: Bool }
private struct ContactsPage: Decodable { let items: [ContactRecord] }
/// POST /v1/auth/login|register 的响应。token 只在这里出现一次，存 Keychain。
private struct AuthSession: Decodable {
    let token: String
    let email: String
    let role: String
    let expires_at: Double?
}
private struct GatewayStatus: Decodable { let device_connected: Bool; let sms_enabled: Bool
    /// 设备心跳带来的 SIM MCC（IMSI 前 3 位）；老服务端没有这个字段时为 nil。
    let sim_mcc: String? }
// 常规刷新（Store.refresh()）顺带拉一次录音列表时用；
// 只解出通知判定需要的字段，服务端返回的其它字段会被忽略。
private struct TranscriptRow: Decodable {
    let id: String
    let transcript_status: String?
    let number: String
    let transcript: String?
}
// 服务端设备注册表里的一台网关（GET /v1/devices）。**不含 token**（凭据只在下发时才出现）。
struct DeviceInfo: Codable, Identifiable, Hashable {
    let id: Int
    let name: String
    let location: String?
    let capabilities: [String]?
    let online: Bool
    let mcc: String?
    let mnc: String?
    let own: String?
    /// 网关硬件号（15 位 IMEI）；老服务端 / 读不到时为 nil。
    let imei: String?
    let last_seen: Double?
    let is_default: Bool
    /// 打电话用哪台网关：`sip_endpoint` = Asterisk 里的 SIP 端点（设备 1 是 1001）；
    /// `dial_prefix` = 拨号时在号码前加的那一位（空 = 不加 = 走历史路径）。
    let sip_endpoint: String?
    let dial_prefix: String?
    /// 语音线路：`route` = 当前线路（us1/us2），`routes` = 可选线路，`sip_host` = 这张卡打电话连哪台服务器。
    let route: String?
    let routes: [String]?
    /// 线路显示名（主控按 DNS 节点名给：us1 → US）；老主控没有这项。
    let route_labels: [String: String]?
    let sip_host: String?
    /// 网关是否已连上选中的线路；nil = 网关脚本太旧，没有上报。
    let route_ready: Bool?
    /// 刚因连不上而自动切回时，是连不上的线路（us1/us2）；其余时候为 nil。
    let route_failed: String?
    /// 中转：`relay` = 这张卡勾了「经中转」，`relay_available` = 机主在中转程序里登录过（有中转机），
    /// `relay_name` = 中转机名字（例如「阿里云北京」），
    /// `relay_down` = 勾了但中转机暂时停了，主控已让板子直连所选节点（恢复后自动切回）。
    let relay: Bool?
    let relay_available: Bool?
    let relay_name: String?
    let relay_down: Bool?
    /// `relay_fallback` = 没勾中转，但直连连不上，主控临时让它经中转（一小时后再试直连）。
    let relay_fallback: Bool?
    /// 网关脚本版本；老服务端或没上报时为 nil。
    let version: String?
    /// 硬件型号：`model_name` 由服务器给出（如「合宙 Air780EHV」），新品牌不用更新 App。
    let model: String?
    let model_name: String?
    /// 设备当前使用的网络：cellular / wifi / ethernet / usb。
    let net: String?
    /// 一键更新：能否用 App 更新、有没有新版本、设备是否还没取走指令、设备上报的进度。
    let update_supported: Bool?
    let update_available: Bool?
    let latest_version: String?
    let update_pending: Bool?
    /// 一键重启：是否已请求、脚本是否够新（旧脚本不显示按钮）。
    let reboot_pending: Bool?
    let reboot_supported: Bool?
    let ota_state: String?
    /// 硬件 SIM（physical）还是 eSIM（esim）。
    let sim_type: String?
    /// 设备硬件支持的网络；PC 桥接所在的系统（windows/macos/linux/synology/fnos）。
    let net_caps: [String]?
    let bridge_os: String?
    /// 配置给设备的 WiFi；密码不会返回，只知道有没有设置、设备应用了没有。
    let wifi_ssid: String?
    let wifi_secured: Bool?
    let wifi_pending: Bool?
    /// 最近一次线路测速（板子 → 当前网络 → 所选服务器）；没测过或服务端太旧为 nil。
    let route_test: RouteTest?
    /// 只走 WiFi 的板子（Air8000W）：WiFi 信号（dBm）和设备报告的 4G 用量；别的板子为 nil。
    let wifi_rssi: Int?
    let cell_usage: CellUsage?
    /// 支持上网方式协议 v1（Air8000W 2.1.0 起）：显示新的「上网方式」页。
    let network_api: Bool?
    /// 诊断日志（2.3.0 起）：脚本是否支持；上传开关到期时间（秒，关着为 nil）。
    let log_supported: Bool?
    let log_until: Double?
    /// 定时关机（脚本 2.4.5 起）：板子是否支持；现在是不是按计划关着手机网络、从什么时候起。
    let quiet_off_supported: Bool?
    let quiet_fly: Bool?
    let quiet_fly_at: Double?
    /// 出口网络：板子连主控用的公网 IP 和运营商（主控离线查 ASN）；没记录过为 nil。
    let egress: Egress?
    /// 这张 SIM 是否真能通话：心跳通，并且已注册到选中的线路。只有短信能力或脚本太旧时只看心跳。
    var connected: Bool { online && route_ready != false }
}
private struct DevicesPage: Decodable { let items: [DeviceInfo] }

/// 只走 WiFi 的板子报告的 4G 用量（字节）：本次开机和记录以来合计。设备自己数的，不是运营商账单。
struct Egress: Codable, Hashable {
    let ip: String
    let asn: Int?
    let cc: String?
    let isp_zh: String?
    let isp_en: String?
    /// 「中国移动 · AS56047 · 203.0.113.4」；查不到运营商时只显示 IP。
    var label: String {
        var parts: [String] = []
        if let name = (L10n.code == "en" ? isp_en : isp_zh), !name.isEmpty { parts.append(name) }
        if let asn { parts.append("AS\(asn)") }
        parts.append(ip)
        return parts.joined(separator: " · ")
    }
}
struct CellUsage: Codable, Hashable {
    let up: Int
    let down: Int
    let total_up: Int
    let total_down: Int
    let data_off: Bool?
}

/// 板子上报的线路测速：连发 20 个 SIP 保活包，按回应算丢包和往返时间。score 0–100 由服务器算。
struct RouteTest: Codable, Hashable {
    let route: String?
    let net: String?
    let sent: Int
    let received: Int
    let loss: Double
    let avg: Int?
    let max: Int?
    let score: Int
    let at: Double?
}

/// 测速条：分数从红（0）经黄到绿（100）连续过渡。颜色自己算，不用系统色。
struct RouteTestBar: View {
    let test: RouteTest?
    let currentRoute: String?
    /// 刚切了线路：从这时起等新的测速结果，期间显示已等秒数，不显示老结果。
    var pendingSince: Date? = nil
    /// 板子是否已连上新线路：没连上时提示「连上后自动测速」。
    var routeReady: Bool? = nil
    /// 手动测速：按下的本机时间（倒计时用）和服务器记下的请求时间（判断结果是不是这次测的）。
    var manualStarted: Date? = nil
    var manualSince: Date? = nil
    var manualFailed = false
    /// 测速按钮能不能点；不能点时显示原因。
    var canTest = false
    var testHint: String? = nil
    var onTest: (() -> Void)? = nil

    /// 手动测速时长：板子发 50 个包、每 200 ms 一个。
    static let manualSeconds = 10.0
    @ObservedObject private var lang = LanguageManager.shared

    private func color(_ score: Int) -> Color {
        Color(hue: Double(Swift.max(0, Swift.min(100, score))) / 100 * 0.33, saturation: 0.85, brightness: 0.85)
    }

    private func verdict(_ score: Int) -> String {
        score >= 75 ? lang.t("线路好") : (score >= 45 ? lang.t("线路一般") : lang.t("线路差"))
    }

    /// 测速结果是不是这条线路、在 since 之后测的。
    static func isFresh(_ test: RouteTest?, route: String?, since: Date) -> Bool {
        guard let test, let at = test.at, let route, test.route == route else { return false }
        return at >= since.timeIntervalSince1970 - 2
    }

    var body: some View {
        if let manualStarted, let manualSince, !Self.isFresh(test, route: currentRoute, since: manualSince) {
            manual(started: manualStarted)
        } else if let pendingSince, !Self.isFresh(test, route: currentRoute, since: pendingSince) {
            waiting(since: pendingSince)
        } else {
            result
        }
    }

    private var testButton: some View {
        Button(lang.t("测速")) { onTest?() }
            .buttonStyle(.bordered)
            .controlSize(.small)
            .disabled(!canTest || onTest == nil || manualStarted != nil)
    }

    /// 手动测速进行中：前 10 秒倒计时，进度条随时间走满；之后等结果上报。
    private func manual(started: Date) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(lang.t("线路测速"))
                Spacer()
                testButton
            }
            TimelineView(.periodic(from: .now, by: 0.2)) { context in
                let elapsed = context.date.timeIntervalSince(started)
                let fraction = Swift.min(1, Swift.max(0, elapsed / Self.manualSeconds))
                VStack(alignment: .leading, spacing: 6) {
                    GeometryReader { proxy in
                        ZStack(alignment: .leading) {
                            Capsule().fill(Color.secondary.opacity(0.2))
                            Capsule().fill(Color.secondary.opacity(0.6))
                                .frame(width: Swift.max(8, proxy.size.width * CGFloat(fraction)))
                        }
                    }
                    .frame(height: 8)
                    Group {
                        if elapsed < Self.manualSeconds {
                            Text("\(lang.t("正在测速，还剩")) \(Int((Self.manualSeconds - elapsed).rounded(.up))) \(lang.t("秒"))")
                        } else {
                            Text("\(lang.t("测完了，正在等结果，已等")) \(Int(elapsed - Self.manualSeconds)) \(lang.t("秒"))")
                        }
                    }
                    .font(.caption)
                    .foregroundStyle(.secondary)
                }
            }
        }
        .padding(.vertical, 2)
    }

    private func waiting(since: Date) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(lang.t("线路测速"))
                Spacer()
                testButton
            }
            Capsule().fill(Color.secondary.opacity(0.2)).frame(height: 8)
            TimelineView(.periodic(from: .now, by: 1)) { context in
                let waited = Int(context.date.timeIntervalSince(since))
                VStack(alignment: .leading, spacing: 2) {
                    Text("\(lang.t(routeReady == true ? "正在测速，已等" : "连上新线路后自动测速，已等")) \(waited) \(lang.t("秒"))")
                    if waited >= 60 {
                        Text(lang.t("板子网络慢，测速结果可能要几分钟才到"))
                    }
                }
                .font(.caption)
                .foregroundStyle(.secondary)
            }
        }
        .padding(.vertical, 2)
    }

    private var result: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(lang.t("线路测速"))
                Spacer()
                if let test {
                    Text("\(deviceNetworkLabel(test.net)) → \(voiceRouteLabel(test.route ?? "", lang))  \(verdict(test.score))")
                        .foregroundStyle(color(test.score))
                        .font(.subheadline.weight(.semibold))
                }
                testButton
            }
            if manualFailed {
                Text(lang.t("这次没测成：板子可能在通话、没连上，或网络太差"))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            if let testHint {
                Text(testHint)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            if let test {
                GeometryReader { proxy in
                    ZStack(alignment: .leading) {
                        Capsule().fill(Color.secondary.opacity(0.2))
                        Capsule().fill(color(test.score))
                            .frame(width: Swift.max(8, proxy.size.width * CGFloat(test.score) / 100))
                    }
                }
                .frame(height: 8)
                .accessibilityLabel("\(lang.t("线路测速")) \(test.score)/100")
                Text(detail(test))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                if let currentRoute, let tested = test.route, tested != currentRoute {
                    Text(lang.t("测速结果不是当前线路，换线路后会重新测"))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            } else {
                Text(lang.t("还没测过，板子上线后会自动测"))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .padding(.vertical, 2)
    }

    private func detail(_ test: RouteTest) -> String {
        var parts = ["\(lang.t("丢包")) \(String(format: "%.0f", test.loss))%"]
        if let avg = test.avg { parts.append("\(lang.t("平均")) \(avg) ms") }
        if let max = test.max { parts.append("\(lang.t("最慢")) \(max) ms") }
        if let at = test.at {
            let formatter = RelativeDateTimeFormatter()
            formatter.locale = Locale(identifier: L10n.code == "en" ? "en_US" : "zh_CN")
            parts.append(formatter.localizedString(for: Date(timeIntervalSince1970: at), relativeTo: Date()))
        }
        return parts.joined(separator: " · ")
    }
}

/// 设备当前网络的显示名。未上报的老脚本显示「未上报」。
@MainActor func deviceNetworkLabel(_ net: String?) -> String {
    switch net {
    case "cellular": return "4G"
    case "wifi": return "WiFi"
    case "ethernet": return LanguageManager.shared.t("网线")
    case "usb": return "USB"
    default: return LanguageManager.shared.t("未上报")
    }
}

/// SIM 类型的显示名。
@MainActor func simTypeLabel(_ type: String?) -> String {
    switch type {
    case "physical": return LanguageManager.shared.t("硬件 SIM")
    case "esim": return "eSIM"
    default: return LanguageManager.shared.t("未上报")
    }
}

/// PC 桥接所在系统的显示名；没走 USB 桥接时显示未连接。
@MainActor func bridgeSystemLabel(_ system: String?) -> String {
    switch system {
    case "windows": return "Windows"
    case "macos": return "macOS"
    case "linux": return "Linux"
    case "synology": return LanguageManager.shared.t("群晖")
    case "fnos": return LanguageManager.shared.t("飞牛")
    default: return LanguageManager.shared.t("未连接")
    }
}

/// 配置设备的 WiFi。设备硬件没有 WiFi 时只显示说明，不让填。
struct DeviceWiFiRows: View {
    @ObservedObject private var store = Store.shared
    @ObservedObject private var lang = LanguageManager.shared
    let device: DeviceInfo
    @State private var ssid = ""
    @State private var password = ""

    private var supported: Bool { device.net_caps?.contains("wifi") == true }
    private var inputValid: Bool {
        let name = ssid.utf8.count
        let secret = password.utf8.count
        return name <= 32 && (secret == 0 || (8...63).contains(secret))
    }
    private var changed: Bool { ssid != (device.wifi_ssid ?? "") || !password.isEmpty }

    var body: some View {
        if supported {
            TextField(lang.t("WiFi 名称"), text: $ssid)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
            SecureField(device.wifi_secured == true ? lang.t("已设置，留空不修改") : lang.t("开放网络可留空"),
                        text: $password)
            if !inputValid {
                Text(lang.t("WiFi 名称最长 32 字节，密码要 8 到 63 位")).font(.footnote).foregroundStyle(Color.red)
            }
            Button(lang.t("保存 WiFi")) {
                let newPassword: String? = password.isEmpty ? nil : password
                Task {
                    await store.saveDeviceWiFi(id: device.id, ssid: ssid, password: newPassword)
                    password = ""
                }
            }
            .disabled(!inputValid || !changed || store.busy || !store.connected)
            .onAppear { ssid = device.wifi_ssid ?? "" }
            if device.wifi_pending == true {
                Text(lang.t("已保存，等设备应用")).font(.footnote).foregroundStyle(.secondary)
            }
            if let rssi = device.wifi_rssi {
                AdaptiveLabeledValue(title: lang.t("WiFi 信号"), trailingInStack: true) {
                    Text("\(rssi) dBm").foregroundStyle(.secondary)
                }
            }
            if let usage = device.cell_usage {
                if usage.data_off == true {
                    AdaptiveLabeledValue(title: lang.t("蜂窝数据"), trailingInStack: true) {
                        Text(lang.t("已关闭（只走 WiFi）")).foregroundStyle(.secondary)
                    }
                }
                let used = usage.up + usage.down
                AdaptiveLabeledValue(title: lang.t("4G 用量（本次开机）"), trailingInStack: true) {
                    Text(ByteCountFormatter.string(fromByteCount: Int64(used), countStyle: .file))
                        .foregroundStyle(used > 0 ? Color.red : Color.secondary)
                }
            }
        }
    }
}

// MARK: - 上网方式（协议 v1，Air8000W 2.1.0 起；见 README.md 5.4）

struct NetLink: Decodable, Hashable {
    let state: String?
    let at: Double?
    let reason: String?
    let ssid: String?
    let rssi: Int?
    let os: String?
}
struct NetState: Decodable, Hashable {
    let active: String?
    let mode: String?
    let cell: String?
    let cell_source: String?
    let rev: Int?
    let links: [String: NetLink]?
}
struct NetCommand: Decodable, Hashable {
    let id: String?
    let kind: String?
    let phase: String?
    let reason: String?
    let at: Double?
}
struct NetScanItem: Decodable, Hashable {
    let ssid: String
    let rssi: Int?
    let ch: Int?
}
struct NetSim: Decodable, Hashable {
    let tail: String?
    let cell: String?
}
struct NetworkInfo: Decodable {
    let supported: Bool
    let online: Bool?
    let state: NetState?
    let sim: NetSim?
    let wifi_ssid: String?
    let command: NetCommand?
    let last_result: NetCommand?
    let scan: [NetScanItem]?
    let scan_at: Double?
    let has_wifi: Bool?
}
struct NetErrorReply: Decodable { let error: String?; let code: String? }

/// 原因码 → 给用户看的话（主控和板子共用一套码，见协议文档）。
func netReasonText(_ code: String?) -> String? {
    switch code {
    case "no_bridge": return L("没检测到桥接")
    case "bridge_no_internet": return L("桥接在，但经它到不了服务器")
    case "no_sim": return L("没有 SIM 卡")
    case "sim_not_ready": return L("SIM 卡还没就绪")
    case "card_forbid": return L("这张卡禁止 4G 上网")
    case "card_off": return L("这张卡的 4G 上网已关闭")
    case "wifi_not_configured": return L("还没配置 Wi‑Fi")
    case "wifi_auth_failed": return L("连不上这个 Wi‑Fi：密码不对，或路由器拒绝了板子（可试试 2.4 GHz、WPA2）")
    case "wifi_no_ip": return L("连上了 Wi‑Fi，但没拿到 IP 地址")
    case "wifi_not_found": return L("没搜到这个 Wi‑Fi")
    case "no_server": return L("这条线到不了服务器")
    case "busy_call": return L("板子正在通话，挂断后再试")
    case "need_other_link": return L("现在没有可用的 Wi‑Fi 或桥接，关闭 4G 会失联")
    case "scan_while_wifi": return L("板子正连着 Wi‑Fi，暂不支持远程扫描，请直接输入 Wi‑Fi 名称")
    case "timeout", "expired": return L("超时没完成，已保持原来的方式")
    case "rolled_back": return L("切过去后验证没通过，已自动恢复原来的方式")
    case "superseded": return L("被新的操作取代了")
    case "busy": return L("上一个操作还没完成")
    case "offline": return L("设备不在线")
    case "unsupported": return L("这台设备的脚本还不支持，请先升级")
    case "invalid": return L("参数不对")
    case "no_wifi": return L("这块板子没有 Wi‑Fi 功能")
    default: return nil
    }
}

@MainActor func netLinkName(_ net: String) -> String {
    switch net {
    case "wifi": return "Wi‑Fi"
    case "usb": return LanguageManager.shared.t("桥接（电脑 / NAS）")
    case "cellular": return "4G"
    default: return LanguageManager.shared.t("没有网络")
    }
}

struct DeviceNetworkView: View {
    @ObservedObject private var store = Store.shared
    @ObservedObject private var lang = LanguageManager.shared
    let device: DeviceInfo
    @State private var info: NetworkInfo?
    @State private var message: String?
    @State private var working = false
    @State private var ssid = ""
    @State private var password = ""
    @State private var openNetwork = false
    @State private var turnOffCellAfter = false
    @State private var confirmCellOff = false
    @State private var pendingCell = ""

    private var state: NetState? { info?.state }
    private var link: (String) -> NetLink? { { state?.links?[$0] } }
    private var cell: String { state?.cell ?? "allow" }
    private var commandRunning: Bool { info?.command != nil }
    /// 780 没有 Wi‑Fi：Wi‑Fi 相关选项全部置灰并说明原因。
    private var hasWifi: Bool { info?.has_wifi ?? (link("wifi")?.state != "unsupported") }

    var body: some View {
        List {
            Section {
                if info?.online == false {
                    Text(lang.t("设备不在线，显示的是最后一次上报的状态。")).font(.footnote).foregroundStyle(.secondary)
                }
                ForEach(["wifi", "usb", "cellular"], id: \.self) { net in
                    linkRow(net)
                }
                Picker(lang.t("主用线路"), selection: Binding(
                    get: { state?.mode ?? "auto" },
                    set: { mode in submit(["mode": mode]) })) {
                    Text(hasWifi ? lang.t("自动（Wi‑Fi > 桥接 > 4G）") : lang.t("自动（桥接 > 4G）")).tag("auto")
                    Text(hasWifi ? lang.t("Wi‑Fi 优先") : lang.t("Wi‑Fi 优先（这块板子没有 Wi‑Fi）")).tag("wifi").disabled(!hasWifi)
                    Text(lang.t("桥接优先")).tag("usb")
                    Text(lang.t("4G 优先")).tag("cellular").disabled(cell != "allow")
                }
                .disabled(working || commandRunning)
            }

            Section {
                Picker(lang.t("4G 上网"), selection: Binding(
                    get: { cell },
                    set: { value in
                        if value == cell { return }
                        if value != "allow" && cell == "allow" { pendingCell = value; confirmCellOff = true; return }
                        submit(["cell": value], suffix: cell == "forbid" || value == "forbid" ? "sim" : "")
                    })) {
                    Text(lang.t("允许")).tag("allow")
                    Text(lang.t("关闭")).tag("off")
                    Text(lang.t("禁止（没流量的卡）")).tag("forbid")
                }
                .disabled(working || commandRunning || info?.sim == nil)
                if info != nil && info?.sim == nil {
                    Text(lang.t("没有识别到 SIM 卡。")).font(.footnote).foregroundStyle(.secondary)
                }
                if let usage = device.cell_usage {
                    AdaptiveLabeledValue(title: lang.t("4G 用量（本次开机）"), trailingInStack: true) {
                        Text(ByteCountFormatter.string(fromByteCount: Int64(usage.up + usage.down), countStyle: .file))
                            .foregroundStyle(.secondary)
                    }
                }
            } header: { Text(lang.t("这张卡的 4G")) }

            Section {
                if !hasWifi {
                    Text(lang.t("这块板子没有 Wi‑Fi 功能，只能用桥接或 4G 上网。"))
                        .font(.footnote).foregroundStyle(.secondary)
                }
                Group {
                if let current = info?.wifi_ssid {
                    AdaptiveLabeledValue(title: lang.t("已配置"), trailingInStack: true) {
                        Text(current).foregroundStyle(.secondary)
                    }
                }
                if state?.active != "wifi" {
                    Button(lang.t("扫描附近 Wi‑Fi")) { submit([:], suffix: "scan") }
                        .disabled(working || commandRunning)
                }
                ForEach(info?.scan ?? [], id: \.self) { item in
                    Button {
                        ssid = item.ssid
                    } label: {
                        HStack {
                            Text(item.ssid)
                            Spacer()
                            Text(scanDetail(item)).foregroundStyle(.secondary).font(.footnote)
                        }
                    }
                }
                TextField(lang.t("Wi‑Fi 名称"), text: $ssid)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                Toggle(lang.t("开放网络（没有密码）"), isOn: $openNetwork)
                if !openNetwork {
                    SecureField(ssid == (info?.wifi_ssid ?? "") ? lang.t("留空＝保留原密码") : lang.t("密码（8–63 位）"),
                                text: $password)
                }
                if cell == "allow" {
                    Toggle(lang.t("连上后关闭 4G（只走 Wi‑Fi / 桥接）"), isOn: $turnOffCellAfter)
                }
                Button(lang.t("让板子连这个 Wi‑Fi")) { connectWifi() }
                    .disabled(working || commandRunning || !wifiInputValid)
                }
                .disabled(!hasWifi)
            } header: { Text("Wi‑Fi") } footer: {
                Text(lang.t("只支持 2.4 GHz"))
            }

            if let command = info?.command {
                Section {
                    Text(phaseText(command)).foregroundStyle(.secondary)
                } header: { Text(lang.t("进行中")) }
            }
            if let last = info?.last_result {
                Section {
                    Text(resultText(last)).foregroundStyle(last.phase == "done" ? Color.secondary : Color.red)
                } header: { Text(lang.t("上一次操作")) }
            }
            if let message {
                Section { Text(message).foregroundStyle(Color.red) }
            }
        }
        .compactSections()
        .navigationTitle(lang.t("上网方式"))
        .navigationBarTitleDisplayMode(.inline)
        .task { await refreshLoop() }
        .alert(lang.t("关闭这张卡的 4G？"), isPresented: $confirmCellOff) {
            Button(lang.t("关闭"), role: .destructive) {
                submit(["cell": pendingCell], suffix: pendingCell == "forbid" ? "sim" : "")
            }
            Button(lang.t("取消"), role: .cancel) {}
        } message: {
            Text(hasWifi ? lang.t("只有 Wi‑Fi 或桥接正常时才能关。关闭后 Wi‑Fi 和桥接都断了，板子会离线，直到它们恢复。")
                 : lang.t("只有桥接正常时才能关。关闭后桥接断了，板子会离线，直到桥接恢复。"))
        }
    }

    private var wifiInputValid: Bool {
        let name = ssid.utf8.count
        if name < 1 || name > 32 { return false }
        if openNetwork { return true }
        let secret = password.utf8.count
        if secret == 0 { return ssid == (info?.wifi_ssid ?? "") }
        return (8...63).contains(secret)
    }

    private func linkRow(_ net: String) -> some View {
        let item = link(net)
        var detail: String
        switch item?.state {
        case "verified": detail = lang.t("能连上服务器")
        case "up": detail = lang.t("在线")
        case "connecting": detail = lang.t("连接中")
        case "idle", "absent": detail = lang.t("没连上")
        case "blocked": detail = lang.t("不能用")
        case "failed": detail = lang.t("失败")
        case "unsupported": detail = lang.t("这块板不支持")
        default: detail = lang.t("未上报")
        }
        if net == "wifi", let name = item?.ssid { detail += " · " + name }
        if net == "wifi", let rssi = item?.rssi { detail += " · \(rssi) dBm" }
        if net == "usb", let os = item?.os { detail += " · " + bridgeSystemLabel(os) }
        var reason = netReasonText(item?.reason)
        if let text = reason, ["idle", "absent", "blocked"].contains(item?.state ?? "") { detail = text; reason = nil }
        return VStack(alignment: .leading, spacing: 2) {
            AdaptiveLabeledValue(title: netLinkName(net), trailingInStack: true) {
                Text(detail).foregroundStyle(state?.active == net ? Color.green : Color.secondary)
            }
            if let reason {
                Text(reason).font(.footnote).foregroundStyle(.secondary)
            }
        }
    }

    private func scanDetail(_ item: NetScanItem) -> String {
        var parts: [String] = []
        if let rssi = item.rssi { parts.append("\(rssi) dBm") }
        if let ch = item.ch { parts.append(ch <= 14 ? "2.4 GHz" : lang.t("5 GHz（连不了）")) }
        return parts.joined(separator: " · ")
    }

    private func phaseText(_ command: NetCommand) -> String {
        switch command.phase {
        case "received": return lang.t("板子已收到")
        case "waiting_idle": return lang.t("等通话结束")
        case "checking": return command.kind == "scan" ? lang.t("正在扫描") : lang.t("正在检测目标线路")
        case "switching": return lang.t("正在切换")
        case "verifying": return lang.t("正在确认能连上服务器")
        default: return lang.t("已发给板子，等它来取")
        }
    }

    private func resultText(_ result: NetCommand) -> String {
        if result.phase == "done" {
            switch result.kind {
            case "scan": return lang.t("扫描完成")
            case "precheck": return lang.t("检测通过")
            default: return lang.t("已切换完成")
            }
        }
        return netReasonText(result.reason) ?? lang.t("没成功，已保持原来的方式")
    }

    private func connectWifi() {
        var wifi: [String: Any] = ["ssid": ssid]
        if openNetwork { wifi["password"] = "" } else if !password.isEmpty { wifi["password"] = password }
        var body: [String: Any] = ["wifi": wifi]
        if turnOffCellAfter && cell == "allow" { body["cell"] = "off"; body["mode"] = "wifi" }
        submit(body)
        password = ""
    }

    private func submit(_ body: [String: Any], suffix: String = "") {
        Task {
            working = true
            message = await store.networkAction(id: device.id, suffix: suffix, body: body)
            working = false
            info = await store.loadNetwork(id: device.id) ?? info
        }
    }

    private func refreshLoop() async {
        while !Task.isCancelled {
            if let fresh = await store.loadNetwork(id: device.id) { info = fresh }
            // 有命令在跑时 2 秒刷一次，平时 10 秒。
            try? await Task.sleep(nanoseconds: (info?.command != nil ? 2 : 10) * 1_000_000_000)
        }
    }
}

struct DeviceLogLine: Decodable, Identifiable, Hashable {
    let id: Int
    let at: Double
    let t: String?
    let lv: String
    let line: String
}
/// 定时静音 / 关机（GET/POST /v1/devices/{id}/quiet）。星期 0=周一 … 6=周日；时间是 quiet_tz 时区的钟点。
struct QuietConfig: Codable, Equatable {
    var quiet_mode: String
    var quiet_start: String
    var quiet_end: String
    var quiet_days: [Int]
    var quiet_tz: String
    var quiet_tz_follow: Bool
    var quiet_answer: Bool
}
struct QuietWindow: Decodable, Equatable { let start: Double; let end: Double }
struct QuietStatus: Decodable {
    let config: QuietConfig
    let active: String?
    let until: Double?
    let current: [Double]?
    let skipped: Bool?
    let next: QuietWindow?
    let fly: Bool?
    let fly_at: Double?
    let poweroff_supported: Bool?
    /// 现在能不能选「关机」：走 4G 的卡、脚本太旧的板子不行，poweroff_block 是原因。
    let poweroff_allowed: Bool?
    let poweroff_block: String?
}

struct DeviceLogPage: Decodable {
    let items: [DeviceLogLine]
    let more: Bool
    let log_until: Double?
}

/// 诊断日志（2.3.0 起）：限时开关、立即上传、看板子传上来的脚本日志。
struct DeviceLogView: View {
    @ObservedObject private var store = Store.shared
    @ObservedObject private var lang = LanguageManager.shared
    let device: DeviceInfo
    @State private var lines: [DeviceLogLine] = []
    @State private var more = false
    @State private var until: Double?
    @State private var warningsOnly = false
    @State private var message: String?
    @State private var working = false
    @State private var confirmClear = false

    private var isOn: Bool { (until ?? 0) > Date().timeIntervalSince1970 }

    private var statusText: String {
        guard isOn, let until else { return lang.t("已关") }
        let date = Date(timeIntervalSince1970: until)
        let formatter = DateFormatter()
        formatter.dateFormat = Calendar.current.isDateInToday(date) ? "HH:mm" : "M/d HH:mm"
        return String(format: lang.t("到 %@ 自动关"), formatter.string(from: date))
    }

    var body: some View {
        List {
            Section {
                AdaptiveLabeledValue(title: lang.t("上传日志"), trailingInStack: true) {
                    Text(statusText).foregroundStyle(isOn ? Color.green : Color.secondary)
                }
                HStack(spacing: 8) {
                    durationButton(30, lang.t("30 分钟"))
                    durationButton(120, lang.t("2 小时"))
                    durationButton(1440, lang.t("24 小时"))
                }
                if isOn {
                    Button(lang.t("关闭上传"), role: .destructive) { act(body: ["minutes": 0]) }
                }
                Button {
                    act(suffix: "now", done: lang.t("已请求，板子在线时马上上传"))
                } label: {
                    Label(lang.t("立即上传最近日志"), systemImage: "arrow.up.doc")
                }
                if let message {
                    Text(message).font(.footnote).foregroundStyle(.orange)
                }
            }
            .disabled(working || !store.connected)

            Section {
                Toggle(lang.t("只看警告和错误"), isOn: $warningsOnly)
                if lines.isEmpty {
                    Text(lang.t("还没有日志")).foregroundStyle(.secondary)
                }
                ForEach(lines) { item in
                    VStack(alignment: .leading, spacing: 2) {
                        Text("\(item.t ?? timeText(item.at))  \(item.lv)")
                            .font(.caption2.monospaced()).foregroundStyle(levelColor(item.lv))
                        Text(item.line).font(.caption.monospaced()).textSelection(.enabled)
                    }
                }
                if more {
                    Button(lang.t("加载更早的")) { Task { await loadMore() } }
                }
            } header: { Text(lang.t("日志")) }

            if !lines.isEmpty {
                Section {
                    Button(lang.t("删除已上传的日志"), role: .destructive) { confirmClear = true }
                }
            }
        }
        .compactSections()
        .navigationTitle(lang.t("诊断日志"))
        .navigationBarTitleDisplayMode(.inline)
        .refreshable { await reload() }
        .task { await refreshLoop() }
        .onChange(of: warningsOnly) { _ in Task { await reload() } }
        .alert(lang.t("删除这台设备已上传的全部日志？"), isPresented: $confirmClear) {
            Button(lang.t("取消"), role: .cancel) {}
            Button(lang.t("删除"), role: .destructive) { act(suffix: "clear") }
        }
    }

    private func durationButton(_ minutes: Int, _ title: String) -> some View {
        Button(title) { act(body: ["minutes": minutes]) }
            .buttonStyle(.bordered)
            .frame(maxWidth: .infinity)
    }

    private func levelColor(_ level: String) -> Color {
        switch level {
        case "E": return .red
        case "W": return .orange
        default: return .secondary
        }
    }

    private func timeText(_ at: Double) -> String {
        let formatter = DateFormatter()
        formatter.dateFormat = "MM-dd HH:mm:ss"
        return formatter.string(from: Date(timeIntervalSince1970: at))
    }

    private func act(suffix: String = "", body: [String: Any] = [:], done: String? = nil) {
        Task {
            working = true
            let failure = await store.deviceLogAction(id: device.id, suffix: suffix, body: body)
            message = failure ?? done
            working = false
            await reload()
        }
    }

    private func reload() async {
        guard let page = await store.loadDeviceLogs(id: device.id, warningsOnly: warningsOnly) else { return }
        lines = page.items
        more = page.more
        until = page.log_until
    }

    private func loadMore() async {
        guard let last = lines.last,
              let page = await store.loadDeviceLogs(id: device.id, before: last.id, warningsOnly: warningsOnly) else { return }
        lines += page.items
        more = page.more
    }

    private func refreshLoop() async {
        until = device.log_until
        while !Task.isCancelled {
            // 翻过页就不自动刷新，免得把已经加载的更早日志冲掉。
            if lines.count <= 200 { await reload() }
            try? await Task.sleep(nanoseconds: (isOn ? 15 : 60) * 1_000_000_000)
        }
    }
}

/// 定时静音 / 定时关机（每台 SIM 一份）。时间按选定的时区算；「跟随手机时区」时出国回国自动跟着改。
struct DeviceQuietView: View {
    @ObservedObject private var store = Store.shared
    @ObservedObject private var lang = LanguageManager.shared
    let device: DeviceInfo
    @State private var status: QuietStatus?
    @State private var draft = QuietConfig(quiet_mode: "off", quiet_start: "23:00", quiet_end: "07:00",
                                           quiet_days: [0, 1, 2, 3, 4, 5, 6], quiet_tz: TimeZone.current.identifier,
                                           quiet_tz_follow: true, quiet_answer: false)
    @State private var loaded = false
    @State private var working = false
    @State private var message: String?
    @State private var failed = false

    /// 能不能选「关机」：服务器说了算（走 4G 的卡不行）；还没读到时按设备清单粗判。
    private static let utc = TimeZone(identifier: "UTC")!
    private var poweroffAllowed: Bool {
        if let allowed = status?.poweroff_allowed { return allowed }
        return (device.quiet_off_supported ?? false) && device.net != "cellular"
    }
    private var poweroffBlock: String {
        status?.poweroff_block ?? (device.net == "cellular"
            ? lang.t("这张卡现在走 4G 上网，关机后就联系不上它，不支持定时关机，只能选静音。")
            : lang.t("这台板子的脚本太旧，不支持定时关机。先在设置里更新脚本。"))
    }
    /// 选了关机但现在不允许：不能保存。
    private var blocked: Bool { draft.quiet_mode == "poweroff" && !poweroffAllowed }
    private var zone: TimeZone { TimeZone(identifier: draft.quiet_tz) ?? .current }
    private var changed: Bool { status.map { $0.config != draft } ?? true }

    var body: some View {
        Form {
            Section {
                Picker(lang.t("模式"), selection: $draft.quiet_mode) {
                    Text(lang.t("关闭", "off")).tag("off")
                    Text(lang.t("静音")).tag("mute")
                    Text(lang.t("关机")).tag("poweroff")
                }
                .pickerStyle(.segmented)
                if let modeExplanation {
                    Text(modeExplanation).font(.footnote).foregroundStyle(.secondary)
                }
                if draft.quiet_mode == "poweroff" && !poweroffAllowed {
                    Text(poweroffBlock).font(.footnote).foregroundStyle(.orange)
                }
            }

            if draft.quiet_mode != "off" {
                Section {
                    DatePicker(lang.t("开始"), selection: timeBinding(\.quiet_start), displayedComponents: .hourAndMinute)
                    DatePicker(crossesMidnight ? lang.t("结束（次日）") : lang.t("结束"),
                               selection: timeBinding(\.quiet_end), displayedComponents: .hourAndMinute)
                    HStack(spacing: 6) {
                        ForEach(0..<7, id: \.self) { day in dayButton(day) }
                    }
                }
                .environment(\.timeZone, Self.utc)

                Section {
                    Toggle(lang.t("跟随手机时区"), isOn: $draft.quiet_tz_follow)
                        .onChange(of: draft.quiet_tz_follow) { on in
                            if on { draft.quiet_tz = TimeZone.current.identifier }
                        }
                    if draft.quiet_tz_follow {
                        AdaptiveLabeledValue(title: lang.t("当前时区"), trailingInStack: true) {
                            Text(zoneLabel(draft.quiet_tz)).foregroundStyle(.secondary)
                        }
                    } else {
                        Picker(lang.t("时区"), selection: $draft.quiet_tz) {
                            ForEach(zoneChoices, id: \.self) { id in Text(zoneLabel(id)).tag(id) }
                        }
                    }
                    if draft.quiet_mode == "mute" {
                        Toggle(lang.t("静音时自动接听留言"), isOn: $draft.quiet_answer)
                    }
                }
            }

            if let status, status.config.quiet_mode != "off" {
                Section {
                    AdaptiveLabeledValue(title: lang.t("现在"), trailingInStack: true) {
                        Text(nowText(status)).foregroundStyle(status.active != nil ? Color.orange : Color.secondary)
                    }
                    if let next = status.next {
                        AdaptiveLabeledValue(title: lang.t("下一次"), trailingInStack: true) {
                            Text(rangeText(next.start, next.end)).foregroundStyle(.secondary)
                        }
                    }
                    if status.active != nil {
                        Button(status.active == "poweroff" ? lang.t("提前开机（只结束这一次）") : lang.t("提前结束静音（只结束这一次）")) {
                            save(["skip_current": true], done: lang.t("已结束这一次，下一次照常"))
                        }
                    }
                }
            }

            if let message {
                Section {
                    Text(message).font(.footnote).foregroundStyle(failed ? Color.red : Color.green)
                }
            }
        }
        .compactSections()
        .disabled(working || !store.connected)
        .navigationTitle(lang.t("定时静音 / 关机"))
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                Button(lang.t("保存")) { save(payload(of: draft), done: lang.t("已保存")) }
                    .disabled(!changed || !loaded || blocked || working || !store.connected)
            }
        }
        .task { await reload() }
        .refreshable { await reload() }
    }

    private var modeExplanation: String? {
        switch draft.quiet_mode {
        case "mute":
            return lang.t("不响铃、不推送，结束时推一条汇总。")
        case "poweroff":
            return lang.t("对方听到「已关机」，短信开机后补收。")
        default:
            return nil
        }
    }

    private var crossesMidnight: Bool { draft.quiet_end <= draft.quiet_start }

    private var zoneChoices: [String] {
        // 全量 IANA 时区；手机当前、已保存的排在最前，避免在长列表里找。
        var list = TimeZone.knownTimeZoneIdentifiers.sorted()
        for id in [TimeZone.current.identifier, status?.config.quiet_tz ?? "", draft.quiet_tz]
            where !id.isEmpty {
            if let index = list.firstIndex(of: id) { list.remove(at: index) }
            list.insert(id, at: 0)
        }
        return list
    }

    private func zoneLabel(_ id: String) -> String {
        guard let tz = TimeZone(identifier: id) else { return id }
        let seconds = tz.secondsFromGMT()
        let sign = seconds < 0 ? "-" : "+"
        let hours = abs(seconds) / 3600, minutes = abs(seconds) % 3600 / 60
        let offset = minutes == 0 ? "UTC\(sign)\(hours)" : String(format: "UTC%@%d:%02d", sign, hours, minutes)
        let name = tz.localizedName(for: .generic, locale: Locale(identifier: L10n.code == "en" ? "en" : "zh_CN")) ?? id
        return "\(name)（\(offset)）"
    }

    /// "HH:mm" ↔ DatePicker：用 UTC 的 1970-01-01 当载体，只取钟点，不受手机时区影响。
    private func timeBinding(_ key: WritableKeyPath<QuietConfig, String>) -> Binding<Date> {
        Binding(get: {
            let parts = draft[keyPath: key].split(separator: ":").compactMap { Int($0) }
            let minutes = parts.count == 2 ? parts[0] * 60 + parts[1] : 0
            return Date(timeIntervalSince1970: TimeInterval(minutes * 60))
        }, set: { date in
            var calendar = Calendar(identifier: .gregorian)
            calendar.timeZone = Self.utc
            let c = calendar.dateComponents([.hour, .minute], from: date)
            draft[keyPath: key] = String(format: "%02d:%02d", c.hour ?? 0, c.minute ?? 0)
        })
    }

    private func dayButton(_ day: Int) -> some View {
        let names = L10n.code == "en" ? ["M", "T", "W", "T", "F", "S", "S"] : ["一", "二", "三", "四", "五", "六", "日"]
        let on = draft.quiet_days.contains(day)
        return Button(names[day]) {
            if on { if draft.quiet_days.count > 1 { draft.quiet_days.removeAll { $0 == day } } }
            else { draft.quiet_days = (draft.quiet_days + [day]).sorted() }
        }
        .buttonStyle(.borderless)
        .frame(maxWidth: .infinity, minHeight: 32)
        .background(on ? Color("AccentColor") : Color(.secondarySystemBackground), in: Circle())
        .foregroundStyle(on ? Color.white : Color.primary)
    }

    private func stamp(_ seconds: Double) -> String {
        let date = Date(timeIntervalSince1970: seconds)
        let formatter = DateFormatter()
        formatter.timeZone = zone
        var calendar = Calendar.current
        calendar.timeZone = zone
        formatter.dateFormat = calendar.isDateInToday(date) ? "HH:mm" : (L10n.code == "en" ? "EEE HH:mm" : "M/d HH:mm")
        if L10n.code != "en" && !calendar.isDateInToday(date) && calendar.isDateInTomorrow(date) {
            formatter.dateFormat = "HH:mm"
            return lang.t("明天") + " " + formatter.string(from: date)
        }
        return formatter.string(from: date)
    }

    private func rangeText(_ start: Double, _ end: Double) -> String { stamp(start) + " – " + stamp(end) }

    private func nowText(_ status: QuietStatus) -> String {
        if status.active == "poweroff" {
            let until = status.until.map { String(format: lang.t("到 %@"), stamp($0)) } ?? ""
            return (status.fly == true ? lang.t("关机中") : lang.t("关机时段（板子还没关手机网络）")) + " " + until
        }
        if status.active == "mute" {
            return lang.t("静音中") + (status.until.map { " " + String(format: lang.t("到 %@"), stamp($0)) } ?? "")
        }
        if status.skipped == true { return lang.t("这一次已提前结束") }
        return lang.t("正常")
    }

    private func payload(of config: QuietConfig) -> [String: Any] {
        var tz = config.quiet_tz
        if config.quiet_tz_follow { tz = TimeZone.current.identifier }
        return ["quiet_mode": config.quiet_mode, "quiet_start": config.quiet_start, "quiet_end": config.quiet_end,
                "quiet_days": config.quiet_days, "quiet_tz": tz, "quiet_tz_follow": config.quiet_tz_follow,
                "quiet_answer": config.quiet_answer]
    }

    private func save(_ payload: [String: Any], done: String) {
        Task {
            working = true
            let (result, error) = await store.saveQuiet(id: device.id, body: payload)
            if let result {
                status = result
                draft = result.config
            }
            failed = error != nil
            message = error ?? done
            working = false
        }
    }

    private func reload() async {
        guard let result = await store.loadQuiet(id: device.id) else {
            if !loaded { failed = true; message = lang.t("读取失败，下拉重试") }
            return
        }
        status = result
        // 没改动时才用服务器的值覆盖（下拉刷新不冲掉正在编辑的内容）
        if !loaded || !changed { draft = result.config }
        if draft.quiet_tz_follow { draft.quiet_tz = TimeZone.current.identifier }
        loaded = true
        if failed && message == lang.t("读取失败，下拉重试") { message = nil; failed = false }
    }
}

/// 一键更新设备脚本：要确认两次，第二次明确告诉用户失败后只能用电脑恢复。
struct DeviceUpdateRow: View {
    @ObservedObject private var store = Store.shared
    @ObservedObject private var lang = LanguageManager.shared
    let device: DeviceInfo
    let callActive: Bool
    @State private var showFirstConfirm = false
    @State private var showSecondConfirm = false

    private var status: String? {
        if device.update_pending == true { return lang.t("等待设备响应…") }
        // 已是最新版本时，设备重启后可能还没上报新状态，旧进度不再显示。
        let state = device.update_available == true ? (device.ota_state ?? "") : ""
        if state == "checking" { return lang.t("正在检查更新…") }
        if state == "busy" { return lang.t("设备正在通话或发短信，稍后再更新。") }
        if state == "downloaded" { return lang.t("已下载，等设备空闲后重启安装。") }
        if state == "installing" { return lang.t("正在重启安装…") }
        if state.hasPrefix("failed") { return lang.t("上次更新失败。") }
        if device.update_supported != true { return lang.t("这台设备的脚本太旧，需要联系管理员用电脑更新。") }
        if device.update_available != true {
            return device.latest_version == nil ? lang.t("暂无可用更新") : lang.t("已是最新版本")
        }
        if !device.online { return lang.t("设备不在线，暂时不能更新。") }
        return nil
    }

    private var canUpdate: Bool {
        device.update_supported == true && device.update_available == true && device.online
            && device.update_pending != true && !callActive && !store.busy && store.connected
            && !["checking", "downloaded", "installing"].contains(device.ota_state ?? "")
    }

    private var buttonTitle: String {
        guard device.update_available == true, let latest = device.latest_version else { return lang.t("更新脚本") }
        return "\(lang.t("更新脚本")) \(latest)"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Button(buttonTitle) { showFirstConfirm = true }
                .disabled(!canUpdate)
            if let status {
                Text(status).font(.footnote).foregroundStyle(.secondary)
            }
        }
        .alert(lang.t("更新设备脚本？"), isPresented: $showFirstConfirm) {
            Button(lang.t("取消"), role: .cancel) {}
            Button(lang.t("继续")) {
                // 等第一个提示收起，否则第二个可能弹不出来。
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { showSecondConfirm = true }
            }
        } message: {
            Text(String(format: lang.t("将把 %@ 从 %@ 更新到 %@。更新时设备会重启，期间这张卡暂时不能打电话和收发短信。"),
                        device.name, device.version ?? "-", device.latest_version ?? "-"))
        }
        .alert(lang.t("再次确认"), isPresented: $showSecondConfirm) {
            Button(lang.t("取消"), role: .cancel) {}
            Button(lang.t("仍要更新"), role: .destructive) {
                Task { await store.requestDeviceUpdate(id: device.id) }
            }
        } message: {
            Text(lang.t("一键更新可能会失败。失败后设备可能无法联网，只能联系管理员用电脑重新烧录才能恢复。确定要更新吗？"))
        }
    }
}
/// 一键重启：只重启设备，不改配置；通话中不可点，避免打断通话。
struct DeviceRebootRow: View {
    @ObservedObject private var store = Store.shared
    @ObservedObject private var lang = LanguageManager.shared
    let device: DeviceInfo
    let callActive: Bool
    @State private var showConfirm = false

    private var updateWaiting: Bool {
        device.update_available == true || device.update_pending == true
    }

    private var canReboot: Bool {
        device.reboot_supported == true && device.online && device.reboot_pending != true
            && !updateWaiting && !callActive && !store.busy && store.connected
    }

    private var status: String? {
        if device.reboot_pending == true { return lang.t("已请求重启，等设备空闲后执行") }
        // 有脚本更新时先更新：升级本身会重启一次，再点重启会多停一次。
        if device.reboot_supported != true { return lang.t("这台设备的脚本太旧，先更新脚本再重启。") }
        return nil
    }

    var body: some View {
        VStack(alignment: .trailing, spacing: 4) {
            Button(lang.t("一键重启")) { showConfirm = true }
                .disabled(!canReboot)
            if let status {
                Text(status).font(.footnote).foregroundStyle(.secondary)
            }
        }
        .alert(lang.t("确认重启这台 SIM？"), isPresented: $showConfirm) {
            Button(lang.t("取消"), role: .cancel) {}
            Button(lang.t("重启"), role: .destructive) {
                Task { await store.rebootDevice(id: device.id) }
            }
        } message: {
            Text(lang.t("重启期间这张卡暂时不能打电话和收发短信。"))
        }
    }
}
struct SimBadge: View {
    @EnvironmentObject var store: Store
    let device: Int?
    private static let palette: [Color] = [.blue, .green, .orange, .purple, .teal, .pink, .indigo, .mint]
    private var name: String {
        guard let device else { return "" }
        if let found = store.devices.first(where: { $0.id == device })?.name, !found.isEmpty { return found }
        return "SIM\(device)"
    }
    private var tint: Color {
        guard let device else { return .secondary }
        let count = Self.palette.count
        let index = ((device - 1) % count + count) % count
        return Self.palette[index]
    }
    var body: some View {
        if let device, device > 0 {
            Text(name)
                .font(.system(size: 10, weight: .semibold))
                .lineLimit(1)
                .padding(.horizontal, 6).padding(.vertical, 2)
                .foregroundStyle(tint)
                .background(tint.opacity(0.14), in: Capsule())
                .overlay(Capsule().stroke(tint.opacity(0.25), lineWidth: 0.5))
                .fixedSize(horizontal: true, vertical: false)
                .accessibilityLabel(Text(name))
        }
    }
}
private struct OkReply: Decodable { let ok: Bool }
private struct RouteTestReply: Decodable { let ok: Bool; let requested_at: Double }

/// 版本号是否不低于 minimum（按数字逐段比较，1.3.35 > 1.3.9）。
/// 语音线路（节点）的显示名：主控下发的名字（US、HK、USBAKUP），没有就用线路名大写。是否经中转是单独的勾选。
@MainActor var voiceRouteNames: [String: String] = [:]
@MainActor func voiceRouteLabel(_ route: String, _ lang: LanguageManager) -> String {
    voiceRouteNames[route] ?? route.uppercased()
}

func versionAtLeast(_ version: String?, _ minimum: String) -> Bool {
    guard let version else { return false }
    let a = version.split(separator: ".").map { Int($0) ?? 0 }
    let b = minimum.split(separator: ".").map { Int($0) ?? 0 }
    for i in 0..<Swift.max(a.count, b.count) {
        let x = i < a.count ? a[i] : 0, y = i < b.count ? b[i] : 0
        if x != y { return x > y }
    }
    return true
}

enum Operator {
    static func name(mcc: String?, mnc: String?) -> String? {
        guard let mcc, mcc.count == 3, let mnc, !mnc.isEmpty else { return nil }
        switch mcc + mnc {
        case "46000", "46002", "46004", "46007", "46008": return "中国移动"
        case "46001", "46006", "46009": return "中国联通"
        case "46003", "46005", "46011": return "中国电信"
        case "302720": return "Rogers"
        case "302610": return "Bell"
        case "302220": return "Telus"
        case "310260": return "T-Mobile"
        case "310410": return "AT&T"
        case "311480": return "Verizon"
        default: return mcc + " " + mnc
        }
    }
}

private struct LocalCache: Codable {
    var messages: [SMS] = []
    var cursor = 0
    var draftID = UUID()
    var draftNumber = ""
    var draftBody = ""
    var calls: [CallRecord]? = nil
    var callCursor: Int? = nil
    var contacts: [ContactRecord]? = nil
    /// 上次拿到的设备列表：冷启动先用它把顶部筛选显示出来，联网后再换成服务器的最新列表。
    var devices: [DeviceInfo]? = nil
}

private final class NotificationPresenter: NSObject, UNUserNotificationCenterDelegate {
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                               withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .list, .sound])
    }
}

@MainActor final class AppNotifier: ObservableObject {
    static let shared = AppNotifier()
    private let presenter = NotificationPresenter()
    @Published private(set) var authorized = false    // 是否已允许通知
    @Published private(set) var determined = false    // 是否已经弹过授权框（区分“未设置”与“已拒绝”）
    private init() { UNUserNotificationCenter.current().delegate = presenter }
    /// 只读取系统里的当前授权状态，不弹窗；用于设置页显示
    func refreshStatus() async {
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        determined = settings.authorizationStatus != .notDetermined
        authorized = settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional
    }
    /// 需要时才弹一次授权框（每次成功连接服务端时调用，已拒绝则不再打扰）
    func requestIfNeeded() async {
        #if targetEnvironment(simulator)
        // App Store 截图用：模拟器里不弹通知授权框，避免挡住界面。
        if ProcessInfo.processInfo.environment["SIMVOICE_DEMO_NO_NOTIFY"] == "1" { return }
        #endif
        await refreshStatus()
        guard !determined else { return }
        _ = try? await UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge])
        await refreshStatus()
    }
    /// 发一条本地通知。正文由调用方决定（短信通知现在直接显示短信原文，锁屏可见）。
    func post(id: String, title: String, body: String) {
        guard authorized else { return }
        let content = UNMutableNotificationContent()
        content.title = title
        content.body = body
        content.sound = .default
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: id, content: content, trigger: nil))
    }
}

@MainActor final class BackgroundKeeper {
    static let shared = BackgroundKeeper()
    private var player: AVAudioPlayer?
    private(set) var running = false
    private init() {}
    /// 开始保活（只在“已退到后台 + 没有通话 + 开关打开”时才调用）
    func start() {
        guard SiteConfig.backgroundKeepAlive, !running else { return }
        do {
            let session = AVAudioSession.sharedInstance()
            try session.setCategory(.playback, mode: .default, options: [.mixWithOthers])
            try session.setActive(true)
            let player = try AVAudioPlayer(data: Self.silentWav())
            player.numberOfLoops = -1     // 无限循环
            player.volume = 0
            guard player.play() else { try? session.setActive(false); return }
            self.player = player
            running = true
        } catch { running = false }
    }
    /// 停止保活并让出音频会话（通话前必须调用）
    func stop() {
        player?.stop(); player = nil
        running = false
    }
    private static func silentWav() -> Data {
        let sampleRate = 8000, dataSize = 8000 * 2
        var d = Data()
        func put(_ s: String) { d.append(contentsOf: Array(s.utf8)) }
        func put32(_ v: Int) { var x = UInt32(v).littleEndian; withUnsafeBytes(of: &x) { d.append(contentsOf: $0) } }
        func put16(_ v: Int) { var x = UInt16(v).littleEndian; withUnsafeBytes(of: &x) { d.append(contentsOf: $0) } }
        put("RIFF"); put32(36 + dataSize); put("WAVE")
        put("fmt "); put32(16); put16(1); put16(1)
        put32(sampleRate); put32(sampleRate * 2); put16(2); put16(16)
        put("data"); put32(dataSize)
        d.append(Data(repeating: 0, count: dataSize))
        return d
    }
}

/// 服务器回给 App 的配置视图：这里只给掩码。完整 Token 只在用户点「复制」时单独请求。
struct TelegramConfig: Codable {
    var enabled: Bool
    var chat_id: String
    var bot_token_set: Bool
    var bot_token_masked: String
    var source: String
}

private struct AccountStatus: Decodable { let deletion_purge_at: Double?; let role: String? }
// 设备管理（README.md 第 7 节）：删除同步、转让、管理员只读后台。
private struct DeletionsPage: Decodable {
    struct Item: Decodable { let kind: String; let ref: String }
    let items: [Item]; let cursor: Int; let more: Bool; let reset: Bool?
}
struct TransferItem: Decodable, Identifiable, Hashable {
    let id: String; let device_id: Int; let name: String; let imei: String; let number: String
    let from_email: String?; let to_email: String?; let expires_at: Double
}
struct TransfersPage: Decodable { var incoming: [TransferItem] = []; var outgoing: [TransferItem] = [] }
struct AdminDevice: Decodable, Identifiable, Hashable {
    let id: Int; let name: String; let imei: String; let number: String; let online: Bool
    let last_seen: Double?; let version: String; let model: String; let net: String
    let claimed: Bool; let owner_email: String; let transfer_pending: Bool
}
private struct AdminDevicesPage: Decodable { let items: [AdminDevice] }
struct AdminContentItem: Decodable, Identifiable, Hashable {
    let id: String; let number: String?; let body: String?; let direction: String?
    let status: String?; let state: String?; let created_at: AdminTime?; let duration: Double?; let owner_email: String?
}
/// 短信 / 通话的时间是字符串，录音的时间是数字：两种都收下，统一成显示用的文字。
struct AdminTime: Decodable, Hashable {
    let text: String
    init(from decoder: Decoder) throws {
        let value = try decoder.singleValueContainer()
        if let number = try? value.decode(Double.self) {
            text = Date(timeIntervalSince1970: number).formatted(date: .abbreviated, time: .shortened)
        } else if let string = try? value.decode(String.self) {
            let iso = ISO8601DateFormatter(); iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
            let plain = ISO8601DateFormatter()
            let trimmed = string.count > 26 ? String(string.prefix(26)) + String(string.suffix(6)) : string
            if let date = iso.date(from: trimmed) ?? plain.date(from: string) ?? iso.date(from: string) {
                text = date.formatted(date: .abbreviated, time: .shortened)
            } else { text = string }
        } else { text = "" }
    }
}
private struct AdminContentPage: Decodable { let items: [AdminContentItem] }
struct TrashItem: Decodable, Identifiable, Hashable {
    let id: String; let device_id: Int; let imei: String; let device_name: String; let owner_email: String
    let reason: String; let created_at: Double; let purge_after: Double; let messages: Int; let calls: Int; let recordings: Int
}
private struct TrashPage: Decodable { let items: [TrashItem] }
private struct TelegramTokenReply: Decodable { let bot_token: String }

struct Preferences: Codable {
    var answer_mode = "off"
    var answer_delay = 20
    var recording = "off"
    var transcribe = false
    var translate = false
    var notify_app = true
    var notify_telegram = true
    var retention_days = 30
    var transcribe_language = "auto"
    var transcribe_language_used = ""

    /// 提交给 worker 的「实际识别语言」。
    /// whisper 本身就能按**语音本身**自动识别（中英夹杂也支持），
    /// 不该被强制成 zh/en，更不该跟 App 界面语言挂钩（界面语言只是操作用的）。
    /// 所以：选「自动识别」→ 回空串（worker 会传 `-l auto` 让它自己判断）；选 中文/English 才强制。
    var resolvedTranscribeLanguage: String {
        transcribe_language == "auto" ? "" : transcribe_language
    }
}

@MainActor final class Store: ObservableObject {
    static let shared = Store()
    /// 默认服务地址来自统一配置；老安装存的 legacyHost 在 init 里自动迁移。
    @Published var address = UserDefaults.standard.string(forKey:"serverAddress") ?? ("https://" + SiteConfig.serverHost)
    /// 「记住密码」：开启后邮箱和密码存 Keychain，下次打开自动填充并静默重登。
    @Published var rememberPassword = UserDefaults.standard.object(forKey:"rememberPassword") as? Bool ?? true {
        didSet { UserDefaults.standard.set(rememberPassword, forKey:"rememberPassword") }
    }
    /// 每次启动只自动登录一次，密码被改过时不会反复重试。
    private var autoLoginTried = false
    /// 启动时手机锁着、token 没读出来：解锁 / 回前台时要重新读一次，不能直接显示登录页。
    private var tokenReadLocked = false

    /// 锁屏时被推送唤起的进程，token 读不到；解锁回前台时重新读。
    func reloadCredentialsIfLocked() {
        guard tokenReadLocked, token.isEmpty else { return }
        let saved = Credentials.read(address)
        if Credentials.lastReadLocked { return }   // 还锁着，下次再来
        tokenReadLocked = false
        if !saved.isEmpty {
            token = saved
            Credentials.migrateAccessibility(address)
            notice = ""
        } else {
            Task { await autoLoginIfNeeded() }
        }
    }
    /// 已申请注销时的计划删除时间；nil = 没有申请。
    @Published var deletionPurgeAt: Date? = {
        let saved = UserDefaults.standard.double(forKey: "deletionPurgeAt")
        return saved > 0 ? Date(timeIntervalSince1970: saved) : nil
    }()
    @Published var token = ""
    /// 当前登录邮箱；旧访问密钥登录时为空，界面显示「旧访问密钥」。
    @Published var email = UserDefaults.standard.string(forKey:"loginEmail") ?? ""
    /// 账户角色：admin 才显示「管理」页（服务器同样只对管理员开放 /v1/admin/*）。
    @Published var role = UserDefaults.standard.string(forKey:"accountRole") ?? "user"
    var isAdmin: Bool { role == "admin" }
    /// 别人转给我的、我发出的待确认转让。
    @Published var transfers = TransfersPage()
    @Published var deviceOnline = false
    @Published var smsEnabled = false
    /// 网关那张 SIM 卡的 MCC；拨号不带 + 时用它查国家码。
    @Published var simMCC: String?
    @Published var draftNumber = ""
    @Published var draftBody = ""
    private var draftID = UUID()
    private var draftSignature = ""
    // 转写检查不必每轮都做（前台轮询 1 秒一轮），最多 10 秒查一次。
    private var lastTranscriptCheck = Date.distantPast
    // 设备列表变化很少，没必要每秒拉：最多 30 秒一次（与通讯录同一口径）。
    private var lastDevicesCheck = Date.distantPast
    private var lastDeletionsCheck = Date.distantPast
    private var cursor = 0
    private var callCursor = 0
    private var loadedAccount = ""
    private var notifiedMessages: [String] = []
    private var notifiedTranscripts: [String] = []
    private var notifiedCalls: [String] = []
    private var seededMessages = false
    private var seededTranscripts = false
    private var seededCalls = false
    private var languagePushed = false
    /// 已经上传成功的推送 token（同一个 token 只传一次）。
    private var pushUploaded = ""
    /// 已经上传成功的 VoIP 推送 token（与普通通知 token 分开记）。
    private var voipUploaded = ""
    /// 只有第一次需要向系统申请推送 token（重复调用没有意义，还白耗资源）。
    private var pushRequested = false
    private var refreshing = false
    // 轮询不再覆盖本地设置，否则设置页刚改的选项 1 秒就被冲回去。
    private var settingsLoaded = false
    private var actionNoticeUntil = Date.distantPast
    @Published var messages: [SMS] = []
    @Published var calls: [CallRecord] = []
    @Published var contacts: [ContactRecord] = []
    // 设备注册表（GET /v1/devices）与当前选中的网关：
    // 短信/通话列表按 selectedDevice 过滤；发给设备的短信也走选中的那台。选择按账号存在 UserDefaults。
    @Published var devices: [DeviceInfo] = []
    @Published var activeDevice: Int? = nil {
        didSet { UserDefaults.standard.set(activeDevice ?? 0, forKey: "selectedDevice-" + account) }
    }
    @Published var settings = Preferences()
    @Published var connected = false
    /// 冷启动后只自动同步一次「跟随手机时区」；之后由 scenePhase→active 处理。
    var quietTzColdStart = true
    @Published var busy = false
    // 哪张卡正在切换线路、从什么时候开始：设置页据此显示已等待的秒数。
    @Published var routeSwitchStarted: [Int: Date] = [:]
    // 哪张卡切了线路、还在等新的测速结果：测速条据此显示倒计时，不再显示老结果。
    @Published var routeTestPending: [Int: Date] = [:]
    // 手动测速：本机开始时间（倒计时）、服务器请求时间（判断结果新旧）、没测成的卡。
    @Published var routeTestManual: [Int: Date] = [:]
    @Published var routeTestManualSince: [Int: Date] = [:]
    @Published var routeTestFailed: Set<Int> = []
    // 哪张卡点了重启、从什么时候开始：重启期间显示「正在重启」而不是红色离线。
    @Published var rebootStarted: [Int: Date] = [:]
    // 构建不允许保活（App Store 版）时恒为 false，开关也不显示。
    @Published var keepAlive = SiteConfig.backgroundKeepAlive
        && (UserDefaults.standard.object(forKey:"backgroundKeepAlive") as? Bool ?? true) {
        didSet {
            if keepAlive && !SiteConfig.backgroundKeepAlive { keepAlive = false; return }
            UserDefaults.standard.set(keepAlive, forKey:"backgroundKeepAlive")
        }
    }
    @Published var notice = ""
    /// 登录/注册页自己的错误提示（和主界面的 notice 分开，免得登录页一打开就显示「尚未连接服务端」）。
    @Published var authNotice = ""
    static let heartbeatGrace: TimeInterval = 5
    private var lastReachableAt: Date?
    /// 这一串连续失败从什么时候开始；成功一次就清掉。
    /// 断线只看「连续失败了多久」，不看「上次成功是多久以前」：App 从后台回来时上次成功可能是几小时前，
    /// 网络还没恢复的第一个请求失败了也不能立刻显示「没连上 / 不在线」。
    private var failingSince: Date?
    @Published private(set) var linkDown = false

    init() {
        if let saved = UserDefaults.standard.string(forKey: "serverAddress"),
           !SiteConfig.legacyHost.isEmpty, saved.contains(SiteConfig.legacyHost), !saved.contains(SiteConfig.serverHost) {
            let updated = saved.replacingOccurrences(of: SiteConfig.legacyHost, with: SiteConfig.serverHost)
            let savedToken = Credentials.read(saved)
            if !savedToken.isEmpty, Credentials.save(savedToken, account: updated) {
                Credentials.delete(saved)
            }
            UserDefaults.standard.set(updated, forKey: "serverAddress")
            address = updated
        }
        token = Credentials.read(address)
        tokenReadLocked = Credentials.lastReadLocked
        if !token.isEmpty { Credentials.migrateAccessibility(address) }
        #if targetEnvironment(simulator)
        // App Store 截图用：模拟器里可以用固定 token 直接进主界面，配合本地缓存出图。
        if token.isEmpty, let demoToken = ProcessInfo.processInfo.environment["SIMVOICE_DEMO_TOKEN"] {
            token = demoToken
        }
        #endif
        loadCache()
        #if targetEnvironment(simulator)
        // App Store 截图用：模拟器通过环境变量自动登录演示账号（Release 包不包含这段）。
        if token.isEmpty,
           let email = ProcessInfo.processInfo.environment["SIMVOICE_DEMO_EMAIL"],
           let password = ProcessInfo.processInfo.environment["SIMVOICE_DEMO_PASSWORD"] {
            Task { await login(email: email, password: password, address: "https://\(SiteConfig.serverHost)") }
        }
        // 模拟器离线截图：用一份固定的设备信息，配合本地缓存出图，不依赖服务器。
        // SIMVOICE_DEMO_DEVICES=offline：同一份设备信息但离线（看顶部「这个设备不在线」提示）。
        if let demo = ProcessInfo.processInfo.environment["SIMVOICE_DEMO_DEVICES"], demo == "1" || demo == "offline" {
            var sample = """
            {"id":9001,"name":"SIM1","location":"上海","capabilities":["sms","voice"],"online":true,"mcc":"460","mnc":"11","own":"+8613800138000","imei":"860000000000001","is_default":true,"sip_endpoint":"1101","route":"us1","routes":["us1","us2"],"sip_host":"us1.example.test","route_ready":true,"version":"1.3.29","model":"Air780EHV","model_name":"合宙 Air780EHV","net":"cellular","update_supported":true,"update_available":false,"update_pending":false,"reboot_pending":false,"reboot_supported":true,"ota_state":"up_to_date","sim_type":"physical","net_caps":["cellular","usb"]}
            """
            if demo == "offline" { sample = sample.replacingOccurrences(of: "\"online\":true", with: "\"online\":false") }
            if let data = sample.data(using: .utf8),
               let device = try? JSONDecoder().decode(DeviceInfo.self, from: data) {
                devices = [device]
                activeDevice = device.id
                deviceOnline = true
                smsEnabled = true
                connected = true
                linkDown = false
            }
        }
        #endif
    }
    private var account: String { SHA256.hash(data:Data((address + "\n" + token).utf8)).map { String(format:"%02x",$0) }.joined() }
    private var cacheURL: URL {
        FileManager.default.urls(for:.applicationSupportDirectory, in:.userDomainMask)[0].appendingPathComponent("sms-" + account + ".json")
    }
    func loadCache() {
        guard loadedAccount != account else { return }
        loadedAccount = account
        let cache = (try? Data(contentsOf:cacheURL)).flatMap { try? JSONDecoder().decode(LocalCache.self, from:$0) } ?? LocalCache()
        messages=cache.messages; cursor=cache.cursor
        calls=cache.calls ?? []; callCursor=cache.callCursor ?? 0
        contacts=cache.contacts ?? []
        let savedDevice = UserDefaults.standard.integer(forKey:"selectedDevice-" + account)
        activeDevice = savedDevice > 0 ? savedDevice : nil
        devices = cache.devices ?? []
        lastDevicesCheck = .distantPast
        draftID=cache.draftID; draftNumber=cache.draftNumber; draftBody=cache.draftBody
        // 恢复缓存后按当前内容重建指纹，保证同内容重试仍复用同一个 UUID。
        draftSignature = cache.draftNumber + "\u{1}" + cache.draftBody
        deviceOnline=false; smsEnabled=false; connected=false; settings=Preferences()
        lastReachableAt = Date(); linkDown = false
        languagePushed=false     // 换了账号/密钥：允许重新把识别语言补齐一次
        settingsLoaded=false     // 换了账号/密钥：允许重新从服务端读一次设置
        notifiedMessages = UserDefaults.standard.stringArray(forKey:"notifiedSMS-" + account) ?? []
        notifiedTranscripts = UserDefaults.standard.stringArray(forKey:"notifiedTranscript-" + account) ?? []
        notifiedCalls = UserDefaults.standard.stringArray(forKey:"notifiedCall-" + account) ?? []
        seededMessages = UserDefaults.standard.bool(forKey:"seededSMS-" + account)
        seededTranscripts = UserDefaults.standard.bool(forKey:"seededTranscript-" + account)
        seededCalls = UserDefaults.standard.bool(forKey:"seededCall-" + account)
    }
    private func persistNotify() {
        UserDefaults.standard.set(Array(notifiedMessages.suffix(300)), forKey:"notifiedSMS-" + account)
        UserDefaults.standard.set(Array(notifiedTranscripts.suffix(300)), forKey:"notifiedTranscript-" + account)
        UserDefaults.standard.set(Array(notifiedCalls.suffix(300)), forKey:"notifiedCall-" + account)
        UserDefaults.standard.set(seededMessages, forKey:"seededSMS-" + account)
        UserDefaults.standard.set(seededTranscripts, forKey:"seededTranscript-" + account)
        UserDefaults.standard.set(seededCalls, forKey:"seededCall-" + account)
    }
    // 记录已见过“服务器转写完成”的录音；从这一刻起，新完成的会弹通知。
    func noteTranscripts(_ rows: [(id: String, status: String?, number: String, text: String?)]) {
        var changed = false
        for row in rows {
            guard row.status == "done", !notifiedTranscripts.contains(row.id) else { continue }
            notifiedTranscripts.append(row.id)
            changed = true
            if seededTranscripts, settings.notify_app {
                let numberText = row.number.isEmpty ? L("未知号码") : row.number
                AppNotifier.shared.post(id:"transcript-" + row.id,
                                        title:L("通话转写完成 · ") + numberText,
                                        body: Self.notificationBody(row.text, empty: L("（无转写内容）")))
            }
        }
        if !seededTranscripts { seededTranscripts = true; changed = true }
        if changed { persistNotify() }
    }
    @discardableResult private func persist() -> Bool {
        do {
            try FileManager.default.createDirectory(at:cacheURL.deletingLastPathComponent(), withIntermediateDirectories:true)
            let data = try JSONEncoder().encode(LocalCache(messages:messages, cursor:cursor, draftID:draftID, draftNumber:draftNumber, draftBody:draftBody, calls:calls, callCursor:callCursor, contacts:contacts, devices:devices))
            try data.write(to:cacheURL, options:[.atomic, .completeFileProtection])
            return true
        } catch { notice = L("本地保存失败，请勿关闭未确认的发送请求"); return false }
    }
    private var draftSignatureValue: String { "\(currentDeviceId)\u{1}" + draftNumber + "\u{1}" + draftBody }
    func draftChanged() {
        let signature = draftSignatureValue
        guard signature != draftSignature else { return }
        draftSignature = signature
        draftID = UUID()
        persist()
    }
    func sendDraft() async -> Bool {
        guard persist() else { return false } // Keep UUID durable before submitting.
        if await submit(id:draftID, number:draftNumber, body:draftBody) {
            draftBody=""; draftID=UUID()
            // 正文被清空后指纹也随之更新并换新 UUID，下一封短信用新的 id。
            draftSignature = draftSignatureValue
            persist()
            return true
        }
        return false
    }

    /// 全局「当前网关」解析成**具体一台**：选了哪台就是哪台；选了「全部 SIM」（nil）、或那台已不在列表里，
    /// 就按「默认网关 → 第一台」退回。设置里的 SIM 资料（IMEI/手机号/运营商）都按它显示。
    var currentDeviceInfo: DeviceInfo? {
        devices.first { $0.id == activeDevice }
            ?? devices.first { $0.is_default }
            ?? devices.first
    }
    /// 服务端 `device_id` 要具体数字：设备列表还没读到时兜底 1（历史上的默认设备）。
    var currentDeviceId: Int { currentDeviceInfo?.id ?? 1 }
    var voiceDeviceInfo: DeviceInfo? {
        let voice = devices.filter { ($0.capabilities ?? []).contains("voice") }
        // 选哪张卡就用哪张卡：选中的卡离线也不自动换卡，打不通由通话结果提示。
        if let selected = voice.first(where: { $0.id == activeDevice }) { return selected }
        // 没选具体某张（「全部 SIM」）时，才挑一张能用的。拨号页标题也用这里的结果，保证一致。
        return voice.first(where: { $0.connected })
            ?? voice.first(where: { $0.online })
            ?? voice.first
    }
    var smsDeviceInfo: DeviceInfo? {
        let sms = devices.filter { ($0.capabilities ?? []).contains("sms") }
        // 选哪张卡就用哪张卡：选中的卡离线也不自动换卡，
        // 服务器会把这 10 分钟内排队；换卡会让收件人看到另一个号码。
        if let selected = sms.first(where: { $0.id == activeDevice }) { return selected }
        return sms.first(where: { $0.online }) ?? sms.first
    }
    var selectedDeviceInfo: DeviceInfo? { currentDeviceInfo }

    /// 按设备过滤（nil = 全部网关）。与 selectedDevice（发送/拨号/设置用的“当前网关”）分开：
    /// 列表页顶部的筛选只影响显示。
    func messages(device: Int?) -> [SMS] { device == nil ? messages : messages.filter { ($0.device_id ?? 1) == device } }
    func calls(device: Int?) -> [CallRecord] { device == nil ? calls : calls.filter { ($0.device_id ?? 1) == device } }

    func contactName(for number: String) -> String? {
        guard let row = contacts.first(where: { $0.number == number }), !row.name.isEmpty else { return nil }
        return row.name
    }
    /// 新增/改名：先写 VPS，再重新拉一次，保证界面显示的就是服务端的真实状态。
    func saveContact(name: String, number: String) async {
        let trimmedNumber = number.trimmingCharacters(in: .whitespacesAndNewlines)
        let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedNumber.isEmpty, !trimmedName.isEmpty else { return }
        _ = try? await requestData("contacts", data: JSONEncoder().encode(["number": trimmedNumber, "name": trimmedName]))
        await reloadContacts()
    }
    /// 删除：服务端约定 name 为空即删除该号码。
    func removeContact(number: String) async {
        _ = try? await requestData("contacts", data: JSONEncoder().encode(["number": number, "name": ""]))
        await reloadContacts()
    }
    private func reloadContacts() async {
        if let page: ContactsPage = try? await request("contacts") { contacts = page.items; persist() }
    }

    // 设备管理：重拉设备列表 / 注册新网关 / 给网关改名。
    private func reloadDevices() async {
        if let page: DevicesPage = try? await request("devices") {
            // 设备 1 的占位行（主控每次启动补建，留给用共享密钥烧录的第一块板子接管；没有 IMEI、从没上线）不是真板子，不显示。
            let items = page.items.filter { !($0.id == 1 && ($0.imei ?? "").isEmpty && ($0.last_seen ?? 0) == 0) }
            if devices != items { devices = items; persist() }
            for item in page.items { voiceRouteNames.merge(item.route_labels ?? [:]) { _, new in new } }   // 值没变不写，避免无谓重绘
            // 选中的设备若已不在列表里（被删 / 换了账号），退回默认设备，避免列表整页空白。
            // 选中的那台已经不在列表里（被删 / 换了账号）：退回「全部 SIM」，由 currentDeviceInfo 兜底解析。
            if activeDevice != nil, !page.items.contains(where: { $0.id == activeDevice }) {
                activeDevice = nil
            }
        }
    }
    // 打开设置页时立刻拉一次设备状态，不等 30 秒的定时刷新。
    func refreshDevicesNow() async {
        lastDevicesCheck = Date()
        await reloadDevices()
    }
    /// 删除一段短信会话（左滑删除）：进回收站。
    func deleteConversation(number: String, device: Int?) async -> String? {
        await trashMessages(conversations: [(number, device)])
    }

    /// 删除短信（多选）：进回收站，30 天内可恢复。ids = 选中的几条；conversations = 选中的几段会话。
    /// 正在排队 / 发送的短信服务器会跳过，本机也留着。
    func trashMessages(ids: [String] = [], conversations: [(number: String, device: Int?)] = []) async -> String? {
        guard connected, !busy else { return L("尚未连接服务端") }
        var payload: [String: Any] = [:]
        if !ids.isEmpty { payload["ids"] = ids }
        if !conversations.isEmpty {
            payload["conversations"] = conversations.map { item -> [String: Any] in
                var entry: [String: Any] = ["number": item.number]
                if let device = item.device { entry["device_id"] = device }
                return entry
            }
        }
        guard !payload.isEmpty else { return nil }
        busy = true
        defer { busy = false }
        do {
            // 服务器一次最多 1000 条短信 / 200 段会话：分批发。
            var skipped = 0
            for chunk in Store.batches(ids, maxCount: 1000, size: { $0.utf8.count + 3 }) {
                let data = try JSONSerialization.data(withJSONObject: ["ids": chunk])
                let reply: MessageTrashReply = try await request("messages/delete", data: data)
                skipped += reply.skipped
            }
            let groups = payload["conversations"] as? [[String: Any]] ?? []
            for chunk in Store.batches(groups, maxCount: 200, size: { (try? JSONSerialization.data(withJSONObject: $0).count) ?? 200 }) {
                let data = try JSONSerialization.data(withJSONObject: ["conversations": chunk])
                let reply: MessageTrashReply = try await request("messages/delete", data: data)
                skipped += reply.skipped
            }
            let picked = Set(ids)
            messages.removeAll { item in
                guard item.status != "queued", item.status != "dispatching" else { return false }
                return picked.contains(item.id) || conversations.contains { conversation in
                    conversation.number == item.number && (conversation.device == nil || conversation.device == (item.device_id ?? 1))
                }
            }
            persist()
            notice = skipped > 0 ? L("已移到回收站；正在发送的短信没删") : L("已移到回收站")
            return nil
        } catch { return L("删除失败，请重试") }
    }

    /// 分批：服务器一次最多 maxCount 条，nginx 和主控一个请求体最多 16 KB（按 12 KB 切，留余量）。
    static func batches<T>(_ items: [T], maxCount: Int, maxBytes: Int = 12_000, size: (T) -> Int) -> [[T]] {
        var result: [[T]] = [], current: [T] = [], bytes = 0
        for item in items {
            let cost = size(item)
            if !current.isEmpty && (current.count >= maxCount || bytes + cost > maxBytes) {
                result.append(current); current = []; bytes = 0
            }
            current.append(item); bytes += cost
        }
        if !current.isEmpty { result.append(current) }
        return result
    }

    /// 短信回收站：删除时间新的在前。失败返回 nil。
    func loadMessageTrash() async -> [SMS]? {
        guard connected else { return nil }
        let page: MessageTrashPage? = try? await request("messages/trash")
        return page?.items
    }

    /// 从回收站恢复：服务器改回来后，同步会把它们放回列表。
    func restoreMessages(ids: [String]) async -> String? {
        guard connected else { return L("尚未连接服务端") }
        guard !ids.isEmpty else { return nil }
        do {
            for chunk in Store.batches(ids, maxCount: 1000, size: { $0.utf8.count + 3 }) {
                let data = try JSONSerialization.data(withJSONObject: ["ids": chunk])
                let _: OkReply = try await request("messages/restore", data: data)
            }
            await refresh()
            notice = L("已恢复")
            return nil
        } catch { return L("操作失败，请重试") }
    }

    /// 永久删除回收站里的短信；all = 清空回收站。
    func purgeMessages(ids: [String], all: Bool = false) async -> String? {
        guard connected else { return L("尚未连接服务端") }
        guard all || !ids.isEmpty else { return nil }
        let bodies: [[String: Any]] = all ? [["all": true]]
            : Store.batches(ids, maxCount: 1000, size: { $0.utf8.count + 3 }).map { ["ids": $0] }
        do {
            for body in bodies {
                let data = try JSONSerialization.data(withJSONObject: body)
                let _: OkReply = try await request("messages/purge", data: data)
            }
            notice = L("已删除")
            return nil
        } catch { return L("删除失败，请重试") }
    }
    /// 删除一条服务端通话记录；本机历史由 VoiceEngine 另行删除。
    func deleteCall(serverID: String?) async -> String? {
        guard connected, !busy else { return L("尚未连接服务端") }
        guard let serverID else { return nil }
        busy = true
        defer { busy = false }
        guard let data = try? JSONSerialization.data(withJSONObject: ["id": serverID]) else {
            return L("删除失败，请重试")
        }
        do {
            let _: OkReply = try await request("calls/delete", data: data)
            calls.removeAll { $0.id == serverID }
            persist()
            return nil
        } catch { return L("删除失败，请重试") }
    }
    func claimDevice(imei: String, number: String, code: String) async -> String? {
        guard connected, !busy else { return L("尚未连接服务端") }
        busy = true
        defer { busy = false }
        let fallback = L("添加失败，请检查 IMEI 与验证码后重试")
        guard let base = URL(string: address),
              let url = URL(string: "v1/devices/claim", relativeTo: base.appendingPathComponent(""))?.absoluteURL else { return fallback }
        var request = URLRequest(url: url)
        request.timeoutInterval = 15
        request.httpMethod = "POST"
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: [
            "imei": imei.trimmingCharacters(in: .whitespacesAndNewlines),
            "number": number.trimmingCharacters(in: .whitespacesAndNewlines),
            "code": code.trimmingCharacters(in: .whitespacesAndNewlines)])
        do {
            let (body, response) = try await URLSession.shared.data(for: request)
            let code = (response as? HTTPURLResponse)?.statusCode ?? 0
            if (200..<300).contains(code) {
                lastDevicesCheck = Date()
                await reloadDevices()
                notice = L("已添加")
                return nil
            }
            if let object = try? JSONSerialization.jsonObject(with: body) as? [String: Any],
               let message = object["error"] as? String, !message.isEmpty { return message }
            return fallback
        } catch { return fallback }
    }
    /// 配网向导第一步：向主控要一张一次性绑定凭证（30 分钟有效），连同 Wi‑Fi 一起交给板子。
    func fetchBindToken(imei: String) async -> (token: String?, error: String?) {
        guard connected else { return (nil, L("尚未连接服务端")) }
        let fallback = L("拿不到绑定凭证，请检查网络后重试")
        guard let base = URL(string: address),
              let url = URL(string: "v1/devices/bind_token", relativeTo: base.appendingPathComponent(""))?.absoluteURL else { return (nil, fallback) }
        var request = URLRequest(url: url)
        request.timeoutInterval = 15
        request.httpMethod = "POST"
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: ["imei": imei])
        do {
            let (body, response) = try await URLSession.shared.data(for: request)
            let object = try? JSONSerialization.jsonObject(with: body) as? [String: Any]
            if let code = (response as? HTTPURLResponse)?.statusCode, (200..<300).contains(code),
               let value = object?["token"] as? String, !value.isEmpty { return (value, nil) }
            if let message = object?["error"] as? String, !message.isEmpty { return (nil, message) }
            return (nil, fallback)
        } catch { return (nil, fallback) }
    }
    /// 配网向导最后一步：板子联网后自动绑到本账户，这里重拉列表看它出现没有。
    func deviceListed(imei: String) async -> Bool {
        await refreshDevicesNow()
        return devices.contains { $0.imei == imei }
    }
    // MARK: 设备管理：移除、转让、删除同步、管理员后台

    private var deletionCursorKey: String { "deletionCursor-" + account }

    /// 拉别处删掉的内容（管理员或另一台手机移除设备并删除数据）：把本机缓存里对应的短信 / 通话删掉。
    /// 老服务端没有这个接口（404）就跳过。游标落在服务器已清理的区间时（reset），清空本机缓存全量重拉。
    func syncDeletions() async {
        var after = UserDefaults.standard.integer(forKey: deletionCursorKey)
        var changed = false
        for _ in 0..<10 {
            guard let page: DeletionsPage = try? await request("deletions?after=\(after)") else { return }
            if page.reset == true {
                messages = []; calls = []; cursor = 0; callCursor = 0; changed = true
            }
            for item in page.items {
                switch item.kind {
                case "device_data":
                    // 这台设备在我名下的数据被删了（可能之后又被管理员恢复，服务器也有意保留了结果未知的短信）：
                    // 本机先删掉这台的缓存，再把短信 / 通话游标归零，下一轮从服务器全量重拉现存的数据——
                    // 这样不管删除和恢复谁先到，最后本机都和服务器一致。
                    if let id = Int(item.ref) {
                        messages.removeAll { ($0.device_id ?? 1) == id }
                        calls.removeAll { ($0.device_id ?? 1) == id }
                        cursor = 0; callCursor = 0
                        changed = true
                    }
                case "message": messages.removeAll { $0.id == item.ref }; changed = true
                case "call": calls.removeAll { $0.id == item.ref }; changed = true
                default: break
                }
            }
            // 先把删过的本机缓存落盘，再推进删除游标：落盘失败就不推进，下次重放这一页（不会出现「游标走了、
            // 被删的正文还在」）。
            if changed {
                guard persist() else { return }
                changed = false
            }
            after = page.cursor
            UserDefaults.standard.set(after, forKey: deletionCursorKey)
            if !page.more { break }
        }
    }

    /// 带服务器错误说明的 POST：成功返回 (数据, nil)，失败返回 (nil, 说明)。
    private func apiPost(_ path: String, _ body: [String: Any] = [:]) async -> (Data?, String?) {
        guard connected else { return (nil, L("尚未连接服务端")) }
        let fallback = L("操作失败，请重试")
        guard let base = URL(string: address),
              let url = URL(string: "v1/" + path, relativeTo: base.appendingPathComponent(""))?.absoluteURL else { return (nil, fallback) }
        var request = URLRequest(url: url)
        request.timeoutInterval = 20
        request.httpMethod = "POST"
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            if let code = (response as? HTTPURLResponse)?.statusCode, (200..<300).contains(code) { return (data, nil) }
            return (nil, Self.serverError(data) ?? fallback)
        } catch { return (nil, fallback) }
    }

    /// 移除设备：wipe=false 只移除绑定（历史留在本账户）；wipe=true 连同这台的短信、通话、录音进回收站。
    func removeDevice(id: Int, wipe: Bool) async -> String? {
        busy = true
        defer { busy = false }
        let (_, error) = await apiPost("devices/\(id)/remove", ["mode": wipe ? "wipe" : "unbind"])
        if let error { return error }
        if wipe {
            messages.removeAll { ($0.device_id ?? 1) == id }
            calls.removeAll { ($0.device_id ?? 1) == id }
            persist()
        }
        if activeDevice == id { activeDevice = nil }
        await refreshDevicesNow()
        await loadTransfers()
        notice = wipe ? L("已移除并删除这台设备的信息") : L("已移除这台设备")
        return nil
    }

    func transferDevice(id: Int, email: String) async -> String? {
        busy = true
        defer { busy = false }
        let (_, error) = await apiPost("devices/\(id)/transfer", ["email": email.trimmingCharacters(in: .whitespacesAndNewlines)])
        if let error { return error }
        await loadTransfers()
        notice = L("已发出转让，等待对方确认")
        return nil
    }

    func loadTransfers() async {
        if let page: TransfersPage = try? await request("transfers") { transfers = page }
    }

    /// action：accept / decline / cancel。
    func actOnTransfer(_ item: TransferItem, action: String) async -> String? {
        busy = true
        defer { busy = false }
        let (_, error) = await apiPost("transfers/\(item.id)/\(action)")
        await loadTransfers()
        if let error { return error }
        if action == "accept" {
            await refreshDevicesNow()
            notice = L("已接收这台设备")
        }
        return nil
    }

    // 管理员后台（只读）
    func adminDevices() async -> [AdminDevice]? {
        (try? await request("admin/devices") as AdminDevicesPage)?.items
    }
    func adminContent(device: Int, kind: String) async -> [AdminContentItem]? {
        (try? await request("admin/devices/\(device)/\(kind)") as AdminContentPage)?.items
    }
    func adminTrash() async -> [TrashItem]? {
        (try? await request("admin/trash") as TrashPage)?.items
    }
    /// 收回到设备池（= 管理员移除绑定）。
    func adminReclaim(device: Int) async -> String? {
        busy = true
        defer { busy = false }
        let (_, error) = await apiPost("admin/devices/\(device)/reclaim")
        return error
    }
    /// 彻底删除设备（先收回再删设备记录；机主的短信、通话、录音保留）。
    func adminDeleteDevice(device: Int) async -> String? {
        busy = true
        defer { busy = false }
        let (_, error) = await apiPost("admin/devices/\(device)/delete")
        return error
    }
    /// 回收站：restore / purge。
    func adminTrashAction(_ id: String, action: String) async -> String? {
        busy = true
        defer { busy = false }
        let (_, error) = await apiPost("admin/trash/\(id)/\(action)")
        return error
    }

    /// 给网关改名（只改服务端登记的名字，不影响设备本身）。
    func renameDevice(id: Int, name: String) async {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard connected, !busy, !trimmed.isEmpty else { return }
        busy = true
        defer { busy = false }
        actionNoticeUntil = Date().addingTimeInterval(6)
        do {
            let data = try JSONSerialization.data(withJSONObject: ["name": trimmed])
            let _: OkReply = try await request("devices/\(id)", data: data)
            lastDevicesCheck = Date()
            await reloadDevices()
            notice = L("已改名")
        } catch { notice = L("改名失败，请重试") }
    }

    func loadNotifyChannel(_ channel: String) async -> NotifyChannelState? {
        let page: NotifyChannelsPage? = try? await request("notify/channels")
        return page?.items.first { $0.channel == channel }
    }

    /// 保存、测试或删除转发渠道。成功返回 nil，失败返回服务器给的说明。
    func notifyChannelRequest(_ channel: String, action: String?, body: [String: Any]) async -> String? {
        guard connected else { return L("未连接服务器，请先连接") }
        guard !busy else { return L("正在处理上一项，请稍后再试") }
        busy = true
        defer { busy = false }
        let path = "v1/notify/channels/\(channel)" + (action.map { "/\($0)" } ?? "")
        guard let base = URL(string: address),
              let url = URL(string: path, relativeTo: base.appendingPathComponent(""))?.absoluteURL
        else { return L("操作失败，请重试") }
        var request = URLRequest(url: url)
        request.timeoutInterval = 30
        request.httpMethod = "POST"
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            if (200..<300).contains((response as? HTTPURLResponse)?.statusCode ?? 0) { return nil }
            if let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let text = object["error"] as? String, !text.isEmpty { return text }
        } catch {}
        return L("操作失败，请重试")
    }

    /// 配置设备 WiFi。password 为 nil 表示不修改原密码。
    func saveDeviceWiFi(id: Int, ssid: String, password: String?) async {
        guard connected, !busy else { return }
        busy = true
        defer { busy = false }
        actionNoticeUntil = Date().addingTimeInterval(6)
        do {
            var body: [String: String] = ["ssid": ssid]
            if let password { body["password"] = password }
            let data = try JSONSerialization.data(withJSONObject: body)
            let _: OkReply = try await request("devices/\(id)/wifi", data: data)
            lastDevicesCheck = Date()
            await reloadDevices()
            notice = L("已保存，等设备应用")
        } catch { notice = L("WiFi 保存失败，请重试") }
    }

    /// 上网方式（协议 v1）：读当前状态、命令进度、扫描结果。失败返回 nil。
    func loadNetwork(id: Int) async -> NetworkInfo? {
        guard connected else { return nil }
        return try? await request("devices/\(id)/network")
    }

    /// 诊断日志（2.3.0 起）：新的在前，before 翻页，warningsOnly 只看警告和错误。失败返回 nil。
    func loadDeviceLogs(id: Int, before: Int? = nil, warningsOnly: Bool = false) async -> DeviceLogPage? {
        guard connected else { return nil }
        var query: [String] = []
        if let before { query.append("before=\(before)") }
        if warningsOnly { query.append("level=W") }
        let path = "devices/\(id)/logs" + (query.isEmpty ? "" : "?" + query.joined(separator: "&"))
        return try? await request(path)
    }

    /// 诊断日志操作：suffix ""（开关，body {minutes}）、"now"（立即上传）、"clear"（删除已上传的）。
    /// 成功返回 nil，失败返回给用户看的原因。
    func deviceLogAction(id: Int, suffix: String = "", body: [String: Any] = [:]) async -> String? {
        guard connected else { return L("没有连上服务器") }
        do {
            let data = try JSONSerialization.data(withJSONObject: body)
            let (status, reply) = try await requestRaw("devices/\(id)/logs" + (suffix.isEmpty ? "" : "/" + suffix), data: data)
            if (200..<300).contains(status) {
                lastDevicesCheck = Date()
                await reloadDevices()
                return nil
            }
            return (try? JSONDecoder().decode(NetErrorReply.self, from: reply))?.error ?? L("操作失败，请重试")
        } catch {
            return L("操作失败，请重试")
        }
    }

    /// 定时静音 / 关机：读这台 SIM 的设置和现在的状态。
    func loadQuiet(id: Int) async -> QuietStatus? {
        guard connected else { return nil }
        return try? await request("devices/\(id)/quiet")
    }

    /// 改定时静音 / 关机（只传要改的项；{"skip_current": true} = 提前结束这一次）。返回新状态或给用户看的错误。
    func saveQuiet(id: Int, body: [String: Any]) async -> (QuietStatus?, String?) {
        guard connected else { return (nil, L("没有连上服务器")) }
        do {
            let data = try JSONSerialization.data(withJSONObject: body)
            let (status, reply) = try await requestRaw("devices/\(id)/quiet", data: data)
            if (200..<300).contains(status) {
                return (try? JSONDecoder().decode(QuietStatus.self, from: reply), nil)
            }
            return (nil, (try? JSONDecoder().decode(NetErrorReply.self, from: reply))?.error ?? L("保存失败，请重试"))
        } catch {
            return (nil, L("保存失败，请重试"))
        }
    }

    /// 「跟随手机时区」：手机时区变了（出国、回国）就把勾了跟随的每台 SIM 的时区改成手机现在的。
    /// App 回到前台时调用；同一个时区成功同步过一次就不再重复请求。
    func syncQuietTimeZone() async {
        guard connected, !devices.isEmpty else { return }
        let zone = TimeZone.current.identifier
        let key = "quietTimeZoneSynced"
        let signature = zone + "|" + devices.map { String($0.id) }.joined(separator: ",")
        if UserDefaults.standard.string(forKey: key) == signature { return }
        var allDone = true
        for device in devices {
            guard let status = await loadQuiet(id: device.id) else { allDone = false; continue }
            if status.config.quiet_tz_follow && status.config.quiet_tz != zone {
                if await saveQuiet(id: device.id, body: ["quiet_tz": zone]).1 != nil { allDone = false }
            }
        }
        if allDone { UserDefaults.standard.set(signature, forKey: key) }
    }

    /// 上网方式命令：suffix 为 ""（主用线路 / 4G / Wi‑Fi）、"sim"（卡的单独设置）、"scan"、"precheck"。
    /// 成功返回 nil，失败返回给用户看的原因。
    func networkAction(id: Int, suffix: String, body: [String: Any]) async -> String? {
        guard connected else { return L("没有连上服务器") }
        do {
            let data = try JSONSerialization.data(withJSONObject: body)
            let path = "devices/\(id)/network" + (suffix.isEmpty ? "" : "/" + suffix)
            let (status, reply) = try await requestRaw(path, data: data)
            if (200..<300).contains(status) { return nil }
            let decoded = try? JSONDecoder().decode(NetErrorReply.self, from: reply)
            if let code = decoded?.code, let text = netReasonText(code) { return text }
            return decoded?.error ?? L("操作失败，请重试")
        } catch {
            return L("操作失败，请重试")
        }
    }

    /// 一键更新设备脚本。服务器记下请求后敲门，设备再自己下载安装。
    func requestDeviceUpdate(id: Int) async {
        guard connected, !busy else { return }
        busy = true
        defer { busy = false }
        actionNoticeUntil = Date().addingTimeInterval(6)
        do {
            let data = try JSONSerialization.data(withJSONObject: [String: String]())
            let _: OkReply = try await request("devices/\(id)/update", data: data)
            lastDevicesCheck = Date()
            await reloadDevices()
            notice = L("已发送更新指令")
            watchDeviceUpdate(id: id)
        } catch { notice = L("更新失败，请重试") }
    }

    /// 一键重启设备。服务器记下请求后敲门；设备忙时等空闲再重启。
    func rebootDevice(id: Int) async {
        guard connected, !busy else { return }
        busy = true
        defer { busy = false }
        actionNoticeUntil = Date().addingTimeInterval(6)
        do {
            let data = try JSONSerialization.data(withJSONObject: [String: String]())
            let _: OkReply = try await request("devices/\(id)/reboot", data: data)
            lastDevicesCheck = Date()
            await reloadDevices()
            notice = L("已发送重启请求，设备空闲后会重启")
            watchDeviceReboot(id: id)
        } catch { notice = L("重启请求发送失败，请重试") }
    }

    /// 更新期间每 5 秒刷新一次设备状态，让进度能显示出来（最多 10 分钟）。
    private func watchDeviceUpdate(id: Int) {
        Task { [weak self] in
            var applied = false
            for _ in 0..<120 {
                try? await Task.sleep(nanoseconds: 5_000_000_000)
                guard let self else { return }
                self.lastDevicesCheck = Date()
                await self.reloadDevices()
                guard let device = self.devices.first(where: { $0.id == id }) else { return }
                if device.ota_state?.hasPrefix("failed") == true {
                    self.rebootStarted[id] = nil
                    return
                }
                if device.update_available != true { applied = true }
                // 进入安装阶段就标记为「正在重启」，掉线时不再显示红色离线。
                if applied, device.ota_state?.hasPrefix("installing") == true {
                    self.rebootStarted[id] = self.rebootStarted[id] ?? Date()
                }
                // 包已经装上了就继续等它重启回来，别在离线那段时间停止刷新。
                if applied && device.connected {
                    self.rebootStarted[id] = nil
                    return
                }
            }
        }
    }

    /// 重启后每 2 秒刷新一次，直到设备重新上线（最多 5 分钟）；期间设置页显示「正在重启」。
    private func watchDeviceReboot(id: Int) {
        let started = Date()
        rebootStarted[id] = started
        Task { [weak self] in
            var seenOffline = false
            for _ in 0..<150 {
                try? await Task.sleep(nanoseconds: 2_000_000_000)
                guard let self, self.rebootStarted[id] == started else { return }
                self.lastDevicesCheck = Date()
                await self.reloadDevices()
                guard let device = self.devices.first(where: { $0.id == id }) else { return }
                if !device.online { seenOffline = true }
                if seenOffline && device.connected { break }
            }
            if self?.rebootStarted[id] == started {
                self?.rebootStarted[id] = nil
            }
        }
    }

    /// 选这张 SIM 走哪台语音 VPS；网关从心跳收到后，空闲时切换 SIP。
    func setVoiceRoute(id: Int, route: String, relay: Bool? = nil) async {
        guard connected, !busy else { return }
        busy = true
        defer { busy = false }
        actionNoticeUntil = Date().addingTimeInterval(6)
        do {
            var body: [String: Any] = ["route": route]
            if let relay { body["relay"] = relay }
            let data = try JSONSerialization.data(withJSONObject: body)
            let _: OkReply = try await request("devices/\(id)/route", data: data)
            lastDevicesCheck = Date()
            await reloadDevices()
            notice = L("正在切换线路，连上后可拨打")
            watchVoiceRoute(id: id)
        } catch { notice = L("切换线路失败，请重试") }
    }

    /// 手动测速：让服务器通知板子测 10 秒，每 2 秒刷新，等这次的结果到（最多 60 秒）。
    func requestRouteTest(id: Int) async {
        guard connected, routeTestManual[id] == nil else { return }
        let started = Date()
        routeTestManual[id] = started
        routeTestFailed.remove(id)
        defer {
            if routeTestManual[id] == started {
                routeTestManual[id] = nil
                routeTestManualSince[id] = nil
            }
        }
        guard let reply: RouteTestReply = try? await request("devices/\(id)/route-test", data: Data("{}".utf8)) else {
            routeTestFailed.insert(id)
            return
        }
        let since = Date(timeIntervalSince1970: reply.requested_at)
        routeTestManualSince[id] = since
        for _ in 0..<30 {
            try? await Task.sleep(nanoseconds: 2_000_000_000)
            guard routeTestManual[id] == started else { return }
            lastDevicesCheck = Date()
            await reloadDevices()
            if let device = devices.first(where: { $0.id == id }),
               RouteTestBar.isFresh(device.route_test, route: device.route, since: since) { return }
        }
        routeTestFailed.insert(id)
    }

    /// 切换后每 2 秒刷新设备状态，直到网关报告已连上、并且新线路的测速结果也到了
    /// （最多 5 分钟，服务器 3 分钟连不上会切回）。板子连上后约 10 秒出测速结果。
    private func watchVoiceRoute(id: Int) {
        let started = Date()
        routeSwitchStarted[id] = started
        routeTestPending[id] = started
        Task { [weak self] in
            for _ in 0..<150 {
                try? await Task.sleep(nanoseconds: 2_000_000_000)
                guard let self, self.routeTestPending[id] == started else { return }
                self.lastDevicesCheck = Date()
                await self.reloadDevices()
                let device = self.devices.first(where: { $0.id == id })
                if device?.route_ready == true, self.routeSwitchStarted[id] == started {
                    self.routeSwitchStarted[id] = nil
                }
                if let device, RouteTestBar.isFresh(device.route_test, route: device.route, since: started) { break }
            }
            guard let self else { return }
            if self.routeSwitchStarted[id] == started { self.routeSwitchStarted[id] = nil }
            if self.routeTestPending[id] == started { self.routeTestPending[id] = nil }
        }
    }

    func saveGatewaySettings(deviceID: Int, answerMode: String, answerDelay: Int,
                             recording: String, transcribeLanguage: String) async -> String? {
        guard connected else { return L("未连接服务器，请先连接") }
        guard !busy else { return L("正在处理上一项，请稍后再试") }
        busy = true
        defer { busy = false }
        actionNoticeUntil = Date().addingTimeInterval(6)
        // 「跟随系统」要由 App 解析成实际语言（zh/en）—— whisper worker 只认 transcribe_language_used。
        let probe = Preferences(transcribe_language: transcribeLanguage)
        let delay = min(max(answerDelay, 5), 20)
        let body: [String: Any] = ["answer_mode": answerMode,
                                   "answer_delay": delay,
                                   "recording": recording,
                                   "transcribe_language": transcribeLanguage,
                                   "transcribe_language_used": probe.resolvedTranscribeLanguage]
        guard let data = try? JSONSerialization.data(withJSONObject: body) else { return L("保存失败，请重试") }
        do {
            _ = try await requestData("devices/\(deviceID)/settings", data: data)
            // 回读：服务器返回的就是「实际生效值」，和刚提交的一致才算成功。
            let raw = try await requestData("devices/\(deviceID)/settings")
            guard let object = (try? JSONSerialization.jsonObject(with: raw)) as? [String: Any],
                  let effective = object["effective"] as? [String: Any] else {
                return L("服务器没有返回设置确认，请重试")
            }
            let savedMode = effective["answer_mode"] as? String
            let savedDelay = (effective["answer_delay"] as? NSNumber)?.intValue
            let savedRecording = effective["recording"] as? String
            let savedLanguage = effective["transcribe_language"] as? String
            guard savedMode == answerMode, savedDelay == delay,
                  savedRecording == recording, savedLanguage == transcribeLanguage else {
                return L("服务器没有保存成功，请重试")
            }
            notice = L("已保存")
            return nil
        } catch {
            notice = L("保存失败，请重试")
            return L("保存失败，请检查网络后重试")
        }
    }

    /// 读取/保存本账号的 Bot Token 与 Chat ID。
    /// 保存后服务器回读确认；Bot Token 只提交不回显（留空 = 保留服务器上的原值）。
    func loadTelegram() async -> TelegramConfig? {
        try? await request("telegram")
    }
    func saveTelegram(enabled: Bool, chatID: String, botToken: String) async -> String? {
        guard connected else { return L("未连接服务器，请先连接") }
        guard !busy else { return L("正在处理上一项，请稍后再试") }
        busy = true
        defer { busy = false }
        actionNoticeUntil = Date().addingTimeInterval(6)
        let token = botToken.trimmingCharacters(in: .whitespacesAndNewlines)
        var body: [String: Any] = ["enabled": enabled,
                                   "chat_id": chatID.trimmingCharacters(in: .whitespacesAndNewlines)]
        if !token.isEmpty { body["bot_token"] = token }
        guard let data = try? JSONSerialization.data(withJSONObject: body) else {
            return L("保存失败，请重试")
        }
        do {
            let raw = try await requestData("telegram", data: data)
            let saved = try JSONDecoder().decode(TelegramConfig.self, from: raw)
            return saved.enabled == enabled ? nil : L("服务器没有保存成功，请重试")
        } catch {
            return L("保存失败，请检查网络后重试")
        }
    }
    /// 用户点「复制」时才向服务器要完整 Token。
    func telegramToken() async -> String? {
        let reply: TelegramTokenReply? = try? await request("telegram/token", data: Data("{}".utf8))
        return reply?.bot_token
    }
    func testTelegram() async -> String? {
        guard connected else { return L("未连接服务器，请先连接") }
        guard !busy else { return L("正在处理上一项，请稍后再试") }
        busy = true
        defer { busy = false }
        actionNoticeUntil = Date().addingTimeInterval(6)
        do {
            let _: OkReply = try await request("telegram/test", data: Data("{}".utf8))
            return nil
        } catch {
            return L("发送失败，请检查 Bot Token、Chat ID 与网络")
        }
    }

    func request<T: Decodable>(_ path: String, data: Data? = nil) async throws -> T {
        try JSONDecoder().decode(T.self, from: await requestData(path, data: data))
    }
    /// 和 requestData 一样，但不把 4xx 当异常：上网方式页要显示主控给的原因（比如「关闭 4G 会失联」）。
    func requestRaw(_ path: String, data: Data? = nil) async throws -> (Int, Data) {
        guard let base = URL(string: address), let host = base.host,
              base.user == nil, base.password == nil,
              base.query == nil, base.fragment == nil,
              base.scheme == "https" || (base.scheme == "http" && host == "localhost"),
              !token.isEmpty else { throw URLError(.badURL) }
        guard let url = URL(string: "v1/" + path, relativeTo: base.appendingPathComponent(""))?.absoluteURL else { throw URLError(.badURL) }
        var request = URLRequest(url: url)
        request.timeoutInterval = 15
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        if let data {
            request.httpMethod = "POST"
            request.httpBody = data
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let (body, response) = try await URLSession.shared.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        if http.statusCode == 401 { expireSession(); throw URLError(.userAuthenticationRequired) }
        return (http.statusCode, body)
    }
    func requestData(_ path: String, data: Data? = nil) async throws -> Data {
        guard let base = URL(string: address), let host = base.host,
              base.user == nil, base.password == nil,
              base.query == nil, base.fragment == nil,
              base.scheme == "https" || (base.scheme == "http" && host == "localhost"),
              !token.isEmpty else { throw URLError(.badURL) }
        guard let url = URL(string: "v1/" + path, relativeTo: base.appendingPathComponent(""))?.absoluteURL else { throw URLError(.badURL) }
        var request = URLRequest(url: url)
        request.timeoutInterval = 15
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        if let data {
            request.httpMethod = "POST"
            request.httpBody = data
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let (body, response) = try await URLSession.shared.data(for: request)
        guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
            // 会话过期/被管理员重置后，服务端回 401：
            // 清掉本机 token，登录页会自动盖上来，避免一直拿废 token 空转。
            if let http = response as? HTTPURLResponse, http.statusCode == 401 {
                expireSession()
            }
            throw URLError(.badServerResponse)
        }
        return body
    }

    /// 会话失效：清 Keychain 与内存 token（登录页由根视图根据 token 是否为空自动显示）。
    private func expireSession() {
        guard !token.isEmpty else { return }
        #if targetEnvironment(simulator)
        // 离线演示：假 token 被服务器拒绝时不退出登录。
        if ProcessInfo.processInfo.environment["SIMVOICE_DEMO_OFFLINE"] == "1" { return }
        #endif
        // 等待期已满、服务器已删除账户时，本机的数据也一起清掉。
        if let purgeAt = deletionPurgeAt, purgeAt <= Date() {
            wipeLocalAccount()
            return
        }
        Credentials.delete(address)
        // 401 和主动退出走同一套销毁流程：停 SIP 续租、撤 CallKit、删通话凭据；
        // 否则登录页已经盖上来，后台还在用旧账号注册、甚至能接旧账号的电话。
        let base = address, bearer = token
        let deviceToken = PushRegistrar.shared.token
        let voipToken = VoIPPushRegistrar.shared.token
        VoiceEngine.shared.stopForSessionExpiry()
        if !bearer.isEmpty {
            Task {
                if !deviceToken.isEmpty {
                    await Self.postJSON(base + "/v1/push/unregister", ["token": deviceToken], bearer: bearer)
                }
                if !voipToken.isEmpty {
                    await Self.postJSON(base + "/v1/push/unregister", ["token": voipToken], bearer: bearer)
                }
            }
        }
        token = ""
        email = ""
        setRole("user")
        pushUploaded = ""
        voipUploaded = ""
        UserDefaults.standard.removeObject(forKey: "loginEmail")
        connected = false
        deviceOnline = false
        setDeletionPurgeAt(nil)
        notice = L("登录已过期，请重新登录")
        // 有记住的密码就静默重登一次，避免用户被莫名踢回登录页。
        Task { await autoLoginIfNeeded() }
    }

    /// 启动时 token 为空（换签名装包、Keychain 被清、服务端会话失效）就静默重登一次。
    /// 每次启动最多试一次：密码被改过时只失败一次，不会反复重试。
    func autoLoginIfNeeded() async {
        // 手机锁着时 Keychain 读不到，等解锁回前台由 reloadCredentialsIfLocked 再来。
        guard token.isEmpty, !autoLoginTried, !tokenReadLocked else { return }
        autoLoginTried = true
        guard rememberPassword, let saved = SavedLoginStore.load() else { return }
        await login(email: saved.email, password: saved.password, address: address)
    }

    /// 统一处理登录/注册：成功后把会话 token 存 Keychain，并立刻刷新一次数据。
    func login(email rawEmail: String, password: String, address rawAddress: String) async {
        await authenticate(path: "auth/login", email: rawEmail, password: password, address: rawAddress)
    }

    func register(email rawEmail: String, password: String, address rawAddress: String) async {
        await authenticate(path: "auth/register", email: rawEmail, password: password, address: rawAddress)
    }

    private func authenticate(path: String, email rawEmail: String, password: String, address rawAddress: String) async {
        busy = true
        authNotice = ""
        defer { busy = false }
        let email = rawEmail.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        var base = rawAddress.trimmingCharacters(in: .whitespacesAndNewlines)
        while base.hasSuffix("/") { base.removeLast() }
        guard !email.isEmpty, !password.isEmpty,
              let url = URL(string: base + "/v1/" + path),
              // 登录入口与 requestData 一致：只走 https；
              // http 仅保留 localhost/127.0.0.1 本机调试例外，杜绝明文密码进公网。
              let scheme = url.scheme, let host = url.host,
              scheme == "https" || (scheme == "http" && (host == "localhost" || host == "127.0.0.1")) else {
            authNotice = L("请填写正确的服务器地址、邮箱和密码")
            return
        }
        var request = URLRequest(url: url)
        request.timeoutInterval = 20
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONEncoder().encode(["email": email, "password": password])
        do {
            let (body, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
            guard (200..<300).contains(http.statusCode) else {
                authNotice = Self.serverError(body) ?? L("登录失败，请检查邮箱和密码")
                return
            }
            let session = try JSONDecoder().decode(AuthSession.self, from: body)
            address = base
            token = session.token
            self.email = session.email
            setRole(session.role)
            UserDefaults.standard.set(base, forKey: "serverAddress")
            UserDefaults.standard.set(session.email, forKey: "loginEmail")
            // 记住密码：只有登录成功才存；关掉开关时顺手清掉旧凭据。
            if rememberPassword {
                SavedLoginStore.save(SavedLogin(email: email, password: password))
            } else {
                SavedLoginStore.clear()
            }
            if !Credentials.save(session.token, account: base) {
                authNotice = L("密钥保存失败")
            }
            loadCache()
            settingsLoaded = false
            // 换了账号就先卸掉上一个账号的 SIP 身份再重新领取：
            // 否则 VoiceEngine 单例会带着旧账号的通话凭据继续注册，来电/拨号都落到旧账号上。
            VoiceEngine.shared.resetForAccount()
            pushUploaded = ""            // 【APNs】换账号后要重新登记推送 token
            voipUploaded = ""            // 【PushKit】VoIP token 也要重新归到这个账号
            actionNoticeUntil = Date().addingTimeInterval(6)
            await refresh()
        } catch {
            authNotice = L("连接失败，请检查服务地址和网络")
        }
    }

    private static func serverError(_ body: Data) -> String? {
        struct ErrorBody: Decodable { let error: String }
        return (try? JSONDecoder().decode(ErrorBody.self, from: body))?.error
    }

    /// 已登录账号自己改密码；成功返回 nil，失败返回可直接显示的原因。
    /// 服务端会踢掉其它会话、保留当前这一个（见 auth.change_password 的 keep_token）。
    /// 服务端同时轮换了 SIP 凭据、删掉了全部推送 token（revoke_user_access），
    /// 所以成功后本机必须立刻放下旧通话身份、重新领凭据并重新登记两类推送（同登录路径的做法）。
    func changePassword(old: String, new: String) async -> String? {
        guard !token.isEmpty, let url = URL(string: address + "/v1/auth/password") else { return L("请先登录") }
        guard !busy else { return L("请稍后再试") }
        guard !VoiceEngine.shared.inCall else { return L("通话结束后才能修改密码") }
        busy = true
        defer { busy = false }
        var request = URLRequest(url: url)
        request.timeoutInterval = 20
        request.httpMethod = "POST"
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONEncoder().encode(["old_password": old, "new_password": new])
        do {
            let (body, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse else { return L("修改失败，请稍后再试") }
            guard (200..<300).contains(http.statusCode) else {
                return Self.serverError(body) ?? L("修改失败，请稍后再试")
            }
            if VoiceEngine.shared.inCall {
                Task { await self.resetVoiceAfterCall() }
            } else {
                VoiceEngine.shared.resetForAccount()
                pushUploaded = ""            // 【APNs】服务端已删 token，重新登记普通推送
                voipUploaded = ""            // 【PushKit】VoIP 推送也重新登记
                await refresh()
            }
            return nil
        } catch {
            return L("修改失败，请稍后再试")
        }
    }

    private func resetVoiceAfterCall() async {
        while !Task.isCancelled && VoiceEngine.shared.inCall {
            try? await Task.sleep(nanoseconds: 500_000_000)
        }
        guard !Task.isCancelled else { return }
        VoiceEngine.shared.resetForAccount()
        pushUploaded = ""
        voipUploaded = ""
        await refresh()
    }

    /// 申请注销：服务器登记 7 天等待期，到期才删除；账户在等待期内照常可用。
    /// 老服务端不返回 purge_at，表示已立即删除，这时清掉本机数据。成功返回 nil，否则返回可显示的原因。
    func deleteAccount(password: String) async -> String? {
        guard !token.isEmpty, let url = URL(string: address + "/v1/auth/delete") else { return L("请先登录") }
        guard !busy else { return L("请稍后再试") }
        busy = true
        defer { busy = false }
        var request = URLRequest(url: url)
        request.timeoutInterval = 20
        request.httpMethod = "POST"
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: ["password": password, "confirm": true])
        do {
            let (body, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse else { return L("删除失败，请稍后再试") }
            guard (200..<300).contains(http.statusCode) else {
                return Self.serverError(body) ?? L("删除失败，请稍后再试")
            }
            let reply = try? JSONDecoder().decode(DeletionReply.self, from: body)
            if let purgeAt = reply?.purge_at {
                setDeletionPurgeAt(Date(timeIntervalSince1970: purgeAt))
            } else {
                wipeLocalAccount()
            }
            return nil
        } catch {
            return L("删除失败，请稍后再试")
        }
    }

    private struct DeletionReply: Decodable { let purge_at: Double? }

    /// 撤销注销。成功返回 nil，否则返回可显示的原因。
    func cancelAccountDeletion() async -> String? {
        do {
            _ = try await requestData("auth/delete/cancel", data: Data("{}".utf8))
            setDeletionPurgeAt(nil)
            return nil
        } catch {
            return L("撤销失败，请稍后再试")
        }
    }

    /// 读服务器上的注销状态，换手机或重新登录后也能看到并撤销。
    func refreshAccountStatus() async {
        guard !email.isEmpty, let status: AccountStatus = try? await request("auth/me") else { return }
        setDeletionPurgeAt(status.deletion_purge_at.map { Date(timeIntervalSince1970: $0) })
        if let role = status.role { setRole(role) }
    }

    private func setDeletionPurgeAt(_ date: Date?) {
        deletionPurgeAt = date
        if let date {
            UserDefaults.standard.set(date.timeIntervalSince1970, forKey: "deletionPurgeAt")
        } else {
            UserDefaults.standard.removeObject(forKey: "deletionPurgeAt")
        }
    }

    /// 注销成功后的本机清理：缓存文件、Keychain 会话、账号相关的本地列表与通话状态。
    /// 服务器地址保留，方便下次用同一台服务器重新注册。
    func setRole(_ value: String) {
        role = value
        UserDefaults.standard.set(value, forKey: "accountRole")
    }

    private func wipeLocalAccount() {
        try? FileManager.default.removeItem(at: cacheURL)
        setRole("user")
        let keys = ["selectedDevice-", "notifiedSMS-", "notifiedTranscript-", "notifiedCall-",
                    "seededSMS-", "seededTranscript-", "seededCall-"]
        for key in keys { UserDefaults.standard.removeObject(forKey: key + account) }
        setDeletionPurgeAt(nil)
        Credentials.delete(address)
        token = ""
        email = ""
        authNotice = ""
        pushUploaded = ""
        voipUploaded = ""
        UserDefaults.standard.removeObject(forKey: "loginEmail")
        VoiceEngine.shared.shutdownForLogout()
        loadCache()
        settingsLoaded = false
        connected = false
        deviceOnline = false
        notice = L("账户已删除")
    }

    /// 把系统推送 token 登记到服务器（同一 token 只传一次；失败下轮再试）。
    func uploadPushToken() async {
        guard !token.isEmpty else { return }
        let deviceToken = PushRegistrar.shared.token
        guard !deviceToken.isEmpty, deviceToken != pushUploaded else { return }
        let payload = try? JSONEncoder().encode(["token": deviceToken, "kind": "alert",
                                                "name": UIDevice.current.name])
        do {
            _ = try await requestData("push/register", data: payload)
            pushUploaded = deviceToken
        } catch {
            // 服务器还没升级 / 网络抖动：静默失败，下一轮刷新再试。
        }
    }

    /// 把 VoIP 推送 token 登记到服务器（kind=voip）。
    /// 它是 PushKit 单独给的，和通知 token 不是一个值；没有它服务器就唤醒不了被挂起的 App。
    func uploadVoipToken() async {
        guard !token.isEmpty else { return }
        let deviceToken = VoIPPushRegistrar.shared.token
        guard !deviceToken.isEmpty, deviceToken != voipUploaded else { return }
        let payload = try? JSONSerialization.data(withJSONObject: ["token": deviceToken, "kind": "voip",
                                                                   "name": UIDevice.current.name,
                                                                   "cancel_voip": true])
        do {
            _ = try await requestData("push/register", data: payload)
            voipUploaded = deviceToken
        } catch {
            // 静默失败：下轮刷新再试（VoIP token 可能比通知 token 晚到几秒）。
        }
    }

    func refresh() async {
        guard !refreshing else { return }
        // 未登录不轮询；登录页盖着时不做无意义的 401 请求。
        guard !token.isEmpty else { connected = false; return }
        #if targetEnvironment(simulator)
        // App Store 截图用：离线出图，不访问服务器，也不显示连接失败提示。
        if ProcessInfo.processInfo.environment["SIMVOICE_DEMO_OFFLINE"] == "1" {
            loadCache()
            connected = true
            linkDown = false
            notice = ""
            return
        }
        #endif
        refreshing = true
        defer { refreshing = false }
        do {
            loadCache()
            await AppNotifier.shared.requestIfNeeded()
            // 已允许通知才去要设备 token；只申请一次（每秒重复调用会白耗系统资源）。
            if AppNotifier.shared.authorized && !pushRequested {
                pushRequested = true
                PushRegistrar.shared.request()
            }
            let status: GatewayStatus = try await request("status")
            if !settingsLoaded {
                let preferences: Preferences = try await request("settings")
                settings = preferences
                clampAnswerDelay()
                settingsLoaded = true
                await pushLanguage()
            }
            if let page: ContactsPage = try? await request("contacts"), page.items != contacts {
                contacts = page.items
                persist()
            }
            // 设备列表：最多 30 秒拉一次（列表为空时立即拉）。用 try? 兜住，
            // 老服务端没有 /v1/devices 时拿不到就保持空列表，界面自然退回单设备表现（只增不改）。
            if devices.isEmpty || Date().timeIntervalSince(lastDevicesCheck) > 30 {
                lastDevicesCheck = Date()
                await reloadDevices()
            }
            var more = true
            var messagesChanged = false
            while more {
                // deleted=1：别的手机删到回收站 / 从回收站恢复的短信也同步过来。
                let page: SyncPage = try await request("sync?after=\(cursor)&deleted=1")
                if !page.items.isEmpty {
                    messagesChanged = true
                    for item in page.items {
                        messages.removeAll { $0.id == item.id }
                        if item.deleted_at == nil { messages.append(item) }
                    }
                    messages.sort { $0.created_at > $1.created_at }
                }
                cursor=page.cursor; more=page.more
            }
            if messagesChanged { persist() }
            var callEvents: [CallRecord] = []
            var callsMore = true
            var callsChanged = false
            while callsMore {
                let page: CallPage = try await request("calls?after=\(callCursor)")
                callEvents.append(contentsOf: page.items)
                if !page.items.isEmpty { callsChanged = true }
                for item in page.items {
                    // 同一通电话的后续事件（响铃→挂断）只换状态，**时间保留最早那一刻（来电时间）**：
                    // 这样列表显示的是来电时刻，跟本机记录的“开始时间”也能对齐判重。
                    if let index = calls.firstIndex(where: { $0.id == item.id }) {
                        let keep = (calls[index].date ?? .distantFuture) < (item.date ?? .distantFuture)
                            ? calls[index].created_at : item.created_at
                        calls[index] = CallRecord(id: item.id, number: item.number, direction: item.direction,
                                                  state: item.state, source_time: item.source_time, created_at: keep,
                                                  device_id: item.device_id, quiet: item.quiet ?? calls[index].quiet)
                    } else {
                        calls.append(item)
                    }
                }
                calls.sort { $0.created_at > $1.created_at }
                callCursor=page.cursor; callsMore=page.more
            }
            if callsChanged { persist() }
            // 删除记录很少变：最多 30 秒查一次（前台轮询 1 秒一轮，不能每轮都打一次接口）。
            if Date().timeIntervalSince(lastDeletionsCheck) > 30 {
                lastDeletionsCheck = Date()
                await syncDeletions()
            }
            if Date().timeIntervalSince(lastTranscriptCheck) > 10 {
                lastTranscriptCheck = Date()
                if let recordings: [TranscriptRow] = try? await request("recordings") {
                    noteTranscripts(recordings.map { ($0.id, $0.transcript_status, $0.number, $0.transcript) })
                }
            }
            var notifyChanged = false
            var notified = Set(notifiedMessages)
            // 取最新的来信对象本身：既用来判定“是否通知过”，也用来取号码和正文
            let recentInbound = messages.prefix(300).filter { $0.direction == "inbound" }
            let recentSet = Set(recentInbound.map { $0.id })
            if !notified.subtracting(recentSet).isEmpty {           // 已滑出窗口的旧登记丢掉
                notified.formIntersection(recentSet); notifyChanged = true
            }
            if !seededMessages {
                // 首次连接：只登记，不推送，避免把历史短信全部刷一遍
                if !recentSet.isSubset(of: notified) { notified.formUnion(recentSet) }
                seededMessages = true; notifyChanged = true
            } else {
                for item in recentInbound where !notified.contains(item.id) {
                    notified.insert(item.id); notifyChanged = true
                    if settings.notify_app && AppNotifier.shared.authorized {
                        AppNotifier.shared.post(id:"sms-" + item.id,
                                                title:L("新短信 · ") + item.number,
                                                body: Self.notificationBody(item.body, empty: L("（空短信）")))
                    }
                }
            }
            var callNotified = Set(notifiedCalls)
            let notifiable = callEvents.filter { $0.direction == "incoming" && ($0.state == "ringing" || $0.state == "missed") }
            if !seededCalls {
                // 首次连接：只登记，不推送，避免把历史通话全部刷一遍
                callNotified.formUnion(notifiable.map { $0.id + "#" + $0.state })
                seededCalls = true; notifyChanged = true
            } else {
                for event in notifiable where !callNotified.contains(event.id + "#" + event.state) {
                    callNotified.insert(event.id + "#" + event.state); notifyChanged = true
                    // 关掉「新短信与转写完成时通知 App」
                    // 只应该让短信/转写安静，**不能顺带把来电也静音**：那是丢电话，不是去打扰。
                    // 通知权限没给（authorized=false）仍然不发，避免无权限时白排一次本地通知。
                    if AppNotifier.shared.authorized {
                        AppNotifier.shared.post(id:"call-" + event.id + "-" + event.state,
                                                title:(event.state == "missed" ? L("未接来电 · ") : L("来电 · ")) + event.number,
                                                body:event.state == "missed" ? L("这通电话没人接") : L("SimVoice SIM 收到来电，正在响铃"))
                    }
                }
            }
            if notifyChanged { notifiedMessages = Array(notified); notifiedCalls = Array(callNotified.suffix(300)); persistNotify() }
            connected = true; deviceOnline=status.device_connected; smsEnabled=status.sms_enabled
            lastReachableAt = Date(); linkDown = false; failingSince = nil
            // 真实连上了：把启动时的「尚未连接服务端」清掉，不要留在界面上。
            if notice == L("尚未连接服务端") { notice = "" }
            // 跟着网关心跳一起更新；根视图会把值同步给通话模块（拨号要按它补国家码）。
            if simMCC != status.sim_mcc { simMCC = status.sim_mcc }
            UserDefaults.standard.set(address, forKey:"serverAddress")
            // 把系统给的推送 token 交给服务器（拿到 token 后每轮检查一次，成功一次就停）。
            await uploadPushToken()
            // VoIP token 也一起登记，来电唤醒要靠它。
            await uploadVoipToken()
            if Date() >= actionNoticeUntil {
                let statusText = status.device_connected ? L("设备在线") : L("接口已连接 · 设备离线；显示已同步短信")
                let finalText = Credentials.save(token, account:address) ? statusText : statusText + L(" · 密钥保存失败")
                if notice != finalText { notice = finalText }
            }
        } catch {
            // 单次失败 / 切页先不打扰：容忍窗口内界面保持原样，连续 5 秒连不上才算断连。
            let since = failingSince ?? Date()
            failingSince = since
            if Date().timeIntervalSince(since) < Self.heartbeatGrace { return }
            connected = false; linkDown = true
            if Date() >= actionNoticeUntil { notice = L("连接失败，请检查服务地址和访问密钥") }
        }
    }

    private func pushLanguage() async {
        guard !languagePushed else { return }
        languagePushed = true
        guard settings.transcribe_language_used != settings.resolvedTranscribeLanguage else { return }
        settings.transcribe_language_used = settings.resolvedTranscribeLanguage
        _ = try? await requestData("settings", data: JSONEncoder().encode(settings))
    }

    private func clampAnswerDelay() {
        let clamped = min(max(settings.answer_delay, 5), 20)
        if settings.answer_delay != clamped { settings.answer_delay = clamped }
    }

    /// 清掉本机保存的会话 token（＝退出登录）。
    /// 退出后保留服务器地址，方便下次登录；根视图会自动盖上登录页。
    /// 同时通知服务端吊销这个会话（失败不影响本机退出，密码重置也会吊销全部会话）。
    func logout() {
        setDeletionPurgeAt(nil)
        if !token.isEmpty {
            let base = address, bearer = token
            let deviceToken = PushRegistrar.shared.token
            let voipToken = VoIPPushRegistrar.shared.token
            Task {
                if !deviceToken.isEmpty {
                    await Self.postJSON(base + "/v1/push/unregister", ["token": deviceToken], bearer: bearer)
                }
                if !voipToken.isEmpty {
                    await Self.postJSON(base + "/v1/push/unregister", ["token": voipToken], bearer: bearer)
                }
                await Self.postJSON(base + "/v1/auth/logout", [:], bearer: bearer)
            }
            Credentials.delete(address)
        }
        token = ""
        email = ""
        authNotice = ""
        pushUploaded = ""
        voipUploaded = ""
        UserDefaults.standard.removeObject(forKey: "loginEmail")
        // 主动退出就忘掉密码，避免下次启动又被自动登回来。
        SavedLoginStore.clear()
        // 退出必须把 SIP 身份一起销毁：注销注册、断开 core、
        // 删掉 Keychain 里的通话凭据、清掉 CallKit 待接来电 —— 否则换账号后仍会用上一个账号通话。
        VoiceEngine.shared.shutdownForLogout()
        loadCache()
        settingsLoaded = false
        connected = false
        deviceOnline = false
        notice = L("已退出登录")
    }

    /// 一个最小的带 Bearer 的 JSON POST（退出/解绑推送用，失败静默）。
    private static func postJSON(_ urlString: String, _ body: [String: String], bearer: String) async {
        guard let url = URL(string: urlString) else { return }
        var request = URLRequest(url: url)
        request.timeoutInterval = 10
        request.httpMethod = "POST"
        request.setValue("Bearer " + bearer, forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONEncoder().encode(body)
        _ = try? await URLSession.shared.data(for: request)
    }

    func save() async -> String? {
        guard connected else { return L("未连接服务器，请先连接") }
        guard !busy else { return L("正在处理上一项，请稍后再试") }
        busy = true
        defer { busy = false }
        // 让「偏好已保存」在设置页里停得住，不被 1 秒后的轮询覆盖
        actionNoticeUntil = Date().addingTimeInterval(6)
        do {
            settings.transcribe_language_used = settings.resolvedTranscribeLanguage
            clampAnswerDelay()
            settings = try await request("settings", data: JSONEncoder().encode(settings))
            clampAnswerDelay()   // 服务端回传后（它仍允许 5…60）再夹一次，防止本机被冲回大值
            // 回读：以服务器上的实际存值为准，核对与刚保存的一致。
            let saved: Preferences = try await request("settings")
            guard saved.transcribe == settings.transcribe,
                  saved.translate == settings.translate,
                  saved.retention_days == settings.retention_days,
                  saved.transcribe_language == settings.transcribe_language else {
                notice = L("保存失败，请重试")
                return L("服务器没有保存成功，请重试")
            }
            settings = saved
            clampAnswerDelay()
            notice = L("偏好已保存，对下一通电话生效")
            return nil
        } catch {
            notice = L("保存失败，请重试")
            return L("保存失败，请检查网络后重试")
        }
    }

    /// 通知正文：直接用原文；太长时截断，避免在通知中心被系统截得乱七八糟。empty 是内容为空时的占位文案。
    private static func notificationBody(_ text: String?, empty: String) -> String {
        let trimmed = (text ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { return empty }
        return trimmed.count > 200 ? String(trimmed.prefix(200)) + "…" : trimmed
    }

    func submit(id: UUID, number: String, body: String) async -> Bool {
        guard connected, !busy else { return false }
        busy = true
        defer { busy = false }
        actionNoticeUntil = Date().addingTimeInterval(6)   // 提交结果（例如“排队等待设备”）别被轮询冲掉
        do {
            // 发出的短信走当前选中的网关：带上 device_id（老服务端会忽略这个键，默认设备 1）。
            // 用 smsDeviceInfo 解析出的具体设备号（选了「全部 SIM」时 = 第一台能发短信的）。
            let data = try JSONSerialization.data(withJSONObject: ["id": id.uuidString, "number": number, "body": body,
                                                                   "device_id": smsDeviceInfo?.id ?? currentDeviceId])
            let message: SMS = try await request("messages", data: data)
            messages.removeAll { $0.id == message.id }
            messages.insert(message, at: 0)
            persist()
            notice = message.statusText
            return true
        } catch { notice = L("提交未确认；请保持内容不变重试，避免重复短信"); return false }
    }
}

@main struct SimVoiceApp: App {
    // 系统回调（设备 token）必须经 AppDelegate 拿到。
    @UIApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @StateObject private var store = Store.shared
    // 通话引擎是单例：App 被 VoIP 推送在后台唤醒时，根视图可能还没建起来，
    // 推送处理必须能直接拿到同一个引擎（否则会拿到一个没接上 CallKit 的新实例）。
    @ObservedObject private var voice = VoiceEngine.shared
    // App 级观察：切换语言时整个视图树重绘（立即生效，不用重启）。
    @StateObject private var lang = LanguageManager.shared
    @Environment(\.scenePhase) private var scenePhase
    @State private var lastProvisionTry = Date.distantPast

    /// 锁屏时被唤起、token 没读出来的进程：解锁 / 回前台后补读，并恢复通话注册。
    private func reloadAfterUnlock() {
        let wasEmpty = store.token.isEmpty
        store.reloadCredentialsIfLocked()
        if wasEmpty, !store.token.isEmpty { voice.restoreOnFirstActive() }
    }
    // 当前选中的页签，以及「按网关能力算出来的可见页签」。
    // App Store 截图用：可以用环境变量直接打开某一页签（Release 包行为不变）。
    @State private var tab = ProcessInfo.processInfo.environment["SIMVOICE_DEMO_TAB"].flatMap(Int.init) ?? 0
    private var capabilities: Set<String> {
        guard let info = store.selectedDeviceInfo, let caps = info.capabilities, !caps.isEmpty else {
            return ["sms", "voice", "recording"]
        }
        return Set(caps)
    }
    private var showsMessages: Bool { capabilities.contains("sms") }
    private var showsVoice: Bool { capabilities.contains("voice") }
    private var visibleTabs: [Int] {
        var tabs: [Int] = []
        if showsMessages { tabs.append(0) }
        if showsVoice { tabs.append(contentsOf: [1, 2]) }
        tabs.append(3)
        if showsVoice { tabs.append(4) }
        return tabs
    }

    init() {
        BGTaskScheduler.shared.register(forTaskWithIdentifier: backgroundRefreshTaskID, using: nil) { task in
            guard let refreshTask = task as? BGAppRefreshTask else { task.setTaskCompleted(success: false); return }
            SimVoiceApp.scheduleRefresh()                        // 先把下一次排上，避免只跑一次
            let work = Task { @MainActor in await Store.shared.refresh() }
            refreshTask.expirationHandler = { work.cancel() }         // 系统要回收时间时取消本轮
            Task { _ = await work.value; refreshTask.setTaskCompleted(success: true) }
        }
    }

    /// 排一次后台刷新。iOS 只是“尽量”在约 15 分钟后或更晚执行，不保证时间、也不保证一定会执行（可能稍等或很长时间）。
    nonisolated static func scheduleRefresh() {
        let request = BGAppRefreshTaskRequest(identifier: backgroundRefreshTaskID)
        request.earliestBeginDate = Date(timeIntervalSinceNow: 15 * 60)
        try? BGTaskScheduler.shared.submit(request)
    }

    var body: some Scene {
        WindowGroup {
            // 未登录时直接把登录页当根视图：
            // 少一次模态动画、也少构建 5 个 tab，打开更快，还不会和设置面板抢同一个展示位。
            Group {
                if store.token.isEmpty {
                    LoginView()
                } else {
                    TabView(selection: $tab) {
                if showsMessages {
                    MessagesView().tabItem { Label(lang.t("短信"), systemImage: "message.fill") }.tag(0)
                }
                if showsVoice {
                    CallsView().tabItem { Label(lang.t("通话"), systemImage: "clock.fill") }.tag(1)
                    KeypadView().tabItem { Label(lang.t("拨号"), systemImage: "circle.grid.3x3.fill") }.tag(2)
                }
                ContactsView().tabItem { Label(lang.t("通讯录"), systemImage: "person.crop.circle.fill") }.tag(3)
                if showsVoice {
                    VoicemailView().tabItem { Label(lang.t("语音"), systemImage: "recordingtape") }.tag(4)
                }
            }
            // 选中的那台网关不支持某个页签时（例如纯短信网关）自动落到还看得见的页签上。
            .onChange(of: capabilities) { _ in
                if !visibleTabs.contains(tab) { tab = visibleTabs.first ?? 3 }
            }
                }
            }
            .environmentObject(store)
            .environmentObject(voice)
            .environmentObject(lang)
            .task {
                // token 丢了（换签名装包、Keychain 被清等）时先用记住的密码静默重登，避免直接弹登录页。
                await store.autoLoginIfNeeded()
                // 开关开着时，退到后台也不再注销 SIP 注册：
                // 音频保活让 App 一直活着，注册就一直有效，来电可以实时进来（而不是等回前台才重连）。
                voice.keepRegisteredInBackground = store.keepAlive
                Task { @MainActor in
                    try? await Task.sleep(nanoseconds: 300_000_000)
                    if !store.token.isEmpty { voice.restoreOnFirstActive() }
                }
                while !Task.isCancelled {
                    if !store.token.isEmpty { await store.refresh() }
                    // 冷启动时 scenePhase 可能已经是 active，不会触发 onChange：这里补一次。
                    if store.quietTzColdStart, store.connected, !store.devices.isEmpty {
                        store.quietTzColdStart = false
                        await store.syncQuietTimeZone()
                    }
                    // 拨号不带「+」时补哪个国家码，由网关那张卡决定（加拿大 +1 / 大陆 +86…）。
                    // 必须跟着**当前选中的网关**取 MCC，不能固定用设备 1 的
                    // （否则「选中网关2」时这行和拨号补码都会按网关1的国家走，拨到错的国家）。
                    // 这段同步已收进 VoiceEngine.applyDialGateway（轮询仍是兜底，
                    // 但切换时 app 会立即调用它，不再是唯一路径 —— 否则「切完马上拨」会用上一台的参数）。
                    // 拨号参数按「能打电话的那台」解析（选了「全部 SIM」= 第一台能打电话的）。
                    voice.applyDialGateway(device: store.voiceDeviceInfo)
                    // 没配置过要领取；TURN 短期凭据快过期（45 分钟）也重新领取，身份不变就不会断开注册。
                    if store.connected, !voice.configured || (voice.credentialsStale && !voice.inCall),
                       !voice.operationPending,
                       Date().timeIntervalSince(lastProvisionTry) > 30 {
                        lastProvisionTry = Date()
                        await voice.provision(using: store)
                    }
                    do { try await Task.sleep(nanoseconds:1_000_000_000) } catch { break }
                }
            }
            .onChange(of: scenePhase) { phase in
                voice.sceneChanged(phase)
                if phase == .background {
                    SimVoiceApp.scheduleRefresh()
                    if store.keepAlive && !voice.hasCall { BackgroundKeeper.shared.start() }
                }
                if phase == .active {
                    reloadAfterUnlock()
                    BackgroundKeeper.shared.stop()
                    Task { await store.syncQuietTimeZone() }
                }
            }
            .onReceive(NotificationCenter.default.publisher(for: UIApplication.protectedDataDidBecomeAvailableNotification)) { _ in
                reloadAfterUnlock()
            }
            .onChange(of: voice.hasCall) { onCall in
                if onCall { BackgroundKeeper.shared.stop() }
                else if scenePhase == .background && store.keepAlive { BackgroundKeeper.shared.start() }
            }
            .onChange(of: store.keepAlive) { on in
                voice.keepRegisteredInBackground = on
                if !on { BackgroundKeeper.shared.stop() }
                else if scenePhase == .background && !voice.hasCall { BackgroundKeeper.shared.start() }
            }
            .fullScreenCover(isPresented: Binding(get: { voice.hasCall || voice.pushWaiting }, set: { _ in })) {
                ActiveCallView().environmentObject(voice).tint(Color("AccentColor"))
            }
            .tint(Color("AccentColor"))
        }
    }
}

/// 列表右侧的时间戳：今天只显示时刻，其余显示日期（对齐 iOS 列表习惯）。
func listStamp(_ date: Date?) -> String {
    guard let date else { return "" }
    return Calendar.current.isDateInToday(date)
        ? date.formatted(date: .omitted, time: .shortened)
        : date.formatted(date: .numeric, time: .omitted)
}

/// `+19055550104` 这种一串数字很难读，按北美习惯排成 `+1 (905) 555-0104`。
/// 只认「+1 开头且共 11 位」这一种情况（NANP）；其它地区（如 +86）没有统一格式，
/// 以及「未上报」这类非号码文本，一律**原样返回** —— 绝不为了好看把号码改错。
func prettyPhone(_ raw: String) -> String {
    let digits = raw.filter { $0.isNumber }
    guard raw.hasPrefix("+1"), digits.count == 11 else { return raw }
    let body = String(digits.dropFirst())          // 去掉国家码 1，剩 10 位
    return "+1 (\(body.prefix(3))) \(body.dropFirst(3).prefix(3))-\(body.suffix(4))"
}

struct ContactRecord: Codable, Identifiable, Hashable {
    var number: String
    var name: String
    var id: String { number }
}

struct SettingsToolbar: ViewModifier {
    @State private var show = false
    @EnvironmentObject private var voice: VoiceEngine
    @EnvironmentObject private var lang: LanguageManager
    func body(content: Content) -> some View {
        content
            .toolbar {
                ToolbarItem(placement: .navigationBarLeading) {
                    Button { show = true } label: { Image(systemName: "gearshape") }.accessibilityLabel(lang.t("设置"))
                }
            }
            .sheet(isPresented: $show) { SettingsView().environmentObject(Store.shared).environmentObject(voice) }
            .onAppear {
                #if targetEnvironment(simulator)
                // App Store 截图用：自动打开设置页。
                if ProcessInfo.processInfo.environment["SIMVOICE_DEMO_SETTINGS"] == "1" { show = true }
                #endif
            }
    }
}
extension View {
    func settingsToolbar() -> some View { modifier(SettingsToolbar()) }
}

/// 顶部 SIM 选择器下面的状态：选中的设备离线（或 App 连不上服务器）时，选择器里打红叉、下面一行红字。
/// voice = 拨号页：板子在线但通话没注册上也提示。没问题时返回 nil。
@MainActor func deviceStatusProblem(_ store: Store, selection: Int?, voice: Bool = false) -> String? {
    let lang = LanguageManager.shared
    if store.linkDown { return lang.t("App 没连上服务器") }
    if let id = selection, let d = store.devices.first(where: { $0.id == id }) {
        if !d.online { return lang.t("这个设备不在线") }
        if voice && !d.connected { return lang.t("通话未连接") }
        return nil
    }
    if !store.devices.isEmpty && store.devices.allSatisfy({ !$0.online }) { return lang.t("全部 SIM 都不在线") }
    return nil
}

/// SIM 选择器的外观（短信 / 通话记录 / 语音信箱 / 拨号页共用）：有问题时图标换成红叉，下面加一行红字。
struct DeviceChipLabel: View {
    let icon: String
    let title: String
    let problem: String?
    var body: some View {
        VStack(spacing: 1) {
            HStack(spacing: 5) {
                Image(systemName: problem == nil ? icon : "xmark.circle.fill").font(.caption)
                    .foregroundStyle(problem == nil ? Color("AccentColor") : Color.red)
                Text(title).font(.subheadline.weight(.medium)).lineLimit(1)
                Image(systemName: "chevron.down").font(.system(size: 9, weight: .bold))
            }
            .foregroundStyle(Color("AccentColor"))
            .padding(.horizontal, 12).padding(.vertical, problem == nil ? 6 : 3)
            .background(Capsule().fill(Color(.secondarySystemBackground)))
            if let problem {
                Text(problem).font(.caption2.weight(.medium)).foregroundStyle(.red).lineLimit(1)
            }
        }
        .accessibilityElement(children: .combine)
    }
}

struct DeviceFilterPicker: View {
    @EnvironmentObject var store: Store
    @ObservedObject private var lang = LanguageManager.shared
    @Binding var selection: Int?
    private var current: String {
        if let id = selection, let d = store.devices.first(where: { $0.id == id }) { return d.name }
        return lang.t("全部 SIM")
    }
    /// 菜单项：当前选中项打勾（Menu 不像 Picker 那样自动打勾，要自己加）。
    @ViewBuilder private func entry(_ title: String, _ value: Int?) -> some View {
        Button { selection = value } label: {
            if selection == value { Label(title, systemImage: "checkmark") } else { Text(title) }
        }
    }
    var body: some View {
        Menu {
            entry(lang.t("全部 SIM"), nil)
            ForEach(store.devices) { d in entry(d.name, d.id) }
        } label: {
            DeviceChipLabel(icon: "line.3.horizontal.decrease.circle", title: current,
                            problem: deviceStatusProblem(store, selection: selection))
        }
    }
}

struct MessagesView: View {
    @EnvironmentObject var store: Store
    @ObservedObject private var lang = LanguageManager.shared
    @Environment(\.horizontalSizeClass) private var hSize
    @State private var compose = false
    @State private var path = NavigationPath()
    @State private var pendingOpen: String?
    @State private var selectedNumber: String?
    // 左滑删除一段短信会话时先弹确认。
    @State private var deleteThread: String?
    // 多选删除：editing 时点行就是勾选；删的是选中的整段会话（进回收站）。
    @State private var editing = false
    @State private var picked = Set<String>()
    @State private var confirmBulk = false
    @State private var showTrash = false
    /// Duo 内屏横屏约 950pt 宽，固定 280 会把「Google Voice 7909」挤成三行。
    /// 现在按窗口宽度取 45%，并夹在 300~440 之间：横屏约 430、竖屏约 300、iPad 最多 440。
    @State private var containerWidth: CGFloat = 0
    private var sidebarIdealWidth: CGFloat {
        min(440, max(300, (containerWidth > 0 ? containerWidth : 700) * 0.45))
    }
    /// 真正的“在线” = 心跳没断且网关心跳在（两个条件都要）
    private var online: Bool { !store.linkDown && store.deviceOnline }
    private var numbers: [String] {
        var seen = Set<String>()
        // 直接用全局那一个选择（store.activeDevice）。
        return store.messages(device: store.activeDevice).compactMap { seen.insert($0.number).inserted ? $0.number : nil }
    }
    var body: some View {
        Group {
            if hSize == .regular {
                splitBody
            } else {
                compactBody
            }
        }
        // 两栏时选中的号码若被筛掉（换网关 / 删记录），自动回到「未选择」，避免右侧停在一个空会话。
        .onChange(of: numbers) { list in
            if let current = selectedNumber, !list.contains(current) { selectedNumber = nil }
            picked.formIntersection(list)
        }
        .onChange(of: store.activeDevice) { _ in picked.removeAll() }
        .sheet(isPresented: $showTrash) {
            MessageTrashView().environmentObject(store)
        }
        .alert(String(format: lang.t("删除 %d 段会话？"), picked.count), isPresented: $confirmBulk) {
            Button(lang.t("取消"), role: .cancel) {}
            Button(lang.t("删除"), role: .destructive) {
                let device = store.activeDevice
                let chosen = picked.map { (number: $0, device: device) }
                Task {
                    if await store.trashMessages(conversations: chosen) == nil {
                        picked.removeAll()
                        editing = false
                    }
                }
            }
        } message: {
            Text(lang.t("会移到回收站，30 天内可以恢复。正在发送的短信不会删。"))
        }
        // 撰写页关掉之后再推入会话（sheet 未关闭时 push 会被系统忽略）。
        .onChange(of: compose) { showing in
            guard !showing, let number = pendingOpen else { return }
            pendingOpen = nil
            path.append(number)
        }
        .task {
            #if targetEnvironment(simulator)
            // App Store 截图用：直接打开指定会话。
            guard let thread = ProcessInfo.processInfo.environment["SIMVOICE_DEMO_THREAD"], !thread.isEmpty else { return }
            try? await Task.sleep(nanoseconds: 2_000_000_000)
            if hSize == .regular { selectedNumber = thread } else { path.append(thread) }
            #endif
        }
        .sheet(isPresented: $compose) {
            NavigationStack {
                // 发完短信：两栏模式直接把右侧切到这段会话，折叠模式等 sheet 关掉再 push。
                ComposeView(onSent: { number in
                    compose = false
                    if hSize == .regular { selectedNumber = number } else { pendingOpen = number }
                }, onOpen: { number in
                    compose = false
                    if hSize == .regular { selectedNumber = number } else { pendingOpen = number }
                })
                .navigationTitle(lang.t("新短信"))
            }.environmentObject(store)
        }
        .alert(lang.t("删除这段短信？"), isPresented: Binding(
            get: { deleteThread != nil },
            set: { if !$0 { deleteThread = nil } }
        )) {
            Button(lang.t("取消"), role: .cancel) { deleteThread = nil }
            Button(lang.t("删除"), role: .destructive) {
                if let number = deleteThread {
                    Task { await store.deleteConversation(number: number, device: store.activeDevice) }
                }
                deleteThread = nil
            }
        } message: {
            Text(lang.t("会移到回收站，30 天内可以恢复。正在发送的短信不会删。"))
        }
    }
    private var compactBody: some View {
        NavigationStack(path: $path) {
            messageList(selection: nil)
                .navigationTitle(lang.t("短信"))
                .toolbar { listToolbar }
                .settingsToolbar()
                // 行的跳转统一用 value:，这样发完短信可以用 path.append 直接进入这段会话。
                .navigationDestination(for: String.self) { number in
                    ConversationView(number: number, deviceFilter: store.activeDevice)
                }
        }
    }
    private var splitBody: some View {
        NavigationSplitView {
            messageList(selection: $selectedNumber)
                .navigationTitle(lang.t("短信"))
                .navigationSplitViewColumnWidth(min: 300, ideal: sidebarIdealWidth, max: 460)
                .toolbar { listToolbar }
                .settingsToolbar()
        } detail: {
            if let number = selectedNumber {
                ConversationView(number: number, deviceFilter: store.activeDevice)
            } else {
                VStack(spacing: 12) {
                    Image(systemName: "bubble.left.and.bubble.right")
                        .font(.system(size: 34, weight: .light)).foregroundStyle(Color("AccentColor"))
                    Text(lang.t("选择一条会话", "select a conversation")).font(.headline)
                    Text(lang.t("左侧点一个号码，会在这里打开对话。", "Pick a number on the left to open the conversation here."))
                        .font(.footnote).foregroundStyle(.secondary).multilineTextAlignment(.center)
                }.frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .onContainerWidthChange { containerWidth = $0 }
    }
    /// 列表本体：compact 用 NavigationLink；regular 用 selection（右侧详情由分栏负责）。
    @ViewBuilder private func messageList(selection: Binding<String?>?) -> some View {
        Group {
            if let selection {
                List(selection: selection) { listRows(selectable: true) }
            } else {
                List { listRows(selectable: false) }
            }
        }
        .listStyle(.plain)
        .scrollContentBackground(.hidden)
        .background(Color(.systemBackground))
        .refreshable { await store.refresh() }
        .safeAreaInset(edge: .bottom) {
            if editing {
                HStack {
                    Button(picked.count == numbers.count && !numbers.isEmpty ? lang.t("取消全选") : lang.t("全选")) {
                        if picked.count == numbers.count { picked.removeAll() } else { picked = Set(numbers) }
                    }
                    Spacer()
                    Text(String(format: lang.t("已选 %d"), picked.count)).font(.footnote).foregroundStyle(.secondary)
                    Spacer()
                    Button(role: .destructive) { confirmBulk = true } label: {
                        Label(lang.t("删除"), systemImage: "trash")
                    }
                    .disabled(picked.isEmpty || store.busy || !store.connected)
                }
                .padding(.horizontal, 16).padding(.vertical, 10)
                .background(.ultraThinMaterial)
            }
        }
    }
    @ViewBuilder private func listRows(selectable: Bool) -> some View {
        if store.linkDown || (store.connected && !store.deviceOnline) {
            Label(store.notice.isEmpty ? L("尚未连接服务端") : store.notice,
                  systemImage: store.linkDown ? "wifi.slash" : "antenna.radiowaves.left.and.right.slash")
                .font(.footnote).foregroundStyle(.secondary)
        }
        if store.messages(device: store.activeDevice).isEmpty {
            EmptyState(icon: "bubble.left.and.bubble.right",
                       title: store.connected ? lang.t("还没有短信") : lang.t("你的短信，随时相连"),
                       detail: store.connected ? "" : lang.t("连接服务后，这里会显示 SimVoice SIM 收到的短信。"))
        }
        ForEach(numbers, id: \.self) { number in
            if editing {
                Button {
                    if picked.contains(number) { picked.remove(number) } else { picked.insert(number) }
                } label: {
                    HStack(spacing: 10) {
                        Image(systemName: picked.contains(number) ? "checkmark.circle.fill" : "circle")
                            .font(.title3)
                            .foregroundStyle(picked.contains(number) ? Color("AccentColor") : Color.secondary)
                        row(number)
                    }
                }
                .buttonStyle(.plain)
            } else if selectable {
                row(number).tag(number)
                    .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                        Button(role: .destructive) { deleteThread = number } label: {
                            Label(lang.t("删除"), systemImage: "trash")
                        }
                    }
            } else {
                NavigationLink(value: number) { row(number) }
                    .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                        Button(role: .destructive) { deleteThread = number } label: {
                            Label(lang.t("删除"), systemImage: "trash")
                        }
                    }
            }
        }
    }
    @ToolbarContentBuilder private var listToolbar: some ToolbarContent {
        ToolbarItem(placement: .principal) {
            if !store.devices.isEmpty { DeviceFilterPicker(selection: $store.activeDevice) }
        }
        // 左上角的设置齿轮由 .settingsToolbar() 提供；右上角：「…」（选择 / 回收站）和「新短信」。
        ToolbarItemGroup(placement: .navigationBarTrailing) {
            if editing {
                Button(lang.t("完成")) { editing = false; picked.removeAll() }
            } else {
                Menu {
                    Button { selectedNumber = nil; editing = true } label: {
                        Label(lang.t("选择"), systemImage: "checkmark.circle")
                    }
                    .disabled(numbers.isEmpty)
                    Button { showTrash = true } label: {
                        Label(lang.t("回收站"), systemImage: "trash")
                    }
                } label: { Image(systemName: "ellipsis.circle") }
                Button { compose = true } label: { Image(systemName: "square.and.pencil") }.disabled(!store.connected)
            }
        }
    }
    @ViewBuilder private func row(_ number: String) -> some View {
        let latest = store.messages(device: store.activeDevice).first { $0.number == number }
        let name = store.contactName(for: number) ?? number
        HStack(spacing: 12) {
            ZStack {
                Circle().fill(Color(.systemGray5))
                Text(String(name.prefix(1))).font(.headline).foregroundStyle(Color("AccentColor"))
            }.frame(width: 44, height: 44)
            VStack(alignment: .leading, spacing: 3) {
                Text(name).font(.headline).foregroundStyle(Color.primary)
                    .lineLimit(2).minimumScaleFactor(0.85)
                Text(latest?.body ?? "").font(.subheadline).foregroundStyle(.secondary).lineLimit(1)
            }
            // 让名字/预览优先拿到宽度，日期列固定不被压缩。
            .layoutPriority(1)
            Spacer(minLength: 8)
            VStack(alignment: .trailing, spacing: 2) {
                Text(listStamp(latest?.date)).font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: true, vertical: false)
                SimBadge(device: latest?.device_id)
            }
        }
    }
}
/// 短信回收站：多选恢复 / 永久删除，或清空。30 天后服务器自动永久删除。
struct MessageTrashView: View {
    @EnvironmentObject var store: Store
    @ObservedObject private var lang = LanguageManager.shared
    @Environment(\.dismiss) private var dismiss
    @State private var items: [SMS] = []
    @State private var loaded = false
    @State private var picked = Set<String>()
    @State private var confirmPurge = false
    @State private var confirmEmpty = false
    @State private var working = false
    @State private var loadFailed = false
    @State private var actionError: String?

    var body: some View {
        NavigationStack {
            List(selection: $picked) {
                if loadFailed && items.isEmpty {
                    Text(lang.t("加载失败，下拉重试")).foregroundStyle(.red)
                } else if loaded && items.isEmpty {
                    Text(lang.t("回收站是空的")).foregroundStyle(.secondary)
                } else if items.count >= 1000 {
                    Text(lang.t("只显示最近删除的 1000 条")).font(.footnote).foregroundStyle(.secondary)
                }
                ForEach(items) { item in
                    VStack(alignment: .leading, spacing: 3) {
                        HStack {
                            Text(store.contactName(for: item.number) ?? item.number).font(.headline)
                            Spacer()
                            SimBadge(device: item.device_id)
                        }
                        Text(item.body).font(.subheadline).foregroundStyle(.secondary).lineLimit(2)
                        HStack {
                            Text(listStamp(item.date))
                            if let at = item.deleted_at {
                                Text(String(format: lang.t("删除于 %@"), listStamp(Date(timeIntervalSince1970: at))))
                            }
                        }
                        .font(.caption2).foregroundStyle(.secondary)
                    }
                    .tag(item.id)
                }
                if !items.isEmpty {
                    Text(lang.t("回收站里的短信 30 天后自动永久删除。")).font(.footnote).foregroundStyle(.secondary)
                }
            }
            .environment(\.editMode, .constant(.active))
            .navigationTitle(picked.isEmpty ? lang.t("短信回收站") : String(format: lang.t("已选 %d"), picked.count))
            .navigationBarTitleDisplayMode(.inline)
            .refreshable { await reload() }
            .task { await reload() }
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(lang.t("关闭", "close")) { dismiss() }
                }
                ToolbarItem(placement: .navigationBarTrailing) {
                    Button(lang.t("清空回收站"), role: .destructive) { confirmEmpty = true }
                        .disabled(items.isEmpty || working)
                }
                ToolbarItemGroup(placement: .bottomBar) {
                    Button(lang.t("恢复")) {
                        let ids = Array(picked)
                        Task { working = true; actionError = await store.restoreMessages(ids: ids); working = false; await reload() }
                    }
                    .disabled(picked.isEmpty || working)
                    Spacer()
                    Button(lang.t("永久删除"), role: .destructive) { confirmPurge = true }
                        .disabled(picked.isEmpty || working)
                }
            }
            .alert(String(format: lang.t("永久删除选中的 %d 条短信？"), picked.count), isPresented: $confirmPurge) {
                Button(lang.t("取消"), role: .cancel) {}
                Button(lang.t("永久删除"), role: .destructive) {
                    let ids = Array(picked)
                    Task { working = true; actionError = await store.purgeMessages(ids: ids); working = false; await reload() }
                }
            } message: { Text(lang.t("永久删除后无法恢复。")) }
            .alert(lang.t("清空回收站里的全部短信？"), isPresented: $confirmEmpty) {
                Button(lang.t("取消"), role: .cancel) {}
                Button(lang.t("清空回收站"), role: .destructive) {
                    Task { working = true; actionError = await store.purgeMessages(ids: [], all: true); working = false; await reload() }
                }
            } message: { Text(lang.t("永久删除后无法恢复。")) }
            .alert(actionError ?? "", isPresented: Binding(get: { actionError != nil }, set: { if !$0 { actionError = nil } })) {
                Button(lang.t("好"), role: .cancel) {}
            }
        }
    }

    private func reload() async {
        if let fresh = await store.loadMessageTrash() {
            items = fresh
            picked.formIntersection(fresh.map(\.id))
            loadFailed = false
        } else {
            loadFailed = true   // 断网 / 老服务端没有回收站接口：不显示「回收站是空的」
        }
        loaded = true
    }
}

struct ConversationView: View {
    @EnvironmentObject var store: Store
    @Environment(\.horizontalSizeClass) private var hSize
    @ObservedObject private var lang = LanguageManager.shared
    let number: String
    /// 跟着会话列表页的筛选走：nil = 全部网关。
    let deviceFilter: Int?
    @State private var draft = ""
    // 多选删除单条短信（进回收站）：长按气泡「删除」删一条，「选择」进多选。
    @State private var selecting = false
    @State private var picked = Set<String>()
    @State private var confirmDelete: [String] = []
    private var messages: [SMS] { store.messages(device: deviceFilter).filter { $0.number == number }.reversed() }
    private var canSend: Bool {
        store.connected && store.smsEnabled && !store.busy && !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }
    var body: some View {
        // 气泡宽度按容器算：小屏约占 80%，Pro Max 收窄到 62%（最多 560pt）。
        // 大屏上一行字不再横跨整个屏幕，阅读视线不用来回扫。
        GeometryReader { proxy in
            let m = AdaptiveMetrics(size: proxy.size, horizontalSizeClass: hSize)
            let bubbleWidth = m.bubbleMaxWidth
            ScrollViewReader { proxy2 in
                ScrollView {
                    // 用 VStack 而不是 LazyVStack：内容比屏幕短（例如只有一条短信）时，LazyVStack + 底部锚定
                    // 在数据刷新重绘后会把唯一那条滚出可视区，整页变成空白。
                    VStack(spacing: m.widthClass == .wide ? 10 : 8) {
                        ForEach(messages) { message in
                            selectableBubble(message, maxWidth: bubbleWidth).id(message.id)
                        }
                    }
                    .padding(.horizontal, m.clamped(proxy.size.width * 0.03, 10, 28))
                    .padding(.vertical, 10)
                    .frame(maxWidth: .infinity)
                }
                .bottomAnchored()
                .safeAreaInset(edge: .bottom) { selecting ? AnyView(selectBar) : AnyView(replyBar) }
                .background(Color(.systemBackground))
                .navigationTitle(store.contactName(for: number) ?? number)
                .navigationBarTitleDisplayMode(.inline)
                .toolbar(.hidden, for: .tabBar)
                .toolbar {
                    ToolbarItem(placement: .navigationBarTrailing) {
                        Button(selecting ? lang.t("完成") : lang.t("选择")) {
                            selecting.toggle()
                            picked.removeAll()
                        }
                        .disabled(messages.isEmpty && !selecting)
                    }
                }
                .alert(String(format: lang.t("删除 %d 条短信？"), confirmDelete.count), isPresented: Binding(
                    get: { !confirmDelete.isEmpty }, set: { if !$0 { confirmDelete = [] } })) {
                    Button(lang.t("取消"), role: .cancel) { confirmDelete = [] }
                    Button(lang.t("删除"), role: .destructive) {
                        let ids = confirmDelete
                        confirmDelete = []
                        Task {
                            if await store.trashMessages(ids: ids) == nil {
                                picked.removeAll()
                                selecting = false
                            }
                        }
                    }
                } message: {
                    Text(lang.t("会移到回收站，30 天内可以恢复。正在发送的短信不会删。"))
                }
                .task {
                    // 进入会话默认停在最新一条
                    try? await Task.sleep(nanoseconds: 60_000_000)
                    if let last = messages.last { proxy2.scrollTo(last.id, anchor: .bottom) }
                }
                .onChange(of: messages.count) { _ in
                    if let last = messages.last { withAnimation { proxy2.scrollTo(last.id, anchor: .bottom) } }
                }
            }
        }
    }
    @ViewBuilder private func selectableBubble(_ message: SMS, maxWidth: CGFloat) -> some View {
        if selecting {
            HStack(spacing: 8) {
                Image(systemName: picked.contains(message.id) ? "checkmark.circle.fill" : "circle")
                    .font(.title3)
                    .foregroundStyle(picked.contains(message.id) ? Color("AccentColor") : Color.secondary)
                bubble(message, maxWidth: maxWidth)
            }
            .contentShape(Rectangle())
            .onTapGesture {
                if picked.contains(message.id) { picked.remove(message.id) } else { picked.insert(message.id) }
            }
        } else {
            bubble(message, maxWidth: maxWidth)
                .contextMenu {
                    Button { UIPasteboard.general.string = message.body } label: {
                        Label(lang.t("拷贝"), systemImage: "doc.on.doc")
                    }
                    Button { selecting = true; picked = [message.id] } label: {
                        Label(lang.t("选择"), systemImage: "checkmark.circle")
                    }
                    Button(role: .destructive) { confirmDelete = [message.id] } label: {
                        Label(lang.t("删除"), systemImage: "trash")
                    }
                }
        }
    }
    private var selectBar: some View {
        HStack {
            Button(picked.count == messages.count && !messages.isEmpty ? lang.t("取消全选") : lang.t("全选")) {
                if picked.count == messages.count { picked.removeAll() } else { picked = Set(messages.map(\.id)) }
            }
            Spacer()
            Text(String(format: lang.t("已选 %d"), picked.count)).font(.footnote).foregroundStyle(.secondary)
            Spacer()
            Button(role: .destructive) { confirmDelete = Array(picked) } label: {
                Label(lang.t("删除"), systemImage: "trash")
            }
            .disabled(picked.isEmpty || store.busy || !store.connected)
        }
        .readableWidth(680)
        .padding(.horizontal, 16).padding(.vertical, 10)
        .background(.ultraThinMaterial)
    }
    @ViewBuilder private func bubble(_ message: SMS, maxWidth: CGFloat) -> some View {
        let outbound = message.direction == "outbound"
        HStack {
            if outbound { Spacer(minLength: 24) }
            VStack(alignment: outbound ? .trailing : .leading, spacing: 4) {
                Text(message.body)
                    .textSelection(.enabled)
                    .foregroundStyle(outbound ? Color.white : Color.primary)
                    .padding(.horizontal, 14).padding(.vertical, 9)
                    .background(outbound ? Color("AccentColor") : Color(.secondarySystemBackground),
                                in: RoundedRectangle(cornerRadius: 18, style: .continuous))
                    .overlay {
                        if !outbound {
                            RoundedRectangle(cornerRadius: 18, style: .continuous).stroke(Color.secondary.opacity(0.18))
                        }
                    }
                if outbound { Text(message.statusText).font(.caption2).foregroundStyle(.secondary) }
                if !outbound && message.quiet != nil {
                    Label(lang.t("静音期间收到"), systemImage: "moon.fill").font(.caption2).foregroundStyle(.secondary)
                }
                Text(listStamp(message.date)).font(.caption2).foregroundStyle(.secondary)
            }
            // 气泡本体不超过算出来的上限；长正文在这里换行，不会被拉成一行。
            .frame(maxWidth: maxWidth, alignment: outbound ? .trailing : .leading)
            if !outbound { Spacer(minLength: 24) }
        }
    }
    private var replyBar: some View {
        HStack(spacing: 8) {
            TextField(lang.t("短信", "短信|messagePlaceholder"), text: $draft, axis: .vertical)
                .lineLimit(1...4)
                .padding(.horizontal, 12).padding(.vertical, 7)
                .background(Color(.secondarySystemBackground), in: Capsule())
                .overlay(Capsule().stroke(Color.secondary.opacity(0.2)))
            Button { Task { await send() } } label: {
                Image(systemName: "arrow.up.circle.fill").font(.system(size: 30))
                    .foregroundStyle(canSend ? Color("AccentColor") : Color.secondary)
            }.disabled(!canSend)
        }
        // 宽屏上输入条本身收窄到易读宽度，但毛玻璃底铺满整宽 —— 否则横屏时两侧会空出一条白边。
        .readableWidth(680)
        .padding(.horizontal, 12).padding(.vertical, 8)
        .background(.ultraThinMaterial)
    }
    private func send() async {
        store.draftNumber = number
        store.draftBody = draft
        store.draftChanged()
        _ = await store.sendDraft()
        if store.draftBody.isEmpty { draft = "" }
    }
}
// /
/// 新短信页的布局对照原生短信：
/// ①导航栏**居中标题 + 右侧浅灰圆形 ✕**（关闭）；②下面是**一条胶囊输入条**（里面是灰色占位「To:」，
/// 右端一个「+」圆从通讯录选人）；③中间大片空白；④**底部一条胶囊输入条**（写正文处）+ 右侧发送箭头。
/// 收件人/发件人都做成胶囊条（发件人是本 App 必需、原生没有的那一项，做小一号放第二条），
/// 正文改到底部的胶囊输入条（会随内容长高，和会话页那条一模一样），送出去的回车键换成右上角的 ✕。
struct ComposeView: View {
    @EnvironmentObject var store: Store
    @Environment(\.dismiss) private var dismiss
    var onSent: ((String) -> Void)? = nil
    /// 点了已有会话：由列表页关掉撰写页并打开那段会话；没传（例如从联系人页进来）就只填收件人。
    var onOpen: ((String) -> Void)? = nil
    @ObservedObject private var lang = LanguageManager.shared
    /// 收件人联想：已有会话在前、通讯录在后；输入为空时列出最近会话，按数字或名字模糊匹配。
    private struct Suggestion: Identifiable {
        let number: String
        let name: String?
        let hasThread: Bool
        var id: String { number }
    }
    private var suggestions: [Suggestion] {
        let query = store.draftNumber.trimmingCharacters(in: .whitespacesAndNewlines)
        let digits = query.filter(\.isNumber)
        func matches(_ number: String, _ name: String?) -> Bool {
            if query.isEmpty { return true }
            if !digits.isEmpty, number.filter(\.isNumber).contains(digits) { return true }
            return name?.localizedCaseInsensitiveContains(query) ?? false
        }
        var seen = Set<String>(), result: [Suggestion] = []
        for sms in store.messages(device: store.activeDevice) where seen.insert(sms.number).inserted {
            let name = store.contactName(for: sms.number)
            if matches(sms.number, name) { result.append(Suggestion(number: sms.number, name: name, hasThread: true)) }
        }
        if !query.isEmpty {
            for c in store.contacts where seen.insert(c.number).inserted && matches(c.number, c.name) {
                result.append(Suggestion(number: c.number, name: c.name.isEmpty ? nil : c.name, hasThread: false))
            }
        }
        return Array(result.prefix(query.isEmpty ? 8 : 20))
    }
    private func pick(_ item: Suggestion) {
        if item.hasThread, let onOpen {
            store.draftNumber = ""
            onOpen(item.number)
        } else {
            store.draftNumber = item.number
            store.draftChanged()
        }
    }
    /// 打开就聚焦收件人（原生也是这样，键盘立刻出来）。
    @FocusState private var focusRecipient: Bool
    /// 只列有**短信能力**的网关；
    /// 选中的直接写回 store.selectedDevice → sendDraft() 提交时带的就是它的 device_id（与设置/拨号页同一个值）。
    private var senderChoices: [DeviceInfo] {
        let sms = store.devices.filter { ($0.capabilities ?? []).contains("sms") }
        return sms.isEmpty ? store.devices : sms
    }
    private var senderBinding: Binding<Int> {
        Binding(
            // 这里显示／改动的就是**全局那一个**选择：
            // 选了「全部 SIM」时显示第一台能发短信的；一旦在这里挑了某台，所有页面一起跟着变。
            get: { store.smsDeviceInfo?.id ?? store.currentDeviceId },
            set: { store.activeDevice = $0 })
    }
    /// 能不能发：和会话页口径一致（连上服务、短信可用、没在忙、正文非空）。
    private var canSend: Bool {
        store.connected && store.smsEnabled && !store.busy
            && !store.draftBody.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }
    var body: some View {
        // 上面两条胶囊条放进 ScrollView：小屏 + 键盘弹起 + 大字号时它们可以被推上去滚动，
        // 不会把底部输入条挤出屏幕；底部输入条永远贴键盘上方。
        VStack(spacing: 0) {
            ScrollView(.vertical, showsIndicators: false) {
                VStack(spacing: 0) {
                    // ① 收件人：一条胶囊输入条（原生「To:」就是这一条），右侧「+」圆从本机通讯录里选人。
                    HStack(spacing: 8) {
                        TextField(lang.t("收件人"), text:$store.draftNumber)
                            .keyboardType(.phonePad).textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                            .focused($focusRecipient)
                        if !store.contacts.isEmpty {
                            Menu {
                                ForEach(store.contacts) { c in
                                    Button { store.draftNumber = c.number; store.draftChanged() } label: {
                                        Text(c.name + "  " + c.number)
                                    }
                                }
                            } label: {
                                Image(systemName: "plus").font(.system(size: 14, weight: .semibold))
                                    .foregroundStyle(.secondary)
                                    .frame(width: 28, height: 28)
                                    .background(Circle().fill(Color(.systemGray5)))
                            }
                        }
                    }
                    .padding(.horizontal, 14).padding(.vertical, 9)
                    .background(Capsule().fill(Color(.secondarySystemBackground)))
                    .padding(.horizontal, 16).padding(.top, 8)

                    // ② 发件人：本 App 必需、原生没有的一项，同样做成胶囊条（小一号），免得破坏原生那种干净感。
                    HStack(spacing: 8) {
                        Text(lang.t("发件人")).font(.subheadline).foregroundStyle(.secondary)
                        if store.devices.isEmpty {
                            Text("SimVoice").font(.subheadline).foregroundStyle(.secondary)
                        } else {
                            Picker("", selection: senderBinding) {
                                ForEach(senderChoices) { d in Text(d.name).tag(d.id) }
                            }.pickerStyle(.menu).labelsHidden()
                        }
                        Spacer(minLength: 0)
                    }
                    .padding(.horizontal, 14).padding(.vertical, 3)
                    .background(Capsule().fill(Color(.secondarySystemBackground)))
                    .padding(.horizontal, 16).padding(.top, 8)

                    // ③ 联想列表：点已有会话直接进入那段对话
                    if !suggestions.isEmpty {
                        VStack(spacing: 0) {
                            ForEach(suggestions) { item in
                                Button { pick(item) } label: {
                                    HStack(spacing: 12) {
                                        ZStack {
                                            Circle().fill(Color(.systemGray5))
                                            Text(String((item.name ?? item.number).prefix(1))).font(.headline)
                                                .foregroundStyle(Color("AccentColor"))
                                        }.frame(width: 38, height: 38)
                                        VStack(alignment: .leading, spacing: 2) {
                                            Text(item.name ?? item.number).font(.body).foregroundStyle(Color.primary).lineLimit(1)
                                            if item.name != nil {
                                                Text(item.number).font(.footnote).foregroundStyle(.secondary).lineLimit(1)
                                            }
                                        }
                                        Spacer(minLength: 8)
                                        if item.hasThread {
                                            Image(systemName: "bubble.left").font(.footnote).foregroundStyle(.secondary)
                                        }
                                    }
                                    .padding(.horizontal, 20).padding(.vertical, 8)
                                    .contentShape(Rectangle())
                                }.buttonStyle(.plain)
                            }
                        }.padding(.top, 10)
                    } else {
                        Color.clear.frame(height: 60)
                    }
                }
                .frame(maxWidth: .infinity)
            }
            .scrollDismissesKeyboard(.interactively)

            // ④ 底部：正文胶囊输入条 + 右侧发送箭头；上面只在有正文/有提示时占一行小字。
            if !store.draftBody.isEmpty || !store.notice.isEmpty {
                VStack(spacing: 2) {
                    Text(lang.t("将通过 SimVoice SIM 发送真实短信。结果不确定时请先核实；不会自动重发。设备离线时排队最多10分钟。"))
                        .font(.caption2).foregroundStyle(.secondary).lineLimit(1)
                    if !store.notice.isEmpty {
                        Text(store.notice).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
                    }
                }.padding(.horizontal, 16).padding(.bottom, 2)
            }
            HStack(spacing: 8) {
                TextField(lang.t("短信", "短信|messagePlaceholder"), text:$store.draftBody, axis: .vertical)
                    .lineLimit(1...4)
                    .padding(.horizontal, 12).padding(.vertical, 7)
                    .background(Color(.secondarySystemBackground), in: Capsule())
                    .overlay(Capsule().stroke(Color.secondary.opacity(0.2)))
                Button {
                    // 发送成功后立刻离开撰写页、进入这段会话（失败时留在原地，正文不丢，方便重试）。
                    let recipient = store.draftNumber
                    Task {
                        if await store.sendDraft() {
                            if let onSent { onSent(recipient) } else { dismiss() }
                        }
                    }
                } label: {
                    Image(systemName: "arrow.up.circle.fill").font(.system(size: 30))
                        .foregroundStyle(canSend ? Color("AccentColor") : Color.secondary)
                }.disabled(!canSend)
            }
            .padding(.horizontal, 12).padding(.vertical, 8)
            .background(.ultraThinMaterial)
        }
        .background(Color(.systemBackground))
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            // 原生右上角那个浅灰圆形 ✕：关掉这一页（sheet 关掉 / push 出来就返回上一页）。
            ToolbarItem(placement: .navigationBarTrailing) {
                Button { dismiss() } label: {
                    Image(systemName: "xmark").font(.system(size: 13, weight: .bold))
                        .foregroundStyle(.secondary)
                        .frame(width: 30, height: 30)
                        .background(Circle().fill(Color(.systemGray5)))
                }
            }
        }
        .onAppear { focusRecipient = true }
        .onChange(of:store.draftNumber) { _ in store.draftChanged() }
        .onChange(of:store.draftBody) { _ in store.draftChanged() }
        .disabled(store.busy)
    }
}

private struct ContactEdit: Identifiable {
    let id: String
    let number: String
    let name: String
}

struct ContactsView: View {
    @EnvironmentObject var store: Store
    @EnvironmentObject var voice: VoiceEngine
    @ObservedObject private var lang = LanguageManager.shared
    @State private var editTarget: ContactEdit?
    var body: some View {
        NavigationStack {
            List {
                if store.contacts.isEmpty {
                    EmptyState(icon: "person.crop.circle.badge.plus", title: lang.t("还没有联系人"),
                               detail: lang.t("点右上角「+」把号码存成联系人，或先收发一条短信。"))
                }
                if !store.contacts.isEmpty {
                    Section {
                        ForEach(store.contacts) { item in
                            Button { editTarget = ContactEdit(id: item.number, number: item.number, name: item.name) } label: {
                                line(item.name, item.number)
                            }.buttonStyle(.plain)
                        }
                    }
                }
            }
            .scrollContentBackground(.hidden).background(Color(.systemBackground))
            .navigationTitle(lang.t("通讯录"))
            .toolbar {
                ToolbarItem(placement: .navigationBarTrailing) {
                    Button { editTarget = ContactEdit(id: "new", number: "", name: "") } label: { Image(systemName: "plus") }
                }
            }
            .settingsToolbar()
            .sheet(item: $editTarget) { target in
                ContactDetailView(number: target.number, name: target.name)
                    .environmentObject(store).environmentObject(voice)
            }
        }
    }
    @ViewBuilder private func line(_ title: String, _ subtitle: String) -> some View {
        HStack(spacing: 12) {
            ZStack {
                Circle().fill(Color(.systemGray5))
                Text(String(title.prefix(1))).font(.headline).foregroundStyle(Color("AccentColor"))
            }.frame(width: 40, height: 40)
            VStack(alignment: .leading, spacing: 3) {
                Text(title).font(.headline).foregroundStyle(Color.primary)
                if subtitle != title { Text(prettyPhone(subtitle)).font(.subheadline).foregroundStyle(.secondary) }
            }
            Spacer(minLength: 8)
            Image(systemName: "info.circle").foregroundStyle(Color("AccentColor"))
        }
    }
}

struct ContactDetailView: View {
    @EnvironmentObject var store: Store
    @EnvironmentObject var voice: VoiceEngine
    @ObservedObject private var lang = LanguageManager.shared
    @Environment(\.dismiss) private var dismiss
    @State private var number: String
    @State private var name: String
    @State private var compose = false
    private var existing: Bool { store.contacts.contains { $0.number == number } }
    private var initial: String { String((name.isEmpty ? number : name).prefix(1)) }

    init(number: String, name: String) {
        _number = State(initialValue: number)
        _name = State(initialValue: name)
    }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    HStack(spacing: 12) {
                        ZStack {
                            Circle().fill(Color(.systemGray5))
                            Text(initial.isEmpty ? "#" : initial).font(.title2.bold()).foregroundStyle(Color("AccentColor"))
                        }.frame(width: 56, height: 56)
                        TextField(lang.t("备注名"), text: $name)
                    }.padding(.vertical, 4)
                    TextField(existing ? lang.t("号码") : lang.t("号码（含 + 国家码）"), text: $number).keyboardType(.phonePad)
                }
                if !number.isEmpty {
                    Section {
                        Button { dial() } label: { Label(lang.t("通过 SIM 拨打"), systemImage: "phone.fill") }
                            .disabled(!voice.registered || voice.hasCall || voice.operationPending)
                        Button { store.draftNumber = number; store.draftChanged(); compose = true } label: { Label(lang.t("发送短信"), systemImage: "message.fill") }
                            .disabled(!store.connected || !store.smsEnabled)
                    }
                }
                if existing {
                    Section {
                        Button(role: .destructive) { Task { await store.removeContact(number: number) }; dismiss() } label: { Label(lang.t("删除联系人"), systemImage: "trash") }
                    }
                }
            }
            .scrollContentBackground(.hidden).background(Color(.systemBackground))
            .navigationTitle(existing ? lang.t("联系人") : lang.t("新建联系人"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button(lang.t("取消")) { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button(lang.t("保存")) { Task { await store.saveContact(name: name, number: number) }; dismiss() }
                        .disabled(name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                                  || number.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }
            .navigationDestination(isPresented: $compose) {
                ComposeView().navigationTitle(lang.t("发送短信")).environmentObject(store)
            }
        }
    }
    private func dial() {
        voice.digits = number
        dismiss()
        Task { await voice.dial() }
    }
}

struct SettingsView: View {
    @EnvironmentObject var store: Store
    @EnvironmentObject var voice: VoiceEngine
    @ObservedObject private var lang = LanguageManager.shared
    @ObservedObject private var notifier = AppNotifier.shared
    @Environment(\.dismiss) private var dismiss
    // 这一段已随「邮箱 + 密码登录」移除：服务器地址和登录都在登录页里填。
    // 添加新网关（拿一次性 token）与重命名当前网关。
    // 用 IMEI + 该设备上的手机号认领。
    @State private var showAddSIM = false
    @State private var showRename = false
    // 设备管理：移除（两种方式）、转让、收到的转让。
    @State private var removeTarget: DeviceInfo?
    @State private var confirmWipe: DeviceInfo?
    @State private var transferTarget: DeviceInfo?
    @State private var transferEmail = ""
    @State private var deviceActionError: String?
    /// 自己改密码的小弹窗（邮箱登录的账号才有；旧访问密钥登录时隐藏）。
    @State private var showChangePassword = false
    @State private var showLogoutConfirm = false
    @State private var showPrivacy = false
    @State private var showDeleteAccount = false
    @State private var renameText = ""
    // 选中网关自己的接听设置：在设备区下面直接编辑，保存到这台网关。
    @State private var gwAnswerMode = "off"
    @State private var gwAnswerDelay = 20
    @State private var gwRecording = "off"
    @State private var gwTranscribeLanguage = "auto"
    /// 已经把这台网关的设置读进上面几个 @State 的设备号；换设备时重读（0 = 还没读）。
    @State private var gwLoadedDevice = 0
    // 两个「保存」按钮都弹框：成功/失败都以服务器回读结果为准。
    @State private var showGwSaveAlert = false
    @State private var gwSaveTitle = ""
    @State private var gwSaveMessage = ""
    @State private var showAppSaveAlert = false
    @State private var appSaveTitle = ""
    @State private var appSaveMessage = ""
    /// 与短信页同一口径：心跳没断且网关心跳在，才算在线。
    private var online: Bool { !store.linkDown && store.deviceOnline }
    // App Store 截图用：模拟器里强制显示已连接、用固定账号名（Release 包行为不变）。
    private var demoConnected: Bool {
        #if targetEnvironment(simulator)
        ProcessInfo.processInfo.environment["SIMVOICE_DEMO_CONNECTED"] == "1"
        #else
        false
        #endif
    }
    private var demoEmail: String? {
        #if targetEnvironment(simulator)
        ProcessInfo.processInfo.environment["SIMVOICE_DEMO_ACCOUNT"]
        #else
        nil
        #endif
    }
    /// 「设备在线 / 接口已连接 · 设备离线」这两句只是轮询刷出来的例行状态，
    /// 上面那条链路（SIM ⇄ 服务器 ⇄ 本机 App）和「APP⇄服务器」已经表达过了，不必再占一行字。
    /// 其它提示（连接失败、已保存、测试通知、发送未确认…）照常显示，别把它们也吞掉。
    private var visibleNotice: String {
        let routine = ["设备在线", "Device online",
                       "接口已连接 · 设备离线；显示已同步短信", "API connected · device offline; showing synced messages"]
        for text in routine {
            if store.notice == text { return "" }
            if store.notice.hasPrefix(text + " · ") { return String(store.notice.dropFirst(text.count + 3)) }
        }
        return store.notice
    }

    // 设备卡片：名字 + 在线圆点 + 运营商/号码；当前选中的高亮一圈。
    // 这张 SIM 的真实状态：以通话线路注册为准，心跳通但没注册时不算在线。
    @ViewBuilder private var simStatus: some View {
        let device = store.selectedDeviceInfo
        if !store.linkDown, device?.online == true, let failed = device?.route_failed {
            let name = failed.uppercased()
            if device?.connected == true {
                statusLabel("\(lang.t("在线")) · \(name)\(lang.t("连不上，已切回"))", color: .green, icon: "checkmark.circle.fill")
            } else {
                statusLabel("\(name)\(lang.t("连不上，已切回，正在连接"))", color: .orange, icon: "arrow.triangle.2.circlepath")
            }
        } else if !store.linkDown, device?.connected == true {
            statusLabel(lang.t("在线"), color: .green, icon: "checkmark.circle.fill")
        } else if !store.linkDown, let id = device?.id, let started = store.rebootStarted[id] {
            // 重启期间板子本来就会掉线，显示「正在重启」比红色「离线」准确。
            TimelineView(.periodic(from: .now, by: 1)) { context in
                Text("\(lang.t("正在重启，已等")) \(Int(context.date.timeIntervalSince(started))) \(lang.t("秒"))")
                    .font(.footnote.weight(.medium)).foregroundStyle(Color.orange)
            }
        } else if !store.linkDown, device?.online == true, let id = device?.id,
                  let started = store.routeSwitchStarted[id] {
            TimelineView(.periodic(from: .now, by: 1)) { context in
                Text("\(lang.t("正在连接，已等")) \(Int(context.date.timeIntervalSince(started))) \(lang.t("秒"))")
                    .font(.footnote.weight(.medium)).foregroundStyle(Color.orange)
            }
        } else if !store.linkDown, device?.online == true {
            // 通话线路没注册时界面其余部分和离线完全一样，提示也统一。
            statusLabel(lang.t("离线"), color: .red, icon: "xmark.circle.fill")
        } else {
            statusLabel(lang.t("离线"), color: .red, icon: "xmark.circle.fill")
        }
    }

    private func statusLabel(_ text: String, color: Color, icon: String) -> some View {
        HStack(spacing: 4) {
            Text(text).font(.footnote.weight(.medium)).foregroundStyle(color)
            Image(systemName: icon).foregroundStyle(color)
        }
    }

    private func gatewayChip(_ item: DeviceInfo) -> some View {
        // 高亮规则跟着全局选择走；「全部 SIM」时高亮当前解析到的那台。
        let selected = item.id == store.activeDevice
            || (store.activeDevice == nil && item.id == store.currentDeviceInfo?.id)
        return VStack(spacing:4) {
            HStack(spacing:6) {
                Circle().fill(item.connected ? Color.green : Color.gray).frame(width:8,height:8)
                Text(item.name).font(.subheadline.weight(.medium)).foregroundStyle(Color.primary)
            }
            Text(Operator.name(mcc: item.mcc, mnc: item.mnc) ?? item.own ?? lang.t("未识别"))
                .font(.caption2).foregroundStyle(.secondary)
        }
        .padding(.horizontal,14).padding(.vertical,10)
        .background(RoundedRectangle(cornerRadius:12)
            .fill(selected ? Color.accentColor.opacity(0.15) : Color(.secondarySystemBackground)))
        .overlay(RoundedRectangle(cornerRadius:12)
            .stroke(selected ? Color.accentColor : Color.clear, lineWidth:1.5))
    }

    private var appVersion: String {
        let info = Bundle.main.infoDictionary
        let version = info?["CFBundleShortVersionString"] as? String ?? "-"
        let build = info?["CFBundleVersion"] as? String ?? "-"
        return "\(version) (\(build))"
    }

    private var accountDisplay: String {
        let raw = store.address
        guard !raw.isEmpty else { return lang.t("未设置") }
        return raw.replacingOccurrences(of: "https://", with: "")
            .replacingOccurrences(of: "http://", with: "")
            .trimmingCharacters(in: CharacterSet(charactersIn: "/"))
    }

    /// 链路里的一个节点：通=绿、不通=红。
    private func linkNode(icon: String, text: String, ok: Bool) -> some View {
        VStack(spacing: 3) {
            Image(systemName: icon).font(.system(size: 15)).foregroundStyle(ok ? Color.green : Color.red)
            Text(text).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
        }.frame(minWidth: 50)
    }

    @ViewBuilder private func linkArrow(ok: Bool) -> some View {
        if ok {
            Image(systemName: "arrow.left.arrow.right").font(.system(size: 11)).foregroundStyle(.secondary)
        } else {
            Image(systemName: "xmark.circle.fill").font(.system(size: 13)).foregroundStyle(Color.red)
        }
    }

    /// 切换网关：短信/通话列表的过滤对象跟着换，并重读这台网关的接听设置。
    /// 同时**立刻**把拨号参数推给通话模块（不再只依赖根视图的 1 秒轮询，
    /// 否则「切完马上拨号」可能仍用上一台 SIM 的参数）。
    private func selectGateway(_ id: Int) {
        store.activeDevice = id
        voice.applyDialGateway(device: store.devices.first { $0.id == id })
        gwLoadedDevice = 0
        Task { await loadGatewaySettings() }
    }

    /// 读取选中网关的有效接听设置（服务端 = 全局设置 + 这台网关的覆盖）。
    private func loadGatewaySettings() async {
        guard store.connected, let device = store.selectedDeviceInfo else { return }
        guard gwLoadedDevice != device.id else { return }
        guard let payload: DeviceSettingsPayload = try? await store.request("devices/\(device.id)/settings") else { return }
        gwAnswerMode = payload.overrides.answer_mode ?? payload.effective.answer_mode
        gwAnswerDelay = min(max(payload.overrides.answer_delay ?? payload.effective.answer_delay, 5), 20)
        gwRecording = payload.overrides.recording ?? payload.effective.recording
        gwTranscribeLanguage = payload.overrides.transcribe_language ?? payload.effective.transcribe_language
        gwLoadedDevice = device.id
    }

    var body: some View {
        NavigationStack {
            Form {
                // 别人转给我的设备：接收 / 拒绝。
                if !store.transfers.incoming.isEmpty {
                    Section {
                        ForEach(store.transfers.incoming) { item in
                            VStack(alignment: .leading, spacing: 8) {
                                Text("\(item.from_email ?? "") \(lang.t("想把设备转让给你"))").font(.subheadline.weight(.semibold))
                                Text("\(item.name)  IMEI \(item.imei)\(item.number.isEmpty ? "" : "  " + item.number)")
                                    .font(.footnote).foregroundStyle(.secondary)
                                HStack {
                                    Button(lang.t("接收")) {
                                        Task { deviceActionError = await store.actOnTransfer(item, action: "accept") }
                                    }.buttonStyle(.borderedProminent)
                                    Button(lang.t("拒绝"), role: .destructive) {
                                        Task { deviceActionError = await store.actOnTransfer(item, action: "decline") }
                                    }.buttonStyle(.bordered)
                                }.disabled(store.busy)
                            }.padding(.vertical, 4)
                        }
                    } header: { Text(lang.t("收到的设备转让")) }
                      footer: { Text(lang.t("接收后设备归你；对方以前的短信、通话、录音仍留在对方账户里。")) }
                }
                // 左上角账户头像占位（多账户以后再做）；下面是设备区，再往下才是 App 设置。
                Section {
                    // 账户一块：头像、邮箱、服务器 · 分机号（绿 = 通话已连上，红 = 没连上，点一下重连），
                    // 下面紧跟「修改密码 / 退出登录」，中间不画分隔线。
                    VStack(alignment: .leading, spacing: 12) {
                    HStack(spacing:14) {
                        ZStack {
                            Circle().fill(Color(.secondarySystemBackground)).frame(width:56,height:56)
                            Image(systemName:"person.crop.circle.fill").resizable().scaledToFit()
                                .frame(width:46,height:46).foregroundStyle(.secondary)
                        }
                        VStack(alignment: .leading, spacing: 3) {
                            Text(demoEmail ?? (store.email.isEmpty ? lang.t("旧访问密钥") : store.email))
                                .font(.title3.bold()).foregroundStyle(Color.primary)
                                .lineLimit(1).minimumScaleFactor(0.7)
                            HStack(spacing: 4) {
                                Text(accountDisplay).foregroundStyle(.secondary)
                                if !voice.sipAccount.isEmpty {
                                    Text("·").foregroundStyle(.secondary)
                                    Button {
                                        Task {
                                            await store.refresh()
                                            if store.connected { await voice.provision(using: store) }
                                        }
                                    } label: {
                                        Text(voice.sipAccount).bold()
                                            .foregroundStyle(voice.registered || demoConnected ? Color.green : Color.red)
                                    }.buttonStyle(.borderless)
                                }
                            }
                            .font(.caption).lineLimit(1)
                        }
                        Spacer()
                    }
                    // 邮箱登录的账号可以自己改密码；旧访问密钥登录没有密码，隐藏这一项。
                    HStack(spacing: 12) {
                        if !store.email.isEmpty {
                            // 列表同一行里放两个按钮必须用 borderless，否则整行是一个点击区，
                            // 点哪里都会两个动作一起触发。
                            Button(lang.t("修改密码")) { showChangePassword = true }
                                .buttonStyle(.borderless)
                                .disabled(store.busy)
                            Spacer(minLength: 0)
                        }
                        Button(lang.t("退出登录"), role: .destructive) {
                            // 两个按钮并排时手指容易点到「退出登录」：先确认一次再退。
                            showLogoutConfirm = true
                        }.buttonStyle(.borderless).disabled(store.busy)
                    }
                    }
                    .padding(.vertical, 6)
                    .confirmationDialog(lang.t("确定退出登录？"), isPresented: $showLogoutConfirm,
                                        titleVisibility: .visible) {
                        Button(lang.t("退出登录"), role: .destructive) {
                            // 先关掉设置面板再退出：登录页是从最外层根视图 present 的，
                            // 面板还开着时 UI 会拒绝第二个模态，登录页可能出不来。
                            dismiss()
                            Task {
                                try? await Task.sleep(nanoseconds: 350_000_000)
                                store.logout()
                            }
                        }
                        Button(lang.t("取消"), role: .cancel) {}
                    }
                    if !visibleNotice.isEmpty { Text(visibleNotice).font(.footnote) }
                }
                // 这一区 = 绑定到本账户的 SIM；「＋ 添加 SIM」用 IMEI + 手机号认领。
                Section {
                    if store.devices.isEmpty {
                        Text(lang.t("尚未读到设备列表")).foregroundStyle(.secondary)
                    } else {
                        ScrollView(.horizontal, showsIndicators: false) {
                            HStack(spacing:10) {
                                ForEach(store.devices) { item in
                                    Button { selectGateway(item.id) } label: { gatewayChip(item) }
                                        .buttonStyle(.plain)
                                }
                            }.padding(.vertical,4)
                        }
                        .listRowInsets(EdgeInsets(top:0, leading:16, bottom:0, trailing:16))
                    }
                    // 添加 SIM：分步向导（选型号 → 扫码 → 4G 板填验证码 / Wi‑Fi 板连热点配网，联网即绑定）。
                    Button {
                        showAddSIM = true
                    } label: { Label(lang.t("添加 SIM"), systemImage: "plus.circle.fill") }
                        .disabled(!store.connected || store.busy)
                    // 设备状态：App 连上 VPS 且这台设备心跳在，才算在线。
                    // 同样是「一行放不下就两行」，小屏不再把在线状态截掉。
                    AdaptiveStatusRow(nodes: {
                        HStack(spacing: 6) {
                            Text(lang.t("设备状态"))
                            linkNode(icon: "antenna.radiowaves.left.and.right",
                                     text: store.selectedDeviceInfo?.name ?? lang.t("无 SIM"),
                                     ok: !store.linkDown && store.selectedDeviceInfo?.connected == true)
                            linkArrow(ok: !store.linkDown && store.selectedDeviceInfo?.connected == true)
                            linkNode(icon: "server.rack", text: lang.t("服务器"), ok: store.connected)
                        }
                    }, status: { simStatus })
                    // 语音线路：每张卡自己选走哪台 VPS；节点上没配这张卡时不显示。
                    if let device = store.selectedDeviceInfo, (device.routes ?? []).count > 1 {
                        Picker(lang.t("语音线路"), selection: Binding(
                            get: { device.route ?? "us1" },
                            set: { route in
                                Task {
                                    await store.setVoiceRoute(id: device.id, route: route)
                                    voice.applyDialGateway(device: store.devices.first { $0.id == device.id })
                                }
                            })) {
                            ForEach(device.routes ?? [], id: \.self) { route in
                                Text(voiceRouteLabel(route, lang)).tag(route)
                            }
                        }
                        .disabled(!store.connected || store.busy || voice.hasCall)
                        // 经中转：任意节点都能勾；板子 → 中转机 → 所选节点。
                        if device.relay_available == true {
                            Toggle(isOn: Binding(
                                get: { device.relay ?? false },
                                set: { on in
                                    Task {
                                        await store.setVoiceRoute(id: device.id, route: device.route ?? "us1", relay: on)
                                        voice.applyDialGateway(device: store.devices.first { $0.id == device.id })
                                    }
                                })) {
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(lang.t("经中转") + ((device.relay_name ?? "").isEmpty ? "" : "（\(device.relay_name!)）"))
                                    if device.relay_down == true {
                                        Text(lang.t("中转机暂时停了，已直连所选节点，恢复后自动切回")).font(.caption).foregroundStyle(Color.orange)
                                    } else if device.relay_fallback == true && device.relay != true {
                                        Text(lang.t("直连连不上，已自动经中转；一小时后再试直连")).font(.caption).foregroundStyle(Color.orange)
                                    }
                                }
                            }
                            .disabled(!store.connected || store.busy || voice.hasCall)
                        }
                    }
                    // 线路测速：板子每次上线自动测「板子 → 电脑或 4G → 所选服务器」，绿好红差。
                    if let device = store.selectedDeviceInfo, device.sip_endpoint != nil {
                        let manualSupported = versionAtLeast(device.version, "1.3.35")
                        RouteTestBar(test: device.route_test, currentRoute: device.route,
                                     pendingSince: store.routeTestPending[device.id], routeReady: device.route_ready,
                                     manualStarted: store.routeTestManual[device.id],
                                     manualSince: store.routeTestManualSince[device.id],
                                     manualFailed: store.routeTestFailed.contains(device.id),
                                     canTest: store.connected && manualSupported && device.connected,
                                     testHint: !manualSupported ? lang.t("板子升级到 1.3.35 后可以手动测速")
                                         : nil,
                                     onTest: { Task { await store.requestRouteTest(id: device.id) } })
                    }
                    // SIM 卡归属地：拨号不带「+」时补哪个国家码由这张卡决定（加拿大 +1 / 大陆 +86…）。
                    AdaptiveLabeledValue(title: lang.t("SIM 卡归属地"), trailingInStack: true) {
                        if let sim = DialPlan.country(mcc: store.selectedDeviceInfo?.mcc ?? store.simMCC) {
                            Text("\(L10n.code == "en" ? sim.en : sim.zh)  +\(sim.code)")
                                .foregroundStyle(Color.secondary)
                        } else {
                            Text(lang.t("未识别")).foregroundStyle(Color.orange)
                        }
                    }
                    AdaptiveLabeledValue(title: lang.t("IMEI"), trailingInStack: true) {
                        Text(store.selectedDeviceInfo?.imei ?? lang.t("未上报")).foregroundStyle(.secondary)
                    }
                    AdaptiveLabeledValue(title: lang.t("手机号"), trailingInStack: true) {
                        // 别再显示成一串 +19055550104，按北美号码习惯排成 +1 (905) 555-0104。
                        Text(prettyPhone(store.selectedDeviceInfo?.own ?? lang.t("未上报"))).foregroundStyle(.secondary)
                    }
                    if let device = store.selectedDeviceInfo {
                        AdaptiveLabeledValue(title: lang.t("设备型号"), trailingInStack: true) {
                            Text(device.model_name ?? lang.t("未上报")).foregroundStyle(.secondary)
                        }
                        AdaptiveLabeledValue(title: lang.t("SIM 类型"), trailingInStack: true) {
                            Text(simTypeLabel(device.sim_type)).foregroundStyle(.secondary)
                        }
                        if device.network_api == true {
                            // 2.1.0 起的板子：Wi‑Fi / 桥接 / 4G 都在「上网方式」页里看和改。
                            NavigationLink {
                                DeviceNetworkView(device: device)
                            } label: {
                                AdaptiveLabeledValue(title: lang.t("上网方式"), trailingInStack: true) {
                                    Text(deviceNetworkLabel(device.net)).foregroundStyle(.secondary)
                                }
                            }
                        } else {
                            AdaptiveLabeledValue(title: lang.t("当前网络"), trailingInStack: true) {
                                Text(deviceNetworkLabel(device.net)).foregroundStyle(.secondary)
                            }
                            AdaptiveLabeledValue(title: lang.t("PC 桥接"), trailingInStack: true) {
                                Text(bridgeSystemLabel(device.bridge_os)).foregroundStyle(.secondary)
                            }
                            DeviceWiFiRows(device: device).id(device.id)
                        }
                        AdaptiveLabeledValue(title: lang.t("固件版本"), trailingInStack: true) {
                            Text(device.version ?? lang.t("未上报")).foregroundStyle(.secondary)
                        }
                        // 更新脚本和重启放一行；同一行两个按钮必须 borderless，否则点一下两个都触发。
                        HStack(alignment: .top) {
                            DeviceUpdateRow(device: device, callActive: voice.hasCall)
                            Spacer(minLength: 12)
                            DeviceRebootRow(device: device, callActive: voice.hasCall)
                        }
                        .buttonStyle(.borderless)
                        NavigationLink {
                            DeviceQuietView(device: device)
                        } label: {
                            AdaptiveLabeledValue(title: lang.t("定时静音 / 关机"), trailingInStack: true) {
                                if device.quiet_fly == true {
                                    Text(lang.t("关机中")).foregroundStyle(Color.orange)
                                }
                            }
                        }
                        if device.log_supported == true {
                            NavigationLink {
                                DeviceLogView(device: device)
                            } label: {
                                AdaptiveLabeledValue(title: lang.t("诊断日志"), trailingInStack: true) {
                                    Text((device.log_until ?? 0) > Date().timeIntervalSince1970 ? lang.t("上传中") : lang.t("已关"))
                                        .foregroundStyle(.secondary)
                                }
                            }
                        }
                    }
                    if let device = store.selectedDeviceInfo {
                        HStack {
                            Text(lang.t("接听设置")).font(.footnote).foregroundStyle(.secondary)
                            Spacer()
                            Button(lang.t("保存")) {
                                Task {
                                    let error = await store.saveGatewaySettings(deviceID: device.id,
                                        answerMode: gwAnswerMode, answerDelay: gwAnswerDelay,
                                        recording: gwRecording, transcribeLanguage: gwTranscribeLanguage)
                                    gwSaveTitle = error == nil ? lang.t("已保存") : lang.t("保存失败")
                                    gwSaveMessage = error ?? lang.t("服务器已确认：这台 SIM 的设置已生效")
                                    showGwSaveAlert = true
                                }
                            }
                            .font(.subheadline.weight(.semibold))
                            .buttonStyle(.borderless)
                            .disabled(!store.connected || store.busy)
                        }
                        .padding(.top, 10).listRowSeparator(.hidden)
                        .alert(gwSaveTitle, isPresented: $showGwSaveAlert) {
                            Button(lang.t("好"), role: .cancel) { }
                        } message: { Text(gwSaveMessage) }
                        Picker(lang.t("自动接听"), selection: $gwAnswerMode) {
                            Text(lang.t("关闭", "off")).tag("off")
                            Text(lang.t("服务器立即接听")).tag("immediate")
                            Text(lang.t("无人接听后接管")).tag("after_delay")
                        }
                        // 上限 20 秒：设备侧 config.lua 的 SIP_RING_TIMEOUT_MS＝25 秒，
                        // 响铃超时即挂断蜂窝来电，选 30/60 秒根本等不到代接。
                        Stepper("\(lang.t("响铃")) \(gwAnswerDelay) \(lang.t("秒"))", value: $gwAnswerDelay, in: 5...20, step: 5)
                        Picker(lang.t("录音范围"), selection: $gwRecording) {
                            Text(lang.t("关闭", "off")).tag("off")
                            Text(lang.t("自动接听的电话")).tag("automatic")
                            Text(lang.t("全部 SIM 通话")).tag("all")
                        }
                        Picker(lang.t("识别语言"), selection: $gwTranscribeLanguage) {
                            Text(lang.t("自动识别")).tag("auto")
                            Text("中文").tag("zh")
                            Text("English").tag("en")
                        }
                    }
                    // 管理：重命名（多张时）/ 转让 / 移除，放一行。
                    if let device = store.selectedDeviceInfo {
                        let pending = store.transfers.outgoing.first(where: { $0.device_id == device.id })
                        HStack {
                            if store.devices.count > 1 {
                                Button(lang.t("重命名")) { renameText = device.name; showRename = true }
                                Spacer()
                            }
                            if pending == nil {
                                Button(lang.t("转让")) { transferEmail = ""; transferTarget = device }
                                Spacer()
                            }
                            Button(lang.t("移除"), role: .destructive) { removeTarget = device }
                        }
                        .buttonStyle(.borderless)
                        .disabled(!store.connected || store.busy)
                        if let pending {
                            HStack {
                                Text("\(lang.t("等待对方确认")) · \(pending.to_email ?? "")").font(.footnote).foregroundStyle(.secondary)
                                Spacer()
                                Button(lang.t("取消转让")) {
                                    Task { deviceActionError = await store.actOnTransfer(pending, action: "cancel") }
                                }.disabled(store.busy)
                            }
                        }
                    }
                    if let deviceActionError {
                        Text(deviceActionError).font(.footnote).foregroundStyle(.red)
                    }
                } header: { Text(lang.t("SIM")) }
                Section {
                    Picker(lang.t("界面语言"), selection: Binding(get: { lang.choice }, set: { lang.select($0) })) {
                        Text(lang.t("跟随系统")).tag("auto")
                        Text("中文").tag("zh")
                        Text("English").tag("en")
                    }
                    // 没给权限时明确显示「未允许」，点这一行可以再要一次
                    // （还没问过 → 弹系统授权框；已拒绝 → 跳到 iPhone 设置里的通知页）。
                    Button {
                        guard !notifier.authorized else { return }
                        if !notifier.determined {
                            Task {
                                await AppNotifier.shared.requestIfNeeded()
                                await AppNotifier.shared.refreshStatus()
                            }
                        } else if let url = URL(string: UIApplication.openSettingsURLString) {
                            UIApplication.shared.open(url)
                        }
                    } label: {
                        HStack {
                            Text(lang.t("通知权限")).foregroundStyle(Color.primary)
                            Spacer()
                            Text(notifier.authorized ? lang.t("已允许") : lang.t("未允许"))
                                .foregroundStyle(notifier.authorized ? Color.green : Color.orange)
                        }
                    }.buttonStyle(.plain)
                    if SiteConfig.backgroundKeepAlive {
                        Toggle(lang.t("后台刷新"), isOn: $store.keepAlive)
                    }
                    Toggle(lang.t("新短信与转写完成时通知 App"), isOn: $store.settings.notify_app)
                    // 这个设置只决定服务器上的录音留多久；
                    // 已经同步到本机的录音不受影响（一直留在 App 里）。
                    // 「永久」在服务端用 0 表示，清理任务会跳过 0（见 voice_storage.cleanup）。
                    // 兼容历史存过的其它天数（如 60）：不在三档里时一律按 30 显示，选一下即写回三档之一。
                    Picker(lang.t("服务器录音保留时长"), selection: Binding(
                        get: { [0, 30, 180].contains(store.settings.retention_days) ? store.settings.retention_days : 30 },
                        set: { store.settings.retention_days = $0 })) {
                        Text("30 " + lang.t("天") + lang.t("（1 个月）")).tag(30)
                        Text("180 " + lang.t("天") + lang.t("（6 个月）")).tag(180)
                        Text(lang.t("永久")).tag(0)
                    }
                    NavigationLink {
                        List {
                            NavigationLink("Telegram") {
                                TelegramSettingsView().environmentObject(store)
                            }
                            ForEach(NotifyChannelKind.allCases) { kind in
                                NavigationLink(lang.t(kind.title)) { NotifyChannelView(kind: kind) }
                            }
                        }
                        .navigationTitle(lang.t("第三方通知"))
                    } label: {
                        Text(lang.t("第三方通知"))
                    }
                    if store.isAdmin {
                        NavigationLink(lang.t("管理")) { AdminView().environmentObject(store) }
                    }
                } header: {
                    HStack {
                        Text(lang.t("App 设置"))
                        Spacer()
                        Button(lang.t("保存")) {
                            Task {
                                let error = await store.save()
                                appSaveTitle = error == nil ? lang.t("已保存") : lang.t("保存失败")
                                appSaveMessage = error ?? lang.t("服务器已确认：App 设置已生效")
                                showAppSaveAlert = true
                            }
                        }
                        .font(.subheadline.weight(.semibold)).textCase(nil)
                        .disabled(!store.connected || store.busy)
                    }
                }
                .disabled(store.busy)
                .alert(appSaveTitle, isPresented: $showAppSaveAlert) {
                    Button(lang.t("好"), role: .cancel) { }
                } message: { Text(appSaveMessage) }
                Section {
                    AdaptiveLabeledValue(title: lang.t("App 版本"), trailingInStack: true) {
                        Text(appVersion).foregroundStyle(.secondary)
                    }
                    Button(lang.t("隐私政策")) { showPrivacy = true }
                    NavigationLink(lang.t("开源许可")) { OpenSourceLicensesView() }
                    if !store.email.isEmpty {
                        if let purgeAt = store.deletionPurgeAt {
                            Text("\(lang.t("账户将于以下时间删除：")) \(purgeAt.formatted(.dateTime.year().month().day().hour().minute().locale(Locale(identifier: L10n.code == "en" ? "en_CA" : "zh_CN"))))")
                                .foregroundStyle(Color.red)
                            Button(lang.t("撤销注销")) {
                                Task {
                                    if let error = await store.cancelAccountDeletion() {
                                        appSaveTitle = lang.t("撤销失败")
                                        appSaveMessage = error
                                        showAppSaveAlert = true
                                    }
                                }
                            }.disabled(store.busy)
                        } else {
                            Button(lang.t("注销账户"), role: .destructive) { showDeleteAccount = true }
                                .disabled(store.busy)
                        }
                    }
                } header: { Text(lang.t("关于")) }
            }.compactSections().scrollContentBackground(.hidden).background(Color(.systemBackground)).navigationTitle(lang.t("设置"))
            // 设置现在是从各页右上角齿轮弹出的 sheet，需要一个明确的「关闭」
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button(lang.t("关闭", "close")) { dismiss() } } }
            // 地址/密钥草稿已随邮箱登录移除，这里只刷新通知权限和网关设置。
            .task {
                await AppNotifier.shared.refreshStatus()   // 进入设置页时刷新通知权限显示
                await loadGatewaySettings()
                await store.refreshAccountStatus()
                await store.loadTransfers()
            }
            // 设备列表/选中设备变化时重读接听设置（例如第二次进设置页、刚拉到设备清单）。
            // 这里监听全局选择（含「全部 SIM」→nil 的切换）。
            .onChange(of: store.activeDevice) { _ in
                gwLoadedDevice = 0
                Task { await loadGatewaySettings() }
            }
            .onChange(of: store.devices.count) { _ in
                Task { await loadGatewaySettings() }
            }
            .task {
                // 设置页开着时设备状态要跟着变：进页面先拉一次，之后每 5 秒刷新。
                while !Task.isCancelled {
                    if !store.token.isEmpty { await store.refreshDevicesNow() }
                    try? await Task.sleep(nanoseconds: 5_000_000_000)
                }
            }
            // 添加 SIM：输入 IMEI + 设备上的手机号 → 服务端校验通过即绑定到本账户。
            .sheet(isPresented: $showAddSIM) { addSIMSheet }
            // 自己改密码（旧访问密钥登录的账号不会看到入口）。
            .sheet(isPresented: $showChangePassword) { ChangePasswordView().environmentObject(store) }
            .sheet(isPresented: $showPrivacy) { PrivacyPolicyView() }
            .sheet(isPresented: $showDeleteAccount) {
                // 老服务端会立即删除并退出登录，这时连设置面板一起关掉，登录页才能盖上来。
                DeleteAccountView(onDeleted: { if store.token.isEmpty { dismiss() } }).environmentObject(store)
            }
            .confirmationDialog(lang.t("移除这台设备"), isPresented: Binding(get: { removeTarget != nil }, set: { if !$0 { removeTarget = nil } }),
                                titleVisibility: .visible, presenting: removeTarget) { device in
                Button(lang.t("只移除绑定")) {
                    Task { deviceActionError = await store.removeDevice(id: device.id, wipe: false) }
                }
                Button(lang.t("移除并删除全部信息"), role: .destructive) { confirmWipe = device }
                Button(lang.t("取消"), role: .cancel) { }
            } message: { _ in
                Text(lang.t("只移除绑定：设备离开你的账户，以前的短信、通话、录音还留在你这里。\n移除并删除全部信息：这台设备在你名下的短信、通话、录音一起删除（服务器上进回收站，30 天内可由管理员恢复）。"))
            }
            .alert(lang.t("确定删除这台设备的全部信息？"), isPresented: Binding(get: { confirmWipe != nil }, set: { if !$0 { confirmWipe = nil } }),
                   presenting: confirmWipe) { device in
                Button(lang.t("取消"), role: .cancel) { }
                Button(lang.t("移除并删除"), role: .destructive) {
                    Task { deviceActionError = await store.removeDevice(id: device.id, wipe: true) }
                }
            } message: { device in
                Text("\(device.name)：\(lang.t("短信、通话记录、录音会从本机和服务器删除；服务器上保留 30 天，期间只有管理员能恢复。"))")
            }
            .alert(lang.t("转让给别人"), isPresented: Binding(get: { transferTarget != nil }, set: { if !$0 { transferTarget = nil } }),
                   presenting: transferTarget) { device in
                TextField(lang.t("对方的登录邮箱"), text: $transferEmail)
                    .keyboardType(.emailAddress).textInputAutocapitalization(.never).autocorrectionDisabled()
                Button(lang.t("取消"), role: .cancel) { }
                Button(lang.t("发出")) {
                    Task { deviceActionError = await store.transferDevice(id: device.id, email: transferEmail) }
                }
            } message: { _ in
                Text(lang.t("对方在 App 里确认后，设备就归对方；你以前的短信、通话、录音仍留在你的账户里。"))
            }
            .alert(lang.t("重命名这台 SIM"), isPresented: $showRename) {
                TextField(lang.t("名称"), text: $renameText)
                Button(lang.t("取消"), role: .cancel) { }
                Button(lang.t("保存")) { Task { await store.renameDevice(id: store.currentDeviceId, name: renameText) } }
            }
        }
    }

    @ViewBuilder private var addSIMSheet: some View {
        AddDeviceFlow { _ in showAddSIM = false }.environmentObject(store)
    }
}

// 某台网关自己的接听设置：只覆盖跟这台网关本身有关的那几项
// （怎么接听、响铃多久、要不要录音、用哪种语言识别）。服务端算「有效设置」= 全局设置 + 这台设备的覆盖。
private struct DeviceOverrides: Decodable {
    let answer_mode: String?
    let answer_delay: Int?
    let recording: String?
    let transcribe_language: String?
}
private struct DeviceSettingsPayload: Decodable { let overrides: DeviceOverrides; let effective: Preferences }

struct LoginView: View {
    @EnvironmentObject private var store: Store
    @ObservedObject private var lang = LanguageManager.shared
    @State private var isRegistering = false
    @State private var address = ""
    @State private var email = ""
    @State private var password = ""
    @State private var confirm = ""
    @State private var showPassword = false

    private var trimmedAddress: String { address.trimmingCharacters(in: .whitespacesAndNewlines) }
    private var trimmedEmail: String { email.trimmingCharacters(in: .whitespacesAndNewlines) }
    private var canSubmit: Bool {
        !store.busy && !trimmedAddress.isEmpty && !trimmedEmail.isEmpty && !password.isEmpty
            && (!isRegistering || (!confirm.isEmpty && password == confirm))
    }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    HStack(spacing: 12) {
                        Image("BrandMark")
                            .resizable().scaledToFit()
                            .frame(width: 44, height: 44)
                            .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                        Text("SimVoice").font(.title.bold())
                    }.padding(.vertical, 10)
                }

                Section {
                    Picker("", selection: $isRegistering) {
                        Text(lang.t("登录")).tag(false)
                        Text(lang.t("注册")).tag(true)
                    }.pickerStyle(.segmented)
                }

                Section {
                    TextField(lang.t("邮箱"), text: $email)
                        .keyboardType(.emailAddress)
                        .textContentType(.username)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    HStack(spacing: 8) {
                        Group {
                            if showPassword {
                                TextField(lang.t("密码"), text: $password)
                            } else {
                                SecureField(lang.t("密码"), text: $password)
                            }
                        }
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .textContentType(isRegistering ? UITextContentType.newPassword : .password)
                        Button { showPassword.toggle() } label: {
                            Image(systemName: showPassword ? "eye.slash" : "eye")
                                .foregroundStyle(.secondary)
                        }.buttonStyle(.plain)
                    }
                    if isRegistering {
                        SecureField(lang.t("确认密码"), text: $confirm)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                            .textContentType(.newPassword)
                        if !confirm.isEmpty && password != confirm {
                            Text(lang.t("两次输入的密码不一致")).font(.footnote).foregroundStyle(.red)
                        }
                    }
                } header: {
                    Text(lang.t("账户"))
                } footer: {
                    if isRegistering { Text(lang.t("密码至少 8 位")) }
                }

                Section {
                    Toggle(lang.t("记住密码"), isOn: Binding(
                        get: { store.rememberPassword },
                        set: { on in
                            store.rememberPassword = on
                            if !on { SavedLoginStore.clear() }
                        }
                    ))
                }

                Section {
                    TextField(lang.t("服务器地址"), text: $address)
                        .keyboardType(.URL)
                        .textContentType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                } header: {
                    Text(lang.t("服务器"))
                }

                if !store.authNotice.isEmpty {
                    Section {
                        Text(lang.t(store.authNotice)).font(.footnote).foregroundStyle(.red)
                    }
                }

                Section {
                    Button {
                        Task { await submit() }
                    } label: {
                        HStack {
                            Spacer()
                            if store.busy {
                                ProgressView()
                            } else {
                                Text(lang.t(isRegistering ? "注册" : "登录")).bold()
                            }
                            Spacer()
                        }
                    }
                    .disabled(!canSubmit)
                }

                Section {
                    Text(lang.t("忘记密码？请联系开通账号的管理员重置。"))
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
            .navigationTitle(lang.t(isRegistering ? "创建账户" : "登录"))
            .navigationBarTitleDisplayMode(.inline)
            .onAppear {
                if address.isEmpty { address = store.address }
                if email.isEmpty { email = store.email }
                // 记住过密码就直接填上，用户点一下登录即可（或由启动时的静默重登直接进主界面）。
                if password.isEmpty, let saved = SavedLoginStore.load() {
                    if email.isEmpty { email = saved.email }
                    password = saved.password
                }
            }
            .onChange(of: isRegistering) { _ in
                password = ""; confirm = ""
                store.authNotice = ""
            }
        }
    }

    private func submit() async {
        guard canSubmit else { return }
        store.authNotice = ""
        if isRegistering {
            await store.register(email: trimmedEmail, password: password, address: trimmedAddress)
        } else {
            await store.login(email: trimmedEmail, password: password, address: trimmedAddress)
        }
        // 成功时 token 已写入 → 根视图自动收起本页；失败时保留邮箱、清空密码重填。
        if store.token.isEmpty { password = ""; confirm = "" }
    }
}

/// 自己改密码：旧密码 + 新密码 + 确认。
/// 成功后服务端会踢掉该账号的其它会话，只保留本机这一个（见 auth.change_password）。
struct ChangePasswordView: View {
    @EnvironmentObject private var store: Store
    @ObservedObject private var lang = LanguageManager.shared
    @ObservedObject private var voice = VoiceEngine.shared
    @Environment(\.dismiss) private var dismiss
    @State private var old = ""
    @State private var fresh = ""
    @State private var confirm = ""
    @State private var error = ""

    private var canSubmit: Bool {
        !store.busy && !voice.inCall && !old.isEmpty && fresh.count >= 8 && fresh == confirm
    }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    SecureField(lang.t("原密码"), text: $old)
                        .textContentType(.password)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                    SecureField(lang.t("新密码"), text: $fresh)
                        .textContentType(.newPassword)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                    SecureField(lang.t("确认密码"), text: $confirm)
                        .textContentType(.newPassword)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                    if !confirm.isEmpty && fresh != confirm {
                        Text(lang.t("两次输入的密码不一致")).font(.footnote).foregroundStyle(.red)
                    }
                    if voice.inCall {
                        Text(lang.t("通话结束后才能修改密码")).font(.footnote).foregroundStyle(.orange)
                    }
                } footer: {
                    Text(lang.t("密码至少 8 位"))
                }
                if !error.isEmpty {
                    Section { Text(lang.t(error)).font(.footnote).foregroundStyle(.red) }
                }
            }
            .navigationTitle(lang.t("修改密码"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(lang.t("取消")) { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button(lang.t("保存")) {
                        Task {
                            let result = await store.changePassword(old: old, new: fresh)
                            if let result { error = result } else { dismiss() }
                        }
                    }.disabled(!canSubmit)
                }
            }
        }
    }
}

struct PrivacyPolicyView: View {
    @ObservedObject private var lang = LanguageManager.shared
    @Environment(\.dismiss) private var dismiss
    private var english: Bool { L10n.code == "en" }

    private struct Item: Identifiable {
        let id = UUID()
        let title: String
        let body: String
    }

    private var items: [Item] {
        if english {
            return [
                Item(title: "Summary", body: "SimVoice connects your own cellular gateway to your iPhone so you can send and receive texts and make and answer calls. To do this, we store messages, call records, and, if you turn them on, recordings and transcripts on servers in the United States. We do not run ads, build profiles, sell personal information, or give your data to third-party AI."),
                Item(title: "Who is responsible and how to reach us", body: "The operator of SimVoice is responsible for your personal information and has designated a privacy lead. For questions, access or correction requests, or complaints, email \(SiteConfig.privacyEmail)."),
                Item(title: "What we collect", body: "Account: email, a salted hash of your password (never the password itself), and sign-in sessions.\nGateway and SIM: IMEI, phone number, carrier and country, firmware version, and online status.\nCommunications: text content, numbers, and times for messages your gateway sends or receives; numbers, direction, time, and state of calls.\nRecordings and transcripts: call audio and transcript text, only if you turn them on.\nWhat you enter: contact notes, your Telegram bot token and chat ID, and the forwarding details you set up (webhook addresses, signing secrets, SendKey, email account, app password, and sender and recipient addresses).\nDevice and operational data: Apple push token, device name, IP address, and error logs.\nMicrophone: used only during calls. The app does not read your iPhone's system contacts. Message content and the numbers of people you communicate with come from your gateway, and this information also relates to those people."),
                Item(title: "How we collect it", body: "From what you enter in the app; automatically from the gateway you bind; and as the app and servers connect, handle calls, and send notifications. We do not buy information from data brokers or other sources."),
                Item(title: "Why we use it", body: "To sign you in and protect your account; to relay messages and calls between your gateway and iPhone; to store your records and recordings; to create transcripts if you turn them on; to send the notifications you turn on; and to troubleshoot and prevent abuse. We will not use it for other purposes unless you consent or the law requires it."),
                Item(title: "Where it is stored and cross-border transfers", body: "Data is stored on your iPhone and on our servers in the United States. If you are in Canada or elsewhere, your information is transferred outside your jurisdiction and is subject to U.S. law, and U.S. courts, law enforcement, or national security authorities may lawfully obtain access to it. Recordings on voice nodes are deleted from the node after they are uploaded to the main server."),
                Item(title: "Recordings and transcripts", body: "Recording is off by default and is turned on separately for each SIM. Transcription runs on a speech recognition model hosted on our own server and is not sent to third-party AI. Translation and summaries are processed on your iPhone. Call recording laws vary, and some places require the consent of everyone on the call. Before turning on recording, you are responsible for understanding the law that applies and telling the other party when required."),
                Item(title: "Who we share it with", body: "Apple Push Notification service: to deliver the notifications you turn on.\nServer hosting providers: for the infrastructure that runs the service.\nMobile carriers: texts and calls travel over their networks.\nTelegram: only if you set it up and turn it on, to send message, call, and transcript notices to your own bot. Telegram is a service you choose to connect, and its own privacy policy applies.\nWeCom, ServerChan, Feishu, DingTalk, and email providers: only if you set them up and turn them on, to send message, call, and transcript notices to the address you choose. These are services you choose to connect, and their own privacy policies apply.\nOther than Telegram, these providers process data only to provide the service, and we require them to give protection at least equal to this policy. We may disclose information when legally required. We do not sell personal information."),
                Item(title: "How long we keep it", body: "Messages and call records: until you delete them or your account is deleted.\nRecordings and transcripts: for the period you choose (30 days, 180 days, or forever); deleting a recording also deletes its transcript.\nOperational logs: automatically overwritten when they reach a storage limit, and not used for other purposes.\nContent synced to your iPhone stays on it; removing the app clears it."),
                Item(title: "Deleting your account", body: "In the app, open Settings, scroll to the bottom, tap Delete account, confirm, and enter your password. A 7-day waiting period follows, during which your account keeps working, notifications continue, and you can cancel at any time. When it ends, we normally permanently delete your account, messages, call records, recordings, transcripts, contact notes, Telegram settings, and credentials within 24 hours, and unbind your gateways. Afterward we keep only a security audit entry with no email, phone number, or content, and an unbound gateway hardware record (IMEI) to prevent device impersonation. Operational logs may remain briefly until they are overwritten."),
                Item(title: "Your rights and choices", body: "You can turn off recording, transcription, notifications, Telegram, and other third-party forwarding in the app at any time, delete individual recordings and notes, or withdraw consent by deleting your account; some features may stop working as a result. You also have the right to access or correct your personal information and to learn how it has been used and disclosed: email \(SiteConfig.privacyEmail) and we will respond within 30 days."),
                Item(title: "Security", body: "We use HTTPS for API traffic, hash passwords, and restrict server access. No system is perfectly secure. If a breach could cause you significant harm, we will notify you and regulators as the law requires."),
                Item(title: "Children", body: "The service is not directed to children under 13, and we do not knowingly collect their personal information. If you believe we have, contact us and we will delete it."),
                Item(title: "Complaints", body: "Please email \(SiteConfig.privacyEmail) first. If you are not satisfied, users in Canada can complain to the Office of the Privacy Commissioner of Canada (priv.gc.ca, 1-800-282-1376), and users in Quebec can contact the Commission d'accès à l'information (cai.gouv.qc.ca)."),
                Item(title: "Changes", body: "If we make a material change, we will update the date on this page and let you know in the app. For new purposes, we will ask for your consent again."),
            ]
        }
        return [
            Item(title: "概要", body: "SimVoice 把你自己的蜂窝网关连接到 iPhone，用来收发短信和接打电话。为此，我们会在位于美国的服务器上保存短信、通话记录，以及你开启后的录音和转写。我们不投放广告、不做用户画像、不出售个人信息，也不把你的数据交给第三方 AI。"),
            Item(title: "负责人与联系方式", body: "SimVoice 的运营者负责处理你的个人信息，并指定隐私负责人处理相关事务。如需咨询、访问或更正数据、投诉，请发邮件至 \(SiteConfig.privacyEmail)。"),
            Item(title: "我们收集哪些信息", body: "账户：邮箱、加盐哈希后的密码（不保存明文）、登录会话。\n网关与 SIM：IMEI、手机号、运营商和国家、固件版本、在线状态。\n通信内容：网关收发的短信内容、号码和时间；通话号码、方向、时间和状态。\n录音和转写：仅在你开启后保存通话录音及转写文字。\n你填写的内容：通讯录备注、Telegram Bot Token 和 Chat ID，以及你配置的转发渠道信息（Webhook 地址、签名密钥、SendKey、邮箱账号、授权码和收发件地址）。\n设备与运行信息：Apple 推送令牌、设备名称、IP 地址、错误日志。\n麦克风：仅在通话时使用。App 不读取 iPhone 系统通讯录。短信内容和通话对方的号码来自你的网关；这些信息也涉及与你通信的人。"),
            Item(title: "我们如何收集", body: "你在 App 中填写信息；你绑定的网关自动上报；App 和服务器在连接、通话、发送通知时产生。我们不向数据经纪商或其他来源购买信息。"),
            Item(title: "我们为什么使用这些信息", body: "登录和保护账户；把短信和来电从网关转到你的 iPhone；保存记录和录音；在你开启后生成转写；发送你开启的通知；排查故障、防止滥用。我们不会将这些信息用于其他目的，除非另行征得你的同意或法律要求。"),
            Item(title: "保存地点和跨境传输", body: "数据保存在你的 iPhone 和我们位于美国的服务器上。你所在地可能是加拿大或其他地区，这意味着你的信息会被传输到境外，并受美国法律约束，美国的法院、执法或国家安全机构可能依法要求获取。语音节点上的录音上传到主服务器后即从节点删除。"),
            Item(title: "录音和转写", body: "录音默认关闭，由你为每张 SIM 单独开启。转写由我们服务器上自行运行的语音识别模型完成，不发送给第三方 AI。翻译和摘要在你的 iPhone 上处理。不同地区对通话录音的要求不同，有些地区要求所有参与方同意；开启录音前，你有责任了解当地法律，并在需要时告知对方。"),
            Item(title: "与谁共享", body: "Apple 推送服务：投递你开启的通知。\n服务器托管商：提供运行服务所需的基础设施。\n移动运营商：短信和通话本身经其网络传输。\nTelegram：仅在你配置并开启后，把短信、来电和转写通知发到你自己的 Bot。Telegram 是你自行选择连接的服务，适用其自己的隐私政策。\n企业微信、Server酱、飞书、钉钉和邮箱服务商：仅在你配置并开启后，把短信、来电和转写通知发到你指定的地址。这些是你自行选择连接的服务，适用其自己的隐私政策。\n除 Telegram 外，上述服务商只为提供服务而处理数据，我们要求其提供不低于本政策的保护。法律要求时，我们可能依法披露信息。我们不出售个人信息。"),
            Item(title: "保留多久", body: "短信和通话记录：保留到你删除或账户被删除。\n录音和转写：按你选择的期限（30 天、180 天或永久）保留；删除录音时转写一并删除。\n运行日志：达到存储上限后自动覆盖，不用于其他目的。\n已同步到 iPhone 的内容保留在本机，卸载 App 即可清除。"),
            Item(title: "注销账户", body: "在 App 中打开“设置”，滑到最底部，选择“注销账户”，确认后输入密码即可申请。申请后有 7 天等待期，账户照常可用，通知也会继续发送，你可以随时撤销。等待期满后，我们通常会在 24 小时内永久删除账户、短信、通话记录、录音、转写、通讯录备注、Telegram 配置和凭据，并解除网关绑定。删除后只保留：不含邮箱、号码或内容的安全审计记录；未绑定的网关硬件记录（IMEI），用于防止设备被冒用。运行日志可能短暂保留，直到被自动覆盖。"),
            Item(title: "你的权利和选择", body: "你可以随时在 App 中关闭录音、转写、通知、Telegram 和其他第三方转发，删除单条录音和备注，或撤回同意并注销账户；撤回后，相关功能可能无法使用。你也有权访问或更正你的个人信息，并了解其使用和披露情况：请发邮件至 \(SiteConfig.privacyEmail)，我们会在 30 天内答复。"),
            Item(title: "安全", body: "我们使用 HTTPS 传输 API 数据，使用哈希保护密码，并限制服务器访问。任何系统都不能保证绝对安全。如发生可能对你造成重大损害的数据泄露，我们会按法律要求通知你和监管机构。"),
            Item(title: "儿童", body: "本服务不面向 13 岁以下儿童，我们也不会有意收集其个人信息。如你认为我们收集了儿童信息，请联系我们删除。"),
            Item(title: "投诉", body: "请先发邮件至 \(SiteConfig.privacyEmail)。如对处理结果不满意，加拿大用户可向加拿大隐私专员办公室（priv.gc.ca，1-800-282-1376）投诉；魁北克用户可联系魁北克信息访问委员会（cai.gouv.qc.ca）。"),
            Item(title: "政策变更", body: "如有重大变更，我们会更新本页日期，并在 App 内提示；涉及新的用途时，会重新征得你的同意。"),
        ]
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    Text(english ? "SimVoice Privacy Policy" : "SimVoice 隐私政策")
                        .font(.title2.bold())
                    Text(english ? "Last updated 2026-11-04" : "最后更新 2026-11-04").font(.footnote).foregroundStyle(.secondary)
                    ForEach(items) { item in
                        VStack(alignment: .leading, spacing: 6) {
                            Text(item.title).font(.headline)
                            Text(item.body).font(.subheadline).foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                }.padding(20)
            }
            .navigationTitle(lang.t("隐私政策"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button(lang.t("关闭", "close")) { dismiss() } } }
        }
    }
}

/// Telegram 通知设置：Chat ID 和 Bot Token 都能看、能粘贴、能复制。
/// 第三方转发渠道。新增渠道只要在这里和服务器的 notify_channels.py 各加一项。
enum NotifyChannelKind: String, CaseIterable, Identifiable {
    case serverchan, wecom, feishu, dingtalk, email, custom
    var id: String { rawValue }
    var title: String {
        switch self {
        case .serverchan: return "微信（Server酱）"
        case .wecom: return "企业微信"
        case .feishu: return "飞书"
        case .dingtalk: return "钉钉"
        case .email: return "邮箱"
        case .custom: return "自定义 POST"
        }
    }
    var hint: String {
        switch self {
        case .serverchan: return "在 Server酱 网站用微信登录，复制 SendKey。消息会经过 Server酱 的服务器，再发到你的微信。"
        case .wecom: return "在企业微信群里添加群机器人，复制它的 Webhook 地址。"
        case .feishu: return "在飞书群里添加自定义机器人，复制 Webhook。开启了签名校验才需要填密钥。"
        case .dingtalk: return "在钉钉群里添加自定义机器人，复制 Webhook。安全设置选“加签”时才需要填密钥。"
        case .email: return "QQ、163 等邮箱要填“授权码”，不是登录密码。"
        case .custom: return "把消息发到你自己的 HTTPS 地址。内容模板是 JSON，{msg} 会换成消息；留空时发 message 字段。"
        }
    }
    /// (服务器字段名, 显示名, 是否密钥)
    var fields: [(key: String, label: String, secret: Bool)] {
        switch self {
        case .serverchan: return [("send_key", "SendKey", true)]
        case .wecom: return [("webhook", "Webhook 地址", true)]
        case .feishu, .dingtalk: return [("webhook", "Webhook 地址", true), ("secret", "签名密钥（可选）", true)]
        case .email: return [("host", "SMTP 服务器", false), ("port", "SMTP 端口（465 或 587）", false),
                             ("username", "邮箱账号", false), ("password", "授权码", true),
                             ("mail_from", "发件邮箱", false), ("mail_to", "收件邮箱", false)]
        case .custom: return [("url", "HTTPS 地址", true), ("body", "内容模板（可选）", false)]
        }
    }
}

struct NotifyChannelState: Decodable {
    let channel: String
    let enabled: Bool
    let configured: Bool
    let keywords: String
    let values: [String: String]
    let masked: [String: String]
}
private struct NotifyChannelsPage: Decodable { let items: [NotifyChannelState] }

/// 一个转发渠道的设置页：字段由渠道决定，密钥只显示掩码，留空表示不修改。
struct NotifyChannelView: View {
    @ObservedObject private var store = Store.shared
    @ObservedObject private var lang = LanguageManager.shared
    let kind: NotifyChannelKind
    @State private var enabled = false
    @State private var configured = false
    @State private var keywords = ""
    @State private var values: [String: String] = [:]
    @State private var masked: [String: String] = [:]
    @State private var message: String?

    private func binding(_ key: String) -> Binding<String> {
        Binding(get: { values[key] ?? "" }, set: { values[key] = $0 })
    }

    private func load() async {
        guard let state = await store.loadNotifyChannel(kind.rawValue) else { return }
        enabled = state.enabled
        configured = state.configured
        keywords = state.keywords
        masked = state.masked
        values = state.values
        if kind == .email, (values["port"] ?? "").isEmpty { values["port"] = "465" }
    }

    private func perform(_ action: String?, success: String) async {
        var body: [String: Any] = [:]
        if action == nil {
            body = ["enabled": enabled, "keywords": keywords, "config": values]
        }
        if let error = await store.notifyChannelRequest(kind.rawValue, action: action, body: body) {
            message = error
        } else {
            message = lang.t(success)
            if action != "test" {
                await load()
                if action == "delete" { values = [:]; enabled = false }
            }
        }
    }

    var body: some View {
        Form {
            Section {
                Toggle(lang.t("启用转发"), isOn: $enabled)
                ForEach(kind.fields, id: \.key) { field in
                    if field.secret {
                        SecureField((masked[field.key] ?? "").isEmpty ? lang.t(field.label)
                                    : "\(lang.t(field.label))  \(masked[field.key] ?? "")", text: binding(field.key))
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                    } else {
                        TextField(lang.t(field.label), text: binding(field.key))
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                    }
                }
            } header: { Text(lang.t("转发设置")) } footer: { Text(lang.t(kind.hint)) }
            Section {
                TextField(lang.t("关键词"), text: $keywords)
            } footer: { Text(lang.t("逗号分隔，留空全部转发；/内容/ 为正则。")) }
            Section {
                Button(lang.t("发送测试消息")) { Task { await perform("test", success: "已发送，请到对应应用查看。") } }
                    .disabled(!configured)
                Button(lang.t("删除这个渠道"), role: .destructive) { Task { await perform("delete", success: "已保存") } }
                    .disabled(!configured)
            }
            .disabled(store.busy || !store.connected)
            if let message {
                Section { Text(message).font(.footnote).foregroundStyle(.secondary) }
            }
        }
        .compactSections()
        .navigationTitle(lang.t(kind.title))
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                Button(lang.t("保存")) { Task { await perform(nil, success: "已保存") } }
                    .disabled(store.busy || !store.connected)
            }
        }
        .task { await load() }
    }
}

struct TelegramSettingsView: View {
    @EnvironmentObject private var store: Store
    @ObservedObject private var lang = LanguageManager.shared
    @State private var enabled = false
    @State private var chatID = ""
    @State private var token = ""
    @State private var tokenSaved = false
    @State private var masked = ""
    @State private var hint = ""
    @State private var showAlert = false
    @State private var alertTitle = ""
    @State private var alertMessage = ""

    private func load() async {
        guard store.connected, let config = await store.loadTelegram() else { return }
        enabled = config.enabled
        chatID = config.chat_id
        tokenSaved = config.bot_token_set
        masked = config.bot_token_masked
        token = ""
    }

    private func pasted() -> String? {
        let value = UIPasteboard.general.string?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if value.isEmpty { hint = lang.t("剪贴板是空的"); return nil }
        hint = ""
        return value
    }

    /// Token 只留在本机剪贴板 2 分钟，不同步到其他设备。
    private func copySecret(_ value: String) {
        UIPasteboard.general.setItems([[UIPasteboard.typeAutomatic: value]],
                                      options: [.localOnly: true, .expirationDate: Date().addingTimeInterval(120)])
        hint = lang.t("Bot Token 已复制，2 分钟后自动清除")
    }

    private func copyToken() {
        let typed = token.trimmingCharacters(in: .whitespacesAndNewlines)
        if !typed.isEmpty { copySecret(typed); return }
        Task {
            if let value = await store.telegramToken() { copySecret(value) }
            else { hint = lang.t("复制失败，请稍后再试") }
        }
    }

    private func actions(paste: @escaping () -> Void, copy: @escaping () -> Void, canCopy: Bool) -> some View {
        HStack(spacing: 24) {
            Button(lang.t("粘贴"), action: paste)
            Button(lang.t("复制"), action: copy).disabled(!canCopy)
            Spacer(minLength: 0)
        }.buttonStyle(.borderless)
    }

    var body: some View {
        Form {
            Section {
                Toggle(lang.t("启用我的 Telegram 通知"), isOn: $enabled)
                Toggle(lang.t("转写完成时通知 Telegram"), isOn: $store.settings.notify_telegram)
            }
            Section {
                TextField(lang.t("数字，群组为负数"), text: $chatID)
                    .keyboardType(.numbersAndPunctuation)
                    .autocorrectionDisabled()
                    .textInputAutocapitalization(.never)
                actions(paste: { if let value = pasted() { chatID = value } },
                        copy: { UIPasteboard.general.string = chatID; hint = lang.t("Chat ID 已复制") },
                        canCopy: !chatID.isEmpty)
            } header: { Text("Chat ID") }
            Section {
                if tokenSaved {
                    AdaptiveLabeledValue(title: lang.t("已保存"), trailingInStack: true) {
                        Text(masked).font(.footnote.monospaced()).foregroundStyle(.secondary)
                    }
                }
                TextField(lang.t(tokenSaved ? "粘贴新的 Token 可替换" : "粘贴 Bot Token"), text: $token, axis: .vertical)
                    .font(.footnote.monospaced())
                    .lineLimit(1...3)
                    .autocorrectionDisabled()
                    .textInputAutocapitalization(.never)
                actions(paste: { if let value = pasted() { token = value } },
                        copy: copyToken,
                        canCopy: tokenSaved || !token.isEmpty)
            } header: { Text("Bot Token") } footer: {
                if !hint.isEmpty { Text(hint) }
            }
            Section {
                Button(lang.t("发送测试消息")) {
                    Task {
                        let error = await store.testTelegram()
                        alertTitle = error == nil ? lang.t("已发送") : lang.t("发送失败")
                        alertMessage = error ?? lang.t("请到 Telegram 里确认收到测试消息")
                        showAlert = true
                    }
                }
                .disabled(!store.connected || store.busy || !enabled)
            }
        }
        .compactSections()
        .navigationTitle("Telegram")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                Button(lang.t("保存")) {
                    Task {
                        var error = await store.saveTelegram(enabled: enabled, chatID: chatID, botToken: token)
                        if error == nil { error = await store.save() }
                        alertTitle = error == nil ? lang.t("已保存") : lang.t("保存失败")
                        alertMessage = error ?? lang.t("服务器已确认：Telegram 设置已生效")
                        showAlert = true
                        if error == nil { await load() }
                    }
                }
                .disabled(!store.connected || store.busy)
            }
        }
        .alert(alertTitle, isPresented: $showAlert) {
            Button(lang.t("好"), role: .cancel) { }
        } message: { Text(alertMessage) }
        .task { await load() }
    }
}

/// 注销流程：三次确认，最后一步输入密码。
struct DeleteAccountView: View {
    @EnvironmentObject private var store: Store
    @ObservedObject private var lang = LanguageManager.shared
    @Environment(\.dismiss) private var dismiss
    @State private var step = 1
    @State private var password = ""
    @State private var error = ""
    var onDeleted: (() -> Void)?

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    switch step {
                    case 1:
                        Text(lang.t("确定要注销这个账户吗？"))
                            .font(.headline)
                        Text(lang.t("账户、设备绑定、短信、通话记录、录音、转写、通讯录备注、Telegram 和其他转发配置都会被删除。"))
                    case 2:
                        Text(lang.t("注销有 7 天等待期"))
                            .font(.headline)
                        Text(lang.t("这 7 天内账户照常可用，通知也会继续发送，你可以在设置最底部撤销。期满后数据会被永久删除，无法恢复。"))
                    default:
                        Text(lang.t("输入密码完成确认"))
                            .font(.headline)
                        SecureField(lang.t("请输入当前密码"), text: $password)
                            .textContentType(.password)
                            .textInputAutocapitalization(.never).autocorrectionDisabled()
                    }
                } header: { Text("\(lang.t("确认")) \(step) / 3") }
                Section {
                    if step < 3 {
                        Button(lang.t("继续注销"), role: .destructive) { step += 1 }
                    } else {
                        Button(lang.t("确认注销"), role: .destructive) {
                            Task {
                                if let result = await store.deleteAccount(password: password) {
                                    error = result
                                } else {
                                    onDeleted?()
                                    dismiss()
                                }
                            }
                        }.disabled(store.busy || password.isEmpty)
                    }
                }
                if !error.isEmpty {
                    Section { Text(lang.t(error)).font(.footnote).foregroundStyle(.red) }
                }
                Section {
                    Text(lang.t("服务器只保留一条不含邮箱、号码或内容的审计记录，以及未绑定的网关硬件记录。"))
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
            .navigationTitle(lang.t("注销账户"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(lang.t("取消")) { dismiss() }
                }
            }
        }
    }
}


// App 里用到的第三方组件的许可声明。WebRTC 是 BSD-3-Clause：以二进制分发时必须在文档或其他材料里附上版权声明和条款，
// 所以放在「设置 → 关于 → 开源许可」（上架要求）。条款原文不翻译。
struct OpenSourceLicensesView: View {
    private static let webrtc = """
    Copyright (c) 2011, The WebRTC project authors. All rights reserved.

    Redistribution and use in source and binary forms, with or without modification, are permitted provided that the following conditions are met:

      * Redistributions of source code must retain the above copyright notice, this list of conditions and the following disclaimer.

      * Redistributions in binary form must reproduce the above copyright notice, this list of conditions and the following disclaimer in the documentation and/or other materials provided with the distribution.

      * Neither the name of Google nor the names of its contributors may be used to endorse or promote products derived from this software without specific prior written permission.

    THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
    """

    var body: some View {
        List {
            Section {
                Text(Self.webrtc)
                    .font(.footnote)
                    .textSelection(.enabled)
            } header: { Text("WebRTC (BSD-3-Clause)") }
        }
        .navigationTitle(L("开源许可"))
    }
}

// 扫设备标签上的 IMEI：条码（Code128 等）、二维码、DataMatrix 都认。
// 标签内容常夹着型号、SN 等别的字段，所以从扫到的文字里找「15 位数字且通过 Luhn 校验」的那一段。
struct IMEIScannerSheet: View {
    let onFound: (String) -> Void
    @Environment(\.dismiss) private var dismiss
    @ObservedObject private var lang = LanguageManager.shared
    @State private var problem: String?

    var body: some View {
        NavigationStack {
            ZStack(alignment: .bottom) {
                IMEIScannerView(onFound: onFound, onProblem: { problem = $0 })
                    .ignoresSafeArea()
                Text(problem.map { lang.t($0) } ?? lang.t("对准设备标签上的 IMEI 条码或二维码"))
                    .font(.footnote)
                    .padding(12)
                    .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 10))
                    .padding(.bottom, 24)
            }
            .navigationTitle(lang.t("扫描 IMEI"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button(lang.t("关闭", "close")) { dismiss() } }
            }
        }
    }

    /// 从任意扫码文字里取出 IMEI：第一段恰好 15 位、通过 Luhn 校验的数字。
    static func imei(in text: String) -> String? {
        var runs: [String] = []
        var current = ""
        for ch in text {
            if ch.isASCII, ch.isNumber { current.append(ch) } else { if !current.isEmpty { runs.append(current) }; current = "" }
        }
        if !current.isEmpty { runs.append(current) }
        return runs.first { $0.count == 15 && luhn($0) }
    }

    static func luhn(_ digits: String) -> Bool {
        var sum = 0
        for (index, ch) in digits.reversed().enumerated() {
            guard var d = ch.wholeNumberValue else { return false }
            if index % 2 == 1 { d *= 2; if d > 9 { d -= 9 } }
            sum += d
        }
        return sum % 10 == 0
    }
}

private struct IMEIScannerView: UIViewControllerRepresentable {
    let onFound: (String) -> Void
    let onProblem: (String) -> Void
    func makeUIViewController(context: Context) -> IMEIScannerController {
        let controller = IMEIScannerController()
        controller.onFound = onFound
        controller.onProblem = onProblem
        return controller
    }
    func updateUIViewController(_ controller: IMEIScannerController, context: Context) {}
}

final class IMEIScannerController: UIViewController, AVCaptureMetadataOutputObjectsDelegate {
    var onFound: ((String) -> Void)?
    var onProblem: ((String) -> Void)?
    private let session = AVCaptureSession()
    private var preview: AVCaptureVideoPreviewLayer?
    private var configured = false
    private var done = false

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .black
    }

    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized: start()
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .video) { granted in
                DispatchQueue.main.async {
                    if granted { self.start() } else { self.onProblem?("没有相机权限：请在系统设置里允许，或手动输入 IMEI") }
                }
            }
        default: onProblem?("没有相机权限：请在系统设置里允许，或手动输入 IMEI")
        }
    }

    override func viewWillDisappear(_ animated: Bool) {
        super.viewWillDisappear(animated)
        let session = self.session
        DispatchQueue.global(qos: .userInitiated).async { if session.isRunning { session.stopRunning() } }
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        preview?.frame = view.bounds
    }

    private func start() {
        if !configured {
            guard let camera = AVCaptureDevice.default(for: .video),
                  let input = try? AVCaptureDeviceInput(device: camera),
                  session.canAddInput(input) else { onProblem?("这台设备不能扫码，请手动输入 IMEI"); return }
            session.addInput(input)
            let output = AVCaptureMetadataOutput()
            guard session.canAddOutput(output) else { onProblem?("这台设备不能扫码，请手动输入 IMEI"); return }
            session.addOutput(output)
            output.setMetadataObjectsDelegate(self, queue: .main)
            let wanted: [AVMetadataObject.ObjectType] = [.qr, .dataMatrix, .code128, .code39, .code93, .ean13, .itf14, .interleaved2of5]
            output.metadataObjectTypes = wanted.filter { output.availableMetadataObjectTypes.contains($0) }
            let layer = AVCaptureVideoPreviewLayer(session: session)
            layer.videoGravity = .resizeAspectFill
            layer.frame = view.bounds
            view.layer.addSublayer(layer)
            preview = layer
            configured = true
        }
        let session = self.session
        DispatchQueue.global(qos: .userInitiated).async { if !session.isRunning { session.startRunning() } }
    }

    func metadataOutput(_ output: AVCaptureMetadataOutput, didOutput metadataObjects: [AVMetadataObject],
                        from connection: AVCaptureConnection) {
        guard !done else { return }
        for object in metadataObjects {
            guard let text = (object as? AVMetadataMachineReadableCodeObject)?.stringValue,
                  let imei = IMEIScannerSheet.imei(in: text) else { continue }
            done = true
            UINotificationFeedbackGenerator().notificationOccurred(.success)
            let session = self.session
            DispatchQueue.global(qos: .userInitiated).async { session.stopRunning() }
            onFound?(imei)
            return
        }
    }
}

// 添加设备向导：
//   ① 选型号：Air780 系列只有 4G；Air8000W 支持 Wi‑Fi。
//   ② 扫设备标签上的 IMEI（也可手动输入），识别出是哪块板子。
//   ③ 4G 板：验证码（IMEI 后 4 位，扫码自动填）→ 添加。
//      Wi‑Fi 板：先向主控要一次性绑定凭证（连上板子热点后手机就没网了）→ 连板子热点
//      （SimVoice-IMEI后4位，密码 12345678）→ 选/填家里的 Wi‑Fi → 板子试连成功后重启联网，
//      带着凭证找主控，自动绑到本账户。
struct AddDeviceFlow: View {
    enum Model { case cellular, wifi }
    enum Step { case model, scan, confirm, hotspot, wifi, finishing }

    let onFinish: (Bool) -> Void
    @EnvironmentObject private var store: Store
    @ObservedObject private var lang = LanguageManager.shared
    @State private var step: Step = .model
    @State private var model: Model = .cellular
    @State private var imei = ""
    @State private var manualIMEI = ""
    @State private var code = ""
    @State private var number = ""
    @State private var bindToken: String?
    @State private var networks: [String] = []
    @State private var ssid = ""
    @State private var password = ""
    @State private var running = false
    @State private var status: String?
    @State private var failure: String?
    @State private var manualJoin = false
    @State private var scannerProblem: String?
    @State private var scanAttempt = 0   // 变了就重建扫码器（扫到一次后它会停住）
    // 当前正在跑的那一步。关闭、返回、开始新的一步都会取消它；异步回来后先看有没有被取消，
    // 免得旧任务把页面推回去，或关掉下一次打开的向导。
    @State private var work: Task<Void, Never>?

    private func launch(_ operation: @escaping @MainActor () async -> Void) {
        work?.cancel()
        work = Task { @MainActor in await operation() }
    }

    // 新板热点叫 SimVoice-后4位；旧板（脚本 2.4.13 及以前）仍是 X Voice-后4位，保留兼容。
    private var hotspotCandidates: [String] {
        let suffix = String(imei.suffix(4))
        return ["SimVoice-" + suffix, "X Voice-" + suffix]
    }
    private var hotspot: String { hotspotCandidates[0] }
    private var hotspotPassword: String { "12345678" }
    private static let portal = URL(string: "http://192.168.4.1")!

    var body: some View {
        NavigationStack {
            Group {
                switch step {
                case .model: modelStep
                case .scan: scanStep
                case .confirm: confirmStep
                case .hotspot: hotspotStep
                case .wifi: wifiStep
                case .finishing: finishingStep
                }
            }
            .navigationTitle(lang.t("添加设备"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(lang.t("关闭", "close")) {
                        work?.cancel(); work = nil
                        if model == .wifi { leaveHotspot() }
                        onFinish(false)
                    }
                }
                if step != .model && step != .finishing && !running {
                    ToolbarItem(placement: .navigationBarLeading) {
                        Button(lang.t("上一步")) { back() }
                    }
                }
            }
            .interactiveDismissDisabled(running)
        }
    }

    // MARK: ① 选型号
    private var modelStep: some View {
        List {
            Section {
                modelRow(.cellular, title: "Air780 系列", detail: "只有 4G：用 SIM 卡的流量上网，不支持 Wi‑Fi", icon: "antenna.radiowaves.left.and.right")
                modelRow(.wifi, title: "Air8000W", detail: "支持 Wi‑Fi：只用 Wi‑Fi 上网，不用 4G 流量。添加时会帮板子连上 Wi‑Fi", icon: "wifi")
            } header: { Text(lang.t("选择你的设备型号")) }
              footer: { Text(lang.t("型号印在模组上（Air780E / Air780EG / Air8000 等）。")) }
        }
    }

    private func modelRow(_ value: Model, title: String, detail: String, icon: String) -> some View {
        Button {
            model = value; failure = nil; step = .scan
        } label: {
            HStack(spacing: 14) {
                Image(systemName: icon).font(.title2).frame(width: 32).foregroundStyle(Color("AccentColor"))
                VStack(alignment: .leading, spacing: 3) {
                    Text(title).font(.headline).foregroundStyle(Color.primary)
                    Text(lang.t(detail)).font(.footnote).foregroundStyle(Color.secondary)
                }
                Spacer()
                Image(systemName: "chevron.right").font(.footnote).foregroundStyle(Color(.tertiaryLabel))
            }
            .padding(.vertical, 6)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    // MARK: ② 扫码
    private var scanStep: some View {
        VStack(spacing: 0) {
            ZStack(alignment: .bottom) {
                IMEIScannerView(onFound: { found in accept(found) }, onProblem: { scannerProblem = $0 })
                    .id(scanAttempt)
                Text(lang.t(scannerProblem ?? "对准设备标签上的 IMEI 条码或二维码"))
                    .font(.footnote)
                    .padding(12)
                    .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 10))
                    .padding(.bottom, 16)
            }
            Form {
                Section {
                    HStack {
                        TextField(lang.t("或手动输入 15 位 IMEI"), text: $manualIMEI).keyboardType(.numberPad)
                        Button(lang.t("下一步")) {
                            let value = manualIMEI.trimmingCharacters(in: .whitespacesAndNewlines)
                            guard value.range(of: "^[0-9]{15}$", options: .regularExpression) != nil else {
                                failure = "请输入 15 位 IMEI"; return
                            }
                            accept(value)
                        }
                        .disabled(running || manualIMEI.trimmingCharacters(in: .whitespaces).isEmpty)
                    }
                }
                messages
            }
            .frame(maxHeight: 220)
        }
    }

    private func accept(_ value: String) {
        guard !running else { return }
        imei = value
        code = String(value.suffix(4))
        failure = nil
        if model == .cellular { step = .confirm; return }
        // Wi‑Fi 板：趁手机还在正常网络上先拿凭证，再去连板子热点。
        launch {
            running = true; status = "正在向主控申请绑定凭证…"
            let (token, error) = await store.fetchBindToken(imei: value)
            if Task.isCancelled { return }
            running = false; status = nil
            guard let token else {
                failure = error ?? "拿不到绑定凭证，请检查网络后重试"
                scanAttempt += 1   // 让扫码器能再扫一次
                return
            }
            bindToken = token
            step = .hotspot
        }
    }

    // MARK: ③a 4G 板：验证码
    private var confirmStep: some View {
        Form {
            Section {
                LabeledContent("IMEI", value: imei)
                TextField(lang.t("验证码（IMEI 后 4 位）"), text: $code).keyboardType(.numberPad)
                TextField(lang.t("手机号（选填，含 + 国家码）"), text: $number).keyboardType(.phonePad)
            } footer: { Text(lang.t("板子要开机并连上主控（30 分钟内）。手机号可以不填。")) }
            Section {
                Button {
                    launch { await claim() }
                } label: { HStack { Text(lang.t("添加")); if running { Spacer(); ProgressView() } } }
                .disabled(running || code.trimmingCharacters(in: .whitespaces).isEmpty)
            }
            messages
        }
    }

    private func claim() async {
        let trimmed = code.trimmingCharacters(in: .whitespacesAndNewlines)
        let valid = trimmed == String(imei.suffix(4)) || trimmed.range(of: "^[0-9]{6}$", options: .regularExpression) != nil
        guard valid else { failure = "验证码不对：应为 IMEI 最后 4 位"; return }
        running = true; failure = nil
        let error = await store.claimDevice(imei: imei, number: number, code: trimmed)
        if Task.isCancelled { return }
        running = false
        if let error { failure = error } else { onFinish(true) }
    }

    // MARK: ③b Wi‑Fi 板：连板子热点
    private var hotspotStep: some View {
        Form {
            Section {
                LabeledContent("IMEI", value: imei)
                LabeledContent(lang.t("板子热点"), value: hotspot)
            } footer: { Text(lang.t("新板第一次开机会自动开热点；已配过的板子快速断电 3 次（每次通电不到 10 秒）重新打开。")) }
            if manualJoin {
                Section {
                    Text(lang.t("没能自动连上。请到「设置 → 无线局域网」连上 \(hotspot)，密码是 \(hotspotPassword)，再回到这里点「我已连上」。"))
                        .font(.footnote)
                    Button(lang.t("我已连上")) {
                        launch {
                            let result = await reachBoard(hotspotName: hotspot)
                            if !result.ok, let error = result.error { failure = error }
                        }
                    }.disabled(running)
                }
            }
            Section {
                Button {
                    launch { await joinAndReach() }
                } label: { HStack { Text(lang.t("连接板子热点")); if running { Spacer(); ProgressView() } } }
                .disabled(running)
                Button(lang.t("板子已经联网了？改用验证码添加")) { step = .confirm; failure = nil }
                    .font(.footnote).disabled(running)
            }
            messages
        }
    }

    private func joinAndReach() async {
        running = true; failure = nil; status = "正在连接板子热点…"
        var lastError: String?
        for candidate in hotspotCandidates {
            let configuration = NEHotspotConfiguration(ssid: candidate, passphrase: hotspotPassword, isWEP: false)
            configuration.joinOnce = true
            do {
                try await NEHotspotConfigurationManager.shared.apply(configuration)
            } catch let error as NSError where error.domain == NEHotspotConfigurationErrorDomain
                        && error.code == NEHotspotConfigurationError.alreadyAssociated.rawValue {
            } catch {
                if Task.isCancelled { return }
                continue
            }
            if Task.isCancelled { return }
            let result = await reachBoard(hotspotName: candidate)
            if result.ok { return }
            if let error = result.error { lastError = error }
        }
        running = false; status = nil; manualJoin = true
        failure = lastError ?? "连不上板子：确认手机已连上 \(hotspot)，板子热点还开着"
    }

    /// 连上热点后核对板子（刚连上时 DHCP 要几秒），顺便拿板子扫到的 Wi‑Fi 列表。
    private func reachBoard(hotspotName: String) async -> (ok: Bool, error: String?) {
        running = true; failure = nil; status = "正在和板子通信…"
        var info: [String: Any]?
        for _ in 0..<10 {
            info = await portalJSON("info")
            if info != nil || Task.isCancelled { break }
            try? await Task.sleep(nanoseconds: 2_000_000_000)
        }
        if Task.isCancelled { return (false, nil) }
        guard let info else {
            running = false; status = nil
            return (false, "连不上板子：确认手机已连上 \(hotspotName)，板子热点还开着")
        }
        if let found = info["imei"] as? String, found != imei {
            running = false; status = nil
            return (false, "连上的不是这块板子（IMEI 不一致）")
        }
        let list = await portalJSON("scan")?["list"] as? [String]
        if Task.isCancelled { return (false, nil) }
        running = false; status = nil
        if let list { networks = list }
        if ssid.isEmpty, let first = networks.first { ssid = first }
        manualJoin = false
        step = .wifi
        return (true, nil)
    }

    // MARK: ④ 给板子配 Wi‑Fi
    private var wifiStep: some View {
        Form {
            Section {
                if !networks.isEmpty {
                    Picker(lang.t("附近的 Wi‑Fi"), selection: $ssid) {
                        ForEach(networks, id: \.self) { Text($0).tag($0) }
                    }
                }
                TextField(lang.t("Wi‑Fi 名称"), text: $ssid)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                SecureField(lang.t("密码（开放网络留空）"), text: $password)
            } header: { Text(lang.t("板子要连的 Wi‑Fi")) }
              footer: { Text(lang.t("只支持 2.4 GHz。板子会先试连，成功才保存；失败原来的设置不受影响。")) }
            Section {
                Button {
                    launch { await sendWiFi() }
                } label: { HStack { Text(lang.t("连接")); if running { Spacer(); ProgressView() } } }
                .disabled(running || ssid.trimmingCharacters(in: .whitespaces).isEmpty || (!password.isEmpty && password.count < 8))
            }
            messages
        }
    }

    private func sendWiFi() async {
        guard let bindToken else { failure = "拿不到绑定凭证，请检查网络后重试"; return }
        let name = ssid.trimmingCharacters(in: .whitespaces)
        running = true; failure = nil; status = "板子正在连接 \(name)，约需 1 分钟…"
        let sent = await portalJSON("connect", body: ["ssid": name, "pwd": password, "bind": bindToken])
        if Task.isCancelled { return }
        if (sent?["state"] as? String) == "busy" { running = false; status = nil; failure = "板子正在通话或发短信，请稍后再试"; return }
        // 试连时板子热点可能短暂断开：请求失败就继续等。
        var state = "trying"
        let deadline = Date().addingTimeInterval(150)
        var lastHeard = Date()
        while Date() < deadline && !Task.isCancelled {
            try? await Task.sleep(nanoseconds: 3_000_000_000)
            if let value = await portalJSON("status")?["state"] as? String { state = value; lastHeard = Date() }
            if state != "trying" && state != "idle" { break }
            // 板子成功后 8 秒就重启、热点消失：连续 30 秒听不到它，多半已经成功重启了，去主控那边确认。
            if Date().timeIntervalSince(lastHeard) > 30 { state = "gone"; break }
        }
        if Task.isCancelled { return }
        running = false; status = nil
        switch state {
        case "unbound":
            leaveHotspot()
            step = .confirm
            failure = "板子已连上 Wi‑Fi，但没存下绑定凭证：请用验证码（IMEI 后 4 位）添加"
        case "busy": failure = "板子正在通话或发短信，请稍后再试"
        case "failed": failure = "板子连不上 \(name)：检查名称和密码，确认是 2.4 GHz"
        default:
            // ok，或没等到结果（错过了 ok、热点已消失）：都回到正常网络，看主控那边有没有绑上。
            leaveHotspot()
            step = .finishing
            await waitForBinding()
        }
    }

    // MARK: ⑤ 板子联网 → 自动绑定
    private var finishingStep: some View {
        Form {
            Section {
                HStack(spacing: 10) {
                    if running { ProgressView() }
                    Text(lang.t(status ?? "Wi‑Fi 已配好，板子正在重启并加入你的账户…"))
                }
            }
            messages
            if failure != nil && !running {
                Section {
                    Button(lang.t("再等等")) { launch { await waitForBinding() } }
                    Button(lang.t("改用验证码添加")) { failure = nil; step = .confirm }
                    Button(lang.t("重新配网")) { failure = nil; manualJoin = false; step = .hotspot }
                }
            }
        }
    }

    private func waitForBinding() async {
        running = true; failure = nil; status = "Wi‑Fi 已配好，板子正在重启并加入你的账户…"
        let until = Date().addingTimeInterval(240)
        while Date() < until && !Task.isCancelled {
            try? await Task.sleep(nanoseconds: 5_000_000_000)
            if Task.isCancelled { return }
            if await store.deviceListed(imei: imei) {
                if Task.isCancelled { return }
                running = false
                store.notice = L("已添加")
                onFinish(true)
                return
            }
        }
        if Task.isCancelled { return }
        running = false; status = nil
        failure = "还没看到板子加入账户：可能 Wi‑Fi 没连上，或还在重启。点「再等等」，或重新配网，也可以改用验证码添加"
    }

    // MARK: 公共
    @ViewBuilder private var messages: some View {
        if let status, running, step != .finishing {
            Section { Text(lang.t(status)).font(.footnote).foregroundStyle(.secondary) }
        }
        if let failure {
            Section { Text(lang.t(failure)).font(.footnote).foregroundStyle(.red) }
        }
    }

    private func back() {
        work?.cancel(); work = nil
        running = false; status = nil
        failure = nil; manualJoin = false
        switch step {
        case .scan: step = .model
        case .confirm: scanAttempt += 1; step = .scan
        case .hotspot: leaveHotspot(); scanAttempt += 1; step = .scan
        case .wifi: leaveHotspot(); step = .hotspot
        default: break
        }
    }

    private func leaveHotspot() {
        guard imei.count == 15 else { return }
        for candidate in hotspotCandidates {
            NEHotspotConfigurationManager.shared.removeConfiguration(forSSID: candidate)
        }
    }

    /// 访问板子热点上的配网接口（http://192.168.4.1），不走蜂窝。
    private func portalJSON(_ path: String, body: [String: Any]? = nil) async -> [String: Any]? {
        var request = URLRequest(url: Self.portal.appendingPathComponent(path))
        request.timeoutInterval = 6
        if let body {
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        }
        let config = URLSessionConfiguration.ephemeral
        config.waitsForConnectivity = false
        config.allowsCellularAccess = false
        guard let (data, response) = try? await URLSession(configuration: config).data(for: request),
              (response as? HTTPURLResponse)?.statusCode == 200 else { return nil }
        return try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    }
}

// MARK: - 管理员后台（只读）：全部设备、设备内容、回收站。只有 role=admin 的账户能进（服务器也只对管理员开放）。
// 这里的设备模型（AdminDevice）和拨号 / 发短信用的 DeviceInfo 完全分开，后台设备不会进入拨号或发短信的选择器。
struct AdminView: View {
    @EnvironmentObject private var store: Store
    @ObservedObject private var lang = LanguageManager.shared
    @State private var devices: [AdminDevice] = []
    @State private var search = ""
    @State private var loading = false
    @State private var failed = false

    private var filtered: [AdminDevice] {
        let key = search.trimmingCharacters(in: .whitespaces).lowercased()
        guard !key.isEmpty else { return devices }
        return devices.filter {
            $0.imei.contains(key) || $0.number.contains(key) || $0.owner_email.lowercased().contains(key)
                || $0.name.lowercased().contains(key)
        }
    }

    var body: some View {
        List {
            Section {
                NavigationLink { AdminTrashView().environmentObject(store) } label: {
                    Label(lang.t("回收站"), systemImage: "trash")
                }
            }
            Section {
                if failed {
                    Text(lang.t("读取失败，请下拉重试")).font(.footnote).foregroundStyle(.red)
                }
                ForEach(filtered) { device in
                    NavigationLink { AdminDeviceView(device: device).environmentObject(store) } label: {
                        VStack(alignment: .leading, spacing: 3) {
                            HStack {
                                Circle().fill(device.online ? Color.green : Color.secondary.opacity(0.4)).frame(width: 8, height: 8)
                                Text(device.name.isEmpty ? "#\(device.id)" : device.name).font(.body.weight(.medium))
                                Spacer()
                                Text(device.claimed ? device.owner_email : lang.t("无主（设备池）"))
                                    .font(.caption).foregroundStyle(.secondary).lineLimit(1)
                            }
                            Text("IMEI \(device.imei.isEmpty ? "—" : device.imei)\(device.number.isEmpty ? "" : "  " + device.number)")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
            } header: {
                Text("\(lang.t("全部设备")) \(devices.count) · \(lang.t("在线")) \(devices.filter(\.online).count)")
            }
        }
        .navigationTitle(lang.t("管理"))
        .searchable(text: $search, prompt: Text(lang.t("搜索 IMEI / 手机号 / 邮箱")))
        .overlay { if loading && devices.isEmpty { ProgressView() } }
        .task { await load() }
        .refreshable { await load() }
    }

    private func load() async {
        loading = true
        defer { loading = false }
        if let items = await store.adminDevices() {
            devices = items.filter { !($0.id == 1 && $0.imei.isEmpty && ($0.last_seen ?? 0) == 0) }   // 设备 1 的占位行不显示
            failed = false
        } else { failed = true }
    }
}

struct AdminDeviceView: View {
    let device: AdminDevice
    @EnvironmentObject private var store: Store
    @ObservedObject private var lang = LanguageManager.shared
    @Environment(\.dismiss) private var dismiss
    @State private var kind = "messages"
    @State private var items: [AdminContentItem] = []
    @State private var loading = false
    @State private var confirmReclaim = false
    @State private var confirmDelete = false
    @State private var error: String?

    var body: some View {
        List {
            Section {
                LabeledContent(lang.t("状态")) {
                    Text(device.online ? lang.t("在线") : lang.t("离线"))
                        .foregroundStyle(device.online ? Color.green : Color.secondary)
                }
                LabeledContent(lang.t("机主"), value: device.claimed ? device.owner_email : lang.t("无主（设备池）"))
                LabeledContent("IMEI", value: device.imei.isEmpty ? "—" : device.imei)
                LabeledContent(lang.t("手机号"), value: device.number.isEmpty ? "—" : device.number)
                LabeledContent(lang.t("版本"), value: device.version.isEmpty ? "—" : device.version)
                LabeledContent(lang.t("型号"), value: device.model.isEmpty ? "—" : device.model)
                LabeledContent(lang.t("网络"), value: device.net.isEmpty ? "—" : netLinkName(device.net))
                if let seen = device.last_seen {
                    LabeledContent(lang.t("最后心跳"), value: Date(timeIntervalSince1970: seen).formatted(date: .abbreviated, time: .shortened))
                }
                if device.transfer_pending {
                    Text(lang.t("有一个转让等待对方确认")).font(.footnote).foregroundStyle(.secondary)
                }
            }
            Section {
                Picker("", selection: $kind) {
                    Text(lang.t("短信")).tag("messages")
                    Text(lang.t("通话")).tag("calls")
                    Text(lang.t("录音")).tag("recordings")
                }.pickerStyle(.segmented)
                if loading { ProgressView() }
                if !loading && items.isEmpty { Text(lang.t("没有记录")).font(.footnote).foregroundStyle(.secondary) }
                ForEach(items) { item in
                    VStack(alignment: .leading, spacing: 3) {
                        HStack {
                            Text(item.number ?? "").font(.subheadline.weight(.medium))
                            Spacer()
                            Text(item.created_at?.text ?? "").font(.caption).foregroundStyle(.secondary)
                        }
                        if let body = item.body { Text(body).font(.footnote) }
                        HStack(spacing: 8) {
                            if let direction = item.direction { Text(direction == "inbound" ? lang.t("收到") : lang.t("已发出")) }
                            if let state = item.status ?? item.state { Text(state) }
                            if let duration = item.duration { Text("\(Int(duration)) \(lang.t("秒"))") }
                            if let owner = item.owner_email, !owner.isEmpty { Text(owner) }
                        }.font(.caption2).foregroundStyle(.secondary)
                    }
                }
            }
            Section {
                if device.claimed {
                    Button(lang.t("收回到设备池"), role: .destructive) { confirmReclaim = true }.disabled(store.busy)
                }
                Button(lang.t("彻底删除设备"), role: .destructive) { confirmDelete = true }.disabled(store.busy)
                if let error { Text(error).font(.footnote).foregroundStyle(.red) }
            }
        }
        .compactSections()
        .navigationTitle(device.name.isEmpty ? "#\(device.id)" : device.name)
        .task(id: kind) {
            loading = true
            items = await store.adminContent(device: device.id, kind: kind) ?? []
            loading = false
        }
        .alert(lang.t("收回这台设备？"), isPresented: $confirmReclaim) {
            Button(lang.t("取消"), role: .cancel) { }
            Button(lang.t("收回"), role: .destructive) {
                Task {
                    error = await store.adminReclaim(device: device.id)
                    if error == nil { dismiss() }
                }
            }
        } message: { Text(device.owner_email + "\n" + lang.t("解除和机主的绑定，机主的短信、通话、录音仍留在机主账户里。")) }
        .alert(lang.t("彻底删除这台设备？"), isPresented: $confirmDelete) {
            Button(lang.t("取消"), role: .cancel) { }
            Button(lang.t("删除"), role: .destructive) {
                Task {
                    error = await store.adminDeleteDevice(device: device.id)
                    if error == nil { dismiss() }
                }
            }
        } message: { Text(lang.t("设备从后台消失，重新烧录后再认领。机主的短信、通话、录音仍留在机主账户里。")) }
    }
}

struct AdminTrashView: View {
    @EnvironmentObject private var store: Store
    @ObservedObject private var lang = LanguageManager.shared
    @State private var items: [TrashItem] = []
    @State private var confirmPurge: TrashItem?
    @State private var error: String?

    var body: some View {
        List {
            if let error { Text(error).font(.footnote).foregroundStyle(.red) }
            if items.isEmpty { Text(lang.t("回收站是空的")).font(.footnote).foregroundStyle(.secondary) }
            ForEach(items) { item in
                VStack(alignment: .leading, spacing: 6) {
                    Text("\(item.device_name.isEmpty ? "#\(item.device_id)" : item.device_name) · \(item.owner_email)")
                        .font(.subheadline.weight(.medium))
                    Text("\(lang.t("短信")) \(item.messages) · \(lang.t("通话")) \(item.calls) · \(lang.t("录音")) \(item.recordings)")
                        .font(.caption).foregroundStyle(.secondary)
                    Text("\(lang.t("删除于")) \(Date(timeIntervalSince1970: item.created_at).formatted(date: .abbreviated, time: .shortened)) · \(lang.t("到期")) \(Date(timeIntervalSince1970: item.purge_after).formatted(date: .abbreviated, time: .omitted))")
                        .font(.caption).foregroundStyle(.secondary)
                    HStack {
                        Button(lang.t("恢复")) {
                            Task {
                                error = await store.adminTrashAction(item.id, action: "restore")
                                await load()
                            }
                        }.buttonStyle(.bordered)
                        Button(lang.t("永久删除"), role: .destructive) { confirmPurge = item }.buttonStyle(.bordered)
                    }.disabled(store.busy)
                }.padding(.vertical, 4)
            }
        }
        .navigationTitle(lang.t("回收站"))
        .task { await load() }
        .refreshable { await load() }
        .alert(lang.t("永久删除？"), isPresented: Binding(get: { confirmPurge != nil }, set: { if !$0 { confirmPurge = nil } }),
               presenting: confirmPurge) { item in
            Button(lang.t("取消"), role: .cancel) { }
            Button(lang.t("永久删除"), role: .destructive) {
                Task {
                    error = await store.adminTrashAction(item.id, action: "purge")
                    await load()
                }
            }
        } message: { _ in Text(lang.t("删除后无法恢复。")) }
    }

    private func load() async {
        if let list = await store.adminTrash() { items = list }
    }
}
