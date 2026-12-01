// 线路测速：从这台 Mac 测到各台语音服务器的线路质量。
// 板子走电脑时，它的语音（UDP）和 HTTPS 都经这台 Mac 出去，所以这里测到的就是板子实际走的线路。
//
// 不用 SIP 探测：服务器的 fail2ban 会把没登录的 SIP 请求记成攻击，几次就封掉这台电脑的 IP。
// 这里只用 ping（看丢包和延迟，接近语音的情况）和主控的 HTTPS 请求（短信、心跳走它）。
// 都不经过系统代理，和桥接转发的路径一致。
import Foundation

/// 可选的服务器，来自统一配置（build.sh 生成 speedTestServers）。
struct SpeedServer {
    let name: String
    let host: String
    /// 主控：短信、设置、心跳的 HTTPS 都走它，额外测 HTTPS。
    let isMain: Bool
}

private func text(_ chinese: String, _ english: String) -> String {
    Locale.preferredLanguages.first?.hasPrefix("zh") == true ? chinese : english
}

enum SpeedTest {
    static let pingCount = 20
    static let httpsCount = 5

    /// 测一台服务器，每得到一行结果就回调一次。在后台线程调用，会阻塞几十秒。
    static func run(_ server: SpeedServer, output: (String) -> Void) {
        output("== \(server.name)  \(server.host)")
        let addresses = resolve(server.host)
        if addresses.isEmpty {
            output(text("  域名解析失败：这台电脑查不到这个域名", "  DNS lookup failed on this computer"))
            return
        }
        output(text("  解析到：", "  Resolves to: ") + addresses.joined(separator: ", "))

        var verdicts: [Quality] = []
        if let result = ping(server.host) {
            let loss = result.sent > 0 ? Double(result.sent - result.received) * 100 / Double(result.sent) : 100
            var line = text("  Ping：", "  Ping: ") + String(format: text("发 %d 收 %d，丢包 %.0f%%", "sent %d, received %d, %.0f%% loss"),
                                                               result.sent, result.received, loss)
            if let average = result.average, let maximum = result.maximum {
                line += String(format: text("，平均 %.0f ms，最慢 %.0f ms", ", avg %.0f ms, max %.0f ms"), average, maximum)
            }
            output(line)
            let quality = Quality.forVoice(loss: loss, average: result.average)
            verdicts.append(quality)
            output(text("  语音线路：", "  Voice: ") + quality.label)
        } else {
            output(text("  Ping：无法运行", "  Ping: could not run"))
        }

        if server.isMain {
            let times = https(server.host)
            let done = times.compactMap { $0 }
            var line = String(format: text("  HTTPS：%2$d 次成功 %1$d 次", "  HTTPS: %1$d of %2$d succeeded"), done.count, times.count)
            if !done.isEmpty {
                let average = done.reduce(0, +) / Double(done.count)
                line += String(format: text("，平均 %.1f 秒，最慢 %.1f 秒", ", avg %.1f s, max %.1f s"), average, done.max() ?? 0)
            }
            output(line)
            let quality = Quality.forHTTPS(succeeded: done.count, total: times.count, times: done)
            verdicts.append(quality)
            output(text("  短信和心跳：", "  SMS and heartbeat: ") + quality.label)
        }
        let worst = verdicts.max() ?? .bad
        output(text("  结论：", "  Overall: ") + worst.label)
    }

    enum Quality: Int, Comparable {
        case good, fair, bad
        static func < (a: Quality, b: Quality) -> Bool { a.rawValue < b.rawValue }
        var label: String {
            switch self {
            case .good: return text("好", "Good")
            case .fair: return text("一般（通话可能偶尔断续）", "Fair (calls may break up now and then)")
            case .bad: return text("差（不适合走这条线路）", "Poor (not suitable for this route)")
            }
        }
        /// 语音：丢包是关键，延迟其次。
        static func forVoice(loss: Double, average: Double?) -> Quality {
            guard let average else { return .bad }
            if loss == 0 && average < 200 { return .good }
            if loss <= 5 && average < 350 { return .fair }
            return .bad
        }
        static func forHTTPS(succeeded: Int, total: Int, times: [Double]) -> Quality {
            if succeeded < total { return succeeded == 0 ? .bad : (succeeded >= total - 1 ? .fair : .bad) }
            let average = times.reduce(0, +) / Double(max(times.count, 1))
            if average < 1.5 { return .good }
            return average < 4 ? .fair : .bad
        }
    }

