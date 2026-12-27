import SwiftUI

struct InboxView: View {
    var isCoveredBySheet = false
    @Environment(WalkFeedStore.self) private var store
    @Environment(\.scenePhase) private var scenePhase
    @AppStorage("pocketWalkMode") private var pocketWalkMode = true
    private var speaker = AnswerSpeaker.shared

    var body: some View {
        @Bindable var bindableStore = store
        List {
            if !store.status.isEmpty {
                Text(store.status)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
            Section("Recent recaps") {
                if store.visibleConversations.isEmpty && !store.loading && store.status.isEmpty {
                    if !store.answers.isEmpty && !store.hiddenAnswerIDs.isEmpty {
                        ContentUnavailableView {
                            Label("All Recaps Hidden", systemImage: "archivebox")
                        } description: {
                            Text("Restore hidden recaps to hear or open them again.")
                        } actions: {
                            Button("Restore hidden", action: store.restoreHidden)
                        }
                    } else {
                        ContentUnavailableView(
                            "No Recaps Yet",
                            systemImage: "dot.radiowaves.left.and.right",
                            description: Text("Finished Codex and Claude turns appear here automatically. Tap Ask Walk or New Chat to start.")
                        )
                    }
                }
                ForEach(store.visibleConversations) { answer in
                    NavigationLink(value: answer) {
                        VStack(alignment: .leading, spacing: 4) {
                            HStack(spacing: 6) {
                                if answer.listenedAt == nil {
                                    Circle()
                                        .fill(Color.accentColor)
                                        .frame(width: 8, height: 8)
                                        .accessibilityLabel("Unread")
                                }
                                if let provider = answer.provider, !provider.isEmpty {
                                    Text(provider.capitalized)
                                        .font(.caption.bold())
                                        .foregroundStyle(.secondary)
                                }
                                Text(answer.project ?? answer.title)
                                    .font(.caption)
                                    .foregroundStyle(.cyan)
                                    .lineLimit(1)
                                Spacer(minLength: 4)
                                if speaker.selectedID == answer.id && (speaker.isPlaying || speaker.isPreparing) {
                                    Image(systemName: "waveform")
                                        .font(.caption)
                                        .foregroundStyle(Color.accentColor)
                                        .accessibilityLabel("Playing")
                                } else {
                                    Text(WalkFeedStore.formattedTimestamp(answer.date))
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                }
                            }
                            Text(answer.body)
                                .font(.subheadline)
                                .lineLimit(2)
                        }
                    }
                    .swipeActions(edge: .leading, allowsFullSwipe: true) {
                        let isActive = speaker.selectedID == answer.id && speaker.isPlaying
                        Button {
                            store.toggleAudio(for: answer)
                        } label: {
                            Label(isActive ? "Pause" : "Listen",
                                  systemImage: isActive ? "pause.fill" : "play.fill")
                        }
                        .tint(.accentColor)
                    }
                    .swipeActions(edge: .trailing, allowsFullSwipe: true) {
                        Button(role: .destructive) {
                            store.hide(answer)
                        } label: {
                            Label("Hide", systemImage: "archivebox")
                        }
                    }
                }
            }
        }
        .safeAreaInset(edge: .bottom) {
            let active = store.activeCard
            LiveFeedCard(
                active: active,
                pocketWalkMode: $pocketWalkMode,
                isListening: store.voice.isListening,
                isRecording: store.voice.isRecording,
                isSending: store.quickSending,
                isPreparing: speaker.isPreparing,
                isPlaying: speaker.isPlaying,
                isPaused: speaker.isPaused,
                speakerError: speaker.error,
                quickDraft: store.quickDraft,
                quickStatus: store.quickStatus,
                queuedCount: store.autoplayQueue.count,
                playButtonTitle: active.map { speaker.buttonTitle(for: $0.id) } ?? "Listen",
                playButtonIcon: active.map { speaker.buttonIcon(for: $0.id) } ?? "speaker.wave.2",
                rateLabel: speaker.rateLabel,
                onToggleMic: {
                    guard let active else { return }
                    store.toggleMic(for: active)
                },
                onTogglePlay: {
                    guard let active else { return }
                    store.voice.stop()
                    store.toggleAudio(for: active)
                },
                onSkipBackward: { speaker.skipBackward(10) },
                onCycleRate: { speaker.cycleRate() },
                onNext: { store.skipToNextQueued() }
            )
        }
        .refreshable { await store.refresh() }
        .navigationTitle("Walk")
        .navigationDestination(for: Answer.self) { answer in
            ConversationHistory(session: answer.session, replyTo: answer, title: answer.title,
                                autoplayOnOpen: speaker.selectedID != answer.id)
        }
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                HStack(spacing: 12) {
                    if !store.hiddenAnswerIDs.isEmpty {
                        Button("Restore hidden", systemImage: "arrow.uturn.backward", action: store.restoreHidden)
                            .labelStyle(.iconOnly)
                    }
                    Button("Refresh", systemImage: "arrow.clockwise") {
                        Task { await store.refresh() }
                    }
                    .labelStyle(.iconOnly)
                    .disabled(store.loading)
                }
            }
        }
        .task(id: store.canRunVoiceLoop) {
            guard store.canRunVoiceLoop else { return }
            while !Task.isCancelled {
                await store.refresh()
                do { try await Task.sleep(for: .seconds(2)) }
                catch { return }
            }
        }
        .onAppear {
            store.isVisible = true
            store.isCoveredBySheet = isCoveredBySheet
            store.scenePhase = scenePhase
            store.attachRemoteHandlers()
        }
        .onDisappear {
            store.isVisible = false
            store.voice.stop()
            store.detachRemoteHandlers()
        }
        .onChange(of: isCoveredBySheet) { _, covered in
            store.isCoveredBySheet = covered
        }
        .onChange(of: scenePhase, initial: true) { _, phase in
            store.scenePhase = phase
        }
        .onChange(of: store.voice.isListening) { _, listening in
            bindableStore.handleListeningChanged(listening)
        }
        .onChange(of: speaker.isPlaying) { _, playing in
            store.handleSpeakerPlayingChanged(playing)
        }
        .onChange(of: speaker.isPreparing || store.quickSending) {
            store.updateIdleTimer()
        }
        .onChange(of: speaker.finishedSequence) {
            store.handleSpeakerFinished()
        }
    }
}
