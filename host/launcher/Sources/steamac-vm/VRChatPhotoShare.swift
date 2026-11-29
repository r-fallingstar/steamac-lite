import AppKit
import CKrun
import Darwin
import Foundation

/// App menu > Export VRChat Photos to Mac…: SteamOS copies VRChat's camera photos into
/// Pictures > SteamAC VRChat Photos, then Finder opens that folder. The folder is attached as
/// the virtio-fs tag fx.photos (the guest mounts it at /run/steamac-vrchat-photos) and is the
/// guest's only writable folder on the Mac. guest/layer/usr/lib/steamac/vrchat-photos answers
/// a request file carrying a UUID with "<uuid> running|done|error <found> <processed> <copied>
/// <failed>"; results for any other UUID are ignored, and Finder only ever opens this folder.
final class VRChatPhotoShare {
    static let folderName = "SteamAC VRChat Photos"
    /// Until the guest first answers (its copier starts with the SteamOS session).
    static let answerTimeout: TimeInterval = 20
    /// Between progress updates while photos are copied (the guest sends one per second).
    static let progressTimeout: TimeInterval = 60

    let directory: URL
    private var marker: URL { directory.appendingPathComponent(".steamac-photo-export") }
    private let session = UUID().uuidString.lowercased()
    private var request: URL { directory.appendingPathComponent(".steamac-request-" + session) }
    private var result: URL { directory.appendingPathComponent(".steamac-result-" + session) }
    private(set) var attached = false
    /// The SteamOS user session has begun and SteamOS is not suspended, asleep or shutting down.
    var steamOSRunning: () -> Bool = { false }
    /// The VM window, for sheets.
    var window: () -> NSWindow? = { nil }

    private struct Export {
        let id: UUID
        let sheet: NSAlert
        let bar: NSProgressIndicator
        var answered = false
        var lastResult = ""
        var lastProgress = Date()
    }
    private enum Outcome {
        case done(found: Int, copied: Int, failed: Int)
        case guestError, noAnswer, stalled
    }
    private var pending: Export?
    private var timer: Timer?
    var busy: Bool { pending != nil }

    private init(directory: URL) { self.directory = directory }

    /// The export folder, created with its marker on first use. A file or folder of the user's
    /// with the same name is never shared.
    static func prepare() -> VRChatPhotoShare? {
        let fm = FileManager.default
        guard let pictures = fm.urls(for: .picturesDirectory, in: .userDomainMask).first else { return nil }
        let share = VRChatPhotoShare(directory: pictures.appendingPathComponent(folderName, isDirectory: true))
        do {
            if !fm.fileExists(atPath: share.directory.path) {
                try fm.createDirectory(at: share.directory, withIntermediateDirectories: false,
                                       attributes: [.posixPermissions: 0o700])
                try Data().write(to: share.marker, options: .withoutOverwriting)
            }
        } catch {
            log("photos: could not prepare the export folder: \(error)")
            return nil
        }
        guard share.folderIntact else {
            log("photos: \(share.directory.path) is not steamac Lite's export folder; not shared")
            return nil
        }
        return share
    }

    /// Before krun_set_kernel: the folder as fx.photos, and the kernel command line argument
    /// that names this boot's control files ("" when it could not be attached).
    func attach(to context: UInt32) -> String {
        let status = krun_add_virtiofs4(context, "fx.photos", directory.path, 0, false,
                                        UInt32(KRUN_SEMANTICS_LINUX_SIMPLIFIED))
        guard status == 0 else {
            log("photos: unable to attach the export folder (\(status))")
            return ""
        }
        attached = true
        return " steamac.photo_session=\(session)"
    }

    /// A real folder (no symlink) that still carries the marker: not moved, renamed or replaced.
    private var folderIntact: Bool {
        var folder = stat(), mark = stat()
        return lstat(directory.path, &folder) == 0 && (folder.st_mode & S_IFMT) == S_IFDIR
            && lstat(marker.path, &mark) == 0 && (mark.st_mode & S_IFMT) == S_IFREG
    }

