// 桥接核心：让 USB 连接的板子用这台 Mac 的网络。和 simvoice_bridge.py 是同一套协议。
// 板子把 IP 包经 USB 虚拟串口发到这里，这里用普通 socket 替它连外网，不需要管理员权限。
// 串口帧：A5 5A + 2 字节长度 + IP 包；A5 5C + 2 字节长度 + JSON 控制消息。
import Darwin
import Foundation
import IOKit
import IOKit.serial

/// 没连上板子时的原因，给用户看。
enum SearchProblem: Equatable {
    case noPort              // 没有任何 USB 串口
    case noAnswer            // 有串口，但都不回应协议（不是板子，或脚本太旧）
    case portBusy            // 有串口被别的程序占用（比如 Luatools）
    case downloadMode        // 板子停在下载模式，要重新插拔
    case selectedUnavailable // 手动选的串口不在了或打不开
    case selectedNoAnswer    // 手动选的串口不回应
}

enum BridgeState: Equatable {
    case searching(SearchProblem)
    case connected(port: String)
    case stopped
}

/// 一个 USB 串口。名称和厂商来自系统的 USB 信息。
struct SerialDevice: Equatable {
    let path: String
    let name: String
    let vendorID: Int

    private static let luatVendor = 0x19D1          // 合宙（AirM2M）
    private static let downloadModeVendor = 0x17D1  // 合宙模组的下载模式
    var isKnownBoard: Bool { vendorID == Self.luatVendor }
    var isDownloadMode: Bool { vendorID == Self.downloadModeVendor }
    var shortPath: String { path.replacingOccurrences(of: "/dev/", with: "") }
}

/// 列出所有 USB 串口。蓝牙和系统调试口不是 USB 设备，不会出现在这里。
/// 已知的板子排在最前面；同一块板的多个口从大到小试，合宙的虚拟串口通常是最后一个。
func listSerialDevices() -> [SerialDevice] {
    guard let matching = IOServiceMatching(kIOSerialBSDServiceValue) else { return [] }
    var iterator: io_iterator_t = 0
    guard IOServiceGetMatchingServices(kIOMainPortDefault, matching, &iterator) == KERN_SUCCESS else { return [] }
    defer { IOObjectRelease(iterator) }
    var devices: [SerialDevice] = []
    var service = IOIteratorNext(iterator)
    while service != 0 {
        defer {
            IOObjectRelease(service)
            service = IOIteratorNext(iterator)
        }
        let path = IORegistryEntryCreateCFProperty(service, kIOCalloutDeviceKey as CFString, kCFAllocatorDefault, 0)?
            .takeRetainedValue() as? String
        func parentValue(_ key: String) -> Any? {
            IORegistryEntrySearchCFProperty(service, kIOServicePlane, key as CFString, kCFAllocatorDefault,
                                            IOOptionBits(kIORegistryIterateRecursively | kIORegistryIterateParents))
        }
        guard let path, let vendor = parentValue("idVendor") as? Int else { continue }
        let name = parentValue("USB Product Name") as? String ?? parentValue("kUSBProductString") as? String ?? "USB 串口"
        devices.append(SerialDevice(path: path, name: name, vendorID: vendor))
    }
    return devices.sorted {
        if $0.isKnownBoard != $1.isKnownBoard { return $0.isKnownBoard }
        return $0.path > $1.path
    }
}

private let boardIP: [UInt8] = [10, 77, 0, 2]
private let bridgeIP: [UInt8] = [10, 77, 0, 1]
private let dnsUpstream: [UInt8] = [223, 5, 5, 5]
private let tcpMSS = 1200
private let tcpMaxInflight = 8192       // 板子内存有限，发给它的数据不能太多
private let tcpRetransmit = 1.0
private let tcpMaxRetransmits = 12
private let tcpIdleSeconds = 3900.0     // 比服务器长连接的超时更长
private let udpIdleSeconds = 180.0
private let maxFlows = 64
private let fin: UInt8 = 1, syn: UInt8 = 2, rst: UInt8 = 4, psh: UInt8 = 8, ack: UInt8 = 16

private func now() -> Double { Date().timeIntervalSince1970 }

// MARK: - 报文

private func checksum(_ data: [UInt8]) -> UInt16 {
    var total: UInt32 = 0
    var index = 0
    while index + 1 < data.count {
        total += UInt32(data[index]) << 8 | UInt32(data[index + 1])
        index += 2
    }
    if index < data.count { total += UInt32(data[index]) << 8 }
    while total >> 16 != 0 { total = (total & 0xFFFF) + (total >> 16) }
    return ~UInt16(total)
}

