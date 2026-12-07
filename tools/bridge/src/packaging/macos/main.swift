// SimVoice Bridge：菜单栏程序。运行时让 USB 连接的板子用这台 Mac 的网络，退出时板子切回 4G。
import AppKit
import Darwin
import Foundation
import IOKit.pwr_mgt
import ServiceManagement

private let isChinese = Locale.preferredLanguages.first?.hasPrefix("zh") == true
private func text(_ chinese: String, _ english: String) -> String { isChinese ? chinese : english }
private let appVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "-"

final class Controller: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let statusLine = NSMenuItem(title: text("正在查找板子…", "Looking for the board…"), action: nil, keyEquivalent: "")
    private let trafficLine = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    private let loginItem = NSMenuItem(title: text("登录时启动", "Open at Login"), action: #selector(toggleLogin), keyEquivalent: "")
    private let awakeItem = NSMenuItem(title: text("连接时防止 Mac 休眠", "Keep Mac Awake While Connected"),
                                       action: #selector(toggleAwake), keyEquivalent: "")
    private let recordItem = NSMenuItem(title: text("桥接时记录短信和通话", "Record SMS and Calls While Bridging"),
                                        action: #selector(toggleRecord), keyEquivalent: "")
    private let accountItem = NSMenuItem(title: "", action: #selector(accountClicked), keyEquivalent: "")
    private let syncItem = NSMenuItem(title: text("同步升级脚本和烧录包", "Sync Scripts and Firmware"), action: #selector(syncClicked), keyEquivalent: "")
    private let portItem = NSMenuItem(title: text("串口", "Serial Port"), action: nil, keyEquivalent: "")
    private let menu = NSMenu()
    private var pendingMenu: DispatchWorkItem?
    private var window: BridgeWindow?
    private var boardOnCellular = false
    private var lastState: BridgeState = .searching(.noPort)
    // 日志只放在内存里，不写文件。
    private var logLines: [String] = []
    private let maxLogLines = 2000
    private let logTime: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "HH:mm:ss"
        return formatter
    }()
    private let portMenu = NSMenu()
    private lazy var engine = BridgeEngine(fixedPort: defaults.string(forKey: "selectedPort"))
    private var connectedPort: String?
    private var connected = false
    private var sleepAssertion: IOPMAssertionID = 0
    private let defaults = UserDefaults.standard

    func applicationDidFinishLaunching(_ notification: Notification) {
        defaults.register(defaults: ["keepAwake": true, "loginConfigured": false, "recordLogs": false])
        setIcon(connected: false)
        statusLine.isEnabled = false
        trafficLine.isEnabled = false
        trafficLine.isHidden = true
        menu.addItem(statusLine)
        menu.addItem(trafficLine)
        menu.addItem(.separator())
        let open = NSMenuItem(title: text("打开窗口", "Open Window"), action: #selector(openWindow), keyEquivalent: "")
        open.target = self
        menu.addItem(open)
        portMenu.delegate = self
        portItem.submenu = portMenu
        menu.addItem(portItem)
        loginItem.target = self
        awakeItem.target = self
        recordItem.target = self
        menu.addItem(loginItem)
        menu.addItem(awakeItem)
        menu.addItem(recordItem)
        menu.addItem(.separator())
        menu.addItem(accountItem)
        menu.addItem(syncItem)
        refreshAccount()
        menu.addItem(.separator())
        let version = NSMenuItem(title: "SimVoice Bridge \(appVersion)", action: nil, keyEquivalent: "")
        version.isEnabled = false
        menu.addItem(version)
        let quit = NSMenuItem(title: text("退出（板子切回 4G）", "Quit (Board Returns to 4G)"), action: #selector(quitApp), keyEquivalent: "q")
        quit.target = self
        menu.addItem(quit)
        // 不直接挂菜单，这样才能分辨单击和双击：单击出菜单，双击开窗口。
        item.button?.target = self
        item.button?.action = #selector(statusClicked)
        item.button?.sendAction(on: [.leftMouseUp, .rightMouseUp])
        configureLoginOnce()
        refreshMenu()
        engine.recordEnabled = defaults.bool(forKey: "recordLogs")
        engine.onLog = { [weak self] entry in
            Records.add(entry)
            DispatchQueue.main.async { self?.window?.reloadRecords() }
        }
        addLog(text("板子脚本 1.3.24 起才有脚本日志。", "Board script logs need script version 1.3.24 or later."))
        engine.onDebugLine = { [weak self] line in
            DispatchQueue.main.async { self?.addLog(line) }
        }
        engine.onFallbackChange = { [weak self] value in
            DispatchQueue.main.async {
                guard let self else { return }
                self.boardOnCellular = value
                self.apply(self.lastState)
            }
        }
        engine.onStateChange = { [weak self] state in
            DispatchQueue.main.async { self?.apply(state) }
        }
        engine.start()
        Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] _ in self?.refreshTraffic() }
    }

    private func setIcon(connected: Bool) {
        let name = connected ? "cable.connector" : "cable.connector.slash"
        let image = NSImage(systemSymbolName: name, accessibilityDescription: "SimVoice Bridge")
        image?.isTemplate = true
        item.button?.image = image
    }

    @objc private func statusClicked() {
        guard let event = NSApp.currentEvent else { return }
        if event.type == .rightMouseUp {
            showMenu()
        } else if event.clickCount >= 2 {
            pendingMenu?.cancel()
            pendingMenu = nil
            openWindow()
        } else {
            // 等一下看是不是双击
            let work = DispatchWorkItem { [weak self] in self?.showMenu() }
            pendingMenu = work
            DispatchQueue.main.asyncAfter(deadline: .now() + NSEvent.doubleClickInterval, execute: work)
        }
    }

    private func showMenu() {
        item.menu = menu
        item.button?.performClick(nil)
        item.menu = nil
    }

    @objc private func openWindow() {
        if window == nil {
            window = BridgeWindow(onChange: { [weak self] in self?.settingsChanged() },
                                  onChoosePort: { [weak self] path in self?.selectPort(path) },
                                  onQuit: { [weak self] in self?.quitApp() },
                                  listPorts: { [weak self] in (self?.defaults.string(forKey: "selectedPort"), self?.connectedPort) },
                                  onClearLog: { [weak self] in self?.logLines.removeAll() })
            window?.setLog(logLines)
        }
        settingsChanged()
        refreshWindowStatus()
        window?.reloadRecords()
        window?.reloadPorts()
        NSApp.activate(ignoringOtherApps: true)
        window?.showWindow(nil)
        window?.window?.makeKeyAndOrderFront(nil)
    }

    /// 在访达里再次打开 App 时也弹出窗口。
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        openWindow()
        return true
    }

    private func addLog(_ line: String) {
        let stamped = logTime.string(from: Date()) + "  " + line
        logLines.append(stamped)
        if logLines.count > maxLogLines {
            logLines.removeFirst(logLines.count - maxLogLines + 200)
            window?.setLog(logLines)
        } else {
            window?.appendLog(stamped)
        }
    }

    private func settingsChanged() {
        refreshMenu()
        updateSleepAssertion()
        engine.recordEnabled = defaults.bool(forKey: "recordLogs")
        window?.refreshChecks(login: SMAppService.mainApp.status == .enabled,
                              awake: defaults.bool(forKey: "keepAwake"),
                              record: defaults.bool(forKey: "recordLogs"))
    }

    private func refreshWindowStatus() {
        window?.showStatus(statusLine.title, traffic: connected && !trafficLine.title.isEmpty ? trafficLine.title : nil)
    }

    private func apply(_ state: BridgeState) {
        lastState = state
        switch state {
        case .connected(let port):
            connected = true
            connectedPort = port
            statusLine.title = boardOnCellular
                ? text("已连接：Mac 线路太差，板子暂时走 4G", "Connected: Mac link is poor; the board is on 4G for now")
                : text("已连接：板子正在用这台 Mac 的网络", "Connected: the board is using this Mac's network")
        case .searching(let problem):
            connected = false
            connectedPort = nil
            switch problem {
            case .noPort:
                statusLine.title = text("未连接：没有找到 USB 串口，请插好板子", "Not connected: no USB serial port. Plug in the board.")
            case .noAnswer:
                statusLine.title = text("未连接：串口没有回应，板子脚本可能太旧", "Not connected: no reply. The board's script may be too old.")
            case .portBusy:
                statusLine.title = text("未连接：串口被占用，请关闭 Luatools 等程序", "Not connected: port in use. Quit Luatools or similar apps.")
            case .downloadMode:
                statusLine.title = text("未连接：板子在下载模式，请重新插拔 USB", "Not connected: board is in download mode. Replug USB.")
            case .selectedUnavailable:
                statusLine.title = text("未连接：选择的串口打不开，可改回自动识别", "Not connected: can't open that port. Try Automatic.")
            case .selectedNoAnswer:
                statusLine.title = text("未连接：选择的串口没有回应，可改回自动识别", "Not connected: that port didn't reply. Try Automatic.")
            }
        case .stopped:
            connected = false
            connectedPort = nil
        }
        setIcon(connected: connected)
        trafficLine.isHidden = !connected
        addLog("[Bridge] " + statusLine.title + (connectedPort.map { "  " + $0 } ?? ""))
        updateSleepAssertion()
        refreshTraffic()
        window?.reloadPorts()
    }

    private func refreshTraffic() {
        defer { refreshWindowStatus() }
        guard connected else { return }
        let megabytes = Double(engine.bytesForwarded) / 1_048_576
        trafficLine.title = text("本次已转发 %.1f MB", "Forwarded %.1f MB this session").replacingOccurrences(of: "%.1f", with: String(format: "%.1f", megabytes))
    }

    /// 每次打开菜单都重新列出串口，这样新插的设备马上能选。
    func menuNeedsUpdate(_ menu: NSMenu) {
        guard menu === portMenu else { return }
        menu.removeAllItems()
        let selected = defaults.string(forKey: "selectedPort")
        let automatic = NSMenuItem(title: text("自动识别（推荐）", "Automatic (Recommended)"), action: #selector(choosePort), keyEquivalent: "")
        automatic.target = self
        automatic.state = selected == nil ? .on : .off
        menu.addItem(automatic)
        let devices = listSerialDevices()
        if !devices.isEmpty { menu.addItem(.separator()) }
        for device in devices {
            var title = "\(device.name)  \(device.shortPath)"
            if device.path == connectedPort { title += text("（正在使用）", " (In Use)") }
            let entry = NSMenuItem(title: title, action: #selector(choosePort), keyEquivalent: "")
            entry.target = self
            entry.representedObject = device.path
            entry.state = device.path == selected ? .on : .off
            menu.addItem(entry)
        }
        if let selected, !devices.contains(where: { $0.path == selected }) {
            let missing = NSMenuItem(title: selected.replacingOccurrences(of: "/dev/", with: "") + text("（未插入）", " (Not Connected)"), action: nil, keyEquivalent: "")
            missing.state = .on
            menu.addItem(missing)
        }
    }

    @objc private func choosePort(_ sender: NSMenuItem) {
        selectPort(sender.representedObject as? String)
    }

    private func selectPort(_ path: String?) {
        defaults.set(path, forKey: "selectedPort")
        engine.selectPort(path)
        window?.reloadPorts()
    }

    /// 第一次打开时设为登录启动，之后尊重用户在菜单里的选择。
    private func configureLoginOnce() {
        guard !defaults.bool(forKey: "loginConfigured") else { return }
        defaults.set(true, forKey: "loginConfigured")
        try? SMAppService.mainApp.register()
    }

    private func refreshMenu() {
        loginItem.state = SMAppService.mainApp.status == .enabled ? .on : .off
        awakeItem.state = defaults.bool(forKey: "keepAwake") ? .on : .off
        recordItem.state = defaults.bool(forKey: "recordLogs") ? .on : .off
    }

    /// 只阻止系统休眠，屏幕照常熄灭。Mac 睡着后板子会退回 4G，没流量的卡就断了。
    private func updateSleepAssertion() {
        let wanted = connected && defaults.bool(forKey: "keepAwake")
        if wanted && sleepAssertion == 0 {
            IOPMAssertionCreateWithName(kIOPMAssertionTypeNoIdleSleep as CFString, IOPMAssertionLevel(kIOPMAssertionLevelOn),
                                        "SimVoice Bridge is sharing the network" as CFString, &sleepAssertion)
        } else if !wanted && sleepAssertion != 0 {
            IOPMAssertionRelease(sleepAssertion)
            sleepAssertion = 0
        }
    }

    @objc private func toggleRecord() {
        defaults.set(!defaults.bool(forKey: "recordLogs"), forKey: "recordLogs")
        settingsChanged()
    }

    @objc private func toggleLogin() {
        do {
            if SMAppService.mainApp.status == .enabled {
                try SMAppService.mainApp.unregister()
            } else {
                try SMAppService.mainApp.register()
            }
        } catch {
            statusLine.title = text("无法设置登录启动，请把 App 放到“应用程序”文件夹", "Couldn't set this. Move the app to Applications.")
        }
        settingsChanged()
    }

    @objc func toggleLoginFromWindow() { toggleLogin() }

    // 账号：不登录只能桥接、看日志、配 Wi‑Fi；登录后才能同步升级脚本和烧录包。
    private func refreshAccount() {
        if let login = AccountSync.current() {
            accountItem.title = text("退出登录（\(login.email)）", "Sign Out (\(login.email))")
            syncItem.isHidden = false
        } else {
            accountItem.title = text("登录 SimVoice 账号…", "Sign In to SimVoice…")
            syncItem.isHidden = true
        }
        accountItem.target = self
        syncItem.target = self
    }

    @objc private func accountClicked() {
        if AccountSync.current() != nil {
            AccountSync.logout()
            refreshAccount()
            return
        }
        let alert = NSAlert()
        alert.messageText = text("登录 SimVoice 账号", "Sign In to SimVoice")
        alert.informativeText = text("登录后可以同步升级脚本和烧录包。", "Sign in to sync scripts and firmware.")
        let server = NSTextField(frame: NSRect(x: 0, y: 56, width: 260, height: 24))
        server.placeholderString = text("主控域名", "Server address")
        server.stringValue = defaults.string(forKey: "accountServer") ?? ""
        let email = NSTextField(frame: NSRect(x: 0, y: 28, width: 260, height: 24))
        email.placeholderString = text("邮箱", "Email")
        let password = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 260, height: 24))
        password.placeholderString = text("密码", "Password")
        let box = NSView(frame: NSRect(x: 0, y: 0, width: 260, height: 80))
        [server, email, password].forEach { box.addSubview($0) }
        alert.accessoryView = box
        alert.addButton(withTitle: text("登录", "Sign In"))
        alert.addButton(withTitle: text("取消", "Cancel"))
        NSApp.activate(ignoringOtherApps: true)
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        defaults.set(server.stringValue, forKey: "accountServer")
        let (host, mail, secret) = (server.stringValue, email.stringValue, password.stringValue)
        Task { @MainActor in
            do {
                _ = try await AccountSync.login(server: host, email: mail, password: secret)
                self.refreshAccount()
            } catch {
                self.showNotice(error.localizedDescription)
            }
        }
    }

    @objc private func syncClicked() {
        syncItem.isEnabled = false
        syncItem.title = text("正在同步…", "Syncing…")
        Task { @MainActor in
            defer {
                self.syncItem.isEnabled = true
                self.syncItem.title = text("同步升级脚本和烧录包", "Sync Scripts and Firmware")
                self.refreshAccount()
            }
            do {
                let (total, changed) = try await AccountSync.sync { _ in }
                self.addLog("[Sync] \(total) files, \(changed) updated")
                self.showNotice(text("同步完成：\(total) 个文件，更新 \(changed) 个。", "Done: \(total) files, \(changed) updated."))
                NSWorkspace.shared.open(AccountSync.destination)
            } catch {
                self.showNotice(error.localizedDescription)
            }
        }
    }

    private func showNotice(_ message: String) {
        let alert = NSAlert()
        alert.messageText = message
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }

    @objc private func toggleAwake() {
        defaults.set(!defaults.bool(forKey: "keepAwake"), forKey: "keepAwake")
        settingsChanged()
    }

    @objc private func quitApp() {
        NSApp.terminate(nil)
    }

    func applicationWillTerminate(_ notification: Notification) {
        engine.stop()
        if sleepAssertion != 0 { IOPMAssertionRelease(sleepAssertion) }
    }
}

/// 双击菜单栏图标打开的窗口：状态、设置和记录都在这里。关掉窗口只是隐藏，桥接继续运行。
final class BridgeWindow: NSWindowController, NSTableViewDataSource, NSTableViewDelegate {
    private let status = NSTextField(labelWithString: "")
    private let traffic = NSTextField(labelWithString: "")
    private let ports = NSPopUpButton(frame: .zero, pullsDown: false)
    private let login = NSButton(checkboxWithTitle: text("登录时启动", "Open at Login"), target: nil, action: nil)
    private let awake = NSButton(checkboxWithTitle: text("连接时防止 Mac 休眠", "Keep Mac Awake While Connected"), target: nil, action: nil)
    private let record = NSButton(checkboxWithTitle: text("桥接时记录短信和通话", "Record SMS and Calls While Bridging"), target: nil, action: nil)
    private let smsTable = NSTableView()
    private let callTable = NSTableView()
    private var smsRows: [[String]] = []
    private var callRows: [[String]] = []
    private let onChange: () -> Void
    private let onChoosePort: (String?) -> Void
    private let onQuit: () -> Void
    private let portState: () -> (String?, String?)
    private let onClearLog: () -> Void
    // 必须用系统的工厂方法：自己创建的文本框尺寸是 0，文字写进去也显示不出来。
    private let logScroll = NSTextView.scrollableTextView()
    private var logView: NSTextView { logScroll.documentView as! NSTextView }
    private let defaults = UserDefaults.standard

    init(onChange: @escaping () -> Void, onChoosePort: @escaping (String?) -> Void, onQuit: @escaping () -> Void,
         listPorts: @escaping () -> (String?, String?), onClearLog: @escaping () -> Void) {
        self.onClearLog = onClearLog
        self.onChange = onChange
        self.onChoosePort = onChoosePort
        self.onQuit = onQuit
        portState = listPorts
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 660, height: 560),
                              styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "SimVoice Bridge"
        window.minSize = NSSize(width: 520, height: 440)
        window.isReleasedWhenClosed = false
        window.center()
        super.init(window: window)
        build(in: window)
    }

    required init?(coder: NSCoder) { nil }

    private func build(in window: NSWindow) {
        status.font = .boldSystemFont(ofSize: NSFont.systemFontSize)
        status.lineBreakMode = .byTruncatingTail
        traffic.textColor = .secondaryLabelColor
        for (button, action) in [(login, #selector(toggleLogin)), (awake, #selector(toggleAwake)), (record, #selector(toggleRecord))] {
            button.target = self
            button.action = action
        }
        ports.target = self
        ports.action = #selector(portChosen)
        let portLabel = NSTextField(labelWithString: text("串口", "Serial Port"))
        let portRow = NSStackView(views: [portLabel, ports])
        portRow.spacing = 8
        ports.setContentHuggingPriority(.defaultLow, for: .horizontal)
        let note = NSTextField(wrappingLabelWithString: text("只在桥接运行时记录。记录只存在这台 Mac，短信内容没有加密。",
                                                              "Recorded only while bridging. Saved on this Mac only; SMS text is not encrypted."))
        note.textColor = .secondaryLabelColor
        note.font = .systemFont(ofSize: NSFont.smallSystemFontSize)

        let tabs = NSTabView()
        addLogTab(tabs)
        addSpeedTab(tabs)
        addTab(tabs, title: text("短信", "SMS"), table: smsTable,
               columns: [(text("时间", "Time"), 140), (text("方向", "Direction"), 90), (text("号码", "Number"), 130), (text("内容", "Text"), 260)])
        addTab(tabs, title: text("通话", "Calls"), table: callTable,
               columns: [(text("时间", "Time"), 140), (text("方向", "Direction"), 70), (text("号码", "Number"), 170), (text("时长", "Duration"), 80), (text("状态", "Status"), 80)])
        smsTable.target = self
        smsTable.doubleAction = #selector(showMessage)

        let openFolder = NSButton(title: text("打开文件夹", "Open Folder"), target: self, action: #selector(openFolderClicked))
        let clear = NSButton(title: text("清除记录…", "Clear Records…"), target: self, action: #selector(clearClicked))
        let quit = NSButton(title: text("退出（板子切回 4G）", "Quit (Board Returns to 4G)"), target: self, action: #selector(quitClicked))
        let spacer = NSView()
        spacer.setContentHuggingPriority(.defaultLow, for: .horizontal)
        let buttons = NSStackView(views: [openFolder, clear, spacer, quit])

        let stack = NSStackView(views: [status, traffic, portRow, login, awake, record, note, tabs, buttons])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 8
        stack.edgeInsets = NSEdgeInsets(top: 16, left: 16, bottom: 16, right: 16)
        stack.translatesAutoresizingMaskIntoConstraints = false
        guard let content = window.contentView else { return }
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor),
            stack.topAnchor.constraint(equalTo: content.topAnchor),
            stack.bottomAnchor.constraint(equalTo: content.bottomAnchor),
            tabs.leadingAnchor.constraint(equalTo: stack.leadingAnchor, constant: 16),
            tabs.trailingAnchor.constraint(equalTo: stack.trailingAnchor, constant: -16),
            buttons.leadingAnchor.constraint(equalTo: stack.leadingAnchor, constant: 16),
            buttons.trailingAnchor.constraint(equalTo: stack.trailingAnchor, constant: -16),
            note.trailingAnchor.constraint(lessThanOrEqualTo: stack.trailingAnchor, constant: -16),
            ports.widthAnchor.constraint(greaterThanOrEqualToConstant: 320),
        ])
        tabs.setContentHuggingPriority(.defaultLow, for: .vertical)
        tabs.setContentCompressionResistancePriority(.defaultLow, for: .vertical)
    }

    private func addTab(_ tabs: NSTabView, title: String, table: NSTableView, columns: [(String, CGFloat)]) {
        for (index, column) in columns.enumerated() {
            let entry = NSTableColumn(identifier: NSUserInterfaceItemIdentifier(String(index)))
            entry.title = column.0
            entry.width = column.1
            table.addTableColumn(entry)
        }
        table.dataSource = self
        table.delegate = self
        table.usesAlternatingRowBackgroundColors = true
        table.allowsMultipleSelection = false
        let scroll = NSScrollView()
        scroll.documentView = table
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder
        let tab = NSTabViewItem()
        tab.label = title
        tab.view = scroll
        tabs.addTabViewItem(tab)
    }

    private func addLogTab(_ tabs: NSTabView) {
        logView.isEditable = false
        logView.font = .monospacedSystemFont(ofSize: NSFont.smallSystemFontSize, weight: .regular)
        let scroll = logScroll
        scroll.borderType = .bezelBorder
        let copy = NSButton(title: text("复制日志", "Copy Log"), target: self, action: #selector(copyLog))
        let clear = NSButton(title: text("清除日志", "Clear Log"), target: self, action: #selector(clearLog))
        let spacer = NSView()
        spacer.setContentHuggingPriority(.defaultLow, for: .horizontal)
        let row = NSStackView(views: [spacer, copy, clear])
        let stack = NSStackView(views: [scroll, row])
        stack.orientation = .vertical
        stack.alignment = .leading
        NSLayoutConstraint.activate([
            scroll.leadingAnchor.constraint(equalTo: stack.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: stack.trailingAnchor),
            row.leadingAnchor.constraint(equalTo: stack.leadingAnchor),
            row.trailingAnchor.constraint(equalTo: stack.trailingAnchor),
        ])
        let tab = NSTabViewItem()
        tab.label = text("串口日志", "Serial Log")
        tab.view = stack
        tabs.addTabViewItem(tab)
    }

    // MARK: 线路测速

    private let speedServers = NSPopUpButton(frame: .zero, pullsDown: false)
    private let speedButton = NSButton(title: text("开始测速", "Run Test"), target: nil, action: nil)
    private let speedScroll = NSTextView.scrollableTextView()
    private var speedView: NSTextView { speedScroll.documentView as! NSTextView }

    private func addSpeedTab(_ tabs: NSTabView) {
        speedServers.addItem(withTitle: text("全部服务器", "All Servers"))
        for server in speedTestServers { speedServers.addItem(withTitle: "\(server.name)  \(server.host)") }
        speedButton.target = self
        speedButton.action = #selector(runSpeedTest)
        let note = NSTextField(wrappingLabelWithString: text(
            "从这台 Mac 测到服务器的线路。板子走这台 Mac 的网络时，语音和短信走的就是这条线路。每台约 10 秒。",
            "Tests the route from this Mac to the server. When the board uses this Mac's network, its calls and SMS take this route. About 10 s per server."))
        note.textColor = .secondaryLabelColor
        note.font = .systemFont(ofSize: NSFont.smallSystemFontSize)
        let row = NSStackView(views: [NSTextField(labelWithString: text("服务器", "Server")), speedServers, speedButton])
        row.spacing = 8
        speedView.isEditable = false
        speedView.font = .monospacedSystemFont(ofSize: NSFont.smallSystemFontSize, weight: .regular)
        speedScroll.borderType = .bezelBorder
        let stack = NSStackView(views: [row, note, speedScroll])
        stack.orientation = .vertical
        stack.alignment = .leading
        NSLayoutConstraint.activate([
            speedScroll.leadingAnchor.constraint(equalTo: stack.leadingAnchor),
            speedScroll.trailingAnchor.constraint(equalTo: stack.trailingAnchor),
            note.trailingAnchor.constraint(lessThanOrEqualTo: stack.trailingAnchor),
        ])
        let tab = NSTabViewItem()
        tab.label = text("线路测速", "Speed Test")
        tab.view = stack
        tabs.addTabViewItem(tab)
    }

    @objc private func runSpeedTest() {
        let index = speedServers.indexOfSelectedItem
        let chosen = index <= 0 ? speedTestServers : [speedTestServers[index - 1]]
        speedButton.isEnabled = false
        speedServers.isEnabled = false
        speedView.string = ""
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            for server in chosen {
                SpeedTest.run(server) { line in DispatchQueue.main.async { self?.appendSpeed(line) } }
                DispatchQueue.main.async { self?.appendSpeed("") }
            }
            DispatchQueue.main.async {
                self?.speedButton.isEnabled = true
                self?.speedServers.isEnabled = true
            }
        }
    }

    private func appendSpeed(_ line: String) {
        speedView.textStorage?.append(NSAttributedString(string: line + "\n", attributes: [
            .font: speedView.font ?? NSFont.systemFont(ofSize: NSFont.smallSystemFontSize),
            .foregroundColor: NSColor.labelColor,
        ]))
        speedView.scrollToEndOfDocument(nil)
    }

    func setLog(_ lines: [String]) {
        logView.string = lines.isEmpty ? "" : lines.joined(separator: "\n") + "\n"
        logView.scrollToEndOfDocument(nil)
    }

    func appendLog(_ line: String) {
        logView.textStorage?.append(NSAttributedString(string: line + "\n", attributes: [
            .font: logView.font ?? NSFont.systemFont(ofSize: NSFont.smallSystemFontSize),
            .foregroundColor: NSColor.labelColor,
        ]))
        logView.scrollToEndOfDocument(nil)
    }

    @objc private func copyLog() {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(logView.string, forType: .string)
    }

    @objc private func clearLog() {
        logView.string = ""
        onClearLog()
    }

    func refreshChecks(login: Bool, awake: Bool, record: Bool) {
        self.login.state = login ? .on : .off
        self.awake.state = awake ? .on : .off
        self.record.state = record ? .on : .off
    }

    func showStatus(_ text: String, traffic trafficText: String?) {
        status.stringValue = text
        traffic.stringValue = trafficText ?? ""
        traffic.isHidden = trafficText == nil
    }

    func reloadPorts() {
        let (selected, connected) = portState()
        ports.removeAllItems()
        ports.addItem(withTitle: text("自动识别（推荐）", "Automatic (Recommended)"))
        ports.lastItem?.representedObject = nil
        ports.select(ports.lastItem)
        let devices = listSerialDevices()
        for device in devices {
            var title = "\(device.name)  \(device.shortPath)"
            if device.path == connected { title += text("（正在使用）", " (In Use)") }
            ports.addItem(withTitle: title)
            ports.lastItem?.representedObject = device.path
            if device.path == selected { ports.select(ports.lastItem) }
        }
        if let selected, !devices.contains(where: { $0.path == selected }) {
            ports.addItem(withTitle: selected.replacingOccurrences(of: "/dev/", with: "") + text("（未插入）", " (Not Connected)"))
            ports.lastItem?.representedObject = selected
            ports.select(ports.lastItem)
        }
    }

    func reloadRecords() {
        smsRows = Records.read(Records.smsFile)
        callRows = Records.read(Records.callsFile).map { row in
            var row = row
            if row.count > 3, let seconds = Int(row[3]) {
                row[3] = seconds >= 3600 ? String(format: "%d:%02d:%02d", seconds / 3600, seconds / 60 % 60, seconds % 60)
                                         : String(format: "%d:%02d", seconds / 60, seconds % 60)
            }
            return row
        }
        smsTable.reloadData()
        callTable.reloadData()
    }

    func numberOfRows(in tableView: NSTableView) -> Int { tableView === smsTable ? smsRows.count : callRows.count }

    func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView? {
        let rows = tableView === smsTable ? smsRows : callRows
        guard let raw = tableColumn?.identifier.rawValue, let index = Int(raw), row < rows.count, index < rows[row].count else { return nil }
        let cell = NSTextField(labelWithString: rows[row][index].replacingOccurrences(of: "\n", with: " "))
        cell.lineBreakMode = .byTruncatingTail
        return cell
    }

    @objc private func showMessage() {
        let row = smsTable.clickedRow
        guard row >= 0, row < smsRows.count, smsRows[row].count > 3 else { return }
        let alert = NSAlert()
        alert.messageText = smsRows[row][2] + "  " + smsRows[row][0]
        alert.informativeText = smsRows[row][3]
        alert.runModal()
    }

    @objc private func toggleLogin() {
        (NSApp.delegate as? Controller)?.toggleLoginFromWindow()
    }

    @objc private func toggleAwake() {
        defaults.set(awake.state == .on, forKey: "keepAwake")
        onChange()
    }

    @objc private func toggleRecord() {
        defaults.set(record.state == .on, forKey: "recordLogs")
        onChange()
    }

    @objc private func portChosen() {
        onChoosePort(ports.selectedItem?.representedObject as? String)
    }

    @objc private func openFolderClicked() {
        try? FileManager.default.createDirectory(at: Records.folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        NSWorkspace.shared.open(Records.folder)
    }

    @objc private func clearClicked() {
        let alert = NSAlert()
        alert.messageText = text("删除这台 Mac 上的全部短信和通话记录？", "Delete all SMS and call records on this Mac?")
        alert.informativeText = text("删除后无法恢复。", "This can't be undone.")
        alert.alertStyle = .warning
        alert.addButton(withTitle: text("取消", "Cancel"))
        alert.addButton(withTitle: text("删除", "Delete"))
        guard alert.runModal() == .alertSecondButtonReturn else { return }
        Records.clear()
        reloadRecords()
    }

    @objc private func quitClicked() { onQuit() }
}

// 命令行模式给自动测试和排查用，不显示界面：
// SimVoiceBridge --cli [--port 串口] [--list-ports] [--allow-private] [--dns-port 端口] [--record-dir 目录]
private func runCommandLine(_ arguments: [String]) -> Never {
    func value(_ name: String) -> String? {
        guard let index = arguments.firstIndex(of: name), index + 1 < arguments.count else { return nil }
        return arguments[index + 1]
    }
    let allowPrivate = arguments.contains("--allow-private")
    let engine = BridgeEngine(fixedPort: value("--port"), allowPrivate: allowPrivate,
                              dnsUpstreamOverride: allowPrivate ? [127, 0, 0, 1] : nil)
    engine.dnsPortOverride = value("--dns-port").flatMap(Int.init)
    if arguments.contains("--list-ports") {
        for device in listSerialDevices() {
            print(device.path, "|", device.name, "|", String(format: "%04x", device.vendorID), device.isKnownBoard ? "| board" : "")
        }
        exit(0)
    }
    // --speedtest [名称]：只测速不桥接，给自动测试和排查用。
    if let index = arguments.firstIndex(of: "--speedtest") {
        let name = index + 1 < arguments.count ? arguments[index + 1].uppercased() : ""
        let chosen = speedTestServers.filter { name.isEmpty || name.hasPrefix("-") || $0.name == name }
        for server in chosen {
            SpeedTest.run(server) { print($0); fflush(stdout) }
            print("")
        }
        exit(chosen.isEmpty ? 2 : 0)
    }
    engine.onStateChange = { print("STATE \($0)"); fflush(stdout) }
    engine.onFallbackChange = { print("FALLBACK \($0)"); fflush(stdout) }
    engine.onDebugLine = { print("DBG \($0)"); fflush(stdout) }
    if let directory = value("--record-dir") {
        Records.folder = URL(fileURLWithPath: directory, isDirectory: true)
        engine.recordEnabled = true
        engine.onLog = { Records.add($0) }
    }
    engine.start()
    signal(SIGTERM, SIG_IGN)
    let source = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
    source.setEventHandler {
        engine.stop()
        exit(0)
    }
    source.resume()
    dispatchMain()
}

if CommandLine.arguments.contains("--cli") {
    runCommandLine(CommandLine.arguments)
}

let app = NSApplication.shared
let delegate = Controller()
app.delegate = delegate
app.setActivationPolicy(.accessory)
// 系统要求退出时（关机、注销、kill）也要先通知板子。
signal(SIGTERM, SIG_IGN)
let terminateSource = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
terminateSource.setEventHandler { NSApp.terminate(nil) }
terminateSource.resume()
app.run()
