import Cocoa
import WebKit

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var statusItem: NSStatusItem!
    private var retryCount = 0
    private let baseURL = "http://127.0.0.1:13351"

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMenu()
        setupStatusItem()
        setupWindow()
        loadPath("/monitor")
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow()
        return true
    }

    private func setupMenu() {
        let mainMenu = NSMenu()
        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "刷新页面", action: #selector(reloadPage), keyEquivalent: "r")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "三机 AI 拓扑与协作流", action: #selector(openMonitor), keyEquivalent: "1")
        appMenu.addItem(withTitle: "运行总览", action: #selector(openOverview), keyEquivalent: "2")
        appMenu.addItem(withTitle: "任务台账", action: #selector(openTasks), keyEquivalent: "3")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "重连 13351 隧道", action: #selector(restartTunnel), keyEquivalent: "t")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "退出 Autoloop", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        NSApp.mainMenu = mainMenu
    }

    private func setupStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.button?.title = "◉ Autoloop"
        let menu = NSMenu()
        menu.addItem(withTitle: "显示三机拓扑与协作流", action: #selector(openMonitor), keyEquivalent: "")
        menu.addItem(withTitle: "显示运行总览", action: #selector(openOverview), keyEquivalent: "")
        menu.addItem(withTitle: "显示任务台账", action: #selector(openTasks), keyEquivalent: "")
        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "刷新页面", action: #selector(reloadPage), keyEquivalent: "")
        menu.addItem(withTitle: "重连 13351 隧道", action: #selector(restartTunnel), keyEquivalent: "")
        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "退出 Autoloop", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "")
        statusItem.menu = menu
    }

    private func setupWindow() {
        let rect = NSRect(x: 0, y: 0, width: 1320, height: 880)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "Autoloop · 三机 AI 拓扑与协作流"
        window.center()
        window.delegate = self
        window.isReleasedWhenClosed = false

        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        webView = WKWebView(frame: rect, configuration: cfg)
        webView.navigationDelegate = self
        webView.autoresizingMask = [.width, .height]
        window.contentView = webView
        showWindow()
    }

    private func showWindow() {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func loadPath(_ path: String) {
        guard let url = URL(string: baseURL + path) else { return }
        webView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 15))
    }

    @objc private func openMonitor() { showWindow(); loadPath("/monitor") }
    @objc private func openOverview() { showWindow(); loadPath("/") }
    @objc private func openTasks() { showWindow(); loadPath("/tasks") }
    @objc private func reloadPage() { webView.reload() }

    @objc private func restartTunnel() {
        let uid = getuid()
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        task.arguments = ["kickstart", "-k", "gui/\(uid)/local.agent-autoloop.dashboard-tunnel"]
        try? task.run()
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
            self?.loadPath("/monitor")
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        retryCount = 0
        statusItem.button?.title = "◉ Autoloop"
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        statusItem.button?.title = "⚠ Autoloop"
        if retryCount < 2 {
            retryCount += 1
            restartTunnel()
        }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        sender.orderOut(nil)
        return false
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
