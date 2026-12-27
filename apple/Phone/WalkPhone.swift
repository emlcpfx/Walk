import AppIntents
import AVFoundation
import FoundationModels
import SwiftUI

@main struct WalkPhone: App {
    @State private var feed = WalkFeedStore()
    @State private var password = ""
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
    @AppStorage("pocketWalkMode") private var pocketWalkMode = true
    @AppStorage("walkEarconsEnabled") private var earconsEnabled = true
    @AppStorage("walkAutoSendPause") private var autoSendPause = false
    @AppStorage("walkPlaybackMode") private var playbackMode = "full"
    @State private var pendingMacPairing: MacPairing?
    @State private var showingPairingAlert = false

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
                VStack(spacing: 8) {
                    if MacPairing.current != nil {
                        Picker("Computer", selection: $useMac) {
                            Text("Mac").tag(true)
                            Text("Windows").tag(false)
                        }
                        .pickerStyle(.segmented)
                        .padding(.horizontal)
                        .onChange(of: useMac) {
                            feed.resetForBridgeSwitch()
                        }
                    }
                    if editingBridge && !useMac {
                        HStack {
                            TextField("HTTPS bridge address", text: $bridgeAddress)
                                .textFieldStyle(.roundedBorder)
                                .autocorrectionDisabled()
                                .textInputAutocapitalization(.never)
                                .keyboardType(.URL)
                            Button("Save address", action: saveBridgeAddress)
                                .disabled(bridgeAddress.isEmpty)
                        }
                        .padding(.horizontal)
                        if !bridgeError.isEmpty {
                            Text(bridgeError).font(.caption)
                        }
                    }
                    if editingPassword && !editingBridge && !useMac {
                        HStack {
                            SecureField("Desktop Walk password", text: $password)
                                .textContentType(.password)
                                .textFieldStyle(.roundedBorder)
                            Button("Save", action: savePassword)
                                .disabled(password.isEmpty)
                        }
                        .padding(.horizontal)
                        if failed {
                            Text("Could not save to Keychain.")
                        }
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
                    ViewThatFits(in: .horizontal) {
                        HStack(spacing: 10) { topActions }
                        VStack(spacing: 8) { topActions }
                    }
                    .padding(.horizontal)
                    InboxView(isCoveredBySheet: sheet != nil)
                }
                .environment(feed)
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
                .onChange(of: pendingMacPairing?.id) { _, id in
                    showingPairingAlert = id != nil
                }
                .alert(
                    "Replace Paired Mac?",
                    isPresented: $showingPairingAlert,
                    presenting: pendingMacPairing
                ) { pair in
                    Button("Pair", role: .destructive) {
                        MacPairing.acceptPendingImport(pair)
                        Link.shared.pushMacPairingIfAvailable()
                        pendingMacPairing = nil
                        feed.resetForBridgeSwitch()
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
                .sheet(item: $sheet, onDismiss: { Task { await feed.refresh() } }) { route in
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

    @ViewBuilder
    private var topActions: some View {
        Button("Ask Walk", systemImage: "waveform") {
            AnswerSpeaker.shared.stop()
            sheet = .walk
        }
        .buttonStyle(.borderedProminent)
        .frame(minHeight: 44)
        Button("Conversations", systemImage: "bubble.left.and.bubble.right") {
            AnswerSpeaker.shared.stop()
            sheet = .conversations
        }
        .buttonStyle(.bordered)
        .frame(minHeight: 44)
        .disabled((editingBridge || editingPassword) && !useMac)
        Button("New Chat", systemImage: "square.and.pencil") {
            AnswerSpeaker.shared.stop()
            sheet = .project
        }
        .buttonStyle(.bordered)
        .frame(minHeight: 44)
        .disabled((editingBridge || editingPassword) && !useMac)
    }

    private func saveBridgeAddress() {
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
        feed.resetForBridgeSwitch()
    }

    private func savePassword() {
        failed = !PhoneAPI.save(password)
        if !failed {
            password = ""
            editingPassword = false
            feed.resetForBridgeSwitch()
        }
    }
}
