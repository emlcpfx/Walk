import AppIntents
import AVFoundation
import SwiftUI
import Security
import FoundationModels
import UIKit

enum PhoneAPI {
    static let bridgeAddressPreference = "windowsBridgeAddress"
    static let appIdentifier = Bundle.main.bundleIdentifier ?? "org.walkbridge.app"
    private static let desktopSession: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 20
        config.timeoutIntervalForResource = 45
        return URLSession(configuration: config, delegate: NoBridgeRedirects(), delegateQueue: nil)
    }()

    static var base: URL {
        if let pair = MacPairing.current, UserDefaults.standard.bool(forKey: "useMac") { return pair.url }
        return windows
    }
    static var windows: URL { configuredWindows ?? URL(string: "https://walk.invalid")! }
    static var configuredWindows: URL? {
        bridgeURL(UserDefaults.standard.string(forKey: bridgeAddressPreference) ?? "")
    }
    static var hasWindowsPassword: Bool {
        guard let desktop = configuredWindows else { return false }
        return SecItemCopyMatching(key(for: desktop) as CFDictionary, nil) == errSecSuccess
    }

    static func bridgeURL(_ input: String) -> URL? {
        guard var origin = URLComponents(string: input.trimmingCharacters(in: .whitespacesAndNewlines)),
              origin.scheme?.lowercased() == "https", let host = origin.host, !host.isEmpty,
              origin.port.map({ (1...65535).contains($0) }) ?? true,
              origin.user == nil, origin.password == nil, origin.query == nil, origin.fragment == nil,
              origin.path.isEmpty || origin.path == "/" else { return nil }
        origin.scheme = "https"
        origin.host = host.lowercased()
        origin.path = ""
        if origin.port == 443 { origin.port = nil }
        return origin.url
    }

    private static func key(for desktop: URL) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: appIdentifier,
         kSecAttrAccount as String: desktop.absoluteString]
    }

    static func save(_ password:String) -> Bool {
        guard let desktop = configuredWindows else { return false }
        let key = key(for: desktop)
        var q=key
        q[kSecValueData as String]=Data(password.utf8)
        q[kSecAttrAccessible as String]=kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        let status=SecItemAdd(q as CFDictionary,nil)
        if status == errSecDuplicateItem {
            return SecItemUpdate(key as CFDictionary,[kSecValueData as String:Data(password.utf8)] as CFDictionary) == errSecSuccess
        }
        return status == errSecSuccess
    }
    static func send(_ packet:[String:String]) async throws -> Data {
        switch packet["action"] {
        case "speech":
            return try await WatchSpeechRelay.shared.chunk(packet)
        case "watchInbox":
            return try await PhoneWatchReplies.shared.watchInbox()
        case "watchReplyStatus":
            return try await PhoneWatchReplies.shared.status(packet)
        case "reply" where packet["watch_delivery"] == "1":
            return try await PhoneWatchReplies.shared.submit(packet)
        case "siriAsk":
            let answer = try await SiriWalk.ask(packet["text"] ?? "")
            return try JSONEncoder().encode(answer)
        case "siriRead":
            let answer = try await SiriWalk.read()
            return try JSONEncoder().encode(answer)
        case "inbox", "read", "reply":
            break
        default:
            throw WalkError(message: "Unsupported Walk action.")
        }
        let desktop = base
        var url=desktop.appendingPathComponent("api/wrist")
        if packet["action"] == "read", let id=packet["id"], UUID(uuidString:id) != nil {
            url=url.appendingPathComponent(id).appending(queryItems:[.init(name:"offset",value:packet["offset"])])
        }
        let data = try await request(url, body: packet["action"] == "reply" ? packet : nil)
        if packet["action"] == "read", packet["offset"] == "0", let session = packet["session"], base == desktop {
            SiriConversation.remember(session, on: desktop)
        }
        return data
    }

    static func speechBridge(for desktop: URL) -> URL {
        desktop
    }

    static func fullAnswerText(_ id: String, on desktop: URL) async throws -> String {
        let answer = desktop.appendingPathComponent("api/wrist").appendingPathComponent(id)
        var text = ""
        var offset = 0
        repeat {
            try Task.checkCancellation()
            let url = answer.appending(queryItems: [.init(name: "offset", value: String(offset))])
            let page = try JSONDecoder().decode(Page.self, from: await request(url))
            guard page.next == 0 || page.next > offset else {
                throw WalkError(message: "Invalid answer position.")
            }
            text += page.body
            guard text.unicodeScalars.count <= 32_000 else {
                throw WalkError(message: "This answer is too long for Kokoro playback.")
            }
            offset = page.next
        } while offset > 0
        return text
    }

    static func kokoroAudio(_ text: String, on bridge: URL) async throws -> Data {
        guard text.unicodeScalars.count <= 32_000 else {
            throw WalkError(message: "This answer is too long for Kokoro playback.")
        }
        let endpoint = bridge.appendingPathComponent("api/wrist/speech")
        let audio = try await request(endpoint, body: ["text": text], timeout: 40)
        guard !audio.isEmpty, audio.count <= 10_000_000 else {
            throw WalkError(message: "Invalid speech audio.")
        }
        return audio
    }

    struct MobileInboxResponse: Decodable {
        struct Row: Decodable {
            let id: String
            let session_id: String
            let body: String
            let created_at: Double
            let title: String
            let project: String?
            let provider: String?
            let listened_at: Double?
        }
        let answers: [Row]
    }

    static func mobileInbox(on desktop: URL = base) async throws -> [Answer] {
        let url = desktop.appendingPathComponent("api/mobile/inbox")
        let data = try await request(url)
        let decoded = try JSONDecoder().decode(MobileInboxResponse.self, from: data)
        return decoded.answers.map {
            Answer(
                id: $0.id,
                session: $0.session_id,
                body: $0.body,
                title: $0.title,
                date: String(Int($0.created_at)),
                project: $0.project,
                provider: $0.provider,
                listenedAt: $0.listened_at
            )
        }
    }

    struct PlaybackSegmentResponse: Decodable {
        let segment_index: Int
        let total_segments: Int
        let audio_url: String?
        let text: String?
    }

    static func playbackSegment(
        messageID: String,
        index: Int,
        mode: String,
        readCode: Bool = false,
        on bridge: URL
    ) async throws -> (audio: Data, totalSegments: Int) {
        var components = URLComponents(
            url: bridge.appendingPathComponent("api/playback/\(messageID)/segments/\(index)"),
            resolvingAgainstBaseURL: false
        )!
        var items = [URLQueryItem(name: "mode", value: mode)]
        if readCode { items.append(URLQueryItem(name: "read_code", value: "true")) }
        components.queryItems = items
        guard let url = components.url else { throw WalkError(message: "Invalid playback URL.") }
        let metaData = try await request(url, timeout: 35)
        let meta = try JSONDecoder().decode(PlaybackSegmentResponse.self, from: metaData)
        guard let audioPath = meta.audio_url, !audioPath.isEmpty else {
            throw WalkError(message: "Playback audio unavailable.")
        }
        let audioURL = bridge.appendingPathComponent(audioPath.trimmingCharacters(in: CharacterSet(charactersIn: "/")))
        let audio = try await request(audioURL, timeout: 30)
        guard !audio.isEmpty, audio.count <= 10_000_000 else {
            throw WalkError(message: "Invalid speech audio.")
        }
        return (audio, meta.total_segments)
    }

    static func interruptSession(_ sessionID: String, on desktop: URL) async throws {
        let url = desktop.appendingPathComponent("api/direct/sessions/\(sessionID)/interrupt")
        _ = try await request(url, body: [:], timeout: 10)
    }

    static func request(_ url: URL, body: [String:String]? = nil, timeout: TimeInterval = 15) async throws -> Data {
        if let mac = MacPairing.current, url.host == mac.url.host, url.port == mac.url.port, url.scheme == "https" {
            return try await perform(url, body, timeout, mac.password, MacPairing.session)
        }
        guard let desktop = configuredWindows else {
            throw WalkError(message: "Set your desktop bridge address in Walk.")
        }
        guard url.host == desktop.host, url.port == desktop.port, url.scheme == desktop.scheme,
              url.user == nil, url.password == nil else {
            throw WalkError(message: "Unknown Walk host.")
        }
        var q=key(for: desktop)
        q[kSecReturnData as String]=true
        var saved:CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary,&saved) == errSecSuccess,
              let raw=saved as? Data, let password=String(data:raw,encoding:.utf8) else {
            throw WalkError(message:"Save your Walk password on iPhone.")
        }
        return try await perform(url, body, timeout, password, desktopSession)
    }
    private static func isTransientTransportError(_ error: Error, attempt: Int) -> Bool {
        let nsError = error as NSError
        if nsError.domain == NSURLErrorDomain {
            switch nsError.code {
            case NSURLErrorResourceUnavailable,
                 NSURLErrorNetworkConnectionLost,
                 NSURLErrorCannotConnectToHost,
                 NSURLErrorCannotFindHost,
                 NSURLErrorNotConnectedToInternet,
                 NSURLErrorDNSLookupFailed:
                return true
            case NSURLErrorTimedOut:
                return attempt == 0
            default:
                return false
            }
        }
        if nsError.domain == NSPOSIXErrorDomain {
            return [35, 53, 54, 57, 60].contains(nsError.code)
        }
        return false
    }

    static func perform(_ url: URL, _ body: [String:String]?, _ timeout: TimeInterval,
                        _ password: String, _ session: URLSession) async throws -> Data {
        var r=URLRequest(url:url,cachePolicy:.reloadIgnoringLocalCacheData,timeoutInterval:timeout)
        r.setValue("Basic "+Data(("walk:"+password).utf8).base64EncodedString(),forHTTPHeaderField:"Authorization")
        if let body {
            r.httpMethod="POST"
            r.setValue("application/json",forHTTPHeaderField:"Content-Type")
            r.httpBody=try JSONEncoder().encode(body)
        }
        let canRetry = body == nil || url.path == "/api/wrist/speech" || body?["request_id"] != nil
        let maxAttempts = canRetry ? 3 : 1
        let delays: [Duration] = [.milliseconds(250), .milliseconds(600)]
        var data: Data?
        var response: URLResponse?
        for attempt in 0..<maxAttempts {
            try Task.checkCancellation()
            do {
                let result = try await session.data(for: r)
                data = result.0
                response = result.1
                break
            } catch {
                guard !Task.isCancelled else { throw error }
                if attempt + 1 < maxAttempts && isTransientTransportError(error, attempt: attempt) {
                    try await Task.sleep(for: delays[min(attempt, delays.count - 1)])
                    continue
                }
                let nsError = error as NSError
                if nsError.domain == NSURLErrorDomain,
                   [NSURLErrorResourceUnavailable, NSURLErrorCannotConnectToHost, NSURLErrorCannotFindHost].contains(nsError.code) {
                    throw WalkError(message: "Couldn’t reach your Walk bridge on Wi-Fi. Check that your Mac is awake.")
                }
                throw error
            }
        }
        guard let data, let response else {
            throw WalkError(message: "Couldn’t reach your Walk bridge on Wi-Fi. Check that your Mac is awake.")
        }
        guard let http=response as? HTTPURLResponse,(200...299).contains(http.statusCode) else {
            if (response as? HTTPURLResponse)?.statusCode == 404 && url.path.hasPrefix("/api/desktop/") {
                throw WalkError(message: "Desktop conversations unavailable. Update the bridge or refresh the list.")
            }
            if (response as? HTTPURLResponse)?.statusCode == 404 && url.path == "/api/wrist/speech" {
                throw WalkError(message: "Update your Walk bridge for Kokoro playback.")
            }
            if (response as? HTTPURLResponse)?.statusCode == 401 {
                throw WalkError(message:"Incorrect password. Tap the key to update it.")
            }
            let detail=(try? JSONSerialization.jsonObject(with:data) as? [String:String])?["detail"]
            throw WalkError(message:detail ?? "Check Tailscale and your Walk password.")
        }
        return data
    }
}