private func be16(_ value: Int) -> [UInt8] { [UInt8((value >> 8) & 255), UInt8(value & 255)] }
private func be32(_ value: UInt32) -> [UInt8] {
    [UInt8(value >> 24), UInt8((value >> 16) & 255), UInt8((value >> 8) & 255), UInt8(value & 255)]
}
private func read16(_ data: ArraySlice<UInt8>, _ at: Int) -> Int {
    let base = data.startIndex + at
    return Int(data[base]) << 8 | Int(data[base + 1])
}
private func read32(_ data: ArraySlice<UInt8>, _ at: Int) -> UInt32 {
    let base = data.startIndex + at
    return UInt32(data[base]) << 24 | UInt32(data[base + 1]) << 16 | UInt32(data[base + 2]) << 8 | UInt32(data[base + 3])
}

private func ipPacket(src: [UInt8], dst: [UInt8], proto: UInt8, payload: [UInt8]) -> [UInt8] {
    var header: [UInt8] = [0x45, 0] + be16(20 + payload.count) + [0, 0, 0x40, 0, 64, proto, 0, 0] + src + dst
    let value = checksum(header)
    header[10] = UInt8(value >> 8)
    header[11] = UInt8(value & 255)
    return header + payload
}

private func transportChecksum(src: [UInt8], dst: [UInt8], proto: UInt8, segment: [UInt8]) -> UInt16 {
    checksum(src + dst + [0, proto] + be16(segment.count) + segment)
}

private func udpPacket(src: [UInt8], sport: Int, dst: [UInt8], dport: Int, data: [UInt8]) -> [UInt8] {
    var segment = be16(sport) + be16(dport) + be16(8 + data.count) + [0, 0] + data
    var value = transportChecksum(src: src, dst: dst, proto: 17, segment: segment)
    if value == 0 { value = 0xFFFF }
    segment[6] = UInt8(value >> 8)
    segment[7] = UInt8(value & 255)
    return ipPacket(src: src, dst: dst, proto: 17, payload: segment)
}

private func tcpPacket(src: [UInt8], sport: Int, dst: [UInt8], dport: Int, seq: UInt32, ackNumber: UInt32,
                       flags: UInt8, data: [UInt8] = [], options: [UInt8] = []) -> [UInt8] {
    let offset = UInt8((20 + options.count) / 4) << 4
    var segment = be16(sport) + be16(dport) + be32(seq) + be32(ackNumber) + [offset, flags] + be16(16384) + [0, 0, 0, 0]
    segment += options
    segment += data
    let value = transportChecksum(src: src, dst: dst, proto: 6, segment: segment)
    segment[16] = UInt8(value >> 8)
    segment[17] = UInt8(value & 255)
    return ipPacket(src: src, dst: dst, proto: 6, payload: segment)
}

/// 板子只需要访问公网，不让它碰这台电脑所在的局域网。
func isPublicAddress(_ ip: [UInt8]) -> Bool {
    let (a, b, c) = (ip[0], ip[1], ip[2])
    if a == 0 || a == 10 || a == 127 || a >= 224 { return false }
    if a == 100 && (64...127).contains(b) { return false }
    if a == 169 && b == 254 { return false }
    if a == 172 && (16...31).contains(b) { return false }
    if a == 192 && b == 168 { return false }
    if a == 192 && b == 0 && (c == 0 || c == 2) { return false }
    if a == 198 && (b == 18 || b == 19) { return false }
    if a == 198 && b == 51 && c == 100 { return false }
    if a == 203 && b == 0 && c == 113 { return false }
    return true
}

private func socketAddress(_ ip: [UInt8], _ port: Int) -> sockaddr_in {
    var address = sockaddr_in()
    address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
    address.sin_family = sa_family_t(AF_INET)
    address.sin_port = in_port_t(port).bigEndian
    address.sin_addr.s_addr = UInt32(ip[0]) | UInt32(ip[1]) << 8 | UInt32(ip[2]) << 16 | UInt32(ip[3]) << 24
    return address
}

private func setNonBlocking(_ fd: Int32) {
    _ = fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK)
    var on: Int32 = 1
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, socklen_t(MemoryLayout<Int32>.size))
}

// MARK: - 连接

private protocol Flow: AnyObject {
    var fd: Int32 { get }
    var pollEvents: Int16 { get }
    func onSocket(_ events: Int16)
    func tick(_ time: Double)
}

