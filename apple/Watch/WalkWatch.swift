import SwiftUI

@main struct WalkWatch: App {
    init() { _ = Link.shared }
    var body: some Scene { WindowGroup { NavigationStack { Inbox() } } }
}