private final class NoBridgeRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

@MainActor private final class WatchSpeechBackgroundGuard {
    static let shared = WatchSpeechBackgroundGuard()
    private var taskID: UIBackgroundTaskIdentifier = .invalid
    private var idleTask: Task<Void, Never>?

    func hold() {
        idleTask?.cancel()
        idleTask = nil
        if taskID == .invalid {
            taskID = UIApplication.shared.beginBackgroundTask(withName: "Walk Watch Kokoro Speech") { [weak self] in
                Task { @MainActor in self?.endNow() }
            }
        }
        scheduleRelease()
    }

    func releaseSoon() {
        guard taskID != .invalid else { return }
        scheduleRelease()
    }

    private func scheduleRelease() {
        idleTask?.cancel()
        idleTask = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(30)) }
            catch { return }
            self?.endNow()
        }
    }

    private func endNow() {
        idleTask?.cancel()
        idleTask = nil
        guard taskID != .invalid else { return }
        let current = taskID
        taskID = .invalid
        UIApplication.shared.endBackgroundTask(current)
    }
}

actor WatchSpeechRelay {
    static let shared = WatchSpeechRelay()
    private var cache: [(id: String, data: Data)] = []
    private var inFlight: [String: Task<Data, Error>] = [:]

    func prewarm(_ id: String) async {
        guard UUID(uuidString: id) != nil else { return }
        guard cachedData(for: id) == nil, inFlight[id] == nil else { return }
        _ = await ensureJob(for: id)
    }

    func chunk(_ packet: [String: String]) async throws -> Data {
        guard UUID(uuidString: packet["token"] ?? "") != nil,
              let id = packet["id"], UUID(uuidString: id) != nil,
              let offset = Int(packet["offset"] ?? ""), offset >= 0 else {
            throw WalkError(message: "Invalid speech request.")
        }
        await WatchSpeechBackgroundGuard.shared.hold()

        let encoder = JSONEncoder()
        let audio: Data
        if let cached = cachedData(for: id) {
            audio = cached
        } else {
            let job = await ensureJob(for: id)
            let waited: Result<Data, Error>? = await withTaskGroup(of: Result<Data, Error>?.self) { group in
                group.addTask {
                    do { return .success(try await job.value) }
                    catch { return .failure(error) }
                }
                group.addTask {
                    do { try await Task.sleep(for: .milliseconds(3500)) }
                    catch { return nil }
                    return nil
                }
                let first = await group.next() ?? nil
                group.cancelAll()
                return first
            }
            guard let waited else {
                return try encoder.encode(WatchSpeechChunk(bytes: nil, next: 0))
            }
            audio = try waited.get()
        }

        guard offset < audio.count else { throw WalkError(message: "Invalid audio position.") }
        let end = min(offset + 16_384, audio.count)
        let next = end == audio.count ? 0 : end
        if next == 0 && inFlight.isEmpty {
            await WatchSpeechBackgroundGuard.shared.releaseSoon()
        }
        return try encoder.encode(WatchSpeechChunk(
            bytes: audio.subdata(in: offset..<end), next: next
        ))
    }

    private func cachedData(for id: String) -> Data? {
        cache.first(where: { $0.id == id })?.data
    }

    private func storeCache(id: String, data: Data) {
        cache.removeAll { $0.id == id }
        cache.append((id: id, data: data))
        if cache.count > 8 { cache.removeFirst(cache.count - 8) }
    }

    private func ensureJob(for id: String) async -> Task<Data, Error> {
        if let existing = inFlight[id] { return existing }
        await WatchSpeechBackgroundGuard.shared.hold()
        let desktop = PhoneAPI.base
        let voiceBridge = PhoneAPI.speechBridge(for: desktop)
        let job = Task<Data, Error> {
            do {
                let audio = try await Self.prepare(id, desktop: desktop, voiceBridge: voiceBridge)
                await self.finishJob(id: id, audio: audio)
                return audio
            } catch {
                await self.finishJob(id: id, audio: nil)
                throw error
            }
        }
        inFlight[id] = job
        return job
    }

    private func finishJob(id: String, audio: Data?) {
        if let audio {
            storeCache(id: id, data: audio)
        }
        inFlight.removeValue(forKey: id)
        if inFlight.isEmpty {
            Task { await WatchSpeechBackgroundGuard.shared.releaseSoon() }
        }
    }

    private static func prepare(_ id: String, desktop: URL, voiceBridge: URL) async throws -> Data {
        let answer = desktop.appendingPathComponent("api/wrist").appendingPathComponent(id)
        var text = ""
        var offset = 0
        repeat {
            try Task.checkCancellation()
            let url = answer.appending(queryItems: [.init(name: "offset", value: String(offset))])
            let page = try JSONDecoder().decode(Page.self, from: await PhoneAPI.request(url))
            guard page.next == 0 || page.next > offset else { throw WalkError(message: "Invalid answer position.") }
            text += page.body
            guard text.unicodeScalars.count <= 32_000 else { throw WalkError(message: "This answer is too long for Kokoro playback.") }
            offset = page.next
        } while offset > 0
        return try await PhoneAPI.kokoroAudio(text, on: voiceBridge)
    }
}

