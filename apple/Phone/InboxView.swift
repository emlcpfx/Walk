import SwiftUI

struct InboxView: View {
    var isCoveredBySheet = false
    @Environment(WalkFeedStore.self) private var store
    @Environment(\.scenePhase) private var scenePhase
    @AppStorage("pocketWalkMode") private var pocketWalkMode = true
    @AppStorage("walkProviderFilter") private var providerFilter = ""
    @State private var searchQuery = ""
    @State private var openedThread: PhoneAPI.OpenedConversation?
    private var speaker = AnswerSpeaker.shared

    var body: some View {
        @Bindable var bindableStore = store
        let conversations = store.unifiedConversations(providerFilter: providerFilter, query: searchQuery)

        List {
            if !store.status.isEmpty {
                Text(store.status)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }

            Picker("Provider", selection: $providerFilter) {
                Text("All").tag("")
                ForEach(WalkProvider.allCases) { provider in
                    Text(provider.label).tag(provider.rawValue)
                }
            }
            .pickerStyle(.segmented)
            .listRowInsets(EdgeInsets(top: 6, leading: 16, bottom: 6, trailing: 16))
            .listRowBackground(Color.clear)

            Section {
                if conversations.isEmpty && !store.loading && !store.catalogLoading && store.status.isEmpty {
                    emptyState
                } else {
                    ForEach(conversations) { item in
                        conversationRow(item)
                    }
                }
            } header: {
                HStack {
                    Text("Conversations")
                    if store.catalogLoading && conversations.isEmpty {
                        ProgressView()
                            .controlSize(.mini)
                    }
                }
            }
        }
        .searchable(text: $searchQuery, placement: .navigationBarDrawer(displayMode: .automatic), prompt: "Search conversations")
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
        .refreshable {
            await refreshAll()
        }
        .navigationTitle("Walk")
        .navigationDestination(for: Answer.self) { answer in
            ConversationHistory(
                session: answer.session,
                provider: answer.provider,
                thread: answer.externalSessionID,
                replyTo: answer,
                title: answer.title,
                autoplayOnOpen: speaker.selectedID != answer.id
            )
        }
        .navigationDestination(for: UnifiedConversation.self) { item in
            if let answer = item.answer {
                ConversationHistory(
                    session: answer.session,
                    provider: item.desktopThread?.provider ?? answer.provider,
                    thread: item.desktopThread?.id ?? answer.externalSessionID,
                    replyTo: answer,
                    title: item.title,
                    autoplayOnOpen: speaker.selectedID != answer.id
                )
            }
        }
        .navigationDestination(item: $openedThread) { opened in
            ConversationHistory(
                session: opened.session,
                provider: opened.provider,
                thread: opened.thread,
                title: opened.title ?? "Conversation"
            )
        }
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                HStack(spacing: 12) {
                    if !store.hiddenAnswerIDs.isEmpty {
                        Button("Restore hidden", systemImage: "arrow.uturn.backward", action: store.restoreHidden)
                            .labelStyle(.iconOnly)
                    }
                    Button("Refresh", systemImage: "arrow.clockwise") {
                        Task { await refreshAll() }
                    }
                    .labelStyle(.iconOnly)
                    .disabled(store.loading && store.catalogLoading)
                }
            }
        }
        .task(id: store.canRunVoiceLoop) {
            guard store.canRunVoiceLoop else { return }
            var tick = 0
            while !Task.isCancelled {
                await store.refresh()
                if tick % 15 == 0 {
                    await store.refreshCatalog()
                }
                tick += 1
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

    @ViewBuilder
    private var emptyState: some View {
        if !searchQuery.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            ContentUnavailableView.search(text: searchQuery)
        } else if !providerFilter.isEmpty {
            ContentUnavailableView {
                Label("No \(WalkProvider.displayName(providerFilter) ?? "Matching") Conversations",
                      systemImage: "bubble.left.and.bubble.right")
            } description: {
                Text("Switch back to All or start a new chat.")
            } actions: {
                Button("Show All") { providerFilter = "" }
            }
        } else if !store.answers.isEmpty && !store.hiddenAnswerIDs.isEmpty {
            ContentUnavailableView {
                Label("All Recaps Hidden", systemImage: "archivebox")
            } description: {
                Text("Restore hidden recaps to hear or open them again.")
            } actions: {
                Button("Restore hidden", action: store.restoreHidden)
            }
        } else {
            ContentUnavailableView(
                "No Conversations Yet",
                systemImage: "dot.radiowaves.left.and.right",
                description: Text("Codex, Claude, and Antigravity conversations appear here automatically. Tap Ask Walk or New Chat to start.")
            )
        }
    }

    @ViewBuilder
    private func conversationRow(_ item: UnifiedConversation) -> some View {
        if let answer = item.answer {
            NavigationLink(value: item) {
                rowContent(item)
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
        } else if let thread = item.desktopThread {
            Button {
                Task {
                    if let opened = await store.openDesktopThread(thread) {
                        openedThread = opened
                    }
                }
            } label: {
                rowContent(item)
            }
            .disabled(store.openingThreadID != nil)
        }
    }

    private func rowContent(_ item: UnifiedConversation) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                if item.isUnread {
                    Circle()
                        .fill(Color.accentColor)
                        .frame(width: 8, height: 8)
                        .accessibilityLabel("Unread")
                }
                if let providerLabel = item.providerLabel {
                    Text(providerLabel)
                        .font(.caption.bold())
                        .foregroundStyle(.secondary)
                }
                if let project = item.project, !project.isEmpty {
                    Text(project)
                        .font(.caption)
                        .foregroundStyle(.cyan)
                        .lineLimit(1)
                }
                Spacer(minLength: 4)
                if let thread = item.desktopThread, store.openingThreadID == thread.id {
                    ProgressView()
                        .controlSize(.mini)
                } else if let answer = item.answer, speaker.selectedID == answer.id,
                          speaker.isPlaying || speaker.isPreparing {
                    Image(systemName: "waveform")
                        .font(.caption)
                        .foregroundStyle(Color.accentColor)
                        .accessibilityLabel("Playing")
                } else {
                    Text(WalkFeedStore.formattedEpoch(item.updatedAt, fallbackRaw: item.rawDate))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            Text(item.title)
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(.primary)
                .lineLimit(2)
            if let preview = item.preview, !preview.isEmpty {
                Text(preview)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
        }
    }

    private func refreshAll() async {
        async let inbox: Void = store.refresh()
        async let catalog: Void = store.refreshCatalog()
        _ = await (inbox, catalog)
    }
}