/// 替板子维持一条 TCP 连接。板子一侧是 lwIP，这里只实现转发需要的最小状态机。
private final class TcpFlow: Flow {
    let fd: Int32
    private unowned let engine: BridgeEngine
    private let key: String
    private let sport: Int, dport: Int
    private let dst: [UInt8]
    private var rcvNxt: UInt32
    private let iss = UInt32.random(in: 0...UInt32.max)
    private var sndUna: UInt32
    private var sndNxt: UInt32
    private var peerWindow: Int
    private var unacked: [UInt8] = []
    private var toRemote: [UInt8] = []
    private var connected = false
    private var established = false
    private var finSeq: UInt32?
    private var remoteEOF = false
    private var boardFIN = false
    private var lastSend = 0.0
    private var retransmits = 0
    private var lastActivity = now()
    private(set) var closed = false

    private var sendWindow: Int { min(peerWindow, tcpMaxInflight) }
    private var mssOption: [UInt8] { [2, 4] + be16(tcpMSS) }

    init?(engine: BridgeEngine, key: String, sport: Int, dst: [UInt8], dport: Int, seq: UInt32, window: Int) {
        let socketFD = socket(AF_INET, SOCK_STREAM, 0)
        guard socketFD >= 0 else { return nil }
        fd = socketFD
        self.engine = engine
        self.key = key
        self.sport = sport
        self.dst = dst
        self.dport = dport
        rcvNxt = seq &+ 1
        sndUna = iss
        sndNxt = iss
        peerWindow = window
        setNonBlocking(fd)
        var on: Int32 = 1
        setsockopt(fd, Int32(IPPROTO_TCP), TCP_NODELAY, &on, socklen_t(MemoryLayout<Int32>.size))
        var address = socketAddress(dst, dport)
        _ = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                connect(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
    }

    var pollEvents: Int16 {
        var events: Int16 = 0
        if !connected || !toRemote.isEmpty { events |= Int16(POLLOUT) }
        if connected && !remoteEOF && unacked.count < sendWindow { events |= Int16(POLLIN) }
        return events
    }

    private func emit(seq: UInt32, flags: UInt8, data: [UInt8] = [], options: [UInt8] = []) {
        engine.sendPacket(tcpPacket(src: dst, sport: dport, dst: boardIP, dport: sport, seq: seq, ackNumber: rcvNxt,
                                    flags: flags, data: data, options: options))
    }

    func onSocket(_ events: Int16) {
        lastActivity = now()
        if !connected {
            var error: Int32 = 0
            var length = socklen_t(MemoryLayout<Int32>.size)
            getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length)
            if error != 0 || events & Int16(POLLNVAL | POLLHUP | POLLERR) != 0 && events & Int16(POLLOUT) == 0 {
                reset()
                return
            }
            guard events & Int16(POLLOUT) != 0 else { return }
            connected = true
            sndNxt = iss &+ 1
            emit(seq: iss, flags: syn | ack, options: mssOption)
            lastSend = now()
        }
        if events & Int16(POLLOUT) != 0 { flushToRemote() }
        if closed { return }
        if events & Int16(POLLIN | POLLHUP) != 0 && !remoteEOF { readRemote() }
    }

    private func flushToRemote() {
        guard !toRemote.isEmpty else { return }
        let sent = toRemote.withUnsafeBytes { write(fd, $0.baseAddress, $0.count) }
        if sent > 0 {
            toRemote.removeFirst(sent)
        } else if sent < 0 && errno != EAGAIN && errno != EWOULDBLOCK {
            reset()
            return
        }
        if toRemote.isEmpty && boardFIN { shutdown(fd, SHUT_WR) }
    }

    private func readRemote() {
        let room = sendWindow - unacked.count
        guard room > 0 else { return }
        var buffer = [UInt8](repeating: 0, count: min(room, tcpMSS * 4))
        let count = read(fd, &buffer, buffer.count)
        if count == 0 {
            remoteEOF = true
            if unacked.isEmpty { sendFIN() }
            return
        }
        if count < 0 {
            if errno != EAGAIN && errno != EWOULDBLOCK { reset() }
            return
        }
        var start = 0
        while start < count {
            let end = min(start + tcpMSS, count)
            let piece = Array(buffer[start..<end])
            emit(seq: sndNxt, flags: ack | psh, data: piece)
            sndNxt &+= UInt32(piece.count)
            start = end
        }
        unacked += buffer[0..<count]
        lastSend = now()
        retransmits = 0
    }

    private func sendFIN() {
        guard finSeq == nil else { return }
        finSeq = sndNxt
        emit(seq: sndNxt, flags: fin | ack)
        sndNxt &+= 1
        lastSend = now()
    }