    func export() {
        guard pending == nil else { return }
        guard folderIntact else {
            log("photos: export folder missing or replaced")
            Self.showUnavailable(on: window())
            return
        }
        guard steamOSRunning() else {
            log("photos: export requested while SteamOS is not running")
            Self.present(String(localized: "SteamOS is not ready"),
                         String(localized: "VRChat photos can be copied once SteamOS has started. If SteamOS is suspended or asleep, resume it first."),
                         on: window())
            return
        }
        let id = UUID()
        do {
            try? FileManager.default.removeItem(at: result)
            try Data(id.uuidString.lowercased().utf8).write(to: request, options: .atomic)
        } catch {
            log("photos: could not queue an export: \(error)")
            Self.present(String(localized: "Could not copy VRChat photos"), error.localizedDescription, on: window())
            return
        }
        log("photos: export requested")
        let sheet = NSAlert()
        sheet.messageText = String(localized: "Copying VRChat photos…")
        sheet.informativeText = String(localized: "Waiting for SteamOS…")
        let bar = NSProgressIndicator(frame: NSRect(x: 0, y: 0, width: 280, height: 16))
        bar.style = .bar
        bar.isIndeterminate = true
        bar.startAnimation(nil)
        sheet.accessoryView = bar
        // Hiding the sheet leaves the copy running; Finder or an alert still follows.
        sheet.addButton(withTitle: String(localized: "Hide"))
        if let window = window() { sheet.beginSheetModal(for: window) }
        pending = Export(id: id, sheet: sheet, bar: bar)
        timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.poll() }
    }

    private func poll() {
        guard var export = pending else { return }
        // A paused VM cannot answer: wait for it instead of reporting a stall.
        if !steamOSRunning() { export.lastProgress = Date() }
        if let text = readResult(), text != export.lastResult, let state = Self.parse(text, id: export.id) {
            export.answered = true
            export.lastResult = text
            export.lastProgress = Date()
            switch state.name {
            case "done": return finish(.done(found: state.found, copied: state.copied, failed: state.failed))
            case "error": return finish(.guestError)
            default:
                export.bar.isIndeterminate = false
                export.bar.maxValue = Double(max(state.found, 1))
                export.bar.doubleValue = Double(state.processed)
                export.sheet.informativeText = String(localized: "\(state.processed) of \(state.found)", comment: "VRChat photo export progress: photos processed of photos found")
            }
        }
        let limit = export.answered ? Self.progressTimeout : Self.answerTimeout
        if Date().timeIntervalSince(export.lastProgress) > limit { return finish(export.answered ? .stalled : .noAnswer) }
        pending = export
    }

    /// A result for request id: (state, found, processed, copied, failed).
    private static func parse(_ text: String, id: UUID) -> (name: String, found: Int, processed: Int, copied: Int, failed: Int)? {
        let parts = text.split(separator: " ").map(String.init)
        guard parts.count == 6, UUID(uuidString: parts[0]) == id, ["running", "done", "error"].contains(parts[1]) else { return nil }
        let counts = parts[2...].compactMap { Int($0) }.filter { $0 >= 0 }
        guard counts.count == 4 else { return nil }
        return (parts[1], counts[0], counts[1], counts[2], counts[3])
    }

    /// The guest writes the result file: read it as a small regular file, never through a symlink.
    private func readResult() -> String? {
        let fd = open(result.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG, (1...160).contains(info.st_size) else { return nil }
        var bytes = [UInt8](repeating: 0, count: Int(info.st_size))
        let count = bytes.withUnsafeMutableBytes { read(fd, $0.baseAddress, $0.count) }
        guard count == bytes.count else { return nil }
        return String(decoding: bytes, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func finish(_ outcome: Outcome) {
        guard let export = pending else { return }
        pending = nil
        timer?.invalidate()
        timer = nil
        // An unanswered request must not start a copy later; the result was read.
        try? FileManager.default.removeItem(at: request)
        try? FileManager.default.removeItem(at: result)
        if let parent = export.sheet.window.sheetParent { parent.endSheet(export.sheet.window) }
        let window = window()
        switch outcome {
        case .done(0, _, _):
            log("photos: no photos found")
            Self.present(String(localized: "No VRChat photos found"),
                         String(localized: "Take a photo with the VRChat camera, then try again. steamac Lite looks in VRChat's default photo folder and in the VRChat folder of SteamOS Pictures."),
                         on: window)
        case let .done(found, copied, 0):
            log("photos: \(found) found, \(copied) copied; opening \(directory.path)")
            NSWorkspace.shared.open(directory)
        case let .done(found, copied, failed):
            log("photos: \(found) found, \(copied) copied, \(failed) failed")
            Self.present(String(localized: "Some VRChat photos could not be copied"),
                         String(localized: "\(failed) of \(found) photos could not be copied. Make sure the Mac has enough free space, then try again."),
                         on: window, folder: directory)
        case .guestError:
            log("photos: SteamOS reported an error")
            Self.present(String(localized: "Could not copy VRChat photos"),
                         String(localized: "SteamOS reported an error while looking for photos. Try again. If it happens again, choose Report a Problem… in the app menu."),
                         on: window)
        case .noAnswer:
            log("photos: no answer from SteamOS within \(Int(Self.answerTimeout)) s")
            Self.present(String(localized: "SteamOS did not respond"),
                         String(localized: "Wait until SteamOS has started, then try again. If it happens again, choose Restart VM in the app menu."),
                         on: window)
        case .stalled:
            log("photos: no progress from SteamOS within \(Int(Self.progressTimeout)) s")
            Self.present(String(localized: "Copying VRChat photos stopped"),
                         String(localized: "SteamOS stopped responding while copying. The photos copied so far are in the folder."),
                         on: window, folder: directory)
        }
    }

    /// The folder could not be prepared or attached when SteamOS started, or was moved since.
    static func showUnavailable(on window: NSWindow?) {
        present(String(localized: "VRChat photo export is unavailable"),
                String(localized: "The folder Pictures > SteamAC VRChat Photos could not be used. If another file or folder has this name, rename it, then choose Restart VM in the app menu."),
                on: window)
    }

    /// An alert over the VM window; with folder, a Show in Finder button opens it.
    private static func present(_ title: String, _ message: String, on window: NSWindow?, folder: URL? = nil) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message
        alert.addButton(withTitle: String(localized: "OK"))
        if folder != nil { alert.addButton(withTitle: String(localized: "Show in Finder")) }
        let respond = { (response: NSApplication.ModalResponse) in
            if response == .alertSecondButtonReturn, let folder { NSWorkspace.shared.open(folder) }
        }
        if let window { alert.beginSheetModal(for: window, completionHandler: respond) } else { respond(alert.runModal()) }
    }
}