@main struct WalkPhone: App {
    @State private var password = ""
    @State private var refreshID = UUID()
    @State private var failed = false
    @State private var editingPassword = !PhoneAPI.hasWindowsPassword
    @State private var editingBridge = PhoneAPI.configuredWindows == nil
    @State private var bridgeAddress = PhoneAPI.configuredWindows?.absoluteString ?? ""
    @State private var bridgeError = ""
    @State private var sheet: WalkRoute?
    @AppStorage(WalkRoute.preference) private var requestedRoute = ""
    @State private var needsWatchDictationPermission = PhoneDictation.needsPermission
    @State private var watchDictationPermissionDenied = false
    @State private var needsMicrophonePermission = AVAudioApplication.shared.recordPermission != .granted
    @State private var microphonePermissionDenied = AVAudioApplication.shared.recordPermission == .denied
    @State private var localCapabilityNotice = LocalWalk.capabilityNotice
    @Environment(\.scenePhase) private var scenePhase
    @AppStorage("useMac") private var useMac = false
    @AppStorage("walkProvider") private var provider = "codex"
    @AppStorage("pocketWalkMode") private var pocketWalkMode = false
    @AppStorage("walkEarconsEnabled") private var earconsEnabled = true
    @AppStorage("walkAutoSendPause") private var autoSendPause = false
    @AppStorage("walkPlaybackMode") private var playbackMode = "full"
    @State private var pendingMacPairing: MacPairing?
    init() {
        _ = MacPairing.current
        _ = Link.shared
        WalkShortcuts.updateAppShortcutParameters()
        #if DEBUG
        if ProcessInfo.processInfo.environment["WALK_OPEN_RECENT"] == "1" {
            _sheet = State(initialValue: .recent)
        }
        if ProcessInfo.processInfo.environment["WALK_CHECK_LOCAL"] == "1" {
            if #available(iOS 26.0, *) {
                Task {
                    let available = SystemLanguageModel.default.isAvailable
                    print("Walk on-device model available: \(available)")
                    guard available else { return }
                    do {
                        let result = try await LanguageModelSession().respond(to: "Reply with the words blue lantern.").content
                        print("Walk on-device response check: \(result.localizedCaseInsensitiveContains("blue lantern"))")
                    } catch {
                        print("Walk on-device response check failed: \((error as NSError).domain) \((error as NSError).code)")
                    }
                }
            }
        }
        if ProcessInfo.processInfo.environment["WALK_CHECK"] == "1" {
            Task {
                do {
                    let data = try await PhoneAPI.send(["action": "inbox"])
                    let answers = try JSONDecoder().decode([Answer].self, from: data)
                    print("Walk check mac=\(PhoneAPI.base != PhoneAPI.windows) answers=\(answers.count)")
                    for name in ["codex", "claude", "antigravity-desktop"] {
                        let response = try await PhoneAPI.request(PhoneAPI.base.appendingPathComponent("api/desktop/\(name)"))
                        let rows = try JSONDecoder().decode([DesktopList.ThreadRow].self, from: response)
                        print("Walk check \(name) count=\(rows.count)")
                    }
                } catch { print("Walk check error \((error as NSError).domain) \((error as NSError).code)") }
            }
        }
        #endif
    }
    var body: some Scene {
        WindowGroup {
            NavigationStack {
                VStack {
                    if MacPairing.current != nil {
                        Picker("Computer", selection: $useMac) {
                            Text("Mac").tag(true)
                            Text("Windows").tag(false)
                        }.pickerStyle(.segmented).padding(.horizontal)
                        .onChange(of: useMac) { refreshID = UUID() }
                    }
                    if editingBridge && !useMac {
                        HStack {
                            TextField("HTTPS bridge address", text: $bridgeAddress)
                                .textFieldStyle(.roundedBorder).autocorrectionDisabled()
                                .textInputAutocapitalization(.never).keyboardType(.URL)
                            Button("Save address") {
                                guard let address = PhoneAPI.bridgeURL(bridgeAddress) else {
                                    bridgeError = "Enter an HTTPS address without a path or login details."
                                    return
                                }
                                UserDefaults.standard.set(address.absoluteString, forKey: PhoneAPI.bridgeAddressPreference)
                                bridgeError = ""
                                editingBridge = false
                                password = ""
                                failed = false
                                editingPassword = !PhoneAPI.hasWindowsPassword
                                refreshID = UUID()
                            }.disabled(bridgeAddress.isEmpty)
                        }.padding(.horizontal)
                        if !bridgeError.isEmpty { Text(bridgeError).font(.caption) }
                    }
                    if editingPassword && !editingBridge && !useMac {
                        HStack {
                            SecureField("Desktop Walk password", text: $password)
                                .textContentType(.password).textFieldStyle(.roundedBorder)
                            Button("Save") {
                                failed = !PhoneAPI.save(password)
                                if !failed {
                                    password = ""
                                    editingPassword = false
                                    refreshID = UUID()
                                }
                            }.disabled(password.isEmpty)
                        }.padding(.horizontal)
                        if failed { Text("Could not save to Keychain.") }
                    }
                    if needsWatchDictationPermission {
                        Button("Enable Watch dictation") {
                            Task {
                                let allowed = await PhoneDictation.requestPermission()
                                needsWatchDictationPermission = !allowed
                                watchDictationPermissionDenied = !allowed
                            }
                        }
                        if watchDictationPermissionDenied {
                            Text("Allow Speech Recognition for Walk in iPhone Settings.")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }
                    if needsMicrophonePermission {
                        if microphonePermissionDenied {
                            Text("Allow Microphone access for Walk in iPhone Settings to dictate replies.")
                                .font(.caption)
                                .foregroundStyle(.orange)
                                .padding(.horizontal)
                        } else {
                            Button("Enable microphone access") {
                                Task {
                                    let allowed = await AVAudioApplication.requestRecordPermission()
                                    needsMicrophonePermission = !allowed
                                    microphonePermissionDenied = !allowed
                                }
                            }
                        }
                    }
                    if let notice = localCapabilityNotice {
                        Text(notice)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .padding(.horizontal)
                    }
                    HStack {
                        Button("Ask Walk", systemImage: "waveform") {
                            AnswerSpeaker.shared.stop()
                            sheet = .walk
                        }.buttonStyle(.borderedProminent)
                        Button("Conversations", systemImage: "bubble.left.and.bubble.right") {
                            AnswerSpeaker.shared.stop()
                            sheet = .conversations
                        }.buttonStyle(.bordered).disabled((editingBridge || editingPassword) && !useMac)
                        Button("New Chat", systemImage: "square.and.pencil") {
                            AnswerSpeaker.shared.stop()
                            sheet = .project
                        }.buttonStyle(.bordered).disabled((editingBridge || editingPassword) && !useMac)
                    }
                    .padding(.horizontal)
                    Inbox(isCoveredBySheet: sheet != nil).id(refreshID)
                }
                .onChange(of: scenePhase, initial: true) { _, phase in
                    if phase == .active {
                        needsWatchDictationPermission = PhoneDictation.needsPermission
                        let mic = AVAudioApplication.shared.recordPermission
                        needsMicrophonePermission = mic != .granted
                        microphonePermissionDenied = mic == .denied
                        localCapabilityNotice = LocalWalk.capabilityNotice
                        if let pending = MacPairing.consumePendingImport() {
                            pendingMacPairing = pending
                        }
                    }
                }
                .alert(
                    "Replace Paired Mac?",
                    isPresented: Binding(
                        get: { pendingMacPairing != nil },
                        set: { if !$0 { pendingMacPairing = nil } }
                    ),
                    presenting: pendingMacPairing
                ) { pair in
                    Button("Pair", role: .destructive) {
                        MacPairing.acceptPendingImport(pair)
                        pendingMacPairing = nil
                        refreshID = UUID()
                    }
                    Button("Cancel", role: .cancel) {
                        pendingMacPairing = nil
                    }
                } message: { pair in
                    Text("Host: \(pair.url.host ?? pair.url.absoluteString)\nFingerprint: \(pair.fingerprint)")
                }
                .task(id: scenePhase) {
                    guard scenePhase == .active else { return }
                    await PhoneWatchReplies.shared.pollWhileForeground()
                }
                .onChange(of: requestedRoute, initial: true) { _, value in
                    guard let route = WalkRoute(rawValue: value) else { return }
                    sheet = route == .answers ? nil : route
                    requestedRoute = ""
                }
                .toolbar {
                    ToolbarItem(placement: .topBarLeading) {
                        Menu("Walk settings", systemImage: "gearshape") {
                            Toggle("Pocket Walk Mode (keep awake in background)", isOn: $pocketWalkMode)
                            Toggle("Audio earcons", isOn: $earconsEnabled)
                            Toggle("Auto-send on pause", isOn: $autoSendPause)
                            Picker("Speech length", selection: $playbackMode) {
                                Text("Full answer").tag("full")
                                Text("Brief TL;DR").tag("brief")
                            }
                            Divider()
                            ShortcutsLink()
                            if !useMac {
                                Divider()
                                Button("Bridge address") { editingBridge = true }
                                Button("Password") {
                                    password = ""
                                    editingPassword = true
                                }.disabled(PhoneAPI.configuredWindows == nil)
                            }
                        }
                    }
                }
                .sheet(item: $sheet, onDismiss: { refreshID = UUID() }) { route in
                    switch route {
                    case .walk: LocalWalkView()
                    case .conversations: DesktopList()
                    case .project: NewConversation()
                    case .answers: EmptyView()
                    case .recent: RecentWalkConversation()
                    }
                }
            }
        }
        .backgroundTask(.appRefresh(PhoneWatchReplies.taskID)) {
            await PhoneWatchReplies.shared.backgroundRefresh()
        }
    }
}