    func onPacket(seq: UInt32, ackNumber: UInt32, flags: UInt8, window: Int, data: ArraySlice<UInt8>) {
        lastActivity = now()
        peerWindow = window
        if flags & rst != 0 {
            close()
            return
        }
        if flags & syn != 0 {
            // 板子重发 SYN：连接已建立就再回一次，否则等连接结果。
            if connected && !established { emit(seq: iss, flags: syn | ack, options: mssOption) }
            return
        }
        if flags & ack != 0 {
            established = true
            let acked = ackNumber &- sndUna
            if acked > 0 && acked <= sndNxt &- sndUna {
                retransmits = 0
                lastSend = now()
                var dataAcked = Int(acked)
                if sndUna == iss { dataAcked -= 1 }  // 第一个 ACK 确认的是 SYN，不占数据字节
                sndUna = ackNumber
                unacked.removeFirst(min(max(dataAcked, 0), unacked.count))
            }
        }
        if !data.isEmpty {
            if seq == rcvNxt {
                toRemote += data
                rcvNxt &+= UInt32(data.count)
            }
            emit(seq: sndNxt, flags: ack)  // 乱序或重发也回 ACK，让对方知道进度
        }
        if flags & fin != 0 && seq &+ UInt32(data.count) == rcvNxt {
            rcvNxt &+= 1
            boardFIN = true
            emit(seq: sndNxt, flags: ack)
            if toRemote.isEmpty { shutdown(fd, SHUT_WR) }
        }
        if remoteEOF && unacked.isEmpty { sendFIN() }
        if finSeq != nil && boardFIN && sndUna == sndNxt {
            close()
            return
        }
        if connected { flushToRemote() }
    }

    func tick(_ time: Double) {
        if time - lastActivity > tcpIdleSeconds {
            reset()
            return
        }
        guard connected, sndNxt != sndUna, time - lastSend >= tcpRetransmit else { return }
        retransmits += 1
        if retransmits > tcpMaxRetransmits {
            reset()
            return
        }
        lastSend = time
        if sndUna == iss {
            emit(seq: iss, flags: syn | ack, options: mssOption)
        } else if !unacked.isEmpty {
            emit(seq: sndUna, flags: ack | psh, data: Array(unacked.prefix(tcpMSS)))
        } else if let finSeq {
            emit(seq: finSeq, flags: fin | ack)
        }
    }

    private func reset() {
        emit(seq: sndNxt, flags: rst | ack)
        close()
    }

    func close() {
        guard !closed else { return }
        closed = true
        Darwin.close(fd)
        engine.removeFlow(tcp: key)
    }
}

private final class UdpFlow: Flow {
    let fd: Int32
    private unowned let engine: BridgeEngine
    private let key: String
    private let sport: Int, dport: Int
    private let replyFrom: [UInt8]
    private var upstream: sockaddr_in
    private var lastActivity = now()
    let pollEvents = Int16(POLLIN)

    init?(engine: BridgeEngine, key: String, sport: Int, replyFrom: [UInt8], dport: Int, upstream: sockaddr_in) {
        let socketFD = socket(AF_INET, SOCK_DGRAM, 0)
        guard socketFD >= 0 else { return nil }
        fd = socketFD
        self.engine = engine
        self.key = key
        self.sport = sport
        self.replyFrom = replyFrom
        self.dport = dport
        self.upstream = upstream
        setNonBlocking(fd)
    }

    func send(_ data: ArraySlice<UInt8>) {
        lastActivity = now()
        let bytes = Array(data)
        _ = withUnsafePointer(to: &upstream) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                sendto(fd, bytes, bytes.count, 0, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
    }

    func onSocket(_ events: Int16) {
        lastActivity = now()
        var buffer = [UInt8](repeating: 0, count: 4096)
        let count = recv(fd, &buffer, buffer.count, 0)
        guard count > 0 else { return }
        // 回包的源地址用板子发出时的目的地址（DNS 时是 10.77.0.1）。
        engine.sendPacket(udpPacket(src: replyFrom, sport: dport, dst: boardIP, dport: sport, data: Array(buffer[0..<count])))
    }

    func tick(_ time: Double) {
        if time - lastActivity > udpIdleSeconds { close() }
    }

    func close() {
        Darwin.close(fd)
        engine.removeFlow(udp: key)
    }
}

// MARK: - 串口

private final class SerialPort {
    let fd: Int32

    init?(path: String) {
        let descriptor = open(path, O_RDWR | O_NOCTTY | O_NONBLOCK)
        guard descriptor >= 0 else { return nil }
        var attributes = termios()
        guard tcgetattr(descriptor, &attributes) == 0 else {
            close(descriptor)
            return nil
        }
        cfmakeraw(&attributes)
        cfsetspeed(&attributes, speed_t(B115200))
        guard tcsetattr(descriptor, TCSANOW, &attributes) == 0 else {
            close(descriptor)
            return nil
        }
        fd = descriptor
    }

