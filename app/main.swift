// Kikitori: a native window around the local Kikitori web app (http://localhost:8097).
// Starts the server if it isn't running (the server keeps running after the app quits so
// queued episodes keep processing).
//
// On another Mac it can open the server on your main Mac instead (README → Watching from another Mac): the
// `server` setting is the HTTPS address a proxy there hands to its localhost:8097, and `sshHost` is that Mac's
// SSH name. The secret comes over SSH whenever the server needs it and is kept only in memory. (`server` may also
// be http://localhost:<port>, an SSH tunnel for example. KIKITORI_SSH stands in for /usr/bin/ssh in tests.)
//   Kikitori --check    says whether the server answers (and how many study tracks it has), without a window
import Cocoa
import CryptoKit
import WebKit

let port = 8097
let settings = UserDefaults.standard
let remote: URL? = {
    guard let s = settings.string(forKey: "server"), let u = URL(string: s), let host = u.host,
          u.scheme == "https" || (u.scheme == "http" && ["localhost", "127.0.0.1"].contains(host)) else { return nil }
    return u
}()
let sshHost = settings.string(forKey: "sshHost") ?? ""
let remoteProject = settings.string(forKey: "remoteProject") ?? "Documents/workspace/kikitori"
let home = remote.map { URL(string: "/", relativeTo: $0)!.absoluteURL } ?? URL(string: "http://localhost:\(port)/")!
let place = remote?.host ?? "this Mac"
func isOurs(_ url: URL?) -> Bool { url?.host == home.host && url?.port == home.port }
// The server answers only requests that carry this run's secret, which it writes where only this account can
// read it. The page load sends it in a header; the server answers with a cookie that covers everything after.
// The secret goes only to a server that has just proved it knows it (whoAnswers): another account could have
// taken the port while Kikitori's server wasn't running.
let tokenFile = NSHomeDirectory() + "/.config/kikitori/token-\(port)"
var serverTrusted = false  // the last check found our own server on the port

let secretLock = NSLock()
var remoteSecret = ""  // the other Mac's secret for this run of its server (remote mode)

