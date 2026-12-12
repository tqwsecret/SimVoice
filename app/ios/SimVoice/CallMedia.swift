import Foundation
import AVFoundation
import WebRTC

// 一通电话的媒体：WebRTC 音频（DTLS-SRTP + ICE），对接 Asterisk 的网页端点（webrtc=yes）。
// 信令由 SipClient 负责；这里只产出/接收 SDP。
// 音频会话由 CallKit 激活：useManualAudio=true，didActivate 后才打开 isAudioEnabled。

struct IceSettings: Codable, Equatable {
    var stun: [String]
    var turnUsername: String?
    var turnCredential: String?
    var turnURLs: [String]?

    var servers: [RTCIceServer] {
        // 不加没验证过的公共 STUN：不响应时收集会拖很久（网页版踩过）。
        // 只用服务器下发的（US1 自己的 STUN/TURN）；国内连不上 Google STUN，加了会白等。
        var list: [RTCIceServer] = stun.isEmpty ? [] : [RTCIceServer(urlStrings: stun)]
        if let urls = turnURLs, !urls.isEmpty, let user = turnUsername, let pass = turnCredential {
            list.append(RTCIceServer(urlStrings: urls, username: user, credential: pass))
        }
        return list
    }
}

enum MediaError: Error { case setup, sdp(String) }

final class CallMedia: NSObject, RTCPeerConnectionDelegate {
    private static let factory: RTCPeerConnectionFactory = {
        RTCInitializeSSL()
        configureAudioSession()
        return RTCPeerConnectionFactory(encoderFactory: RTCDefaultVideoEncoderFactory(),
                                        decoderFactory: RTCDefaultVideoDecoderFactory())
    }()

    /// 只在第一次用到时设置一次：音频由 App（CallKit）手动开关。
    static func configureAudioSession() {
        let config = RTCAudioSessionConfiguration.webRTC()
        config.category = AVAudioSession.Category.playAndRecord.rawValue
        config.mode = AVAudioSession.Mode.voiceChat.rawValue
        config.categoryOptions = [.allowBluetoothHFP]
        RTCAudioSessionConfiguration.setWebRTC(config)
        let session = RTCAudioSession.sharedInstance()
        session.useManualAudio = true
        session.isAudioEnabled = false
    }

    /// 通话音频会话当前是否已激活（CallKit didActivate 或 App 自己打开）。
    static private(set) var audioActive = false

    /// CallKit 激活/释放音频会话时调用。
    static func audioSession(activated: Bool, _ session: AVAudioSession) {
        _ = factory
        let rtc = RTCAudioSession.sharedInstance()
        audioActive = activated
        CallDebug.log("audio \(activated ? "activated" : "deactivated") by callkit category=\(session.category.rawValue)")
        if activated {
            rtc.audioSessionDidActivate(session)
            rtc.isAudioEnabled = true
        } else {
            rtc.isAudioEnabled = false
            rtc.audioSessionDidDeactivate(session)
        }
    }

    /// CallKit 接听 / 拨出之前先把类别设成通话：苹果要求在 fulfill 之前就配好，
    /// 否则锁屏被推送唤起的新进程（类别还是默认 SoloAmbient）CallKit 不会 didActivate，整通无声。
    /// 只设类别不 setActive（后台不允许，激活交给 CallKit）。
    static func prepareForCallKit() {
        _ = factory
        let rtc = RTCAudioSession.sharedInstance()
        rtc.lockForConfiguration()
        do {
            try rtc.setCategory(.playAndRecord, mode: .voiceChat, options: [.allowBluetoothHFP])
        } catch { CallDebug.log("audio prepare category failed \(error)") }
        rtc.unlockForConfiguration()
        CallDebug.log("audio prepared category=\(AVAudioSession.sharedInstance().category.rawValue)")
    }

    /// 系统通话界面不可用（例如被地区禁用）时，自己打开音频。
    static func enableAudioWithoutCallKit() {
        _ = factory
        let rtc = RTCAudioSession.sharedInstance()
        rtc.lockForConfiguration()
        do {
            try rtc.setCategory(.playAndRecord, mode: .voiceChat, options: [.allowBluetoothHFP])
            try rtc.setActive(true)
            audioActive = true
        } catch { CallDebug.log("audio self-activate failed \(error)") }
        rtc.unlockForConfiguration()
        rtc.isAudioEnabled = true
    }