    /// 没数据时返回空数组；串口断开时返回 nil。
    func readAvailable() -> [UInt8]? {
        var buffer = [UInt8](repeating: 0, count: 65536)
        let count = read(fd, &buffer, buffer.count)
        if count > 0 { return Array(buffer[0..<count]) }
        if count == 0 { return nil }
        return errno == EAGAIN || errno == EWOULDBLOCK ? [] : nil
    }

    func writeAll(_ data: [UInt8]) -> Bool {
        var sent = 0
        let deadline = now() + 2
        while sent < data.count {
            let count = data[sent...].withUnsafeBytes { write(fd, $0.baseAddress, $0.count) }
            if count > 0 {
                sent += count
            } else if errno == EAGAIN || errno == EWOULDBLOCK {
                if now() > deadline { return false }
                var entry = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
                poll(&entry, 1, 20)
            } else {
                return false
            }
        }
        return true
    }

    deinit { close(fd) }
}

private struct FrameParser {
    private var buffer: [UInt8] = []

    mutating func feed(_ data: [UInt8]) -> [(UInt8, ArraySlice<UInt8>)] {
        buffer += data
        var frames: [(UInt8, ArraySlice<UInt8>)] = []
        var position = 0
        while buffer.count - position >= 4 {
            if buffer[position] != 0xA5 || (buffer[position + 1] != 0x5A && buffer[position + 1] != 0x5C) {
                position += 1
                continue
            }
            let length = Int(buffer[position + 2]) << 8 | Int(buffer[position + 3])
            if buffer.count - position < 4 + length { break }
            let payload = Array(buffer[(position + 4)..<(position + 4 + length)])
            frames.append((buffer[position + 1], payload[...]))
            position += 4 + length
        }
        buffer.removeFirst(position)
        return frames
    }
}

private func encodeFrame(_ kind: UInt8, _ payload: [UInt8]) -> [UInt8] {
    [0xA5, kind] + be16(payload.count) + payload
}

// MARK: - 引擎

final class BridgeEngine {
    var onStateChange: ((BridgeState) -> Void)?
    private(set) var bytesForwarded: UInt64 = 0
    private var selectedPort: String?
    private let allowPrivate: Bool
    private var dnsAddress: [UInt8]
    private var thread: Thread?
    private let stopLock = NSLock()
    private var stopRequested = false
    private let finished = DispatchSemaphore(value: 0)
    private var tcpFlows: [String: TcpFlow] = [:]
    private var udpFlows: [String: UdpFlow] = [:]
    private var port: SerialPort?
    private var lastState: BridgeState?