struct NewConversation: View {
    @AppStorage("walkProvider") private var provider = "codex"
    struct Projects: Decodable {
        let workspaces: [String]
        let last_project: String?
    }
    private let desktop = PhoneAPI.base
    private var lastKey: String { "lastWalkProject." + desktop.absoluteString }
    @State private var sortingProjects = false
    struct Created: Decodable {
        struct Session: Decodable { let id: String }
        let session: Session
    }
    @Environment(\.dismiss) private var dismiss
    @State private var projects: [String] = []
    @State private var project = ""
    @State private var filter = ""
    @State private var choosing = false
    @State private var prompt = ""
    @State private var status = ""
    @State private var sending = false
    @State private var sessionID: String?
    @State private var requestID = UUID().uuidString
    @State private var voiceCapture = PhoneVoiceCapture()
    @State private var opened: DesktopList.Opened?

    var body: some View {
        NavigationStack {
            Form {
                Picker("Provider", selection: $provider) {
                    Text("Codex").tag("codex")
                    Text("Claude Code").tag("claude")
                    Text("Antigravity").tag("antigravity-desktop")
                }
                .pickerStyle(.segmented)
                .disabled(sending || sessionID != nil)
                Button {
                    filter = ""
                    choosing = true
                } label: {
                    LabeledContent("Project", value: project.isEmpty ? "Choose a project" : project)
                }.disabled(sending || sessionID != nil || projects.isEmpty)
                PhoneVoiceInput(title: "Dictate prompt", text: $prompt,
                                onSend: { Task { await send() } }, capture: voiceCapture)
                    .disabled(sending)
                Button("Send", action: { Task { await send() } })
                    .disabled(sending || voiceCapture.isListening || project.isEmpty || prompt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                if sending { ProgressView("Waiting for a reply…") }
                if !status.isEmpty { Text(status) }
            }
            .navigationDestination(isPresented: $choosing) {
                List {
                    PhoneVoiceInput(title: "Find a project by voice", text: $filter)
                    ForEach(projects.filter { VoiceSearch.matches($0, query: filter) }, id: \.self) { name in
                        Button(name) {
                            project = name
                            choosing = false
                        }
                    }
                }
                .navigationTitle("Projects")
                .disabled(sortingProjects)
                .overlay { if sortingProjects { ProgressView("Sorting by recent changes...").padding().background(.regularMaterial, in: RoundedRectangle(cornerRadius: 12)) } }
                .task { await orderProjects() }
            }
            .navigationTitle("New conversation")
            .navigationBarTitleDisplayMode(.inline)
            .navigationDestination(item: $opened) { chat in
                ConversationHistory(session: chat.session, provider: chat.thread.isEmpty ? nil : provider,
                                    thread: chat.thread.isEmpty ? nil : chat.thread, title: chat.title ?? "Conversation",
                                    autoplayOnOpen: true)
            }
            .interactiveDismissDisabled(sending)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Close") { dismiss() }.disabled(sending)
                }
            }
            .task {
                do {
                    let data = try await PhoneAPI.request(desktop.appendingPathComponent("api/state"))
                    let state = try JSONDecoder().decode(Projects.self, from: data)
                    projects = state.workspaces
                    if project.isEmpty {
                        let saved = UserDefaults.standard.string(forKey: lastKey)
                        project = [saved, state.last_project].compactMap { $0 }.first { projects.contains($0) } ?? ""
                    }
                    if projects.isEmpty { status = "No projects found on the desktop." }
                    else { await orderProjects() }
                } catch { status = error.localizedDescription }
            }
        }
    }

    @MainActor func orderProjects() async {
        guard !sortingProjects else { return }
        sortingProjects = true
        defer { sortingProjects = false }
        do {
            let data = try await PhoneAPI.request(desktop.appendingPathComponent("api/mobile/projects"), timeout: 45)
            projects = try JSONDecoder().decode(Projects.self, from: data).workspaces
            if !sending && !projects.contains(project) { project = "" }
        } catch {
            if !Task.isCancelled { status = "Recent changes unavailable. Showing the original project list." }
        }
    }

    @MainActor func send() async {
        guard !sending, !prompt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        guard !project.isEmpty else { status = "Choose a project before sending."; return }
        guard desktop == PhoneAPI.base else { status = "Desktop changed. Reopen New Conversation."; return }
        sending = true
        status = ""
        defer { sending = false }
        do {
            if provider != "codex" || PhoneAPI.base != PhoneAPI.windows {
                let data = try await PhoneAPI.request(PhoneAPI.base.appendingPathComponent("api/desktop/turn"),
                    body: ["provider": provider, "project": project, "prompt": prompt, "request_id": requestID], timeout: 330)
                UserDefaults.standard.set(project, forKey: lastKey)
                opened = try JSONDecoder().decode(DesktopList.Opened.self, from: data)
                return
            }
            let endpoint = PhoneAPI.base.appendingPathComponent("api/direct/sessions")
            if sessionID == nil {
                let data = try await PhoneAPI.request(endpoint, body: ["cwd": project, "title": String(prompt.prefix(60))], timeout: 60)
                sessionID = try JSONDecoder().decode(Created.self, from: data).session.id
            }
            guard let id = sessionID, UUID(uuidString: id) != nil else {
                throw WalkError(message: "Invalid conversation ID.")
            }
            _ = try await PhoneAPI.request(endpoint.appendingPathComponent(id).appendingPathComponent("turns"),
                                           body: ["prompt": prompt, "request_id": requestID], timeout: 300)
            UserDefaults.standard.set(project, forKey: lastKey)
            opened = DesktopList.Opened(session: id, thread: "", title: "Conversation")
        } catch {
            status = error.localizedDescription + " Your prompt is saved here — tap Send to retry."
        }
    }
}

