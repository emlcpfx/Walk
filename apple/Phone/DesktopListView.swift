import SwiftUI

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