    static func disableAudio() {
        RTCAudioSession.sharedInstance().isAudioEnabled = false
        audioActive = false
    }

    private let pc: RTCPeerConnection
    private var sender: RTCRtpSender?
    private var audioTrack: RTCAudioTrack?
    private var gatheringDone: (() -> Void)?
    private var firstCandidateAt: Date?
    /// ICE 连接状态变化（通话界面显示「媒体连接失败」用）
    var onIceState: ((RTCIceConnectionState) -> Void)?

    init(ice: IceSettings) throws {
        let config = RTCConfiguration()
        config.iceServers = ice.servers
        config.sdpSemantics = .unifiedPlan
        config.bundlePolicy = .maxBundle
        config.rtcpMuxPolicy = .require
        config.continualGatheringPolicy = .gatherOnce
        let constraints = RTCMediaConstraints(mandatoryConstraints: nil,
                                              optionalConstraints: ["DtlsSrtpKeyAgreement": "true"])
        guard let pc = Self.factory.peerConnection(with: config, constraints: constraints, delegate: nil) else {
            throw MediaError.setup
        }
        self.pc = pc
        super.init()
        pc.delegate = self
        let source = Self.factory.audioSource(with: RTCMediaConstraints(mandatoryConstraints: nil, optionalConstraints: nil))
        let track = Self.factory.audioTrack(with: source, trackId: "audio0")
        audioTrack = track
        sender = pc.add(track, streamIds: ["simvoice"])
    }

    private var audioOnly: RTCMediaConstraints {
        RTCMediaConstraints(mandatoryConstraints: ["OfferToReceiveAudio": "true", "OfferToReceiveVideo": "false"],
                            optionalConstraints: nil)
    }

    // MARK: SDP

    /// 去电：生成带全部候选地址的 offer（不用 trickle，和网页版一致）。
    func makeOffer() async throws -> String {
        let offer = try await withCheckedThrowingContinuation { (c: CheckedContinuation<RTCSessionDescription, Error>) in
            pc.offer(for: audioOnly) { sdp, error in
                if let sdp { c.resume(returning: sdp) } else { c.resume(throwing: error ?? MediaError.sdp("offer")) }
            }
        }
        try await setLocal(offer)
        return await gatheredSDP()
    }

    /// 去电：对方的 183（早期媒体）或 200 OK。
    func applyAnswer(_ sdp: String, provisional: Bool) async throws {
        if !provisional, pc.signalingState == .stable { return }   // 早期媒体已协商过，200 同一份 SDP
        let type: RTCSdpType = provisional ? .prAnswer : .answer
        try await setRemote(RTCSessionDescription(type: type, sdp: sdp))
    }

    /// 来电或重新协商：收对方 offer，回 answer。
    func answer(offer: String) async throws -> String {
        try await setRemote(RTCSessionDescription(type: .offer, sdp: offer))
        let answer = try await withCheckedThrowingContinuation { (c: CheckedContinuation<RTCSessionDescription, Error>) in
            pc.answer(for: audioOnly) { sdp, error in
                if let sdp { c.resume(returning: sdp) } else { c.resume(throwing: error ?? MediaError.sdp("answer")) }
            }
        }
        try await setLocal(answer)
        let direction = answer.sdp.split(whereSeparator: \.isNewline)
            .first { ["a=sendrecv", "a=recvonly", "a=sendonly", "a=inactive"].contains(String($0)) } ?? "?"
        CallDebug.log("answer sdp direction=\(direction) senders=\(pc.senders.count) track=\(sender?.track != nil)")
        return await gatheredSDP()
    }

    private func setLocal(_ sdp: RTCSessionDescription) async throws {
        try await withCheckedThrowingContinuation { (c: CheckedContinuation<Void, Error>) in
            pc.setLocalDescription(sdp) { error in
                if let error { c.resume(throwing: error) } else { c.resume() }
            }
        }
    }

    private func setRemote(_ sdp: RTCSessionDescription) async throws {
        try await withCheckedThrowingContinuation { (c: CheckedContinuation<Void, Error>) in
            pc.setRemoteDescription(sdp) { error in
                if let error { c.resume(throwing: error) } else { c.resume() }
            }
        }
    }

