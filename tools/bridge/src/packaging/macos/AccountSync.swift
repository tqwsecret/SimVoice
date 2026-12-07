// 登录后同步升级脚本和烧录包。不登录只能桥接、看板子日志、给板子配 Wi‑Fi（和 Windows 版同一规则）。
// 接口和 Windows 版、Python 版（simvoice_sync.py）相同：/v1/auth/login → token；
// /v1/downloads/manifest（每行「sha256  相对路径」）+ /v1/downloads/files/<路径>（支持 Range 断点续传）。
// 登录信息（会话 token，不是密码）和 Python 版共用 ~/.config/simvoice/bridge_login.json，权限 600。
import CryptoKit
import Foundation

struct AccountLogin: Codable {
    var server: String
    var email: String
    var token: String
}

enum AccountSync {
    static let loginFile = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent(".config/simvoice/bridge_login.json")
    static let destination = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("SimVoice-下载", isDirectory: true)

    static func current() -> AccountLogin? {
        guard let data = try? Data(contentsOf: loginFile),
              let login = try? JSONDecoder().decode(AccountLogin.self, from: data),
              !login.token.isEmpty else { return nil }
        return login
    }

    static func logout() { try? FileManager.default.removeItem(at: loginFile) }

    static func normalize(_ server: String) -> String {
        var value = server.trimmingCharacters(in: .whitespacesAndNewlines)
        while value.hasSuffix("/") { value.removeLast() }
        if let range = value.range(of: "://") { value = String(value[range.upperBound...]) }
        return "https://" + value
    }

    private static func request(_ url: URL, token: String? = nil, body: Data? = nil, range: Int64 = 0) -> URLRequest {
        var req = URLRequest(url: url, timeoutInterval: 60)
        if let body { req.httpMethod = "POST"; req.httpBody = body; req.setValue("application/json", forHTTPHeaderField: "Content-Type") }
        if let token { req.setValue("Bearer " + token, forHTTPHeaderField: "Authorization") }
        if range > 0 { req.setValue("bytes=\(range)-", forHTTPHeaderField: "Range") }
        return req
    }

    static func login(server: String, email: String, password: String) async throws -> AccountLogin {
        let base = normalize(server)
        guard let url = URL(string: base + "/v1/auth/login") else { throw message("服务器地址不对", "Invalid server address") }
        let body = try JSONSerialization.data(withJSONObject: ["email": email, "password": password])
        let (data, response) = try await URLSession.shared.data(for: request(url, body: body))
        let reply = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
        guard (response as? HTTPURLResponse)?.statusCode == 200, let token = reply["token"] as? String else {
            throw message("登录失败：" + ((reply["error"] as? String) ?? "\((response as? HTTPURLResponse)?.statusCode ?? 0)"),
                          "Sign-in failed: " + ((reply["error"] as? String) ?? "\((response as? HTTPURLResponse)?.statusCode ?? 0)"))
        }
        let login = AccountLogin(server: base, email: (reply["email"] as? String) ?? email, token: token)
        try FileManager.default.createDirectory(at: loginFile.deletingLastPathComponent(), withIntermediateDirectories: true)
        try JSONEncoder().encode(login).write(to: loginFile, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: loginFile.path)
        return login
    }

    /// 清单解析：跳过说明行和想跳出目标目录的路径。
    static func parseManifest(_ text: String) -> [(sha: String, path: String)] {
        text.split(separator: "\n").compactMap { line in
            guard !line.hasPrefix("#"), let gap = line.range(of: "  ") else { return nil }
            let sha = String(line[..<gap.lowerBound]).lowercased()
            let path = String(line[gap.upperBound...]).trimmingCharacters(in: .whitespaces)
            guard sha.count == 64, !path.isEmpty, !path.hasPrefix("/"),
                  !path.split(separator: "/").contains("..") else { return nil }
            return (sha, path)
        }
    }

    static func sha256(_ url: URL) -> String? {
        guard let handle = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? handle.close() }
        var hasher = SHA256()
        while let chunk = try? handle.read(upToCount: 1 << 20), !chunk.isEmpty { hasher.update(data: chunk) }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }

    /// 同步：只下载本地没有或内容不同的文件。返回（总数，更新数）。
    static func sync(progress: @escaping (String) -> Void) async throws -> (Int, Int) {
        guard let login = current() else { throw message("还没登录", "Not signed in") }
        guard let manifestURL = URL(string: login.server + "/v1/downloads/manifest") else { throw message("服务器地址不对", "Invalid server address") }
        let (data, response) = try await URLSession.shared.data(for: request(manifestURL, token: login.token))
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        if status == 401 { logout(); throw message("登录已过期，请重新登录", "Session expired. Please sign in again.") }
        guard status == 200 else { throw message("读清单失败：HTTP \(status)", "Could not read the list: HTTP \(status)") }
        let items = parseManifest(String(decoding: data, as: UTF8.self))
        let fm = FileManager.default
        var changed = 0
        for item in items {
            let target = destination.appendingPathComponent(item.path)
            if sha256(target) == item.sha { continue }
            try fm.createDirectory(at: target.deletingLastPathComponent(), withIntermediateDirectories: true)
            let part = target.appendingPathExtension("part")
            let start = (try? fm.attributesOfItem(atPath: part.path)[.size] as? Int64) ?? 0
            let encoded = item.path.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? item.path
            guard let url = URL(string: login.server + "/v1/downloads/files/" + encoded) else { continue }
            progress(item.path)
            let (temp, reply) = try await URLSession.shared.download(for: request(url, token: login.token, range: start))
            let code = (reply as? HTTPURLResponse)?.statusCode ?? 0
            guard code == 200 || code == 206 else { try? fm.removeItem(at: temp); continue }
            if code == 206, start > 0, let out = try? FileHandle(forWritingTo: part) {
                out.seekToEndOfFile(); out.write(try Data(contentsOf: temp)); try? out.close()
                try? fm.removeItem(at: temp)
            } else {
                try? fm.removeItem(at: part)
                try fm.moveItem(at: temp, to: part)
            }
            guard sha256(part) == item.sha else { try? fm.removeItem(at: part); continue }
            try? fm.removeItem(at: target)
            try fm.moveItem(at: part, to: target)
            try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: target.path)
            changed += 1
        }
        return (items.count, changed)
    }

    private static func message(_ chinese: String, _ english: String) -> NSError {
        let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
        return NSError(domain: "SimVoice", code: 1, userInfo: [NSLocalizedDescriptionKey: zh ? chinese : english])
    }
}
