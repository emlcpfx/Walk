import SwiftUI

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
    @State private var opened: PhoneAPI.OpenedConversation?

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
                .overlay {
                    if sortingProjects {
                        ProgressView("Sorting by recent changes…")
                            .padding()
                            .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 12))
                    }
                }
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
                opened = try JSONDecoder().decode(PhoneAPI.OpenedConversation.self, from: data)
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
            opened = PhoneAPI.OpenedConversation(session: id, thread: "", title: "Conversation")
        } catch {
            status = error.localizedDescription + " Your prompt is saved here — tap Send to retry."
        }
    }
}