    static func resolve(_ host: String) -> [String] {
        var hints = addrinfo(ai_flags: 0, ai_family: AF_INET, ai_socktype: SOCK_DGRAM, ai_protocol: 0,
                             ai_addrlen: 0, ai_canonname: nil, ai_addr: nil, ai_next: nil)
        var result: UnsafeMutablePointer<addrinfo>?
        guard getaddrinfo(host, nil, &hints, &result) == 0 else { return [] }
        defer { freeaddrinfo(result) }
        var addresses: [String] = []
        var node = result
        while let current = node {
            if let address = current.pointee.ai_addr, current.pointee.ai_family == AF_INET {
                var name = [CChar](repeating: 0, count: Int(NI_MAXHOST))
                if getnameinfo(address, current.pointee.ai_addrlen, &name, socklen_t(name.count), nil, 0, NI_NUMERICHOST) == 0 {
                    let value = String(cString: name)
                    if !addresses.contains(value) { addresses.append(value) }
                }
            }
            node = current.pointee.ai_next
        }
        return addresses
    }

    struct PingResult { let sent: Int; let received: Int; let average: Double?; let maximum: Double? }

    /// 用系统的 ping：不需要管理员权限。-q 只输出汇总。
    static func ping(_ host: String) -> PingResult? {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/sbin/ping")
        process.arguments = ["-q", "-c", String(pingCount), "-i", "0.2", "-W", "1000", "-t", "15", host]
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = Pipe()
        do { try process.run() } catch { return nil }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        return parsePing(String(decoding: data, as: UTF8.self))
    }

    static func parsePing(_ output: String) -> PingResult? {
        guard let counts = output.range(of: #"(\d+) packets transmitted, (\d+) (packets )?received"#, options: .regularExpression) else { return nil }
        let numbers = output[counts].split(whereSeparator: { !$0.isNumber }).compactMap { Int($0) }
        guard numbers.count >= 2 else { return nil }
        var average: Double?, maximum: Double?
        if let stats = output.range(of: #"= [\d.]+/[\d.]+/[\d.]+"#, options: .regularExpression) {
            let values = output[stats].dropFirst(2).split(separator: "/").compactMap { Double($0) }
            if values.count == 3 { average = values[1]; maximum = values[2] }
        }
        return PingResult(sent: numbers[0], received: numbers[1], average: average, maximum: maximum)
    }

    /// 每次都新建连接（含 TLS 握手），和板子每次请求的情况一致。任何 HTTP 状态码都算连通。
    static func https(_ host: String) -> [Double?] {
        guard let url = URL(string: "https://\(host)/") else { return [] }
        var times: [Double?] = []
        for _ in 0..<httpsCount {
            let configuration = URLSessionConfiguration.ephemeral
            configuration.connectionProxyDictionary = [:]   // 不走系统代理
            configuration.timeoutIntervalForRequest = 15
            configuration.timeoutIntervalForResource = 15
            configuration.requestCachePolicy = .reloadIgnoringLocalAndRemoteCacheData
            let session = URLSession(configuration: configuration)
            let done = DispatchSemaphore(value: 0)
            var elapsed: Double?
            let start = Date()
            session.dataTask(with: url) { _, response, _ in
                if response is HTTPURLResponse { elapsed = Date().timeIntervalSince(start) }
                done.signal()
            }.resume()
            done.wait()
            session.invalidateAndCancel()
            times.append(elapsed)
        }
        return times
    }
}
