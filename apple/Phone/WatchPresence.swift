import Foundation
import Observation
import UIKit

@MainActor @Observable final class WatchPresence {
    static let shared = WatchPresence()
    private var activeUntil: ContinuousClock.Instant?
    var onWristBecameActive: (() -> Void)?

    var isActiveOnWrist: Bool {
        guard UIApplication.shared.applicationState != .active else { return false }
        return activeUntil.map { ContinuousClock.now < $0 } ?? false
    }

    func noteActivity(active: Bool = true) {
        if active {
            activeUntil = ContinuousClock.now + .seconds(5)
            onWristBecameActive?()
        } else {
            activeUntil = nil
        }
    }
}
