import SwiftUI
import WatchConnectivity

@main struct WalkWatch: App {
    @State private var queue = WatchReplyQueue.shared
    @Environment(\.scenePhase) private var phase

    init() {
        _ = WatchReplyQueue.shared
        _ = Link.shared
        WristWalkShortcuts.updateAppShortcutParameters()
    }

    var body: some Scene {
        WindowGroup {
            NavigationStack(path: $queue.path) {
                List {
                    if let error = queue.error {
                        Text(error).font(.caption).foregroundStyle(.orange)
                    }
                    if let warning = queue.notificationWarning {
                        Text(warning).font(.footnote).foregroundStyle(.secondary)
                    }
                    if !queue.ready.isEmpty {
                        Section("Queue") {
                            Button("Play next (\(queue.ready.count))", systemImage: "play.fill", action: queue.openQueue)
                            ForEach(queue.ready) { answer in answerLink(answer) }
                            Button("Clear queue", role: .destructive, action: queue.clearQueue)
                                .font(.caption)
                        }
                    }
                    Section("Answers") {
                        ForEach(queue.answers) { answer in answerLink(answer) }
                        if queue.answers.isEmpty {
                            ContentUnavailableView("No Answers", systemImage: "waveform",
                                                   description: Text("Start a conversation on iPhone or wait for an agent recap."))
                        }
                    }
                    Button("Refresh") { Task { await queue.sync() } }
                    if queue.canEnableNotifications {
                        Button("Enable reply notifications") { Task { await queue.enableNotifications() } }
                    }
                }
                .navigationTitle("Walk")
                .navigationDestination(for: Answer.self) { answer in
                    Detail(answer: answer, queue: queue)
                }
            }
            .onOpenURL { url in
                guard url.scheme == "walk" else { return }
                Task {
                    await queue.sync()
                    queue.openQueue()
                }
            }
            .onChange(of: phase, initial: true) { _, value in queue.setActive(value == .active) }
            .task(id: phase) {
                guard phase == .active else { return }
                await queue.checkNotificationPermission()
                while !Task.isCancelled {
                    await queue.sync()
                    do { try await Task.sleep(for: .seconds(3)) }
                    catch { return }
                }
            }
        }
        .backgroundTask(.watchConnectivity) {
            for _ in 0..<40 {
                let session = WCSession.default
                if session.activationState == .activated && !session.hasContentPending { break }
                do { try await Task.sleep(for: .milliseconds(250)) }
                catch { break }
            }
        }
    }

    private func answerLink(_ answer: Answer) -> some View {
        Button {
            queue.openAnswer(answer)
        } label: {
            VStack(alignment: .leading, spacing: 4) {
                Text(answer.title).font(.caption).foregroundStyle(.cyan)
                Text(answer.body).lineLimit(3)
            }
        }
    }
}