struct DesktopList: View {
    struct ThreadRow: Decodable, Identifiable {
        let id, title, project: String
        let updated: TimeInterval
    }
    struct Opened: Decodable, Hashable {
        let session, thread: String
        let title: String?
    }
    @AppStorage("walkProvider") private var provider = "codex"
    @Environment(\.dismiss) private var dismiss
    @State private var threads: [ThreadRow] = []
    @State private var filter = ""
    @State private var status = ""
    @State private var loading = false
    @State private var opened: Opened?
    var endpoint: URL { PhoneAPI.base.appendingPathComponent("api/desktop/\(provider)") }

    var body: some View {
        NavigationStack {
            List {
                Picker("Provider", selection: $provider) {
                    Text("Codex").tag("codex")
                    Text("Claude Code").tag("claude")
                    Text("Antigravity").tag("antigravity-desktop")
                }
                .pickerStyle(.segmented)
                .onChange(of: provider) { _, _ in
                    threads = []
                    status = ""
                    Task { await refresh() }
                }
                PhoneVoiceInput(title: "Find a conversation by voice", text: $filter)
                if loading { ProgressView() }
                if !status.isEmpty { Text(status) }
                ForEach(threads.filter { VoiceSearch.matches($0.title + " " + $0.project, query: filter) }) { row in
                    Button { Task { await open(row) } } label: {
                        VStack(alignment: .leading) {
                            Text(row.title).lineLimit(3).foregroundStyle(.primary)
                            HStack {
                                Text(row.project)
                                Spacer()
                                Text(Date(timeIntervalSince1970: row.updated), style: .relative)
                            }.font(.caption).foregroundStyle(.secondary)
                        }
                    }.disabled(loading)
                }
            }
            .navigationTitle("Conversations")
            .toolbar { Button("Done") { dismiss() } }
            .navigationDestination(item: $opened) { item in
                ConversationHistory(session: item.session, provider: provider, thread: item.thread,
                                    title: item.title ?? "Conversation")
            }
            .refreshable { await refresh() }
            .task { await refresh() }
        }
    }

    @MainActor func refresh() async {
        guard !loading else { return }
        loading = true
        defer { loading = false }
        do {
            threads = try JSONDecoder().decode([ThreadRow].self, from: await PhoneAPI.request(endpoint, timeout: 60))
            status = threads.isEmpty ? "No desktop conversations found for this provider." : ""
        } catch { status = error.localizedDescription }
    }

    @MainActor func open(_ row: ThreadRow) async {
        loading = true
        defer { loading = false }
        do {
            opened = try JSONDecoder().decode(Opened.self, from: await PhoneAPI.request(endpoint.appendingPathComponent(row.id), timeout: 60))
        } catch { status = error.localizedDescription }
    }
}