    /// 等候选地址收集完：完成即返回；拿到第一个候选后最多再等 2 秒；总共最多 6 秒。
    private func gatheredSDP() async -> String {
        if pc.iceGatheringState != .complete {
            await withCheckedContinuation { (c: CheckedContinuation<Void, Never>) in
                let once = GatherOnce(c)
                let finish: @Sendable () -> Void = { once.fire() }
                gatheringDone = finish
                DispatchQueue.global().asyncAfter(deadline: .now() + 6, execute: finish)
                // 第一个候选可能在这里挂上回调之前就到了：那就从现在起再等 2 秒。
                if firstCandidateAt != nil { DispatchQueue.global().asyncAfter(deadline: .now() + 2, execute: finish) }
                if pc.iceGatheringState == .complete { finish() }
            }
            gatheringDone = nil
        }
        return pc.localDescription?.sdp ?? ""
    }

    // MARK: 控制

    /// 本机已发出的语音包数（outbound-rtp packetsSent）。取不到返回 nil。
    func packetsSent() async -> Int? {
        await withCheckedContinuation { (c: CheckedContinuation<Int?, Never>) in
            pc.statistics { report in
                var total: Int?
                for stats in report.statistics.values where stats.type == "outbound-rtp" {
                    if let value = stats.values["packetsSent"] as? NSNumber { total = (total ?? 0) + value.intValue }
                }
                c.resume(returning: total)
            }
        }
    }

    /// 本地音频引擎卡住（连接正常但不录也不放）时重启：只把 WebRTC 的音频单元关掉再打开，
    /// 不碰 ICE / DTLS / SIP，通话不会断。
    static func restartAudio() async {
        let rtc = RTCAudioSession.sharedInstance()
        rtc.isAudioEnabled = false
        try? await Task.sleep(nanoseconds: 300_000_000)
        if !audioActive {
            rtc.lockForConfiguration()
            do {
                try rtc.setCategory(.playAndRecord, mode: .voiceChat, options: [.allowBluetoothHFP])
                try rtc.setActive(true)
                audioActive = true     // 只有真的激活成功才算（以前失败了也标成已激活，日志会误导）
            } catch { CallDebug.log("audio restart activate failed \(error)") }
            rtc.unlockForConfiguration()
        }
        rtc.isAudioEnabled = true
    }

    var muted: Bool {
        get { !(audioTrack?.isEnabled ?? true) }
        set { audioTrack?.isEnabled = !newValue }
    }

    /// RFC 4733 按键（Asterisk 端点 dtmf_mode=rfc4733）。
    func sendDtmf(_ digits: String) {
        _ = sender?.dtmfSender?.insertDtmf(digits, duration: 0.12, interToneGap: 0.07)
    }

    func close() {
        gatheringDone?()
        pc.close()
    }

    // MARK: RTCPeerConnectionDelegate

    func peerConnection(_ peerConnection: RTCPeerConnection, didChange stateChanged: RTCSignalingState) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didAdd stream: RTCMediaStream) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didRemove stream: RTCMediaStream) {}
    func peerConnectionShouldNegotiate(_ peerConnection: RTCPeerConnection) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didChange newState: RTCIceConnectionState) {
        CallDebug.log("ice state \(newState.rawValue) audioActive=\(Self.audioActive) enabled=\(RTCAudioSession.sharedInstance().isAudioEnabled)")
        onIceState?(newState)
    }
    func peerConnection(_ peerConnection: RTCPeerConnection, didChange newState: RTCIceGatheringState) {
        if newState == .complete { gatheringDone?() }
    }
    func peerConnection(_ peerConnection: RTCPeerConnection, didGenerate candidate: RTCIceCandidate) {
        guard firstCandidateAt == nil else { return }
        firstCandidateAt = Date()
        let done = gatheringDone
        DispatchQueue.global().asyncAfter(deadline: .now() + 2) { done?() }
    }
    func peerConnection(_ peerConnection: RTCPeerConnection, didRemove candidates: [RTCIceCandidate]) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didOpen dataChannel: RTCDataChannel) {}
}

/// 续体只能恢复一次：超时、收集完成、第一个候选后 2 秒，谁先到谁恢复。
private final class GatherOnce: @unchecked Sendable {
    private let lock = NSLock()
    private var continuation: CheckedContinuation<Void, Never>?
    init(_ continuation: CheckedContinuation<Void, Never>) { self.continuation = continuation }
    func fire() {
        lock.lock(); let c = continuation; continuation = nil; lock.unlock()
        c?.resume()
    }
}