    private static let helloPayload = Array(#"{"t":"hello","os":"macos","v":"1.2.1","dbg":1}"#.utf8)
    private static let helloRecordingPayload = Array(#"{"t":"hello","os":"macos","v":"1.2.1","dbg":1,"log":1}"#.utf8)
    private static let byePayload = Array(#"{"t":"bye"}"#.utf8)

    init(fixedPort: String? = nil, allowPrivate: Bool = false, dnsUpstreamOverride: [UInt8]? = nil) {
        selectedPort = fixedPort
        self.allowPrivate = allowPrivate
        dnsAddress = dnsUpstreamOverride ?? dnsUpstream
    }

    /// 板子发来的短信或通话记录（后台线程调用）。
    var onLog: (([String: Any]) -> Void)?
    /// 电脑线路太差，板子暂时走 4G（后台线程调用）。
    var onFallbackChange: ((Bool) -> Void)?
    /// 板子的脚本日志（后台线程调用）。
    var onDebugLine: ((String) -> Void)?
    private var recording = false
    private var boardFallback = false

    var recordEnabled: Bool {
        get { stopLock.lock(); defer { stopLock.unlock() }; return recording }
        set { stopLock.lock(); recording = newValue; stopLock.unlock() }
    }

    private var currentHello: [UInt8] { recordEnabled ? Self.helloRecordingPayload : Self.helloPayload }

    private func setFallback(_ value: Bool) {
        guard value != boardFallback else { return }
        boardFallback = value
        onFallbackChange?(value)
    }

    private func handleControl(_ payload: ArraySlice<UInt8>) {
        guard let object = try? JSONSerialization.jsonObject(with: Data(payload)),
              let message = object as? [String: Any], let kind = message["t"] as? String else { return }
        if kind == "ready" {
            setFallback(message["fallback"] as? Bool == true)
        } else if kind == "dbg" {
            if let line = message["m"] as? String { onDebugLine?(line) }
        } else if kind == "log", recordEnabled {
            onLog?(message)
        }
    }

    private var shouldStop: Bool {
        stopLock.lock()
        defer { stopLock.unlock() }
        return stopRequested
    }

    private var requestedPort: String? {
        stopLock.lock()
        defer { stopLock.unlock() }
        return selectedPort
    }

    /// 手动选串口；nil 表示自动识别。正在连着别的口时会先断开。
    func selectPort(_ path: String?) {
        stopLock.lock()
        selectedPort = path
        stopLock.unlock()
    }

    func start() {
        let worker = Thread { [weak self] in self?.runLoop() }
        worker.name = "simvoice-bridge"
        thread = worker
        worker.start()
    }

    /// 通知板子切回 4G 后停止。最多等 2 秒。
    func stop() {
        stopLock.lock()
        let alreadyStopping = stopRequested
        stopRequested = true
        stopLock.unlock()
        guard !alreadyStopping, thread != nil else { return }
        _ = finished.wait(timeout: .now() + 2)
    }

    private func report(_ state: BridgeState) {
        guard state != lastState else { return }
        lastState = state
        onStateChange?(state)
    }

    private func runLoop() {
        while !shouldStop {
            let (found, problem) = findBoard()
            if let (serial, path) = found {
                port = serial
                report(.connected(port: path))
                runSession(serial, path: path)
                closeAllFlows()
                setFallback(false)
                port = nil
                continue
            }
            report(.searching(problem))
            var waited = 0
            while waited < 30 && !shouldStop {
                usleep(100_000)
                waited += 1
            }
        }
        report(.stopped)
        finished.signal()
    }

    /// 逐个串口问一遍，只有运行了桥接模块的板子才会回答。所以不靠端口名猜，换板子也能认出来。
    private func findBoard() -> ((SerialPort, String)?, SearchProblem) {
        let selected = requestedPort
        let devices = selected == nil ? listSerialDevices() : []
        let paths = selected.map { [$0] } ?? devices.map(\.path)
        var problem: SearchProblem
        if selected != nil {
            problem = .selectedNoAnswer
        } else if devices.isEmpty {
            problem = .noPort
        } else if devices.allSatisfy(\.isDownloadMode) {
            return (nil, .downloadMode)  // 下载模式下不要往口里写东西
        } else {
            problem = .noAnswer
        }
        for path in paths where !shouldStop {
            if devices.first(where: { $0.path == path })?.isDownloadMode == true { continue }
            guard let serial = SerialPort(path: path) else {
                if selected != nil {
                    problem = .selectedUnavailable
                } else if errno == EBUSY {
                    problem = .portBusy
                }
                continue
            }
            guard serial.writeAll(encodeFrame(0x5C, currentHello)) else { continue }
            var parser = FrameParser()
            let deadline = now() + 1.5
            while now() < deadline {
                var entry = pollfd(fd: serial.fd, events: Int16(POLLIN), revents: 0)
                poll(&entry, 1, 100)
                guard let data = serial.readAvailable() else { break }
                var ready = false
                for (kind, payload) in parser.feed(data) where kind == 0x5C {
                    let content = String(decoding: payload, as: UTF8.self)
                    // 板子会在回应之前补发开机日志，不能丢。
                    if content.contains("\"t\":\"dbg\"") {
                        handleControl(payload[...])
                    } else if content.contains("\"ready\"") {
                        ready = true
                    }
                }
                if ready { return ((serial, path), problem) }
            }
        }
        return (nil, problem)
    }

    private func runSession(_ serial: SerialPort, path: String) {
        var parser = FrameParser()
        var lastHello = 0.0
        var lastTick = 0.0
        while true {
            let switching = requestedPort.map { $0 != path } ?? false
            if shouldStop || switching {
                // 退出时主动告诉板子切回 4G；老脚本不认识也没关系，它 7 秒收不到问候也会切回。
                _ = serial.writeAll(encodeFrame(0x5C, Self.byePayload))
                tcdrain(serial.fd)   // 等消息真正发出去；马上关串口的话缓冲区里的内容会丢
                usleep(200_000)
                return
            }
            let time = now()
            if time - lastHello >= 2 {
                if !serial.writeAll(encodeFrame(0x5C, currentHello)) { return }
                lastHello = time
            }
            let flows: [Flow] = Array(tcpFlows.values) + Array(udpFlows.values)
            var entries = [pollfd(fd: serial.fd, events: Int16(POLLIN), revents: 0)]
            entries += flows.map { pollfd(fd: $0.fd, events: $0.pollEvents, revents: 0) }
            poll(&entries, nfds_t(entries.count), 50)
            if entries[0].revents != 0 {
                guard let data = serial.readAvailable() else { return }
                for (kind, payload) in parser.feed(data) {
                    if kind == 0x5A {
                        handlePacket(payload)
                    } else if kind == 0x5C {
                        handleControl(payload[...])
                    }
                }
            }
            for (index, flow) in flows.enumerated() where entries[index + 1].revents != 0 {
                // 上面处理串口时，这条连接可能已经关掉了，不能再碰它的 fd
                if let tcp = flow as? TcpFlow, tcp.closed { continue }
                if flow is UdpFlow, !udpFlows.values.contains(where: { $0 === flow }) { continue }
                flow.onSocket(entries[index + 1].revents)
            }
            if time - lastTick >= 0.25 {
                lastTick = time
                for flow in Array(tcpFlows.values) as [Flow] + Array(udpFlows.values) as [Flow] { flow.tick(time) }
            }
        }
    }

    private func closeAllFlows() {
        for flow in Array(tcpFlows.values) { flow.close() }
        for flow in Array(udpFlows.values) { flow.close() }
    }

    fileprivate func sendPacket(_ packet: [UInt8]) {
        bytesForwarded &+= UInt64(packet.count)
        _ = port?.writeAll(encodeFrame(0x5A, packet))
    }

    fileprivate func removeFlow(tcp key: String) { tcpFlows[key] = nil }
    fileprivate func removeFlow(udp key: String) { udpFlows[key] = nil }

    private func allowed(_ ip: [UInt8]) -> Bool { allowPrivate || isPublicAddress(ip) }

    private func handlePacket(_ packet: ArraySlice<UInt8>) {
        guard packet.count >= 20, packet.first! >> 4 == 4 else { return }
        bytesForwarded &+= UInt64(packet.count)
        let base = packet.startIndex
        let headerLength = Int(packet[base] & 15) * 4
        let total = min(read16(packet, 2), packet.count)
        guard total > headerLength else { return }
        let dst = Array(packet[(base + 16)..<(base + 20)])
        let payload = packet[(base + headerLength)..<(base + total)]
        switch packet[base + 9] {
        case 17 where payload.count >= 8: handleUDP(dst: dst, payload)
        case 6 where payload.count >= 20: handleTCP(dst: dst, payload)
        default: break
        }
    }

    private func handleUDP(dst: [UInt8], _ payload: ArraySlice<UInt8>) {
        let sport = read16(payload, 0), dport = read16(payload, 2)
        let upstream: sockaddr_in
        if dst == bridgeIP {
            guard dport == 53 else { return }
            upstream = socketAddress(dnsAddress, dnsPortOverride ?? 53)
        } else {
            guard allowed(dst) else { return }
            upstream = socketAddress(dst, dport)
        }
        let key = "\(sport)|\(dst)|\(dport)"
        var flow = udpFlows[key]
        if flow == nil {
            guard udpFlows.count < maxFlows else { return }
            flow = UdpFlow(engine: self, key: key, sport: sport, replyFrom: dst, dport: dport, upstream: upstream)
            udpFlows[key] = flow
        }
        flow?.send(payload.dropFirst(8))
    }

    /// 只给测试用：把 DNS 转到本机的测试端口。
    var dnsPortOverride: Int?

    private func handleTCP(dst: [UInt8], _ payload: ArraySlice<UInt8>) {
        let sport = read16(payload, 0), dport = read16(payload, 2)
        let seq = read32(payload, 4), ackNumber = read32(payload, 8)
        let base = payload.startIndex
        let offset = Int(payload[base + 12] >> 4) * 4
        let flags = payload[base + 13]
        let window = read16(payload, 14)
        guard payload.count >= offset else { return }
        let data = payload.dropFirst(offset)
        let key = "\(sport)|\(dst)|\(dport)"
        if let flow = tcpFlows[key] {
            flow.onPacket(seq: seq, ackNumber: ackNumber, flags: flags, window: window, data: data)
        } else if flags & syn != 0 && flags & ack == 0 {
            guard allowed(dst), tcpFlows.count < maxFlows,
                  let flow = TcpFlow(engine: self, key: key, sport: sport, dst: dst, dport: dport, seq: seq, window: window)
            else {
                sendPacket(tcpPacket(src: dst, sport: dport, dst: boardIP, dport: sport, seq: 0,
                                     ackNumber: seq &+ 1, flags: rst | ack))
                return
            }
            tcpFlows[key] = flow
        } else if flags & rst == 0 {
            // 不认识的连接（比如桥接程序重启过）：告诉板子断开，它会重连。
            sendPacket(tcpPacket(src: dst, sport: dport, dst: boardIP, dport: sport, seq: ackNumber,
                                 ackNumber: seq &+ UInt32(data.count), flags: rst | ack))
        }
    }
}

/// 桥接时的短信和通话记录，只保存在这台电脑，不上传。用 CSV 是为了能直接用 Excel 或 Numbers 打开。
enum Records {
    private static let gate = NSLock()
    static var folder: URL = {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        return base.appendingPathComponent("SimVoice Bridge", isDirectory: true)
    }()
    static var smsFile: URL { folder.appendingPathComponent("sms.csv") }
    static var callsFile: URL { folder.appendingPathComponent("calls.csv") }
    static let displayLimit = 1000

    private static let formatter: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyy-MM-dd HH:mm:ss"
        return formatter
    }()

    /// 短信内容是别人能控制的。开头是公式符号时加单引号，防止用表格软件打开时被当成公式执行。
    static func safe(_ value: String) -> String {
        guard let first = value.first, "=+-@\t\r".contains(first) else { return value }
        if first == "+", value.dropFirst().allSatisfy(\.isNumber) { return value }
        return "'" + value
    }

    static func unsafe(_ value: String) -> String {
        let characters = Array(value)
        if characters.count > 1, characters[0] == "'", "=+-@\t\r".contains(characters[1]) { return String(value.dropFirst()) }
        return value
    }

    private static func field(_ raw: String) -> String {
        let value = safe(raw)
        guard value.contains(where: { $0 == "," || $0 == "\"" || $0.isNewline }) else { return value }
        return "\"" + value.replacingOccurrences(of: "\"", with: "\"\"") + "\""
    }

    private static func append(_ url: URL, header: String, _ fields: [String]) {
        gate.lock()
        defer { gate.unlock() }
        let manager = FileManager.default
        try? manager.createDirectory(at: folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        if !manager.fileExists(atPath: url.path) {
            let bom: [UInt8] = [0xEF, 0xBB, 0xBF]
            manager.createFile(atPath: url.path, contents: Data(bom) + Data((header + "\r\n").utf8), attributes: [.posixPermissions: 0o600])
        }
        guard let handle = try? FileHandle(forWritingTo: url) else { return }
        defer { try? handle.close() }
        _ = try? handle.seekToEnd()
        try? handle.write(contentsOf: Data((fields.map(field).joined(separator: ",") + "\r\n").utf8))
    }

    private static func text(_ value: Any?) -> String {
        if let string = value as? String { return string }
        if let number = value as? NSNumber { return number.stringValue }
        return ""
    }

    static func add(_ item: [String: Any]) {
        let kind = item["k"] as? String
        let direction = item["dir"] as? String
        func number(_ name: String) -> Int { max((item[name] as? NSNumber)?.intValue ?? 0, 0) }
        if kind == "sms" {
            let failed = direction == "out" && item["ok"] as? Bool == false
            let label = direction == "in" ? "收到" : failed ? "发出（未确认）" : "发出"
            append(smsFile, header: "时间,方向,号码,内容", [formatter.string(from: Date()), label, text(item["num"]), text(item["body"])])
        } else if kind == "call" {
            let started = Date().addingTimeInterval(-Double(number("age")))
            append(callsFile, header: "时间,方向,号码,时长（秒）,状态",
                   [formatter.string(from: started), direction == "in" ? "呼入" : "呼出", text(item["num"]), String(number("dur")),
                    item["ans"] as? Bool == true ? "已接通" : "未接通"])
        }
    }

    /// 读取时跳过表头，最新的在最前面。
    static func read(_ url: URL) -> [[String]] {
        gate.lock()
        let data = try? Data(contentsOf: url)
        gate.unlock()
        guard let data, var content = String(data: data, encoding: .utf8) else { return [] }
        if content.hasPrefix("\u{FEFF}") { content.removeFirst() }
        var rows: [[String]] = []
        var row: [String] = []
        var current = ""
        var quoted = false
        let characters = Array(content.unicodeScalars)
        var index = 0
        while index < characters.count {
            let c = characters[index]
            if quoted {
                if c != "\"" {
                    current.unicodeScalars.append(c)
                } else if index + 1 < characters.count, characters[index + 1] == "\"" {
                    current.append("\"")
                    index += 1
                } else {
                    quoted = false
                }
            } else if c == "\"" {
                quoted = true
            } else if c == "," {
                row.append(unsafe(current))
                current = ""
            } else if c == "\n" {
                row.append(unsafe(current))
                current = ""
                rows.append(row)
                row = []
            } else if c != "\r" {
                current.unicodeScalars.append(c)
            }
            index += 1
        }
        if !rows.isEmpty { rows.removeFirst() }
        return Array(rows.reversed().prefix(displayLimit))
    }

    static func clear() {
        gate.lock()
        defer { gate.unlock() }
        try? FileManager.default.removeItem(at: smsFile)
        try? FileManager.default.removeItem(at: callsFile)
    }
}