func token() -> String {
    if remote != nil { secretLock.lock(); defer { secretLock.unlock() }; return remoteSecret }
    return ((try? String(contentsOfFile: tokenFile, encoding: .utf8)) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
}

func shellQuote(_ s: String) -> String { "'" + s.replacingOccurrences(of: "'", with: "'\\''") + "'" }

// Runs a command on sshHost. Connections are shared for a few minutes. If the SSH server first wants you to sign
// in (Tailscale SSH's check mode prints a login.tailscale.com link), the link opens in your browser and signIn runs.
func ssh(_ command: String, timeout: TimeInterval, signIn: (() -> Void)? = nil) -> (ok: Bool, out: String, err: String) {
    let dotSSH = NSHomeDirectory() + "/.ssh"
    try? FileManager.default.createDirectory(atPath: dotSSH, withIntermediateDirectories: true,
                                             attributes: [.posixPermissions: 0o700])
    let p = Process()
    p.executableURL = URL(fileURLWithPath: ProcessInfo.processInfo.environment["KIKITORI_SSH"] ?? "/usr/bin/ssh")
    p.arguments = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ControlMaster=auto",
                   "-o", "ControlPath=\(dotSSH)/kikitori-%C", "-o", "ControlPersist=300", "--", sshHost, command]
    let out = Pipe(), err = Pipe()
    p.standardInput = FileHandle.nullDevice
    p.standardOutput = out
    p.standardError = err
    let lock = NSLock()
    var said = Data(), problems = Data(), opened = false
    out.fileHandleForReading.readabilityHandler = { h in let d = h.availableData; lock.lock(); said.append(d); lock.unlock() }
    err.fileHandleForReading.readabilityHandler = { h in
        let d = h.availableData
        lock.lock(); problems.append(d); let text = String(decoding: problems, as: UTF8.self); let first = !opened; lock.unlock()
        guard first, let r = text.range(of: #"https://login\.tailscale\.com/[^\s"'<>]+"#, options: .regularExpression),
              let url = URL(string: String(text[r])) else { return }
        lock.lock(); opened = true; lock.unlock()
        NSWorkspace.shared.open(url)
        signIn?()
    }
    let done = DispatchSemaphore(value: 0)
    p.terminationHandler = { _ in done.signal() }
    do { try p.run() } catch { return (false, "", "ssh didn't start") }
    if done.wait(timeout: .now() + timeout) == .timedOut { p.terminate(); _ = done.wait(timeout: .now() + 2) }
    Thread.sleep(forTimeInterval: 0.1)  // let the last of the output arrive
    out.fileHandleForReading.readabilityHandler = nil
    err.fileHandleForReading.readabilityHandler = nil
    lock.lock(); defer { lock.unlock() }
    let problem = String(decoding: problems, as: UTF8.self).split(separator: "\n").last.map(String.init) ?? ""
    return (!p.isRunning && p.terminationStatus == 0, String(decoding: said, as: UTF8.self), problem)
}

// Asks the other Mac for its server's secret. nil when it came; otherwise what went wrong.
func fetchSecret(signIn: (() -> Void)? = nil) -> String? {
    guard !sshHost.isEmpty else { return "The sshHost setting is empty, so Kikitori can't ask for the server's secret." }
    let r = ssh("cat .config/kikitori/token-\(port)", timeout: 120, signIn: signIn)
    let secret = r.out.trimmingCharacters(in: .whitespacesAndNewlines)
    guard r.ok, secret.range(of: #"^[A-Za-z0-9_-]{20,200}$"#, options: .regularExpression) != nil else {
        return r.ok ? "\(sshHost) has no secret for Kikitori's server (is it running there?)"
                    : "Couldn't ask \(sshHost) over SSH" + (r.err.isEmpty ? "." : ": \(r.err)")
    }
    secretLock.lock(); remoteSecret = secret; secretLock.unlock()
    return nil
}

func signed(_ url: URL) -> URLRequest {
    var req = URLRequest(url: url)
    req.setValue(token(), forHTTPHeaderField: "X-Kikitori-Token")
    return req
}

func hex<D: Sequence>(_ bytes: D) -> String where D.Element == UInt8 { bytes.map { String(format: "%02x", $0) }.joined() }

enum Answerer { case mine, none, other, unreachable }

// Who answers on the port: our server (it returns an HMAC of a fresh random challenge under the secret, as
// kikitori/session.py's proof() does), nothing, or something else, which must not be sent the secret.
// Remote: the proxy says the server is down (502), or the other Mac can't be reached at all.
func whoAnswers() -> Answerer {
    let challenge = hex((0..<32).map { _ in UInt8.random(in: 0...255) })
    var req = URLRequest(url: URL(string: "api/ping", relativeTo: home)!.absoluteURL)
    req.timeoutInterval = remote == nil ? 1 : 8
    req.setValue(challenge, forHTTPHeaderField: "X-Kikitori-Challenge")
    let sem = DispatchSemaphore(value: 0)
    var who = Answerer.other
    URLSession.shared.dataTask(with: req) { data, resp, err in
        defer { sem.signal() }
        guard let http = resp as? HTTPURLResponse else {
            let code = (err as? URLError)?.code
            if remote == nil { if code == .cannotConnectToHost { who = .none } } else { who = .unreachable }
            return
        }
        if remote != nil, [502, 503, 504].contains(http.statusCode) { who = .none; return }
        guard http.statusCode == 200, let data,
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let got = json["proof"] as? String else { return }
        let secret = token()
        let want = HMAC<SHA256>.authenticationCode(for: Data("kikitori-proof:\(challenge)".utf8),
                                                   using: SymmetricKey(data: Data(secret.utf8)))
        if !secret.isEmpty && got == hex(want) { who = .mine }
    }.resume()
    _ = sem.wait(timeout: .now() + (remote == nil ? 2 : 10))
    return who
}

// whoAnswers, asking the other Mac for the secret again when the one held doesn't match (its server restarted).
// The String is what went wrong asking.
func whoAnswersRemote(signIn: (() -> Void)? = nil) -> (Answerer, String?) {
    var who = whoAnswers()
    if who == .other {
        if let problem = fetchSecret(signIn: signIn) { return (who, problem) }
        who = whoAnswers()
    }
    return (who, nil)
}

// Starts the server on the other Mac (its bin/kikitori-server), then gets the new secret. nil when it worked.
func startRemoteServer(signIn: (() -> Void)? = nil) -> String? {
    let r = ssh("\(shellQuote(remoteProject))/bin/kikitori-server", timeout: 60, signIn: signIn)
    guard r.ok else { return "Kikitori's server isn't running on \(sshHost), and starting it didn't work" +
                             (r.err.isEmpty ? "." : ": \(r.err)") }
    return fetchSecret(signIn: signIn)
}

func projectDir() -> String {
    if let p = Bundle.main.object(forInfoDictionaryKey: "StudyProjectDir") as? String { return p }
    return NSHomeDirectory() + "/Documents/workspace/kikitori"
}

func startLocalServer() {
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
    var req = signed(URL(string: "api/log", relativeTo: home)!.absoluteURL)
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

        showStatus(remote == nil ? "Starting Kikitori…" : "Connecting to Kikitori on \(place)…")
        connect()
    }

    // The page to (re)load: the one showing, else the library.
    func pageURL() -> URL {
        if let url = web.url, isOurs(url) { return url }
        return home
    }

    // Load the app (the page showing, or `url`) once our server answers, starting it if nothing is on the port
    // (again every 15s while it stays down). Something else on the port gets nothing: not the secret, not a load.
    func connect(to url: URL? = nil) {
        if remote != nil { return connectRemote(to: url) }
        DispatchQueue.global().async {
            var who = whoAnswers()
            if who == .none {
                var start = false
                DispatchQueue.main.sync {
                    start = Date().timeIntervalSince(self.lastServerStart) > 15
                    if start { self.lastServerStart = Date() }
                }
                if start { startLocalServer() }
                for _ in 0..<40 { who = whoAnswers(); if who != .none { break }; Thread.sleep(forTimeInterval: 0.25) }
            }
            DispatchQueue.main.async {
                serverTrusted = who == .mine
                switch who {
                case .mine: self.web.load(signed(url ?? self.pageURL()))
                case .none, .unreachable: self.retry()
                case .other:
                    self.showStatus("Something other than your Kikitori server is answering on port \(port), " +
                        "so Kikitori isn't connecting to it.<br><br>Quit whatever is using the port " +
                        "(an older Kikitori server counts), and Kikitori will connect by itself.")
                    DispatchQueue.main.asyncAfter(deadline: .now() + 5) { self.connect(to: url) }
                }
            }
        }
    }

    // Remote: the same, over the network to the other Mac's server, with its secret from SSH.
    func connectRemote(to url: URL?) {
        DispatchQueue.global().async {
            let signIn = { DispatchQueue.main.async {
                self.showStatus("Sign in to Tailscale in your browser (it just opened) so Kikitori can reach \(sshHost).")
            } }
            var (who, problem) = whoAnswersRemote(signIn: signIn)
            if who == .none && problem == nil {
                var start = false
                DispatchQueue.main.sync {
                    start = Date().timeIntervalSince(self.lastServerStart) > 15
                    if start { self.lastServerStart = Date() }
                }
                if start {
                    DispatchQueue.main.async { self.showStatus("Starting Kikitori's server on \(sshHost)…") }
                    problem = startRemoteServer(signIn: signIn)
                    if problem == nil { who = whoAnswers() }
                }
            }
            DispatchQueue.main.async {
                serverTrusted = who == .mine
                if who == .mine { self.web.load(signed(url ?? self.pageURL())); return }
                let text: String
                switch who {
                case .unreachable: text = "Can't reach \(place). Is Tailscale on?"
                case .none: text = problem ?? "Kikitori's server on \(sshHost) isn't answering yet."
                default: text = problem ?? "The server at \(place) doesn't know the secret \(sshHost) gave, so Kikitori isn't connecting to it."
                }
                self.showStatus(text + "<br><br>Trying again in a moment.")
                DispatchQueue.main.asyncAfter(deadline: .now() + 10) { self.connect(to: url) }
            }
        }
    }

    // Shown instead of an empty window while the server isn't answering.
    func showStatus(_ text: String) {
        let text = text.replacingOccurrences(of: "<br>", with: "\u{1}").replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;").replacingOccurrences(of: "\u{1}", with: "<br>")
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
        if let url = action.request.url, !isOurs(url), url.scheme?.hasPrefix("http") == true {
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
        guard isOurs(webView.url) else { return }
        if refused { retry() } else { failedLoads = 0; tellPageFullScreen() }
    }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { retry() }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { retry() }
    func retry() {
        failedLoads += 1
        if failedLoads == 6 {
            showStatus("Can't reach the Kikitori server yet; still trying.<br><br>Details: logs/server.log in the project folder" +
                       (remote == nil ? "" : " on \(sshHost)"))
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

// Kikitori --check: is the server answering (starting nothing), and how many study tracks has it got.
func check() -> Int32 {
    var (who, problem) = remote == nil ? (whoAnswers(), nil) : whoAnswersRemote()
    if who == .mine {
        let sem = DispatchSemaphore(value: 0)
        var count: Int?
        URLSession.shared.dataTask(with: signed(URL(string: "api/episodes", relativeTo: home)!.absoluteURL)) { data, resp, _ in
            defer { sem.signal() }
            if (resp as? HTTPURLResponse)?.statusCode == 200, let data,
               let list = try? JSONSerialization.jsonObject(with: data) as? [Any] { count = list.count }
        }.resume()
        _ = sem.wait(timeout: .now() + 30)
        if let count { print("Kikitori: the server on \(place) answers, with \(count) study tracks"); return 0 }
        problem = "the server on \(place) answered the check but not the list of study tracks"
        who = .other
    }
    let text: String
    switch who {
    case .none: text = "nothing answering on \(place): Kikitori's server isn't running there"
    case .unreachable: text = "can't reach \(place) (is Tailscale on?)"
    default: text = "something on \(place) answered without knowing the secret"
    }
    print("Kikitori: " + (problem ?? text))
    return 1
}

if CommandLine.arguments.dropFirst().first == "--check" { exit(check()) }

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
