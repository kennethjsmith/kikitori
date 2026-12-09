// Kikitori: a native window around the local Kikitori web app (http://localhost:8097).
// Starts the server if it isn't running (the server keeps running after the app quits so
// queued episodes keep processing).
import Cocoa
import CryptoKit
import WebKit

let port = 8097
let home = URL(string: "http://localhost:\(port)/")!
// The server answers only requests that carry this run's secret, which it writes where only this account can
// read it. The page load sends it in a header; the server answers with a cookie that covers everything after.
// The secret goes only to a server that has just proved it knows it (whoAnswers): another account could have
// taken the port while Kikitori's server wasn't running.
let tokenFile = NSHomeDirectory() + "/.config/kikitori/token-\(port)"
var serverTrusted = false  // the last check found our own server on the port

func token() -> String {
    ((try? String(contentsOfFile: tokenFile, encoding: .utf8)) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
}

func signed(_ url: URL) -> URLRequest {
    var req = URLRequest(url: url)
    req.setValue(token(), forHTTPHeaderField: "X-Kikitori-Token")
    return req
}

func hex<D: Sequence>(_ bytes: D) -> String where D.Element == UInt8 { bytes.map { String(format: "%02x", $0) }.joined() }

enum Answerer { case mine, none, other }

// Who answers on the port: our server (it returns an HMAC of a fresh random challenge under the secret, as
// kikitori/session.py's proof() does), nothing, or something else, which must not be sent the secret.
func whoAnswers() -> Answerer {
    let challenge = hex((0..<32).map { _ in UInt8.random(in: 0...255) })
    var req = URLRequest(url: URL(string: "http://localhost:\(port)/api/ping")!)
    req.timeoutInterval = 1
    req.setValue(challenge, forHTTPHeaderField: "X-Kikitori-Challenge")
    let sem = DispatchSemaphore(value: 0)
    var who = Answerer.other
    URLSession.shared.dataTask(with: req) { data, resp, err in
        defer { sem.signal() }
        guard let http = resp as? HTTPURLResponse else {
            if (err as? URLError)?.code == .cannotConnectToHost { who = .none }
            return
        }
        guard http.statusCode == 200, let data,
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let got = json["proof"] as? String else { return }
        let secret = token()
        let want = HMAC<SHA256>.authenticationCode(for: Data("kikitori-proof:\(challenge)".utf8),
                                                   using: SymmetricKey(data: Data(secret.utf8)))
        if !secret.isEmpty && got == hex(want) { who = .mine }
    }.resume()
    _ = sem.wait(timeout: .now() + 2)
    return who
}

func projectDir() -> String {
    if let p = Bundle.main.object(forInfoDictionaryKey: "StudyProjectDir") as? String { return p }
    return NSHomeDirectory() + "/Documents/workspace/kikitori"
}

func startServer() {
    let dir = projectDir()
    let logDir = dir + "/logs"
    try? FileManager.default.createDirectory(atPath: logDir, withIntermediateDirectories: true)
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/bin/zsh")
    // nohup + & so the server outlives the app (processing jobs keep going)
    // the start and the exit status go in logs/server.log, so a server that fails to come up leaves a trace
    let stamp = "$(date '+%Y-%m-%d %H:%M:%S')"
    p.arguments = ["-c", "cd '\(dir)' && { echo \"\(stamp) [app] starting server\"; nohup /opt/homebrew/bin/uv run python -m kikitori.server --port \(port); rc=$?; echo \"\(stamp) [app] server stopped (exit $rc)\"; } >> logs/server.log 2>&1 &"]
    try? p.run()
    p.waitUntilExit()
}

// App events (full screen, minimize, web view crashes) go to the server's event log (logs/server.log)
// next to the player's own events.
func logEvent(_ detail: String) {
    guard serverTrusted else { return }
    var req = signed(URL(string: "http://localhost:\(port)/api/log")!)
    req.httpMethod = "POST"
    req.setValue("application/json", forHTTPHeaderField: "Content-Type")
    req.httpBody = try? JSONSerialization.data(withJSONObject: [
        "src": "app", "ev": detail, "at": Date().timeIntervalSince1970 * 1000])
    URLSession.shared.dataTask(with: req).resume()
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate,
                         WKScriptMessageHandler {
    var window: NSWindow!
    var web: WKWebView!
    var minimizeAfterFullScreen = false
    var fullscreenObserver: NSKeyValueObservation?
    var lastServerStart = Date.distantPast
    var lastReauth = Date.distantPast
    var failedLoads = 0
    var refused = false  // the last page load was turned away (old or missing secret)

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenu()
        let cfg = WKWebViewConfiguration()
        cfg.mediaTypesRequiringUserActionForPlayback = []
        cfg.preferences.isElementFullscreenEnabled = true
        cfg.applicationNameForUserAgent = "KikitoriApp/1.0"
        cfg.preferences.setValue(true, forKey: "developerExtrasEnabled")
        // the page asks for full screen through this (window.webkit.messageHandlers.kikitori)
        cfg.userContentController.add(self, name: "kikitori")
        web = WKWebView(frame: .zero, configuration: cfg)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.setValue(false, forKey: "drawsBackground")  // no white flash before the page paints

        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 800),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Kikitori"
        window.titlebarAppearsTransparent = true
        window.titleVisibility = .hidden
        window.backgroundColor = NSColor(red: 0.05, green: 0.06, blue: 0.08, alpha: 1)
        window.minSize = NSSize(width: 720, height: 480)
        window.contentView = web
        window.center()
        window.setFrameAutosaveName("KikitoriMain")
        window.collectionBehavior = [.fullScreenPrimary]
        window.delegate = self
        window.makeKeyAndOrderFront(nil)

        // The player's full screen (F) moves the web view into WebKit's own full-screen window.
        fullscreenObserver = web.observe(\.fullscreenState) { [weak self] web, _ in
            DispatchQueue.main.async {
                guard let self else { return }
                switch web.fullscreenState {
                case .inFullscreen: logEvent("player full screen on")
                case .notInFullscreen: logEvent("player full screen off")
                default: return
                }
                self.continueMinimize()
            }
        }

        showStatus("Starting Kikitori…")
        connect()
    }

    // The page to (re)load: the one showing, else the library.
    func pageURL() -> URL {
        if let url = web.url, url.host == "localhost" { return url }
        return home
    }

    // Load the app (the page showing, or `url`) once our server answers, starting it if nothing is on the port
    // (again every 15s while it stays down). Something else on the port gets nothing: not the secret, not a load.
    func connect(to url: URL? = nil) {
        DispatchQueue.global().async {
            var who = whoAnswers()
            if who == .none {
                var start = false
                DispatchQueue.main.sync {
                    start = Date().timeIntervalSince(self.lastServerStart) > 15
                    if start { self.lastServerStart = Date() }
                }
                if start { startServer() }
                for _ in 0..<40 { who = whoAnswers(); if who != .none { break }; Thread.sleep(forTimeInterval: 0.25) }
            }
            DispatchQueue.main.async {
                serverTrusted = who == .mine
                switch who {
                case .mine: self.web.load(signed(url ?? self.pageURL()))
                case .none: self.retry()
                case .other:
                    self.showStatus("Something other than your Kikitori server is answering on port \(port), " +
                        "so Kikitori isn't connecting to it.<br><br>Quit whatever is using the port " +
                        "(an older Kikitori server counts), and Kikitori will connect by itself.")
                    DispatchQueue.main.asyncAfter(deadline: .now() + 5) { self.connect(to: url) }
                }
            }
        }
    }

    // Shown instead of an empty window while the server isn't answering.
    func showStatus(_ text: String) {
        web.loadHTMLString("<html><body style='margin:0;height:100vh;display:grid;place-items:center;" +
            "background:#0d0f14;color:#9aa3b5;font:15px -apple-system,sans-serif;text-align:center'>\(text)</body></html>",
            baseURL: nil)
    }

    // The page's full-screen button and F key use the window's own full screen in the app.
    // "reauth": the server turned a request away, so it restarted with a new secret; load the page again with it.
    func userContentController(_ uc: WKUserContentController, didReceive message: WKScriptMessage) {
        switch message.body as? String {
        case "toggleFullScreen": window.toggleFullScreen(nil)
        case "reauth" where Date().timeIntervalSince(lastReauth) > 10:
            lastReauth = Date()
            logEvent("server restarted with a new secret; reloading")
            connect()
        default: break
        }
    }

    func tellPageFullScreen() {
        web.evaluateJavaScript("window.Player && Player.setAppFullscreen(\(window.styleMask.contains(.fullScreen)))")
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ app: NSApplication) -> Bool { true }

    // Links that leave the app (Jisho, etc.) open in the default browser.
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let url = action.request.url, url.host != "localhost", url.scheme?.hasPrefix("http") == true {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url { NSWorkspace.shared.open(url) }
        return nil
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        if response.isForMainFrame { refused = (response.response as? HTTPURLResponse)?.statusCode == 401 }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard webView.url?.host == "localhost" else { return }
        if refused { retry() } else { failedLoads = 0; tellPageFullScreen() }
    }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { retry() }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { retry() }
    func retry() {
        failedLoads += 1
        if failedLoads == 6 {
            showStatus("Can't reach the Kikitori server yet; still trying.<br><br>Details: logs/server.log in the project folder")
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + (failedLoads < 6 ? 1.5 : 10)) { self.connect() }
    }

    // A crashed web content process leaves a blank, dead window: note it and reload.
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        logEvent("web view process ended unexpectedly; reloading")
        connect()
    }

    // ⌘M: macOS won't minimize a full-screen window, so leave full screen first, then minimize.
    // Either full screen can be on: the player's (F) or the window's (⌃⌘F / green button).
    @objc func minimize() {
        logEvent("⌘M")
        minimizeAfterFullScreen = true
        continueMinimize()
    }

    func continueMinimize() {
        guard minimizeAfterFullScreen else { return }
        switch web.fullscreenState {
        case .inFullscreen: web.evaluateJavaScript("document.exitFullscreen()"); return
        case .enteringFullscreen, .exitingFullscreen: return  // fullscreenState fires again when it settles
        default: break
        }
        if window.styleMask.contains(.fullScreen) {
            window.toggleFullScreen(nil)  // windowDidExitFullScreen continues
            return
        }
        minimizeAfterFullScreen = false
        // after a full-screen exit, let the Space switch finish or the minimize is ignored
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { self.window.miniaturize(nil) }
    }

    func windowDidEnterFullScreen(_ n: Notification) { logEvent("window full screen on"); tellPageFullScreen() }
    func windowDidExitFullScreen(_ n: Notification) {
        logEvent("window full screen off"); tellPageFullScreen(); continueMinimize()
    }
    func windowDidMiniaturize(_ n: Notification) { logEvent("minimized") }
    func windowDidDeminiaturize(_ n: Notification) { logEvent("restored from Dock") }

    @objc func reload() { connect() }
    @objc func goHome() { connect(to: home) }

    func buildMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem(); main.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "About Kikitori", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Hide Kikitori", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(withTitle: "Quit Kikitori", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem(); main.addItem(editItem)
        let edit = NSMenu(title: "Edit")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit

        let viewItem = NSMenuItem(); main.addItem(viewItem)
        let view = NSMenu(title: "View")
        view.addItem(withTitle: "Library", action: #selector(goHome), keyEquivalent: "l")
        view.addItem(withTitle: "Reload", action: #selector(reload), keyEquivalent: "r")
        let fs = view.addItem(withTitle: "Enter Full Screen", action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
        fs.keyEquivalentModifierMask = [.control, .command]
        viewItem.submenu = view

        let winItem = NSMenuItem(); main.addItem(winItem)
        let win = NSMenu(title: "Window")
        win.addItem(withTitle: "Minimize", action: #selector(minimize), keyEquivalent: "m")
        win.addItem(withTitle: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        winItem.submenu = win
        NSApp.mainMenu = main
        NSApp.windowsMenu = win
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
