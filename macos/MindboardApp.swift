import Cocoa
import WebKit
import Speech
import AVFoundation
import Security
import CommonCrypto
import SQLite3
import ApplicationServices
import UniformTypeIdentifiers

final class NativeVoiceEngine {
    enum Mode {
        case command
        case dictation
    }

    private let recognizer = SFSpeechRecognizer(locale: Locale(identifier: "en-US"))
    private let audioEngine = AVAudioEngine()
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var task: SFSpeechRecognitionTask?
    private var silenceTimer: Timer?
    private var latestTranscript: String = ""
    private var sessionGeneration: UInt64 = 0
    private var lastLevelPushAt: CFAbsoluteTime = 0
    private(set) var isListening: Bool = false
    private(set) var mode: Mode = .command

    var onPartial: ((String, Mode) -> Void)?
    var onSegmentFinal: ((String, Mode) -> Void)?
    var onFinal: ((String, Mode) -> Void)?
    var onError: ((String, Mode) -> Void)?
    var onAudioLevel: ((Double, Mode) -> Void)?

    func toggle(mode: Mode = .command) {
        if isListening {
            stopAndCommit()
        } else {
            start(mode: mode)
        }
    }

    func start(mode: Mode = .command) {
        if isListening {
            if self.mode == mode { return }
            stopInternal(commit: false)
        }
        self.mode = mode
        SFSpeechRecognizer.requestAuthorization { [weak self] auth in
            DispatchQueue.main.async {
                guard let self = self else { return }
                guard auth == .authorized else {
                    self.onError?("Allow Speech Recognition in System Settings → Privacy", mode)
                    return
                }
                AVCaptureDevice.requestAccess(for: .audio) { granted in
                    DispatchQueue.main.async {
                        if !granted {
                            self.onError?("Allow Microphone in System Settings → Privacy", mode)
                            return
                        }
                        self.beginRecording(mode: mode)
                    }
                }
            }
        }
    }

    private func beginRecording(mode: Mode) {
        stopInternal(commit: false)
        guard let recognizer = recognizer, recognizer.isAvailable else {
            onError?("Speech recognizer unavailable", mode)
            return
        }
        let inputNode = audioEngine.inputNode
        let format = inputNode.outputFormat(forBus: 0)
        guard format.sampleRate > 0 && format.channelCount > 0 else {
            onError?("No microphone input detected", mode)
            return
        }

        let req = SFSpeechAudioBufferRecognitionRequest()
        req.shouldReportPartialResults = true
        if mode == .dictation {
            req.taskHint = .dictation
            if #available(macOS 13.0, *) {
                req.addsPunctuation = true
            }
        }
        if #available(macOS 13.0, *), recognizer.supportsOnDeviceRecognition {
            req.requiresOnDeviceRecognition = true
        }
        sessionGeneration &+= 1
        let activeGen = sessionGeneration
        self.mode = mode
        self.request = req
        self.latestTranscript = ""
        self.lastLevelPushAt = 0
        self.isListening = true

        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: 1024, format: format) { [weak self] buffer, _ in
            req.append(buffer)
            guard mode == .dictation, let self = self else { return }
            let now = CFAbsoluteTimeGetCurrent()
            if now - self.lastLevelPushAt < 0.085 { return }
            self.lastLevelPushAt = now
            if let ch = buffer.floatChannelData?[0] {
                let n = Int(buffer.frameLength)
                if n > 0 {
                    var sum: Float = 0
                    let step = max(1, n / 128)
                    var count = 0
                    var i = 0
                    while i < n {
                        let s = ch[i]
                        sum += s * s
                        count += 1
                        i += step
                    }
                    let rms = sqrt(sum / Float(max(1, count)))
                    let norm = min(1.0, max(0.0, Double((rms - 0.004) * 9.5)))
                    DispatchQueue.main.async {
                        guard self.isListening, self.sessionGeneration == activeGen else { return }
                        self.onAudioLevel?(norm, mode)
                    }
                }
            }
        }
        do {
            audioEngine.prepare()
            try audioEngine.start()
        } catch {
            stopInternal(commit: false)
            onError?("Mic start failed", mode)
            return
        }

        resetSilenceTimer(delay: mode == .dictation ? 18.0 : 6.0)
        task = recognizer.recognitionTask(with: req) { [weak self] result, error in
            DispatchQueue.main.async {
                guard let self = self, self.isListening, self.sessionGeneration == activeGen else { return }
                if let res = result {
                    let txt = res.bestTranscription.formattedString.trimmingCharacters(in: .whitespacesAndNewlines)
                    if !txt.isEmpty {
                        self.latestTranscript = txt
                        self.onPartial?(txt, mode)
                        self.resetSilenceTimer(delay: mode == .dictation ? 12.0 : 1.15)
                    }
                    if res.isFinal {
                        if mode == .dictation {
                            let seg = self.latestTranscript.trimmingCharacters(in: .whitespacesAndNewlines)
                            if !seg.isEmpty {
                                self.onSegmentFinal?(seg, mode)
                            }
                            self.beginRecording(mode: .dictation)
                        } else {
                            self.stopAndCommit()
                        }
                        return
                    }
                }
                if error != nil {
                    self.stopAndCommit()
                }
            }
        }
    }

    private func resetSilenceTimer(delay: TimeInterval) {
        silenceTimer?.invalidate()
        silenceTimer = Timer.scheduledTimer(withTimeInterval: delay, repeats: false) { [weak self] _ in
            self?.stopAndCommit()
        }
    }

    func stopAndCommit() {
        stopInternal(commit: true)
    }

    func cancel() {
        stopInternal(commit: false)
    }

    private func stopInternal(commit: Bool) {
        silenceTimer?.invalidate()
        silenceTimer = nil
        sessionGeneration &+= 1
        let finalTxt = latestTranscript.trimmingCharacters(in: .whitespacesAndNewlines)
        let wasListening = isListening
        let activeMode = mode
        isListening = false
        if audioEngine.isRunning {
            audioEngine.stop()
        }
        audioEngine.inputNode.removeTap(onBus: 0)
        request?.endAudio()
        task?.cancel()
        request = nil
        task = nil
        latestTranscript = ""
        if commit && wasListening {
            onFinal?(finalTxt, activeMode)
        }
    }
}

// MARK: - Opt-In Chrome / Chromium Session Importer (Keychain + PBKDF2 + AES-128-CBC → WKHTTPCookieStore)

// MARK: - Isolated Multi-Profile Browser Containers (`WKWebsiteDataStore(forIdentifier:)`)

struct BrowserProfileContainer {
    let id: String
    var name: String
    var color: String
    let storeUUID: String?
    var lastSync: [String: Any]
    var lastCookieMtime: Double

    var isDefault: Bool { id == "default" || storeUUID == nil }

    func toDict() -> [String: Any] {
        var d: [String: Any] = [
            "id": id,
            "name": name,
            "color": color,
            "is_default": isDefault,
            "last_cookie_mtime": lastCookieMtime,
        ]
        if let u = storeUUID, !u.isEmpty {
            d["store_uuid"] = u
        }
        if !lastSync.isEmpty {
            d["last_sync"] = lastSync
        }
        return d
    }

    func toPublicPayload() -> [String: Any] {
        let browserLabel = (lastSync["browser"] as? String) ?? ""
        let email = (lastSync["email"] as? String) ?? ""
        let profName = (lastSync["profile_name"] as? String) ?? ""
        let imported = (lastSync["imported"] as? Int) ?? 0
        var summary = ""
        if imported > 0 || !browserLabel.isEmpty {
            let who = !email.isEmpty ? email : (!profName.isEmpty ? profName : browserLabel)
            summary = !browserLabel.isEmpty && !who.isEmpty && who != browserLabel
                ? "\(browserLabel) · \(who)"
                : (!who.isEmpty ? who : browserLabel)
        }
        return [
            "id": id,
            "name": name,
            "color": color,
            "is_default": isDefault,
            "last_sync": lastSync,
            "last_cookie_mtime": lastCookieMtime,
            "sync_summary": summary,
        ]
    }
}

final class BrowserProfileStore {
    static let storageKey = "SpareMonitorBrowserProfilesV1"
    static let paletteOrder = ["periwinkle", "mint", "yellow", "tangerine", "sky", "crimson"]

    static var supportsIsolatedProfiles: Bool {
        if #available(macOS 14.0, *) { return true }
        return false
    }

    private var containers: [BrowserProfileContainer] = []

    init() {
        load()
    }

    private func load() {
        var loaded: [BrowserProfileContainer] = []
        if let raw = UserDefaults.standard.array(forKey: Self.storageKey) as? [[String: Any]] {
            for item in raw {
                guard let id = item["id"] as? String, !id.isEmpty else { continue }
                let name = ((item["name"] as? String) ?? (id == "default" ? "Main" : "Profile")).trimmingCharacters(in: .whitespacesAndNewlines)
                let color = (item["color"] as? String) ?? (id == "default" ? "sky" : "periwinkle")
                let uuid = (id == "default") ? nil : (item["store_uuid"] as? String)
                let lastSync = (item["last_sync"] as? [String: Any]) ?? [:]
                let lastMtime = (item["last_cookie_mtime"] as? NSNumber)?.doubleValue ?? 0
                loaded.append(BrowserProfileContainer(
                    id: id,
                    name: name.isEmpty ? (id == "default" ? "Main" : "Profile") : name,
                    color: color,
                    storeUUID: uuid,
                    lastSync: lastSync,
                    lastCookieMtime: lastMtime
                ))
            }
        }
        if !loaded.contains(where: { $0.id == "default" }) {
            let legacySync = UserDefaults.standard.dictionary(forKey: "MindboardChromeLastSyncV1") ?? [:]
            let legacyMtime = UserDefaults.standard.double(forKey: "MindboardChromeLastCookieMtimeV1")
            loaded.insert(BrowserProfileContainer(
                id: "default",
                name: "Main",
                color: "sky",
                storeUUID: nil,
                lastSync: legacySync,
                lastCookieMtime: legacyMtime
            ), at: 0)
        } else if let idx = loaded.firstIndex(where: { $0.id == "default" }) {
            if loaded[idx].lastSync.isEmpty {
                let legacySync = UserDefaults.standard.dictionary(forKey: "MindboardChromeLastSyncV1") ?? [:]
                let legacyMtime = UserDefaults.standard.double(forKey: "MindboardChromeLastCookieMtimeV1")
                if !legacySync.isEmpty {
                    loaded[idx].lastSync = legacySync
                    loaded[idx].lastCookieMtime = legacyMtime
                }
            }
            if idx != 0 {
                let def = loaded.remove(at: idx)
                loaded.insert(def, at: 0)
            }
        }
        self.containers = loaded
        persist()
    }

    private func persist() {
        UserDefaults.standard.set(containers.map { $0.toDict() }, forKey: Self.storageKey)
    }

    func allProfiles() -> [BrowserProfileContainer] {
        return containers
    }

    func listPayloads() -> [[String: Any]] {
        return containers.map { $0.toPublicPayload() }
    }

    func profile(forId id: String?) -> BrowserProfileContainer {
        let clean = (id ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if !clean.isEmpty, let exact = containers.first(where: { $0.id == clean }) {
            return exact
        }
        return containers[0]
    }

    func profile(forIdOrName raw: String?) -> BrowserProfileContainer {
        let clean = (raw ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if clean.isEmpty { return containers[0] }
        if let exact = containers.first(where: { $0.id == clean }) { return exact }
        let low = clean.lowercased()
        if low == "main" || low == "default" { return containers[0] }
        if let byName = containers.first(where: { $0.name.lowercased() == low }) { return byName }
        return containers[0]
    }

    func dataStore(forProfileId id: String) -> WKWebsiteDataStore {
        let prof = profile(forId: id)
        guard !prof.isDefault, let uuidStr = prof.storeUUID, let uuid = UUID(uuidString: uuidStr) else {
            return .default()
        }
        if #available(macOS 14.0, *) {
            return WKWebsiteDataStore(forIdentifier: uuid)
        }
        return .default()
    }

    @discardableResult
    func createProfile(name rawName: String, color rawColor: String? = nil) -> BrowserProfileContainer {
        let trimmed = rawName.trimmingCharacters(in: .whitespacesAndNewlines)
        let finalName = trimmed.isEmpty ? "Profile \(containers.count)" : String(trimmed.prefix(32))
        let chosenColor: String
        if let c = rawColor?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
           Self.paletteOrder.contains(c) {
            chosenColor = c
        } else {
            let customCount = max(0, containers.count - 1)
            chosenColor = Self.paletteOrder[customCount % Self.paletteOrder.count]
        }
        let shortHex = UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(8).lowercased()
        let item = BrowserProfileContainer(
            id: "prof-\(shortHex)",
            name: finalName,
            color: chosenColor,
            storeUUID: UUID().uuidString,
            lastSync: [:],
            lastCookieMtime: 0
        )
        containers.append(item)
        persist()
        return item
    }

    @discardableResult
    func renameProfile(id: String, name rawName: String?, color rawColor: String? = nil) -> BrowserProfileContainer? {
        guard let idx = containers.firstIndex(where: { $0.id == id }) else { return nil }
        if let n = rawName?.trimmingCharacters(in: .whitespacesAndNewlines), !n.isEmpty {
            containers[idx].name = String(n.prefix(32))
        }
        if let c = rawColor?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
           Self.paletteOrder.contains(c) {
            containers[idx].color = c
        }
        persist()
        return containers[idx]
    }

    func deleteProfile(id: String, completion: @escaping (Bool) -> Void) {
        guard id != "default", let idx = containers.firstIndex(where: { $0.id == id }) else {
            completion(false)
            return
        }
        let removed = containers.remove(at: idx)
        persist()
        if #available(macOS 14.0, *),
           let uuidStr = removed.storeUUID,
           let uuid = UUID(uuidString: uuidStr) {
            WKWebsiteDataStore.remove(forIdentifier: uuid) { _ in
                DispatchQueue.main.async { completion(true) }
            }
        } else {
            DispatchQueue.main.async { completion(true) }
        }
    }

    func recordSync(profileId: String, syncMeta: [String: Any], cookiesMtime: Double) {
        let targetId = profile(forId: profileId).id
        guard let idx = containers.firstIndex(where: { $0.id == targetId }) else { return }
        containers[idx].lastSync = syncMeta
        if cookiesMtime > 0 {
            containers[idx].lastCookieMtime = cookiesMtime
        }
        persist()
        if targetId == "default" {
            UserDefaults.standard.set(syncMeta, forKey: "MindboardChromeLastSyncV1")
            if cookiesMtime > 0 {
                UserDefaults.standard.set(cookiesMtime, forKey: "MindboardChromeLastCookieMtimeV1")
            }
        }
    }

    func clearSyncMeta(profileId: String) {
        if profileId == "all" {
            for idx in containers.indices {
                containers[idx].lastSync = [:]
                containers[idx].lastCookieMtime = 0
            }
            persist()
            UserDefaults.standard.removeObject(forKey: "MindboardChromeLastSyncV1")
            UserDefaults.standard.removeObject(forKey: "MindboardChromeLastCookieMtimeV1")
            return
        }
        let targetId = profile(forId: profileId).id
        guard let idx = containers.firstIndex(where: { $0.id == targetId }) else { return }
        containers[idx].lastSync = [:]
        containers[idx].lastCookieMtime = 0
        persist()
        if targetId == "default" {
            UserDefaults.standard.removeObject(forKey: "MindboardChromeLastSyncV1")
            UserDefaults.standard.removeObject(forKey: "MindboardChromeLastCookieMtimeV1")
        }
    }
}

final class ChromeSessionImporter {
    struct BrowserSpec {
        let id: String
        let label: String
        let relativeRoot: String
        let keychainService: String
        let keychainAccount: String
    }

    static let supportedBrowsers: [BrowserSpec] = [
        BrowserSpec(
            id: "chrome",
            label: "Google Chrome",
            relativeRoot: "Library/Application Support/Google/Chrome",
            keychainService: "Chrome Safe Storage",
            keychainAccount: "Chrome"
        ),
        BrowserSpec(
            id: "vivaldi",
            label: "Vivaldi",
            relativeRoot: "Library/Application Support/Vivaldi",
            keychainService: "Vivaldi Safe Storage",
            keychainAccount: "Vivaldi"
        ),
        BrowserSpec(
            id: "arc",
            label: "Arc",
            relativeRoot: "Library/Application Support/Arc/User Data",
            keychainService: "Arc Safe Storage",
            keychainAccount: "Arc"
        ),
        BrowserSpec(
            id: "dia",
            label: "Dia",
            relativeRoot: "Library/Application Support/Dia/User Data",
            keychainService: "Dia Safe Storage",
            keychainAccount: "Dia"
        ),
        BrowserSpec(
            id: "brave",
            label: "Brave",
            relativeRoot: "Library/Application Support/BraveSoftware/Brave-Browser",
            keychainService: "Brave Safe Storage",
            keychainAccount: "Brave"
        ),
        BrowserSpec(
            id: "edge",
            label: "Microsoft Edge",
            relativeRoot: "Library/Application Support/Microsoft Edge",
            keychainService: "Microsoft Edge Safe Storage",
            keychainAccount: "Microsoft Edge"
        ),
        BrowserSpec(
            id: "opera",
            label: "Opera",
            relativeRoot: "Library/Application Support/com.operasoftware.Opera",
            keychainService: "Opera Safe Storage",
            keychainAccount: "Opera"
        ),
        BrowserSpec(
            id: "chrome-canary",
            label: "Chrome Canary",
            relativeRoot: "Library/Application Support/Google/Chrome Canary",
            keychainService: "Chrome Safe Storage",
            keychainAccount: "Chrome"
        ),
        BrowserSpec(
            id: "chromium",
            label: "Chromium",
            relativeRoot: "Library/Application Support/Chromium",
            keychainService: "Chromium Safe Storage",
            keychainAccount: "Chromium"
        ),
    ]

    static func resolveCookiesDB(rootURL: URL, profileDir: String) -> URL? {
        let fm = FileManager.default
        let profURL = rootURL.appendingPathComponent(profileDir)
        let direct = profURL.appendingPathComponent("Cookies")
        if fm.fileExists(atPath: direct.path) { return direct }
        let nested = profURL.appendingPathComponent("Network/Cookies")
        if fm.fileExists(atPath: nested.path) { return nested }
        return nil
    }

    private static func inspectCookieMetadata(dbURL: URL) -> [String: Any] {
        var activeCookies = 0
        var gmailSlots = 0
        var xMultiAccount = false
        var hasX = false
        var hasReddit = false
        var hasGitHub = false
        var hasGoogle = false

        let fm = FileManager.default
        let tmpDir = fm.temporaryDirectory.appendingPathComponent("sm-cmeta-\(UUID().uuidString)")
        defer { try? fm.removeItem(at: tmpDir) }
        do {
            try fm.createDirectory(at: tmpDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            let tmpDb = tmpDir.appendingPathComponent("Cookies")
            try fm.copyItem(at: dbURL, to: tmpDb)
            try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: tmpDb.path)
            for ext in ["-wal", "-shm"] {
                let side = URL(fileURLWithPath: dbURL.path + ext)
                if fm.fileExists(atPath: side.path) {
                    let dstSide = URL(fileURLWithPath: tmpDb.path + ext)
                    try? fm.copyItem(at: side, to: dstSide)
                    try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: dstSide.path)
                }
            }
            var db: OpaquePointer?
            if sqlite3_open_v2(tmpDb.path, &db, SQLITE_OPEN_READONLY, nil) == SQLITE_OK, let handle = db {
                defer { sqlite3_close(handle) }
                let nowUnix = Date().timeIntervalSince1970
                let windowsEpochOffset: Double = 11_644_473_600.0
                let cutoffUtc = Int64((nowUnix + windowsEpochOffset) * 1_000_000.0)

                var hasPartitionCol = false
                var pragmaStmt: OpaquePointer?
                if sqlite3_prepare_v2(handle, "PRAGMA table_info(cookies)", -1, &pragmaStmt, nil) == SQLITE_OK {
                    while sqlite3_step(pragmaStmt) == SQLITE_ROW {
                        if let colPtr = sqlite3_column_text(pragmaStmt, 1),
                           String(cString: colPtr) == "top_frame_site_key" {
                            hasPartitionCol = true
                            break
                        }
                    }
                }
                sqlite3_finalize(pragmaStmt)

                let whereNP = hasPartitionCol ? "top_frame_site_key = ''" : "1=1"
                let activeClause = "(\(whereNP)) AND (expires_utc = 0 OR expires_utc > \(cutoffUtc))"

                var cntStmt: OpaquePointer?
                if sqlite3_prepare_v2(handle, "SELECT COUNT(*) FROM cookies WHERE \(activeClause)", -1, &cntStmt, nil) == SQLITE_OK {
                    if sqlite3_step(cntStmt) == SQLITE_ROW {
                        activeCookies = Int(sqlite3_column_int64(cntStmt, 0))
                    }
                }
                sqlite3_finalize(cntStmt)

                var gmailSet = Set<String>()
                var gmailStmt: OpaquePointer?
                let gmailSql = "SELECT DISTINCT path FROM cookies WHERE \(activeClause) AND host_key = 'mail.google.com' AND path LIKE '/mail/u/%'"
                if sqlite3_prepare_v2(handle, gmailSql, -1, &gmailStmt, nil) == SQLITE_OK {
                    while sqlite3_step(gmailStmt) == SQLITE_ROW {
                        if let pPtr = sqlite3_column_text(gmailStmt, 0) {
                            let pStr = String(cString: pPtr)
                            let rest = pStr.dropFirst("/mail/u/".count)
                            let digits = rest.prefix(while: { $0.isNumber })
                            if !digits.isEmpty {
                                gmailSet.insert(String(digits))
                            }
                        }
                    }
                }
                sqlite3_finalize(gmailStmt)
                gmailSlots = gmailSet.count

                var keyStmt: OpaquePointer?
                let keySql = """
                SELECT host_key, name FROM cookies
                WHERE \(activeClause)
                  AND host_key IN ('.x.com', 'x.com', '.twitter.com', '.google.com', 'accounts.google.com', '.reddit.com', 'www.reddit.com', '.github.com', 'github.com')
                """
                if sqlite3_prepare_v2(handle, keySql, -1, &keyStmt, nil) == SQLITE_OK {
                    while sqlite3_step(keyStmt) == SQLITE_ROW {
                        guard let hPtr = sqlite3_column_text(keyStmt, 0),
                              let nPtr = sqlite3_column_text(keyStmt, 1) else { continue }
                        let hk = String(cString: hPtr).lowercased()
                        let nm = String(cString: nPtr)
                        if hk == ".x.com" || hk == "x.com" || hk == ".twitter.com" {
                            if nm == "auth_multi" {
                                xMultiAccount = true
                                hasX = true
                            } else if nm == "auth_token" {
                                hasX = true
                            }
                        } else if hk == ".google.com" || hk == "accounts.google.com" {
                            if nm == "SID" || nm == "__Secure-1PSID" || nm == "LSID" || nm == "__Host-1PLSID" {
                                hasGoogle = true
                            }
                        } else if hk == ".reddit.com" || hk == "www.reddit.com" {
                            if nm == "reddit_session" || nm == "token_v2" || nm == "session_tracker" {
                                hasReddit = true
                            }
                        } else if hk == ".github.com" || hk == "github.com" {
                            if nm == "user_session" || nm == "__Host-user_session_same_site" {
                                hasGitHub = true
                            }
                        }
                    }
                }
                sqlite3_finalize(keyStmt)
            }
        } catch {
            // Keep zeroed metadata defaults on read errors
        }
        return [
            "active_cookies": activeCookies,
            "gmail_slots": gmailSlots,
            "x_multi_account": xMultiAccount,
            "has_x": hasX,
            "has_reddit": hasReddit,
            "has_github": hasGitHub,
            "has_google": hasGoogle,
        ]
    }

    private static func readProfileEmails(rootURL: URL, profileDir: String, primaryEmail: String) -> [String] {
        var emails: [String] = []
        let cleanPrimary = primaryEmail.trimmingCharacters(in: .whitespacesAndNewlines)
        if !cleanPrimary.isEmpty {
            emails.append(cleanPrimary)
        }
        let prefsURL = rootURL.appendingPathComponent(profileDir).appendingPathComponent("Preferences")
        if let data = try? Data(contentsOf: prefsURL),
           let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
           let accounts = obj["account_info"] as? [[String: Any]] {
            for acct in accounts {
                let em = (acct["email"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                if !em.isEmpty && !emails.contains(where: { $0.lowercased() == em.lowercased() }) {
                    emails.append(em)
                }
            }
        }
        return emails
    }

    static func listProfiles() -> [[String: Any]] {
        let fm = FileManager.default
        let home = fm.homeDirectoryForCurrentUser
        var results: [[String: Any]] = []

        let bundleToId: [String: String] = [
            "com.google.chrome": "chrome",
            "com.vivaldi.vivaldi": "vivaldi",
            "company.thebrowser.browser": "arc",
            "company.thebrowser.dia": "dia",
            "com.brave.browser": "brave",
            "com.microsoft.edgemac": "edge",
            "com.operasoftware.opera": "opera",
            "com.google.chrome.canary": "chrome-canary",
            "org.chromium.chromium": "chromium",
        ]
        var defaultBrowserId = ""
        if let probeURL = URL(string: "https://example.com"),
           let appURL = NSWorkspace.shared.urlForApplication(toOpen: probeURL),
           let bid = Bundle(url: appURL)?.bundleIdentifier?.lowercased() {
            defaultBrowserId = bundleToId[bid] ?? ""
        }
        var runningBrowserIds = Set<String>()
        for app in NSWorkspace.shared.runningApplications {
            if let bid = app.bundleIdentifier?.lowercased(), let mapped = bundleToId[bid] {
                runningBrowserIds.insert(mapped)
            }
        }

        for spec in supportedBrowsers {
            let rootURL = home.appendingPathComponent(spec.relativeRoot)
            guard fm.fileExists(atPath: rootURL.path) else { continue }

            var infoCache: [String: [String: Any]] = [:]
            let localStateURL = rootURL.appendingPathComponent("Local State")
            if let data = try? Data(contentsOf: localStateURL),
               let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
               let profile = obj["profile"] as? [String: Any],
               let cache = profile["info_cache"] as? [String: [String: Any]] {
                infoCache = cache
            }

            var candidateDirs = Array(infoCache.keys)
            if let entries = try? fm.contentsOfDirectory(at: rootURL, includingPropertiesForKeys: [.isDirectoryKey], options: [.skipsHiddenFiles]) {
                for entry in entries {
                    let cname = entry.lastPathComponent
                    if cname == "Guest Profile" || cname == "System Profile" || cname == "Snapshots" { continue }
                    if candidateDirs.contains(cname) { continue }
                    if cname == "Default" || cname.hasPrefix("Profile ") {
                        if resolveCookiesDB(rootURL: rootURL, profileDir: cname) != nil {
                            candidateDirs.append(cname)
                        }
                    }
                }
            }
            if candidateDirs.isEmpty {
                candidateDirs = ["Default"]
            }

            for dir in candidateDirs {
                guard let dbURL = resolveCookiesDB(rootURL: rootURL, profileDir: dir) else { continue }
                let meta = infoCache[dir] ?? [:]
                let rawName = (meta["name"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                let gaiaName = (meta["gaia_name"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                let primaryEmail = (meta["user_name"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                let emails = readProfileEmails(rootURL: rootURL, profileDir: dir, primaryEmail: primaryEmail)
                let email = !primaryEmail.isEmpty ? primaryEmail : (emails.first ?? "")
                let displayName = !gaiaName.isEmpty ? gaiaName : (!rawName.isEmpty ? rawName : dir)
                let activeTime = (meta["active_time"] as? NSNumber)?.doubleValue ?? 0
                let cMtime = cookiesMtime(browserId: spec.id, profileDir: dir)
                let cMeta = inspectCookieMetadata(dbURL: dbURL)
                var row: [String: Any] = [
                    "id": "\(spec.id)::\(dir)",
                    "browser_id": spec.id,
                    "browser": spec.label,
                    "profile_dir": dir,
                    "name": displayName,
                    "profile_label": rawName.isEmpty ? dir : rawName,
                    "email": email,
                    "emails": emails,
                    "active_time": activeTime,
                    "cookies_mtime": cMtime,
                    "is_default_browser": (!defaultBrowserId.isEmpty && spec.id == defaultBrowserId),
                    "is_running": runningBrowserIds.contains(spec.id),
                ]
                for (k, v) in cMeta { row[k] = v }
                results.append(row)
            }
        }

        results.sort { a, b in
            let aCnt = (a["active_cookies"] as? Int) ?? 0
            let bCnt = (b["active_cookies"] as? Int) ?? 0
            let aHas = aCnt > 0
            let bHas = bCnt > 0
            if aHas != bHas { return aHas }
            let aDef = ((a["is_default_browser"] as? Bool) ?? false) && aHas
            let bDef = ((b["is_default_browser"] as? Bool) ?? false) && bHas
            if aDef != bDef { return aDef }
            let aMtime = (a["cookies_mtime"] as? Double) ?? 0
            let bMtime = (b["cookies_mtime"] as? Double) ?? 0
            if abs(aMtime - bMtime) > 1.0 { return aMtime > bMtime }
            if aCnt != bCnt { return aCnt > bCnt }
            let aTime = (a["active_time"] as? Double) ?? 0
            let bTime = (b["active_time"] as? Double) ?? 0
            if aTime != bTime { return aTime > bTime }
            return ((a["name"] as? String) ?? "") < ((b["name"] as? String) ?? "")
        }
        return results
    }

    private static func readKeychainPassword(service: String, account: String) -> (Data?, OSStatus) {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var item: CFTypeRef?
        var status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecItemNotFound {
            let fallback: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: service,
                kSecReturnData as String: true,
                kSecMatchLimit as String: kSecMatchLimitOne,
            ]
            status = SecItemCopyMatching(fallback as CFDictionary, &item)
        }
        if status == errSecSuccess, let data = item as? Data, !data.isEmpty {
            return (data, status)
        }
        return (nil, status)
    }

    private static func deriveAESKey(passwordData: Data) -> Data? {
        let salt = Data("saltysalt".utf8)
        var derived = Data(count: kCCKeySizeAES128)
        let status = derived.withUnsafeMutableBytes { dkPtr in
            passwordData.withUnsafeBytes { pwPtr in
                salt.withUnsafeBytes { saltPtr in
                    CCKeyDerivationPBKDF(
                        CCPBKDFAlgorithm(kCCPBKDF2),
                        pwPtr.bindMemory(to: Int8.self).baseAddress,
                        passwordData.count,
                        saltPtr.bindMemory(to: UInt8.self).baseAddress,
                        salt.count,
                        CCPseudoRandomAlgorithm(kCCPRFHmacAlgSHA1),
                        1003,
                        dkPtr.bindMemory(to: UInt8.self).baseAddress,
                        kCCKeySizeAES128
                    )
                }
            }
        }
        return status == kCCSuccess ? derived : nil
    }

    private static func sha256(_ text: String) -> Data {
        var digest = Data(count: Int(CC_SHA256_DIGEST_LENGTH))
        let bytes = Data(text.utf8)
        digest.withUnsafeMutableBytes { outPtr in
            bytes.withUnsafeBytes { inPtr in
                _ = CC_SHA256(inPtr.baseAddress, CC_LONG(bytes.count), outPtr.bindMemory(to: UInt8.self).baseAddress)
            }
        }
        return digest
    }

    private static func decryptCookieValue(_ encrypted: Data, key: Data, hostKey: String, dbVersion: Int) -> String? {
        guard encrypted.count > 3 else { return nil }
        // Chromium on macOS prefixes AES-128-CBC values with ASCII "v10"
        let prefix = encrypted.prefix(3)
        guard prefix.elementsEqual([0x76, 0x31, 0x30]) else { return nil }
        let cipher = encrypted.dropFirst(3)
        guard !cipher.isEmpty else { return "" }

        let iv = Data(repeating: 0x20, count: kCCBlockSizeAES128)
        let outCap = cipher.count + kCCBlockSizeAES128
        var outBuf = Data(count: outCap)
        var outLen: size_t = 0

        let status = outBuf.withUnsafeMutableBytes { outPtr in
            cipher.withUnsafeBytes { inPtr in
                key.withUnsafeBytes { keyPtr in
                    iv.withUnsafeBytes { ivPtr in
                        CCCrypt(
                            CCOperation(kCCDecrypt),
                            CCAlgorithm(kCCAlgorithmAES),
                            CCOptions(kCCOptionPKCS7Padding),
                            keyPtr.baseAddress, kCCKeySizeAES128,
                            ivPtr.baseAddress,
                            inPtr.baseAddress, cipher.count,
                            outPtr.baseAddress, outCap,
                            &outLen
                        )
                    }
                }
            }
        }
        guard status == kCCSuccess else { return nil }
        var plain = outBuf.prefix(outLen)

        // Chrome 130+ (Cookies DB meta.version >= 24) prepends SHA-256(host_key) (32 bytes) before plaintext
        if dbVersion >= 24 && plain.count >= 32 {
            let expectedHash = sha256(hostKey)
            if plain.prefix(32) == expectedHash {
                plain = plain.dropFirst(32)
            } else if String(data: plain, encoding: .utf8) == nil {
                let sliced = plain.dropFirst(32)
                if let fallback = String(data: sliced, encoding: .utf8) {
                    return fallback
                }
            }
        }
        return String(data: plain, encoding: .utf8)
    }

    private static func hostMatchesFilters(_ hostKey: String, filters: [String]) -> Bool {
        if filters.isEmpty { return true }
        let cleanHost = hostKey.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "."))
        for raw in filters {
            let f = raw.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: " ."))
            if f.isEmpty { continue }
            if cleanHost == f || cleanHost.hasSuffix(".\(f)") {
                return true
            }
        }
        return false
    }

    private static func isValidCookieString(_ s: String) -> Bool {
        for scalar in s.unicodeScalars {
            let v = scalar.value
            if v < 0x20 || v == 0x7F { return false }
        }
        return true
    }

    static func cookiesMtime(browserId: String, profileDir: String) -> Double {
        let spec = supportedBrowsers.first(where: { $0.id == browserId }) ?? supportedBrowsers[0]
        let rootURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(spec.relativeRoot)
        let targetDir = profileDir.isEmpty ? "Default" : profileDir
        guard let dbURL = resolveCookiesDB(rootURL: rootURL, profileDir: targetDir) else {
            return 0
        }
        var latest: Double = 0
        let fm = FileManager.default
        for path in [dbURL.path, dbURL.path + "-wal"] {
            if let attrs = try? fm.attributesOfItem(atPath: path),
               let modDate = attrs[.modificationDate] as? Date {
                latest = max(latest, modDate.timeIntervalSince1970)
            }
        }
        return latest
    }

    static func importCookies(
        browserId: String,
        profileDir: String,
        domains: [String]?,
        targetStore: WKWebsiteDataStore = .default(),
        targetProfileId: String = "default",
        clearBeforeImport: Bool = false,
        completion: @escaping ([String: Any]) -> Void
    ) {
        let profiles = listProfiles()
        var resolvedBrowserId = browserId.trimmingCharacters(in: .whitespacesAndNewlines)
        var resolvedProfileDir = profileDir.trimmingCharacters(in: .whitespacesAndNewlines)
        if resolvedBrowserId.isEmpty || resolvedBrowserId == "auto" {
            if let best = profiles.first,
               let bid = best["browser_id"] as? String,
               let pdir = best["profile_dir"] as? String {
                resolvedBrowserId = bid
                resolvedProfileDir = pdir
            } else {
                resolvedBrowserId = "chrome"
                resolvedProfileDir = "Default"
            }
        }
        let spec = supportedBrowsers.first(where: { $0.id == resolvedBrowserId }) ?? supportedBrowsers[0]
        let home = FileManager.default.homeDirectoryForCurrentUser
        let rootURL = home.appendingPathComponent(spec.relativeRoot)
        let targetDir = resolvedProfileDir.isEmpty ? "Default" : resolvedProfileDir

        guard let cookiesSrc = resolveCookiesDB(rootURL: rootURL, profileDir: targetDir) else {
            DispatchQueue.main.async {
                completion(["ok": false, "error": "Could not find \(spec.label) cookies for profile '\(targetDir)'."])
            }
            return
        }

        let sourceMtime = cookiesMtime(browserId: spec.id, profileDir: targetDir)
        let profileMeta = profiles.first(where: {
            ($0["browser_id"] as? String) == spec.id && ($0["profile_dir"] as? String) == targetDir
        })
        let profileName = (profileMeta?["name"] as? String) ?? targetDir
        let profileEmail = (profileMeta?["email"] as? String) ?? ""
        let profileEmails = (profileMeta?["emails"] as? [String]) ?? (profileEmail.isEmpty ? [] : [profileEmail])
        let profileGmailSlots = (profileMeta?["gmail_slots"] as? Int) ?? 0
        let profileXMulti = (profileMeta?["x_multi_account"] as? Bool) ?? false
        let domainFilters = (domains ?? []).map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }

        DispatchQueue.global(qos: .userInitiated).async {
            let (pwData, kcStatus) = readKeychainPassword(service: spec.keychainService, account: spec.keychainAccount)
            guard let passwordData = pwData else {
                let errMsg: String
                if kcStatus == errSecAuthFailed || kcStatus == errSecUserCanceled {
                    errMsg = "macOS Keychain access was cancelled. Click Always Allow once on the Keychain prompt so SpareMonitor can grab your \(spec.label) logins automatically."
                } else {
                    errMsg = "Could not read '\(spec.keychainService)' from macOS Keychain (status \(kcStatus))."
                }
                DispatchQueue.main.async {
                    completion(["ok": false, "cancelled": (kcStatus == errSecAuthFailed || kcStatus == errSecUserCanceled), "error": errMsg])
                }
                return
            }

            guard let aesKey = deriveAESKey(passwordData: passwordData) else {
                DispatchQueue.main.async { completion(["ok": false, "error": "Failed to derive decryption key for \(spec.label)."]) }
                return
            }

            let fm = FileManager.default
            let tmpDir = fm.temporaryDirectory.appendingPathComponent("mindboard-chrome-\(UUID().uuidString)")
            defer { try? fm.removeItem(at: tmpDir) }
            do {
                try fm.createDirectory(at: tmpDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
                try? fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: tmpDir.path)
                let tmpDb = tmpDir.appendingPathComponent("Cookies")
                try fm.copyItem(at: cookiesSrc, to: tmpDb)
                try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: tmpDb.path)
                for ext in ["-wal", "-shm"] {
                    let srcSide = URL(fileURLWithPath: cookiesSrc.path + ext)
                    if fm.fileExists(atPath: srcSide.path) {
                        let dstSide = URL(fileURLWithPath: tmpDb.path + ext)
                        try? fm.copyItem(at: srcSide, to: dstSide)
                        try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: dstSide.path)
                    }
                }

                var db: OpaquePointer?
                guard sqlite3_open_v2(tmpDb.path, &db, SQLITE_OPEN_READONLY, nil) == SQLITE_OK, let handle = db else {
                    DispatchQueue.main.async { completion(["ok": false, "error": "Could not open \(spec.label) cookie database."]) }
                    return
                }
                defer { sqlite3_close(handle) }

                var dbVersion = 0
                var verStmt: OpaquePointer?
                if sqlite3_prepare_v2(handle, "SELECT value FROM meta WHERE key = 'version'", -1, &verStmt, nil) == SQLITE_OK {
                    if sqlite3_step(verStmt) == SQLITE_ROW, let cStr = sqlite3_column_text(verStmt, 0) {
                        dbVersion = Int(String(cString: cStr)) ?? 0
                    }
                }
                sqlite3_finalize(verStmt)

                // Exclude CHIPS third-party partitioned cookies (top_frame_site_key != '') so they
                // never clobber real first-party login cookies; fall back on older Chrome schemas.
                let sqlPartitionSafe = "SELECT host_key, name, value, encrypted_value, path, expires_utc, is_secure, is_httponly, samesite FROM cookies WHERE top_frame_site_key = '' ORDER BY last_access_utc ASC"
                let sqlFallback = "SELECT host_key, name, value, encrypted_value, path, expires_utc, is_secure, is_httponly, samesite FROM cookies"
                var stmt: OpaquePointer?
                if sqlite3_prepare_v2(handle, sqlPartitionSafe, -1, &stmt, nil) != SQLITE_OK {
                    guard sqlite3_prepare_v2(handle, sqlFallback, -1, &stmt, nil) == SQLITE_OK else {
                        DispatchQueue.main.async { completion(["ok": false, "error": "Unexpected \(spec.label) cookie schema."]) }
                        return
                    }
                }
                defer { sqlite3_finalize(stmt) }

                let nowUnix = Date().timeIntervalSince1970
                let windowsEpochOffset: Double = 11_644_473_600.0
                var cookiesToSet: [HTTPCookie] = []
                var matchedDomains = Set<String>()
                var skipped = 0

                while sqlite3_step(stmt) == SQLITE_ROW {
                    guard let hostPtr = sqlite3_column_text(stmt, 0),
                          let namePtr = sqlite3_column_text(stmt, 1) else {
                        skipped += 1
                        continue
                    }
                    let hostKey = String(cString: hostPtr)
                    let name = String(cString: namePtr)
                    if hostKey.isEmpty || name.isEmpty { skipped += 1; continue }
                    if !hostMatchesFilters(hostKey, filters: domainFilters) { continue }

                    let expiresUtc = sqlite3_column_int64(stmt, 5)
                    let expiresDate: Date
                    if expiresUtc > 0 {
                        let unixSec = (Double(expiresUtc) / 1_000_000.0) - windowsEpochOffset
                        if unixSec < nowUnix {
                            skipped += 1
                            continue
                        }
                        expiresDate = Date(timeIntervalSince1970: min(unixSec, nowUnix + 86400.0 * 365.0 * 5.0))
                    } else {
                        // Give active Chrome session cookies a 24h TTL so WKHTTPCookieStore preserves them reliably
                        expiresDate = Date(timeIntervalSince1970: nowUnix + 86400.0)
                    }

                    var cookieVal = ""
                    if let valPtr = sqlite3_column_text(stmt, 2) {
                        cookieVal = String(cString: valPtr)
                    }
                    if cookieVal.isEmpty {
                        // Per SQLite C API docs: call sqlite3_column_blob BEFORE sqlite3_column_bytes
                        if let blobPtr = sqlite3_column_blob(stmt, 3) {
                            let blobLen = Int(sqlite3_column_bytes(stmt, 3))
                            if blobLen > 0 {
                                let encData = Data(bytes: blobPtr, count: blobLen)
                                if let dec = decryptCookieValue(encData, key: aesKey, hostKey: hostKey, dbVersion: dbVersion) {
                                    cookieVal = dec
                                } else {
                                    skipped += 1
                                    continue
                                }
                            }
                        }
                    }

                    guard isValidCookieString(name), isValidCookieString(cookieVal) else {
                        skipped += 1
                        continue
                    }

                    let pathStr = sqlite3_column_text(stmt, 4).map { String(cString: $0) } ?? "/"
                    let isSecure = sqlite3_column_int(stmt, 6) != 0
                    let isHttpOnly = sqlite3_column_int(stmt, 7) != 0
                    let sameSite = sqlite3_column_int(stmt, 8)

                    var props: [HTTPCookiePropertyKey: Any] = [
                        .domain: hostKey,
                        .path: pathStr.isEmpty ? "/" : pathStr,
                        .name: name,
                        .value: cookieVal,
                        .expires: expiresDate,
                    ]
                    if isSecure {
                        props[.secure] = "TRUE"
                    }
                    if isHttpOnly {
                        props[HTTPCookiePropertyKey("HttpOnly")] = "TRUE"
                    }
                    if #available(macOS 10.15, *) {
                        if sameSite == 1 {
                            props[.sameSitePolicy] = HTTPCookieStringPolicy.sameSiteLax
                        } else if sameSite == 2 {
                            props[.sameSitePolicy] = HTTPCookieStringPolicy.sameSiteStrict
                        }
                    }

                    if let cookie = HTTPCookie(properties: props) {
                        cookiesToSet.append(cookie)
                        matchedDomains.insert(hostKey.trimmingCharacters(in: CharacterSet(charactersIn: ".")).lowercased())
                    } else {
                        skipped += 1
                    }
                }

                DispatchQueue.main.async {
                    let store = targetStore.httpCookieStore
                    let batchSize = 64
                    func injectBatch(start: Int) {
                        if start >= cookiesToSet.count {
                            completion([
                                "ok": true,
                                "imported": cookiesToSet.count,
                                "domains": matchedDomains.count,
                                "skipped": skipped,
                                "browser_id": spec.id,
                                "browser": spec.label,
                                "profile_dir": targetDir,
                                "profile_name": profileName,
                                "email": profileEmail,
                                "emails": profileEmails,
                                "gmail_slots": profileGmailSlots,
                                "x_multi_account": profileXMulti,
                                "cookies_mtime": sourceMtime,
                                "target_profile_id": targetProfileId,
                            ])
                            return
                        }
                        let end = min(start + batchSize, cookiesToSet.count)
                        let group = DispatchGroup()
                        for idx in start..<end {
                            group.enter()
                            store.setCookie(cookiesToSet[idx]) {
                                group.leave()
                            }
                        }
                        group.notify(queue: .main) {
                            injectBatch(start: end)
                        }
                    }
                    if clearBeforeImport && domainFilters.isEmpty {
                        let clearTypes: Set<String> = [
                            WKWebsiteDataTypeCookies,
                            WKWebsiteDataTypeServiceWorkerRegistrations,
                            WKWebsiteDataTypeFetchCache,
                            WKWebsiteDataTypeDiskCache,
                            WKWebsiteDataTypeMemoryCache,
                        ]
                        targetStore.removeData(ofTypes: clearTypes, modifiedSince: Date.distantPast) {
                            injectBatch(start: 0)
                        }
                    } else {
                        injectBatch(start: 0)
                    }
                }
            } catch {
                DispatchQueue.main.async {
                    completion(["ok": false, "error": "Failed reading \(spec.label) profile: \(error.localizedDescription)"])
                }
            }
        }
    }

    static func clearAllSessions(targetStore: WKWebsiteDataStore = .default(), completion: @escaping ([String: Any]) -> Void) {
        DispatchQueue.main.async {
            let types: Set<String> = [
                WKWebsiteDataTypeCookies,
                WKWebsiteDataTypeLocalStorage,
                WKWebsiteDataTypeSessionStorage,
                WKWebsiteDataTypeIndexedDBDatabases,
            ]
            targetStore.removeData(ofTypes: types, modifiedSince: Date.distantPast) {
                completion(["ok": true])
            }
        }
    }
}

// MARK: - Native WebKit AdBlock (`WKContentRuleListStore`) & Local Browser Plugins

final class BrowserExtensionsManager {
    private let enabledKey = "MindboardAdBlockEnabledV1"
    private let ytSkipKey = "MindboardYouTubeSkipperEnabledV1"
    private let pausedDomainsKey = "MindboardAdBlockPausedDomainsV1"
    private let approvedPluginsKey = "SpareMonitorApprovedPluginsV1"
    private let compiledSigKey = "MindboardAdBlockCompiledSigV1"
    private let compiledCountKey = "MindboardAdBlockCompiledCountV1"
    private let compiledSourceKey = "MindboardAdBlockCompiledSourceV1"
    private let ruleListId = "mindboard.adblock.v1"

    private let rulesCacheURL: URL
    private let pluginsDirURL: URL

    private(set) var compiledRuleList: WKContentRuleList?
    private(set) var ruleCount: Int = 0
    private(set) var rulesSource: String = "core"
    private(set) var isCompiling: Bool = false

    var onUpdated: ((Bool) -> Void)?

    var adblockEnabled: Bool {
        get {
            if UserDefaults.standard.object(forKey: enabledKey) == nil { return true }
            return UserDefaults.standard.bool(forKey: enabledKey)
        }
        set { UserDefaults.standard.set(newValue, forKey: enabledKey) }
    }

    var youtubeSkipperEnabled: Bool {
        get {
            if UserDefaults.standard.object(forKey: ytSkipKey) == nil { return true }
            return UserDefaults.standard.bool(forKey: ytSkipKey)
        }
        set { UserDefaults.standard.set(newValue, forKey: ytSkipKey) }
    }

    var pausedDomains: [String] {
        get { (UserDefaults.standard.stringArray(forKey: pausedDomainsKey) ?? []).map { $0.lowercased() } }
        set { UserDefaults.standard.set(Array(Set(newValue.map { $0.lowercased() })).sorted(), forKey: pausedDomainsKey) }
    }

    var approvedPlugins: [String: String] {
        get { (UserDefaults.standard.dictionary(forKey: approvedPluginsKey) as? [String: String]) ?? [:] }
        set { UserDefaults.standard.set(newValue, forKey: approvedPluginsKey) }
    }

    private func sha256Hex(for data: Data) -> String {
        var hash = [UInt8](repeating: 0, count: Int(CC_SHA256_DIGEST_LENGTH))
        data.withUnsafeBytes { ptr in
            _ = CC_SHA256(ptr.baseAddress, CC_LONG(data.count), &hash)
        }
        return hash.map { String(format: "%02x", $0) }.joined()
    }

    func setPluginEnabled(id: String, enabled: Bool) {
        let safeId = URL(fileURLWithPath: id).lastPathComponent
        guard !safeId.isEmpty, safeId == id, safeId != ".", safeId != ".." else { return }
        var approved = approvedPlugins
        if enabled {
            let fileURL = pluginsDirURL.appendingPathComponent(safeId)
            guard let data = try? Data(contentsOf: fileURL), !data.isEmpty else { return }
            approved[safeId] = sha256Hex(for: data)
        } else {
            approved.removeValue(forKey: safeId)
        }
        approvedPlugins = approved
    }

    init() {
        let home = FileManager.default.homeDirectoryForCurrentUser
        self.rulesCacheURL = home.appendingPathComponent(".cache/mindboard/adblock_rules.json")
        self.pluginsDirURL = home.appendingPathComponent(".mindboard/browser-plugins", isDirectory: true)
        try? FileManager.default.createDirectory(at: pluginsDirURL, withIntermediateDirectories: true)
    }

    private func coreRulesObjects() -> [[String: Any]] {
        return [
            [
                "trigger": [
                    "url-filter": ".*",
                    "if-domain": ["*doubleclick.net", "*googlesyndication.com", "*googleadservices.com", "*adservice.google.com", "*ads.youtube.com", "*pagead2.googlesyndication.com", "*tpc.googlesyndication.com", "*taboola.com", "*outbrain.com", "*criteo.com", "*criteo.net", "*amazon-adsystem.com", "*adnxs.com", "*rubiconproject.com", "*pubmatic.com", "*openx.net", "*casalemedia.com", "*moatads.com", "*adsrvr.org", "*mediavine.com", "*adthrive.com", "*revcontent.com", "*mgid.com", "*teads.tv", "*gumgum.com"],
                    "load-type": ["third-party"],
                ],
                "action": ["type": "block"],
            ],
            [
                "trigger": [
                    "url-filter": ".*",
                    "if-domain": ["*google-analytics.com", "*googletagmanager.com", "*hotjar.com", "*fullstory.com", "*mixpanel.com", "*segment.io", "*amplitude.com", "*scorecardresearch.com", "*quantserve.com", "*bat.bing.com", "*analytics.tiktok.com", "*ads-twitter.com", "*px.ads.linkedin.com", "*clarity.ms"],
                    "load-type": ["third-party"],
                ],
                "action": ["type": "block"],
            ],
            [
                "trigger": [
                    "url-filter": "^https?://[^/]*youtube\\.com/(?:api/stats/ads|pagead/|ptracking|get_midroll_info)",
                    "resource-type": ["raw", "script", "image", "document"],
                ],
                "action": ["type": "block"],
            ],
            [
                "trigger": [
                    "url-filter": "^https?://.*",
                    "unless-domain": ["localhost", "127.0.0.1"],
                ],
                "action": [
                    "type": "css-display-none",
                    "selector": "ins.adsbygoogle, [id^='google_ads_iframe'], [id^='div-gpt-ad'], .ad-banner, .ad-container, .ad-slot, .ad-wrapper, ytd-ad-slot-renderer, ytd-promoted-sparkles-web-renderer, ytd-display-ad-renderer, ytd-banner-promo-renderer, #masthead-ad, .ytp-ad-overlay-container, .ytp-ad-text-overlay",
                ],
            ],
        ]
    }

    private func buildIgnoreRulesJSONFragment() -> String {
        var domains = ["localhost", "127.0.0.1", "*.localhost", "*.local"]
        for d in pausedDomains {
            let clean = d.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            if clean.isEmpty { continue }
            let bare = clean.hasPrefix("www.") ? String(clean.dropFirst(4)) : clean
            domains.append(bare)
            domains.append("*\(bare)")
        }
        let rule: [String: Any] = [
            "trigger": [
                "url-filter": ".*",
                "if-domain": Array(Set(domains)).sorted(),
            ],
            "action": ["type": "ignore-previous-rules"],
        ]
        if let data = try? JSONSerialization.data(withJSONObject: rule),
           let s = String(data: data, encoding: .utf8) {
            return s
        }
        return ""
    }

    private func computeRulesCacheSignature() -> (sig: String, count: Int, source: String) {
        let fm = FileManager.default
        let pausedKey = pausedDomains.joined(separator: ",")
        if let attrs = try? fm.attributesOfItem(atPath: rulesCacheURL.path),
           let fSize = (attrs[.size] as? NSNumber)?.int64Value,
           fSize > 10_000 {
            let mtime = (attrs[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
            let metaURL = rulesCacheURL.deletingLastPathComponent().appendingPathComponent("adblock_meta.json")
            var rc = 0
            if let mData = try? Data(contentsOf: metaURL),
               let mObj = try? JSONSerialization.jsonObject(with: mData) as? [String: Any],
               let metaCount = mObj["rule_count"] as? Int, metaCount > 0 {
                rc = metaCount
            }
            return ("easylist|\(fSize)|\(Int64(mtime))|\(pausedKey)", rc, "easylist")
        }
        return ("core|\(coreRulesObjects().count)|\(pausedKey)", coreRulesObjects().count, "core")
    }

    func compileRules(reloadActiveAfter: Bool = false, forceRecompile: Bool = false, completion: (() -> Void)? = nil) {
        isCompiling = true
        let sigInfo = computeRulesCacheSignature()

        // Fast path: reuse WebKit's precompiled binary rule list from disk (0ms startup overhead)
        if !forceRecompile,
           UserDefaults.standard.string(forKey: compiledSigKey) == sigInfo.sig {
            DispatchQueue.main.async {
                WKContentRuleListStore.default().lookUpContentRuleList(forIdentifier: self.ruleListId) { [weak self] cachedList, _ in
                    guard let self = self else { return }
                    if let rl = cachedList {
                        self.compiledRuleList = rl
                        let savedCount = UserDefaults.standard.integer(forKey: self.compiledCountKey)
                        self.ruleCount = savedCount > 0 ? savedCount : sigInfo.count
                        self.rulesSource = UserDefaults.standard.string(forKey: self.compiledSourceKey) ?? sigInfo.source
                        self.isCompiling = false
                        self.onUpdated?(reloadActiveAfter)
                        completion?()
                        return
                    }
                    // Binary cache missing from WebKit store; compile once and cache
                    self.compileRules(reloadActiveAfter: reloadActiveAfter, forceRecompile: true, completion: completion)
                }
            }
            return
        }

        let cacheURL = self.rulesCacheURL
        let ignoreFrag = self.buildIgnoreRulesJSONFragment()
        let fallbackObjs = self.coreRulesObjects()
        let targetSig = sigInfo.sig

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self else { return }
            var encoded = ""
            var count = fallbackObjs.count
            var source = "core"

            if let rawData = try? Data(contentsOf: cacheURL),
               rawData.count > 10_000,
               var rawStr = String(data: rawData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines),
               rawStr.hasPrefix("["), rawStr.hasSuffix("]") {
                if !ignoreFrag.isEmpty {
                    rawStr.removeLast()
                    rawStr += "," + ignoreFrag + "]"
                }
                encoded = rawStr
                // Fast approximate count from cached meta if available, else estimate
                let metaURL = cacheURL.deletingLastPathComponent().appendingPathComponent("adblock_meta.json")
                if let mData = try? Data(contentsOf: metaURL),
                   let mObj = try? JSONSerialization.jsonObject(with: mData) as? [String: Any],
                   let rc = mObj["rule_count"] as? Int, rc > 0 {
                    count = rc
                } else {
                    count = max(1000, rawStr.components(separatedBy: "\"trigger\"").count - 1)
                }
                source = "easylist"
            }

            if encoded.isEmpty {
                var objs = fallbackObjs
                if !ignoreFrag.isEmpty,
                   let d = ignoreFrag.data(using: .utf8),
                   let igObj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] {
                    objs.append(igObj)
                }
                if let data = try? JSONSerialization.data(withJSONObject: objs),
                   let s = String(data: data, encoding: .utf8) {
                    encoded = s
                }
                count = fallbackObjs.count
                source = "core"
            }

            DispatchQueue.main.async {
                WKContentRuleListStore.default().compileContentRuleList(
                    forIdentifier: self.ruleListId,
                    encodedContentRuleList: encoded
                ) { [weak self] ruleList, error in
                    guard let self = self else { return }
                    if let rl = ruleList, error == nil {
                        self.compiledRuleList = rl
                        self.ruleCount = count
                        self.rulesSource = source
                        self.isCompiling = false
                        UserDefaults.standard.set(targetSig, forKey: self.compiledSigKey)
                        UserDefaults.standard.set(count, forKey: self.compiledCountKey)
                        UserDefaults.standard.set(source, forKey: self.compiledSourceKey)
                        self.onUpdated?(reloadActiveAfter)
                        completion?()
                        return
                    }
                    // If EasyList ever fails WebKit compile, fall back gracefully to core rules
                    if source == "easylist" {
                        var objs = fallbackObjs
                        if !ignoreFrag.isEmpty,
                           let d = ignoreFrag.data(using: .utf8),
                           let igObj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] {
                            objs.append(igObj)
                        }
                        if let data = try? JSONSerialization.data(withJSONObject: objs),
                           let fallbackStr = String(data: data, encoding: .utf8) {
                            WKContentRuleListStore.default().compileContentRuleList(
                                forIdentifier: self.ruleListId + ".core",
                                encodedContentRuleList: fallbackStr
                            ) { [weak self] coreList, _ in
                                guard let self = self else { return }
                                self.compiledRuleList = coreList
                                self.ruleCount = fallbackObjs.count
                                self.rulesSource = "core"
                                self.isCompiling = false
                                self.onUpdated?(reloadActiveAfter)
                                completion?()
                            }
                            return
                        }
                    }
                    self.isCompiling = false
                    completion?()
                }
            }
        }
    }

    func makeYouTubeSkipperScript() -> WKUserScript? {
        guard youtubeSkipperEnabled else { return nil }
        let src = """
        (function() {
          try {
            var h = String((window.location && window.location.hostname) || '').toLowerCase();
            if (h !== 'youtube.com' && !h.endsWith('.youtube.com')) return;
          } catch (_) { return; }
          var pending = false;
          function sweep() {
            pending = false;
            try {
              var skip = document.querySelector('.ytp-skip-ad-button, .ytp-ad-skip-button, .ytp-ad-skip-button-modern, button.ytp-ad-skip-button-modern');
              if (skip && typeof skip.click === 'function') skip.click();
              var player = document.getElementById('movie_player');
              if (player && (player.classList.contains('ad-showing') || player.classList.contains('ad-interrupting'))) {
                var v = player.querySelector('video.html5-main-video');
                if (v) {
                  v.muted = true;
                  if (isFinite(v.duration) && v.duration > 0 && v.currentTime < v.duration - 0.1) {
                    v.currentTime = v.duration;
                  }
                }
              }
            } catch (_) {}
          }
          function scheduleSweep() {
            if (pending) return;
            pending = true;
            requestAnimationFrame(sweep);
          }
          var playerObs = null;
          function attachPlayerObserver() {
            var player = document.getElementById('movie_player');
            if (!player) return false;
            if (playerObs) playerObs.disconnect();
            playerObs = new MutationObserver(scheduleSweep);
            playerObs.observe(player, { attributes: true, attributeFilter: ['class'], childList: true, subtree: true });
            scheduleSweep();
            return true;
          }
          if (!attachPlayerObserver() && document.documentElement) {
            var bootObs = new MutationObserver(function() {
              if (attachPlayerObserver()) bootObs.disconnect();
            });
            bootObs.observe(document.documentElement, { childList: true, subtree: true });
          }
          window.addEventListener('yt-navigate-finish', function() { attachPlayerObserver(); }, { passive: true });
        })();
        """
        return WKUserScript(source: src, injectionTime: .atDocumentEnd, forMainFrameOnly: true)
    }

    func listLocalPlugins() -> [[String: Any]] {
        let fm = FileManager.default
        guard let items = try? fm.contentsOfDirectory(at: pluginsDirURL, includingPropertiesForKeys: nil, options: [.skipsHiddenFiles]) else {
            return []
        }
        let approved = approvedPlugins
        var out: [[String: Any]] = []
        for url in items.sorted(by: { $0.lastPathComponent < $1.lastPathComponent }) {
            let ext = url.pathExtension.lowercased()
            guard ext == "js" || ext == "css" else { continue }
            let id = url.lastPathComponent
            let name = url.deletingPathExtension().lastPathComponent
                .replacingOccurrences(of: "-", with: " ")
                .replacingOccurrences(of: "_", with: " ")
            let currentHash = (try? Data(contentsOf: url)).map { sha256Hex(for: $0) } ?? ""
            let approvedHash = approved[id]
            let isEnabled = !currentHash.isEmpty && approvedHash == currentHash
            out.append([
                "id": id,
                "name": name.isEmpty ? id : name,
                "kind": ext,
                "enabled": isEnabled,
                "modified": approvedHash != nil && approvedHash != currentHash,
            ])
        }
        return out
    }

    func loadEnabledCustomScripts() -> [WKUserScript] {
        let fm = FileManager.default
        guard let items = try? fm.contentsOfDirectory(at: pluginsDirURL, includingPropertiesForKeys: nil, options: [.skipsHiddenFiles]) else {
            return []
        }
        let approved = approvedPlugins
        var scripts: [WKUserScript] = []
        for url in items.sorted(by: { $0.lastPathComponent < $1.lastPathComponent }) {
            let ext = url.pathExtension.lowercased()
            let id = url.lastPathComponent
            guard ext == "js" || ext == "css",
                  let expectedHash = approved[id], !expectedHash.isEmpty,
                  let rawData = try? Data(contentsOf: url),
                  sha256Hex(for: rawData) == expectedHash,
                  let content = String(data: rawData, encoding: .utf8),
                  !content.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { continue }
            if ext == "css" {
                if let cssData = try? JSONSerialization.data(withJSONObject: [content]),
                   let cssArr = String(data: cssData, encoding: .utf8),
                   let idData = try? JSONSerialization.data(withJSONObject: [id]),
                   let idArr = String(data: idData, encoding: .utf8) {
                    let js = """
                    (function(){
                      try {
                        var h = String((window.location && window.location.hostname) || '').toLowerCase();
                        if (h === 'localhost' || h === '127.0.0.1') return;
                        var s = document.createElement('style');
                        s.setAttribute('data-mb-plugin', (\(idArr))[0]);
                        s.textContent = (\(cssArr))[0];
                        (document.head || document.documentElement).appendChild(s);
                      } catch(_) {}
                    })();
                    """
                    scripts.append(WKUserScript(source: js, injectionTime: .atDocumentEnd, forMainFrameOnly: true))
                }
            } else {
                let wrapped = """
                (function(){
                  try {
                    var h = String((window.location && window.location.hostname) || '').toLowerCase();
                    if (h === 'localhost' || h === '127.0.0.1') return;
                    \(content)
                  } catch(_) {}
                })();
                """
                scripts.append(WKUserScript(source: wrapped, injectionTime: .atDocumentEnd, forMainFrameOnly: true))
            }
        }
        return scripts
    }

    func openPluginsFolder() {
        try? FileManager.default.createDirectory(at: pluginsDirURL, withIntermediateDirectories: true)
        NSWorkspace.shared.open(pluginsDirURL)
    }

    func statusPayload() -> [String: Any] {
        return [
            "ok": true,
            "adblock_enabled": adblockEnabled,
            "youtube_skipper": youtubeSkipperEnabled,
            "paused_domains": pausedDomains,
            "rule_count": ruleCount,
            "rules_source": rulesSource,
            "rules_compiled": compiledRuleList != nil,
            "compiling": isCompiling,
            "plugins_dir": pluginsDirURL.path,
            "plugins": listLocalPlugins(),
        ]
    }
}

// MARK: - Native WebKit Web Extensions (`WKWebExtensionController`, macOS 15.4+ — Proton Pass & MV3)

@available(macOS 15.4, *)
@MainActor
final class WebExtTabAdapter: NSObject, WKWebExtensionTab {
    weak var browser: NativeRealBrowserController?
    weak var tab: RealBrowserTab?
    weak var windowAdapter: WebExtWindowAdapter?

    init(browser: NativeRealBrowserController, tab: RealBrowserTab, windowAdapter: WebExtWindowAdapter) {
        self.browser = browser
        self.tab = tab
        self.windowAdapter = windowAdapter
        super.init()
    }

    func window(for context: WKWebExtensionContext) -> (any WKWebExtensionWindow)? {
        windowAdapter
    }

    func indexInWindow(for context: WKWebExtensionContext) -> Int {
        guard let b = browser, let t = tab, let idx = b.tabs.firstIndex(where: { $0.id == t.id }) else {
            return NSNotFound
        }
        return idx
    }

    func webView(for context: WKWebExtensionContext) -> WKWebView? {
        tab?.webView
    }

    func title(for context: WKWebExtensionContext) -> String? {
        guard let t = tab else { return nil }
        if t.isBlankNewTab { return "New Tab" }
        let live = t.webView.title?.trimmingCharacters(in: .whitespacesAndNewlines)
        if let l = live, !l.isEmpty { return l }
        return t.cachedTitle
    }

    func url(for context: WKWebExtensionContext) -> URL? {
        guard let t = tab, !t.isBlankNewTab else { return nil }
        if let u = t.webView.url, u.absoluteString != "about:blank", !u.absoluteString.contains("/__newtab") {
            return u
        }
        if let p = t.pendingURL, !p.isEmpty {
            return URL(string: p)
        }
        return nil
    }

    func pendingURL(for context: WKWebExtensionContext) -> URL? {
        guard let p = tab?.pendingURL, !p.isEmpty else { return nil }
        return URL(string: p)
    }

    func isLoadingComplete(for context: WKWebExtensionContext) -> Bool {
        guard let t = tab else { return true }
        return !t.webView.isLoading
    }

    func loadURL(_ url: URL, for context: WKWebExtensionContext, completionHandler: @escaping ((any Error)?) -> Void) {
        guard let b = browser, let t = tab else {
            completionHandler(nil)
            return
        }
        let scheme = (url.scheme ?? "").lowercased()
        if scheme == "webkit-extension" {
            // Normal WKWebViews cannot navigate directly to webkit-extension:// URLs;
            // open an extension-configured tab and swap cleanly.
            let oldId = t.id
            let wasActive = (b.activeTabId == oldId)
            b.createTab(
                initialURL: url.absoluteString,
                makeActive: wasActive,
                customConfiguration: context.webViewConfiguration,
                profileId: t.profileId,
                focusWebView: wasActive,
                suppressAddressBarFocus: true
            )
            if b.tabs.count > 1 {
                b.closeTab(id: oldId, stopLoading: true)
            }
            completionHandler(nil)
            return
        }
        t.isBlankNewTab = false
        t.pendingURL = nil
        t.webView.load(URLRequest(url: url))
        completionHandler(nil)
    }

    func reload(fromOrigin: Bool, for context: WKWebExtensionContext, completionHandler: @escaping ((any Error)?) -> Void) {
        guard let t = tab else { completionHandler(nil); return }
        if fromOrigin {
            t.webView.reloadFromOrigin()
        } else {
            t.webView.reload()
        }
        completionHandler(nil)
    }

    func close(for context: WKWebExtensionContext, completionHandler: @escaping ((any Error)?) -> Void) {
        if let b = browser, let t = tab {
            b.closeTab(id: t.id, stopLoading: true)
        }
        completionHandler(nil)
    }

    func activate(for context: WKWebExtensionContext, completionHandler: @escaping ((any Error)?) -> Void) {
        if let b = browser, let t = tab {
            b.activateTab(id: t.id, focusWebView: !t.isBlankNewTab)
        }
        completionHandler(nil)
    }
}

@available(macOS 15.4, *)
@MainActor
final class WebExtWindowAdapter: NSObject, WKWebExtensionWindow {
    weak var browser: NativeRealBrowserController?
    weak var manager: NativeWebExtensionsManager?

    init(browser: NativeRealBrowserController, manager: NativeWebExtensionsManager) {
        self.browser = browser
        self.manager = manager
        super.init()
    }

    func tabs(for context: WKWebExtensionContext) -> [any WKWebExtensionTab] {
        guard let b = browser, let m = manager else { return [] }
        return b.tabs.map { m.adapter(for: $0) }
    }

    func activeTab(for context: WKWebExtensionContext) -> (any WKWebExtensionTab)? {
        guard let b = browser, let m = manager, let cur = b.activeTab else { return nil }
        return m.adapter(for: cur)
    }

    func windowType(for context: WKWebExtensionContext) -> WKWebExtension.WindowType {
        .normal
    }

    func windowState(for context: WKWebExtensionContext) -> WKWebExtension.WindowState {
        if let win = browser?.containerView.window, win.styleMask.contains(.fullScreen) {
            return .fullscreen
        }
        return .normal
    }

    func isPrivate(for context: WKWebExtensionContext) -> Bool {
        false
    }

    func frame(for context: WKWebExtensionContext) -> CGRect {
        browser?.containerView.window?.frame ?? CGRect(x: 0, y: 0, width: 1200, height: 800)
    }
}

@available(macOS 15.4, *)
@MainActor
final class NativeWebExtensionsManager: NSObject, WKWebExtensionControllerDelegate, NSPopoverDelegate {
    nonisolated static let protonPassChromeId = "ghmbeldphafepmbegfdlkpapadhbakde"
    nonisolated static let shimVersion = 2

    struct DiscoveredExtension {
        let id: String
        let name: String
        let version: String
        let description: String
        let sourceDir: URL
        let sourceBrowser: String
        let isProtonPass: Bool
    }

    let controller: WKWebExtensionController
    weak var browser: NativeRealBrowserController?
    private(set) var windowAdapter: WebExtWindowAdapter!

    private let stagedRootURL: URL
    private let unpackedRootURL: URL
    private let enabledIdsKey = "SpareMonitorWebExtEnabledIdsV1"
    private let customPathsKey = "SpareMonitorWebExtCustomPathsV1"

    private var discovered: [String: DiscoveredExtension] = [:]
    private var loadedContexts: [String: WKWebExtensionContext] = [:]
    private var loadingIds: Set<String> = []
    private var loadErrors: [String: String] = [:]
    private var iconDataURLCache: [String: String] = [:]
    private var badgeTextCache: [String: String] = [:]
    private var activePopover: NSPopover?
    private var activePopoverExtId: String?

    var onChanged: (() -> Void)?
    var onRequestPopoverAnchor: (() -> (hostView: NSView, fallbackContainer: NSView)?)?

    init(browser: NativeRealBrowserController) {
        self.browser = browser
        let cfg = WKWebExtensionController.Configuration.default()
        self.controller = WKWebExtensionController(configuration: cfg)
        let home = FileManager.default.homeDirectoryForCurrentUser
        let base = home.appendingPathComponent(".mindboard/web-extensions", isDirectory: true)
        self.stagedRootURL = base.appendingPathComponent("staged", isDirectory: true)
        self.unpackedRootURL = base.appendingPathComponent("unpacked", isDirectory: true)
        try? FileManager.default.createDirectory(at: stagedRootURL, withIntermediateDirectories: true)
        try? FileManager.default.createDirectory(at: unpackedRootURL, withIntermediateDirectories: true)
        super.init()
        self.windowAdapter = WebExtWindowAdapter(browser: browser, manager: self)
        self.controller.delegate = self
    }

    func adapter(for tab: RealBrowserTab) -> WebExtTabAdapter {
        if let existing = tab.webExtTabAdapterStorage as? WebExtTabAdapter {
            return existing
        }
        let created = WebExtTabAdapter(browser: browser!, tab: tab, windowAdapter: windowAdapter)
        tab.webExtTabAdapterStorage = created
        return created
    }

    var isProtonPassLoaded: Bool {
        loadedContexts[Self.protonPassChromeId] != nil
    }

    private var enabledMap: [String: Bool] {
        get { (UserDefaults.standard.dictionary(forKey: enabledIdsKey) as? [String: Bool]) ?? [:] }
        set { UserDefaults.standard.set(newValue, forKey: enabledIdsKey) }
    }

    private var customPaths: [String: String] {
        get { (UserDefaults.standard.dictionary(forKey: customPathsKey) as? [String: String]) ?? [:] }
        set { UserDefaults.standard.set(newValue, forKey: customPathsKey) }
    }

    func bootstrap() {
        controller.didOpenWindow(windowAdapter)
        controller.didFocusWindow(windowAdapter)
        refreshDiscovery(autoLoadEnabled: true)
    }

    func refreshDiscovery(autoLoadEnabled: Bool = true) {
        let fm = FileManager.default
        var found: [String: DiscoveredExtension] = [:]

        // 1. Auto-discover Proton Pass from installed Chromium browsers (Chrome, Brave, Arc, Edge)
        let appSupport = fm.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support", isDirectory: true)
        let browserRoots: [(name: String, base: URL)] = [
            ("Chrome", appSupport.appendingPathComponent("Google/Chrome", isDirectory: true)),
            ("Brave", appSupport.appendingPathComponent("BraveSoftware/Brave-Browser", isDirectory: true)),
            ("Arc", appSupport.appendingPathComponent("Arc/User Data", isDirectory: true)),
            ("Edge", appSupport.appendingPathComponent("Microsoft Edge", isDirectory: true)),
        ]
        var bestProton: (ver: String, ext: DiscoveredExtension)? = nil
        for br in browserRoots {
            guard fm.fileExists(atPath: br.base.path) else { continue }
            var profileDirs: [URL] = [br.base.appendingPathComponent("Default", isDirectory: true)]
            if let subs = try? fm.contentsOfDirectory(at: br.base, includingPropertiesForKeys: [.isDirectoryKey], options: [.skipsHiddenFiles]) {
                for s in subs where s.lastPathComponent.hasPrefix("Profile ") {
                    profileDirs.append(s)
                }
            }
            for prof in profileDirs {
                let extRoot = prof.appendingPathComponent("Extensions/\(Self.protonPassChromeId)", isDirectory: true)
                guard let versions = try? fm.contentsOfDirectory(at: extRoot, includingPropertiesForKeys: [.isDirectoryKey], options: [.skipsHiddenFiles]),
                      !versions.isEmpty else { continue }
                let sorted = versions.sorted {
                    $0.lastPathComponent.compare($1.lastPathComponent, options: .numeric) == .orderedDescending
                }
                for vDir in sorted {
                    let manifestURL = vDir.appendingPathComponent("manifest.json")
                    guard let meta = readManifestMeta(at: manifestURL) else { continue }
                    let candidate = DiscoveredExtension(
                        id: Self.protonPassChromeId,
                        name: meta.name.isEmpty ? "Proton Pass" : meta.name,
                        version: meta.version,
                        description: meta.description,
                        sourceDir: vDir,
                        sourceBrowser: br.name,
                        isProtonPass: true
                    )
                    if bestProton == nil || candidate.version.compare(bestProton!.ver, options: .numeric) == .orderedDescending {
                        bestProton = (candidate.version, candidate)
                    }
                    break
                }
            }
        }
        if let p = bestProton?.ext {
            found[p.id] = p
        }

        // 2. Scan ~/.mindboard/web-extensions/unpacked/
        if let unpackedSubs = try? fm.contentsOfDirectory(at: unpackedRootURL, includingPropertiesForKeys: [.isDirectoryKey], options: [.skipsHiddenFiles]) {
            for dir in unpackedSubs {
                let manifestURL = dir.appendingPathComponent("manifest.json")
                guard let meta = readManifestMeta(at: manifestURL) else { continue }
                let isPP = dir.lastPathComponent == Self.protonPassChromeId || meta.name.lowercased().contains("proton pass")
                let extId = isPP ? Self.protonPassChromeId : sanitizeExtensionId(dir.lastPathComponent)
                if found[extId] == nil {
                    found[extId] = DiscoveredExtension(
                        id: extId,
                        name: meta.name.isEmpty ? dir.lastPathComponent : meta.name,
                        version: meta.version,
                        description: meta.description,
                        sourceDir: dir,
                        sourceBrowser: "Local Folder",
                        isProtonPass: isPP
                    )
                }
            }
        }

        // 3. Scan user-imported custom unpacked extension paths
        for (extId, rawPath) in customPaths {
            let dir = URL(fileURLWithPath: rawPath, isDirectory: true)
            let manifestURL = dir.appendingPathComponent("manifest.json")
            guard let meta = readManifestMeta(at: manifestURL) else { continue }
            let isPP = extId == Self.protonPassChromeId || meta.name.lowercased().contains("proton pass")
            found[extId] = DiscoveredExtension(
                id: extId,
                name: meta.name.isEmpty ? dir.lastPathComponent : meta.name,
                version: meta.version,
                description: meta.description,
                sourceDir: dir,
                sourceBrowser: "Custom",
                isProtonPass: isPP
            )
        }

        self.discovered = found

        // Auto-enable Proton Pass on first discovery unless the user explicitly disabled it
        if found[Self.protonPassChromeId] != nil {
            var map = enabledMap
            if map[Self.protonPassChromeId] == nil {
                map[Self.protonPassChromeId] = true
                enabledMap = map
            }
        }

        if autoLoadEnabled {
            let map = enabledMap
            for (extId, ext) in found where map[extId] == true {
                if loadedContexts[extId] == nil && !loadingIds.contains(extId) {
                    loadExtension(ext)
                }
            }
        }
        onChanged?()
    }

    private func sanitizeExtensionId(_ raw: String) -> String {
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_."))
        let cleaned = raw.unicodeScalars.map { allowed.contains($0) ? Character($0) : "-" }
        let s = String(cleaned).trimmingCharacters(in: CharacterSet(charactersIn: "-."))
        return s.isEmpty ? "ext-\(abs(raw.hashValue))" : String(s.prefix(48))
    }

    private func readManifestMeta(at url: URL) -> (name: String, version: String, description: String, manifestVersion: Int)? {
        guard let data = try? Data(contentsOf: url),
              let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            return nil
        }
        let mv = (obj["manifest_version"] as? NSNumber)?.intValue ?? 0
        guard mv >= 2 else { return nil }
        let name = ((obj["name"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let ver = ((obj["version"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let desc = ((obj["description"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return (name, ver, desc, mv)
    }

    nonisolated private static func webkitShimSource() -> String {
        return """
        (function() {
          var noopEv = function() {
            return {
              addListener: function() {},
              removeListener: function() {},
              hasListener: function() { return false; },
              hasListeners: function() { return false; }
            };
          };
          var _b = (typeof browser !== 'undefined' && browser) ? browser : null;
          var _c = (typeof chrome !== 'undefined' && chrome) ? chrome : null;
          var list = [_b, _c];
          for (var i = 0; i < list.length; i++) {
            var ns = list[i];
            if (!ns || !ns.runtime) continue;
            if (!ns.runtime.onUpdateAvailable) {
              try { Object.defineProperty(ns.runtime, 'onUpdateAvailable', { value: noopEv(), configurable: true }); } catch (_) {}
            }
            if (!ns.runtime.onRestartRequired) {
              try { Object.defineProperty(ns.runtime, 'onRestartRequired', { value: noopEv(), configurable: true }); } catch (_) {}
            }
          }
          if (_b) {
            try { Object.defineProperty(globalThis, 'browser', { get: function() { return _b; }, set: function() {}, configurable: false }); } catch (_) {}
          }
          if (_c) {
            try { Object.defineProperty(globalThis, 'chrome', { get: function() { return _c; }, set: function() {}, configurable: false }); } catch (_) {}
          }
        })();
        """
    }

    /// Stages a WebKit-compatible copy of an unpacked Chrome/MV3 extension into ~/.mindboard/web-extensions/staged/<id>
    nonisolated private static func stageExtension(_ ext: DiscoveredExtension, stagedRootURL: URL) throws -> URL {
        let fm = FileManager.default
        let dest = stagedRootURL.appendingPathComponent(ext.id, isDirectory: true)
        let metaURL = dest.appendingPathComponent(".sm_stage_meta.json")
        if fm.fileExists(atPath: dest.path),
           let mData = try? Data(contentsOf: metaURL),
           let mObj = (try? JSONSerialization.jsonObject(with: mData)) as? [String: Any],
           (mObj["source"] as? String) == ext.sourceDir.path,
           (mObj["version"] as? String) == ext.version,
           (mObj["shim_version"] as? Int) == Self.shimVersion {
            return dest
        }

        if fm.fileExists(atPath: dest.path) {
            try fm.removeItem(at: dest)
        }
        try fm.copyItem(at: ext.sourceDir, to: dest)

        // Write WebKit compatibility shim
        let shimFileName = "_sm_webkit_shim.js"
        try Self.webkitShimSource().write(to: dest.appendingPathComponent(shimFileName), atomically: true, encoding: .utf8)

        // Patch manifest.json for WebKit MV3 compatibility
        let manifestURL = dest.appendingPathComponent("manifest.json")
        if let mData = try? Data(contentsOf: manifestURL),
           var manifest = (try? JSONSerialization.jsonObject(with: mData)) as? [String: Any] {
            if var bg = manifest["background"] as? [String: Any] {
                if let sw = bg["service_worker"] as? String, !sw.isEmpty {
                    manifest["background"] = [
                        "scripts": [shimFileName, sw],
                        "persistent": false,
                    ]
                } else if var scripts = bg["scripts"] as? [String] {
                    if !scripts.contains(shimFileName) {
                        scripts.insert(shimFileName, at: 0)
                    }
                    bg["scripts"] = scripts
                    let mv = (manifest["manifest_version"] as? NSNumber)?.intValue ?? 3
                    if mv >= 3 {
                        bg["persistent"] = false
                    }
                    manifest["background"] = bg
                }
            }
            if var csList = manifest["content_scripts"] as? [[String: Any]] {
                for i in 0..<csList.count {
                    let world = ((csList[i]["world"] as? String) ?? "").uppercased()
                    if world == "MAIN" { continue }
                    if var jsArr = csList[i]["js"] as? [String], !jsArr.contains(shimFileName) {
                        jsArr.insert(shimFileName, at: 0)
                        csList[i]["js"] = jsArr
                    }
                }
                manifest["content_scripts"] = csList
            }
            let outData = try JSONSerialization.data(withJSONObject: manifest, options: [.prettyPrinted])
            try outData.write(to: manifestURL)
        }

        // Inject shim into top-level extension HTML pages (popup.html, settings.html, onboarding.html, dropdown.html, toast.html)
        if let items = try? fm.contentsOfDirectory(at: dest, includingPropertiesForKeys: nil, options: [.skipsHiddenFiles]) {
            for file in items where file.pathExtension.lowercased() == "html" {
                guard var html = try? String(contentsOf: file, encoding: .utf8),
                      !html.contains(shimFileName) else { continue }
                let tag = "<script src=\"\(shimFileName)\"></script>"
                if let r = html.range(of: "<head>", options: [.caseInsensitive]) {
                    html.replaceSubrange(r, with: "<head>\(tag)")
                    try? html.write(to: file, atomically: true, encoding: .utf8)
                }
            }
        }

        let stageMeta: [String: Any] = [
            "source": ext.sourceDir.path,
            "version": ext.version,
            "shim_version": Self.shimVersion,
        ]
        if let metaData = try? JSONSerialization.data(withJSONObject: stageMeta, options: [.prettyPrinted]) {
            try? metaData.write(to: metaURL)
        }
        return dest
    }

    private func loadExtension(_ ext: DiscoveredExtension) {
        guard loadedContexts[ext.id] == nil, !loadingIds.contains(ext.id) else { return }
        loadingIds.insert(ext.id)
        loadErrors.removeValue(forKey: ext.id)
        let extCopy = ext
        let stageRoot = self.stagedRootURL

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self else { return }
            do {
                let stagedURL = try NativeWebExtensionsManager.stageExtension(extCopy, stagedRootURL: stageRoot)
                Task { @MainActor [weak self] in
                    guard let self = self else { return }
                    defer { self.loadingIds.remove(extCopy.id) }
                    do {
                        let wkExt = try await WKWebExtension(resourceBaseURL: stagedURL)
                        let ctx = WKWebExtensionContext(for: wkExt)
                        ctx.uniqueIdentifier = extCopy.id
                        ctx.isInspectable = true
                        for perm in wkExt.requestedPermissions {
                            ctx.setPermissionStatus(.grantedExplicitly, for: perm)
                        }
                        for mp in wkExt.allRequestedMatchPatterns {
                            ctx.setPermissionStatus(.grantedExplicitly, for: mp)
                        }
                        if let allUrls = try? WKWebExtension.MatchPattern(string: "<all_urls>") {
                            ctx.setPermissionStatus(.grantedExplicitly, for: allUrls)
                        }
                        try self.controller.load(ctx)
                        self.loadedContexts[extCopy.id] = ctx
                        self.cacheIcon(for: extCopy.id, context: ctx, tab: self.browser?.activeTab)
                        // Re-attach user scripts so account.proton.me auth bridge activates immediately
                        self.browser?.applyExtensionsToAllTabs(reloadActive: false)
                        self.onChanged?()
                    } catch {
                        self.loadErrors[extCopy.id] = error.localizedDescription
                        self.onChanged?()
                    }
                }
            } catch {
                DispatchQueue.main.async { [weak self] in
                    guard let self = self else { return }
                    self.loadingIds.remove(extCopy.id)
                    self.loadErrors[extCopy.id] = error.localizedDescription
                    self.onChanged?()
                }
            }
        }
    }

    func setExtensionEnabled(id: String, enabled: Bool) {
        var map = enabledMap
        map[id] = enabled
        enabledMap = map
        if enabled {
            if let ext = discovered[id] {
                loadExtension(ext)
            } else {
                refreshDiscovery(autoLoadEnabled: true)
            }
        } else {
            if activePopoverExtId == id {
                activePopover?.performClose(nil)
                activePopover = nil
                activePopoverExtId = nil
            }
            if let ctx = loadedContexts.removeValue(forKey: id) {
                try? controller.unload(ctx)
            }
            badgeTextCache.removeValue(forKey: id)
            browser?.applyExtensionsToAllTabs(reloadActive: false)
            onChanged?()
        }
    }

    func importUnpackedExtensionWithPanel(hostWindow: NSWindow?, completion: @escaping ([String: Any]) -> Void) {
        let panel = NSOpenPanel()
        panel.title = "Choose Unpacked Web Extension Folder"
        panel.message = "Select an unpacked extension folder containing manifest.json (Chrome / MV3 / Proton Pass)."
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        let finish: (NSApplication.ModalResponse) -> Void = { [weak self] resp in
            guard let self = self else { return }
            guard resp == .OK, let dirURL = panel.url else {
                completion(["ok": false, "cancelled": true])
                return
            }
            let manifestURL = dirURL.appendingPathComponent("manifest.json")
            guard let meta = self.readManifestMeta(at: manifestURL) else {
                completion(["ok": false, "error": "No valid manifest.json found in \(dirURL.lastPathComponent)"])
                return
            }
            let isPP = dirURL.path.contains(Self.protonPassChromeId) || meta.name.lowercased().contains("proton pass")
            let extId = isPP ? Self.protonPassChromeId : self.sanitizeExtensionId(dirURL.lastPathComponent)
            var paths = self.customPaths
            paths[extId] = dirURL.path
            self.customPaths = paths
            var map = self.enabledMap
            map[extId] = true
            self.enabledMap = map
            if let old = self.loadedContexts.removeValue(forKey: extId) {
                try? self.controller.unload(old)
            }
            self.refreshDiscovery(autoLoadEnabled: true)
            completion(["ok": true, "id": extId, "name": meta.name])
        }
        if let win = hostWindow {
            panel.beginSheetModal(for: win, completionHandler: finish)
        } else {
            finish(panel.runModal())
        }
    }

    private func pngDataURL(from image: NSImage?) -> String? {
        guard let img = image else { return nil }
        let targetSize = NSSize(width: 32, height: 32)
        let rep = NSBitmapImageRep(
            bitmapDataPlanes: nil,
            pixelsWide: Int(targetSize.width),
            pixelsHigh: Int(targetSize.height),
            bitsPerSample: 8,
            samplesPerPixel: 4,
            hasAlpha: true,
            isPlanar: false,
            colorSpaceName: .deviceRGB,
            bytesPerRow: 0,
            bitsPerPixel: 0
        )
        guard let bitmap = rep else { return nil }
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: bitmap)
        img.draw(in: NSRect(origin: .zero, size: targetSize), from: .zero, operation: .sourceOver, fraction: 1.0)
        NSGraphicsContext.restoreGraphicsState()
        guard let png = bitmap.representation(using: .png, properties: [:]) else { return nil }
        return "data:image/png;base64,\(png.base64EncodedString())"
    }

    private func cacheIcon(for extId: String, context: WKWebExtensionContext, tab: RealBrowserTab?) {
        let tabAdapter = tab.map { adapter(for: $0) }
        let action = context.action(for: tabAdapter)
        let img = action?.icon(for: CGSize(width: 32, height: 32))
            ?? context.webExtension.actionIcon(for: CGSize(width: 32, height: 32))
            ?? context.webExtension.icon(for: CGSize(width: 32, height: 32))
        if let dataURL = pngDataURL(from: img) {
            iconDataURLCache[extId] = dataURL
        }
        if let badge = action?.badgeText {
            badgeTextCache[extId] = badge
        }
    }

    /// Lightweight bridge active ONLY on account.proton.me & pass.proton.me so Proton's
    /// "Sign in with Proton" fork handshake connects seamlessly to the loaded Proton Pass extension.
    func makeProtonAuthBridgeScript() -> WKUserScript? {
        guard isProtonPassLoaded else { return nil }
        let ppId = Self.protonPassChromeId
        let src = """
        (function() {
          try {
            var h = String((window.location && window.location.hostname) || '').toLowerCase();
            if (h !== 'account.proton.me' && h !== 'pass.proton.me') return;
          } catch (_) { return; }
          var PP_ID = '\(ppId)';
          var PP_TYPES = {
            'pass-installed': 1,
            'pass-account-probe': 1,
            'fork': 1,
            'auth-ext': 1,
            'pass-onboarding': 1
          };
          var br = (typeof window.browser !== 'undefined' && window.browser && window.browser.runtime && window.browser.runtime.sendMessage)
            ? window.browser.runtime
            : null;
          if (!br) return;
          var origSend = br.sendMessage.bind(br);
          function rewriteId(extId, msg) {
            if (msg && typeof msg === 'object' && PP_TYPES[msg.type]) return PP_ID;
            if (typeof extId === 'string' && extId.toLowerCase().indexOf('proton') >= 0) return PP_ID;
            return extId || PP_ID;
          }
          try {
            Object.defineProperty(br, 'sendMessage', {
              value: function(extId, msg, opts) {
                if (typeof extId === 'string') {
                  var target = rewriteId(extId, msg);
                  return arguments.length >= 3 ? origSend(target, msg, opts) : origSend(target, msg);
                }
                return origSend.apply(br, arguments);
              },
              configurable: true,
              writable: true
            });
          } catch (_) {}
          if (!window.chrome) {
            try { window.chrome = {}; } catch (_) {}
          }
          if (window.chrome && !window.chrome.runtime) {
            window.chrome.runtime = {
              lastError: undefined,
              sendMessage: function(extId, msg, opts, cb) {
                var callback = null;
                var message = msg;
                var target = PP_ID;
                if (typeof extId === 'string') {
                  target = rewriteId(extId, msg);
                  if (typeof opts === 'function') { callback = opts; }
                  else if (typeof cb === 'function') { callback = cb; }
                } else {
                  message = extId;
                  if (typeof msg === 'function') { callback = msg; }
                  else if (typeof opts === 'function') { callback = opts; }
                }
                var p = origSend(target, message);
                if (callback) {
                  p.then(function(res) {
                    window.chrome.runtime.lastError = undefined;
                    try { callback(res); } catch (_) {}
                  }, function(err) {
                    window.chrome.runtime.lastError = { message: String(err && err.message || err || 'Extension error') };
                    try { callback(undefined); } catch (_) {}
                  });
                  return;
                }
                return p;
              }
            };
          }
        })();
        """
        return WKUserScript(source: src, injectionTime: .atDocumentStart, forMainFrameOnly: false)
    }

    func toggleActionPopup(id: String, domRect: [String: Double]?) {
        guard let ctx = loadedContexts[id] else {
            if let ext = discovered[id] {
                setExtensionEnabled(id: id, enabled: true)
                _ = ext
            }
            return
        }
        if let pop = activePopover, pop.isShown, activePopoverExtId == id {
            pop.performClose(nil)
            activePopover = nil
            activePopoverExtId = nil
            return
        }
        activePopover?.performClose(nil)
        activePopover = nil
        activePopoverExtId = nil

        let curTabAdapter = browser?.activeTab.map { adapter(for: $0) }
        guard let action = ctx.action(for: curTabAdapter) else { return }
        if !action.presentsPopup {
            ctx.performAction(for: curTabAdapter)
            return
        }
        presentPopover(for: action, extId: id, domRect: domRect)
    }

    func openExtensionOptions(id: String) {
        guard let ctx = loadedContexts[id], let b = browser else { return }
        let targetURL = ctx.optionsPageURL ?? ctx.baseURL.appendingPathComponent("settings.html")
        activePopover?.performClose(nil)
        b.createTab(
            initialURL: targetURL.absoluteString,
            makeActive: true,
            customConfiguration: ctx.webViewConfiguration,
            focusWebView: true,
            suppressAddressBarFocus: true
        )
    }

    private func presentPopover(for action: WKWebExtension.Action, extId: String, domRect: [String: Double]?) {
        guard let popover = action.popupPopover,
              let anchorCtx = onRequestPopoverAnchor?() else { return }
        let hostView = anchorCtx.hostView
        let fallback = anchorCtx.fallbackContainer
        popover.behavior = .transient
        popover.animates = true
        popover.delegate = self

        let anchorRect: NSRect
        if let r = domRect,
           let x = r["x"], let y = r["y"], let w = r["width"], let h = r["height"],
           w > 2, h > 2 {
            let flippedY = Double(hostView.bounds.height) - (y + h)
            let clampedX = min(max(8.0, x), max(8.0, Double(hostView.bounds.width) - w - 8.0))
            let clampedY = min(max(8.0, flippedY), max(8.0, Double(hostView.bounds.height) - h - 8.0))
            anchorRect = NSRect(x: clampedX, y: clampedY, width: w, height: h)
        } else {
            let f = fallback.frame
            anchorRect = NSRect(x: max(12, f.maxX - 110), y: min(hostView.bounds.height - 32, f.maxY + 4), width: 28, height: 24)
        }

        activePopover = popover
        activePopoverExtId = extId
        popover.show(relativeTo: anchorRect, of: hostView, preferredEdge: .minY)
        if let popWV = action.popupWebView {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.08) {
                popWV.window?.makeKey()
                popWV.window?.makeFirstResponder(popWV)
            }
        }
    }

    func popoverDidClose(_ notification: Notification) {
        if let pop = notification.object as? NSPopover, pop === activePopover {
            activePopover = nil
            activePopoverExtId = nil
        }
    }

    // MARK: Tab Lifecycle Notifications

    func notifyTabOpened(_ tab: RealBrowserTab) {
        controller.didOpenTab(adapter(for: tab))
    }

    func notifyTabClosed(_ tab: RealBrowserTab) {
        controller.didCloseTab(adapter(for: tab), windowIsClosing: false)
    }

    func notifyTabActivated(_ tab: RealBrowserTab, previous: RealBrowserTab?) {
        controller.didActivateTab(adapter(for: tab), previousActiveTab: previous.map { adapter(for: $0) })
        for (extId, ctx) in loadedContexts {
            cacheIcon(for: extId, context: ctx, tab: tab)
        }
    }

    func notifyTabPropertiesChanged(_ props: WKWebExtension.TabChangedProperties, for tab: RealBrowserTab) {
        controller.didChangeTabProperties(props, for: adapter(for: tab))
    }

    func handleKeyEvent(_ event: NSEvent) -> Bool {
        for ctx in loadedContexts.values {
            if ctx.performCommand(for: event) {
                return true
            }
        }
        return false
    }

    func statusPayloads() -> [[String: Any]] {
        let map = enabledMap
        let sorted = discovered.values.sorted { a, b in
            if a.isProtonPass != b.isProtonPass { return a.isProtonPass }
            return a.name.localizedCaseInsensitiveCompare(b.name) == .orderedAscending
        }
        return sorted.map { ext in
            let ctx = loadedContexts[ext.id]
            let isLoaded = (ctx != nil)
            let isEnabled = (map[ext.id] == true)
            let badge = badgeTextCache[ext.id] ?? ""
            var item: [String: Any] = [
                "id": ext.id,
                "name": ext.isProtonPass ? "Proton Pass" : ext.name,
                "full_name": ext.name,
                "version": ext.version,
                "description": ext.description,
                "source_browser": ext.sourceBrowser,
                "is_proton_pass": ext.isProtonPass,
                "enabled": isEnabled,
                "loaded": isLoaded,
                "loading": loadingIds.contains(ext.id),
                "badge_text": badge,
                "has_options": ctx?.webExtension.hasOptionsPage ?? false,
            ]
            if let icon = iconDataURLCache[ext.id] {
                item["icon_data_url"] = icon
            }
            if let err = loadErrors[ext.id], !err.isEmpty {
                item["error"] = err
            }
            return item
        }
    }

    // MARK: WKWebExtensionControllerDelegate

    func webExtensionController(_ controller: WKWebExtensionController, openWindowsFor extensionContext: WKWebExtensionContext) -> [any WKWebExtensionWindow] {
        [windowAdapter]
    }

    func webExtensionController(_ controller: WKWebExtensionController, focusedWindowFor extensionContext: WKWebExtensionContext) -> (any WKWebExtensionWindow)? {
        windowAdapter
    }

    func webExtensionController(
        _ controller: WKWebExtensionController,
        openNewTabUsing configuration: WKWebExtension.TabConfiguration,
        for extensionContext: WKWebExtensionContext,
        completionHandler: @escaping ((any WKWebExtensionTab)?, (any Error)?) -> Void
    ) {
        guard let b = browser else {
            completionHandler(nil, nil)
            return
        }
        let urlStr = configuration.url?.absoluteString
        let isExtURL = (configuration.url?.scheme?.lowercased() == "webkit-extension")
        let shouldActivate = configuration.shouldBeActive
        activePopover?.performClose(nil)
        let created = b.createTab(
            initialURL: urlStr,
            makeActive: shouldActivate,
            customConfiguration: isExtURL ? extensionContext.webViewConfiguration : nil,
            focusWebView: shouldActivate,
            suppressAddressBarFocus: true
        )
        completionHandler(adapter(for: created), nil)
    }

    func webExtensionController(
        _ controller: WKWebExtensionController,
        openNewWindowUsing configuration: WKWebExtension.WindowConfiguration,
        for extensionContext: WKWebExtensionContext,
        completionHandler: @escaping ((any WKWebExtensionWindow)?, (any Error)?) -> Void
    ) {
        guard let b = browser else {
            completionHandler(nil, nil)
            return
        }
        activePopover?.performClose(nil)
        for u in configuration.tabURLs {
            let isExtURL = (u.scheme?.lowercased() == "webkit-extension")
            b.createTab(
                initialURL: u.absoluteString,
                makeActive: true,
                customConfiguration: isExtURL ? extensionContext.webViewConfiguration : nil,
                focusWebView: true,
                suppressAddressBarFocus: true
            )
        }
        completionHandler(windowAdapter, nil)
    }

    func webExtensionController(
        _ controller: WKWebExtensionController,
        openOptionsPageFor extensionContext: WKWebExtensionContext,
        completionHandler: @escaping ((any Error)?) -> Void
    ) {
        openExtensionOptions(id: extensionContext.uniqueIdentifier)
        completionHandler(nil)
    }

    func webExtensionController(
        _ controller: WKWebExtensionController,
        promptForPermissions permissions: Set<WKWebExtension.Permission>,
        in tab: (any WKWebExtensionTab)?,
        for extensionContext: WKWebExtensionContext,
        completionHandler: @escaping (Set<WKWebExtension.Permission>, Date?) -> Void
    ) {
        completionHandler(permissions, nil)
    }

    func webExtensionController(
        _ controller: WKWebExtensionController,
        promptForPermissionMatchPatterns matchPatterns: Set<WKWebExtension.MatchPattern>,
        in tab: (any WKWebExtensionTab)?,
        for extensionContext: WKWebExtensionContext,
        completionHandler: @escaping (Set<WKWebExtension.MatchPattern>, Date?) -> Void
    ) {
        completionHandler(matchPatterns, nil)
    }

    func webExtensionController(
        _ controller: WKWebExtensionController,
        promptForPermissionToAccess urls: Set<URL>,
        in tab: (any WKWebExtensionTab)?,
        for extensionContext: WKWebExtensionContext,
        completionHandler: @escaping (Set<URL>, Date?) -> Void
    ) {
        completionHandler(urls, nil)
    }

    func webExtensionController(_ controller: WKWebExtensionController, didUpdate action: WKWebExtension.Action, forExtensionContext context: WKWebExtensionContext) {
        let extId = context.uniqueIdentifier
        badgeTextCache[extId] = action.badgeText
        if let img = action.icon(for: CGSize(width: 32, height: 32)), let dataURL = pngDataURL(from: img) {
            iconDataURLCache[extId] = dataURL
        }
        onChanged?()
    }

    func webExtensionController(
        _ controller: WKWebExtensionController,
        presentActionPopup action: WKWebExtension.Action,
        for context: WKWebExtensionContext,
        completionHandler: @escaping ((any Error)?) -> Void
    ) {
        presentPopover(for: action, extId: context.uniqueIdentifier, domRect: nil)
        completionHandler(nil)
    }
}

// MARK: - Native macOS WebKit Download Manager (`WKDownloadDelegate` + Finder 1:1 Reveal)

final class NativeDownloadManager: NSObject, WKDownloadDelegate {
    final class Entry {
        let id: String
        var download: WKDownload?
        var filename: String
        var sourceURL: String
        var destinationURL: URL?
        var state: String // "starting" | "downloading" | "completed" | "failed" | "cancelled"
        var bytesReceived: Int64 = 0
        var totalBytes: Int64 = -1
        var progress: Double = 0.0
        var errorMessage: String = ""
        let startedAt: Double
        var finishedAt: Double?
        var transientTabId: String?
        var observations: [NSKeyValueObservation] = []
        var lastEmitAt: CFAbsoluteTime = 0

        init(id: String, download: WKDownload, sourceURL: URL?, transientTabId: String?) {
            self.id = id
            self.download = download
            self.sourceURL = sourceURL?.absoluteString ?? ""
            let fallbackName = sourceURL?.lastPathComponent.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            self.filename = (fallbackName.isEmpty || fallbackName == "/") ? "Downloading…" : fallbackName
            self.state = "starting"
            self.startedAt = Date().timeIntervalSince1970
            self.transientTabId = transientTabId
        }

        func toDict() -> [String: Any] {
            var d: [String: Any] = [
                "id": id,
                "filename": filename,
                "source_url": sourceURL,
                "path": destinationURL?.path ?? "",
                "state": state,
                "bytes_received": bytesReceived,
                "total_bytes": totalBytes,
                "progress": progress,
                "started_at": startedAt,
            ]
            if let fin = finishedAt {
                d["finished_at"] = fin
            }
            if !errorMessage.isEmpty {
                d["error"] = errorMessage
            }
            return d
        }
    }

    private var activeByObjectId: [ObjectIdentifier: Entry] = [:]
    private var recentEntries: [Entry] = []
    private var reservedPaths = Set<String>()
    private var nextSeq: Int = 1
    private let maxRecentEntries: Int = 25

    var onDownloadsChanged: (([String: Any]) -> Void)?
    var onCloseTransientTab: ((String) -> Void)?

    var downloadsDirectoryURL: URL {
        FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Downloads", isDirectory: true)
    }

    static func isAttachmentDisposition(_ response: URLResponse) -> Bool {
        guard let http = response as? HTTPURLResponse else { return false }
        for (k, v) in http.allHeaderFields {
            if String(describing: k).lowercased() == "content-disposition" {
                let val = String(describing: v).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                if val == "attachment" || val.hasPrefix("attachment;") || val.hasPrefix("attachment ") {
                    return true
                }
            }
        }
        return false
    }

    static func sanitizeFilename(_ raw: String, response: URLResponse?) -> String {
        var name = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if name.isEmpty, let suggested = response?.suggestedFilename {
            name = suggested.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        if name.isEmpty, let last = response?.url?.lastPathComponent {
            name = last.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        // Strip path separators & control characters to prevent traversal
        let forbidden = CharacterSet(charactersIn: "/\\:\0").union(.controlCharacters)
        name = name.components(separatedBy: forbidden).joined(separator: "-")
        name = name.trimmingCharacters(in: CharacterSet(charactersIn: " ."))
        if name.isEmpty || name == "." || name == ".." {
            name = "download"
        }
        // Append inferred extension when filename has none (common for blob:/data: downloads)
        let ns = name as NSString
        if ns.pathExtension.isEmpty,
           let mime = response?.mimeType?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
           !mime.isEmpty,
           mime != "application/octet-stream",
           let ut = UTType(mimeType: mime),
           let ext = ut.preferredFilenameExtension,
           !ext.isEmpty {
            name = "\(name).\(ext)"
        }
        // Cap excessively long filenames while preserving extension
        if name.count > 180 {
            let ext = (name as NSString).pathExtension
            let stem = (name as NSString).deletingPathExtension
            if !ext.isEmpty && ext.count <= 16 {
                let keep = max(16, 178 - ext.count)
                name = "\(stem.prefix(keep)).\(ext)"
            } else {
                name = String(name.prefix(180))
            }
        }
        return name
    }

    static func splitStemAndExtension(_ filename: String) -> (stem: String, ext: String) {
        let lower = filename.lowercased()
        let compoundExts = [".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst", ".user.js"]
        for cext in compoundExts {
            if lower.hasSuffix(cext) && filename.count > cext.count {
                let cut = filename.index(filename.endIndex, offsetBy: -cext.count)
                return (String(filename[..<cut]), String(filename[cut...]))
            }
        }
        let ns = filename as NSString
        let ext = ns.pathExtension
        let stem = ns.deletingPathExtension
        if !ext.isEmpty && !stem.isEmpty {
            return (stem, ".\(ext)")
        }
        return (filename, "")
    }

    private func resolveUniqueDestinationURL(suggestedFilename: String, response: URLResponse) -> URL {
        let fm = FileManager.default
        let dir = downloadsDirectoryURL
        try? fm.createDirectory(at: dir, withIntermediateDirectories: true)
        let clean = Self.sanitizeFilename(suggestedFilename, response: response)
        let firstCandidate = dir.appendingPathComponent(clean)
        if !fm.fileExists(atPath: firstCandidate.path) && !reservedPaths.contains(firstCandidate.path) {
            reservedPaths.insert(firstCandidate.path)
            return firstCandidate
        }
        let parts = Self.splitStemAndExtension(clean)
        for idx in 1...9999 {
            let candidateName = "\(parts.stem) (\(idx))\(parts.ext)"
            let candidate = dir.appendingPathComponent(candidateName)
            if !fm.fileExists(atPath: candidate.path) && !reservedPaths.contains(candidate.path) {
                reservedPaths.insert(candidate.path)
                return candidate
            }
        }
        let fallbackName = "\(parts.stem)-\(UUID().uuidString.prefix(8))\(parts.ext)"
        let fallback = dir.appendingPathComponent(fallbackName)
        reservedPaths.insert(fallback.path)
        return fallback
    }

    func attach(_ download: WKDownload, sourceURL: URL?, transientTabId: String? = nil) {
        let work = { [weak self] in
            guard let self = self else { return }
            let oid = ObjectIdentifier(download)
            if self.activeByObjectId[oid] != nil { return }
            let id = "dl-\(self.nextSeq)"
            self.nextSeq += 1
            let entry = Entry(id: id, download: download, sourceURL: sourceURL, transientTabId: transientTabId)
            self.activeByObjectId[oid] = entry
            self.recentEntries.insert(entry, at: 0)
            if self.recentEntries.count > self.maxRecentEntries {
                self.recentEntries = Array(self.recentEntries.prefix(self.maxRecentEntries))
            }
            download.delegate = self

            let prog = download.progress
            let syncProgress: () -> Void = { [weak self, weak entry] in
                guard let self = self, let entry = entry, entry.state == "downloading" || entry.state == "starting" else { return }
                let completed = prog.completedUnitCount
                let total = prog.totalUnitCount
                if completed >= 0 { entry.bytesReceived = completed }
                if total > 0 {
                    entry.totalBytes = total
                    entry.progress = min(1.0, max(0.0, Double(completed) / Double(total)))
                } else {
                    entry.progress = max(0.0, min(1.0, prog.fractionCompleted))
                }
                let now = CFAbsoluteTimeGetCurrent()
                if now - entry.lastEmitAt >= 0.14 {
                    entry.lastEmitAt = now
                    self.emitUpdate(event: "progress", entry: entry)
                }
            }
            entry.observations = [
                prog.observe(\.completedUnitCount, options: [.new]) { _, _ in
                    DispatchQueue.main.async(execute: syncProgress)
                },
                prog.observe(\.totalUnitCount, options: [.new]) { _, _ in
                    DispatchQueue.main.async(execute: syncProgress)
                },
                prog.observe(\.fractionCompleted, options: [.new]) { _, _ in
                    DispatchQueue.main.async(execute: syncProgress)
                },
            ]
            self.emitUpdate(event: "starting", entry: entry)
        }
        if Thread.isMainThread {
            work()
        } else {
            DispatchQueue.main.async(execute: work)
        }
    }

    func statusPayload(event: String = "sync", entry: Entry? = nil) -> [String: Any] {
        let activeCount = recentEntries.filter { $0.state == "starting" || $0.state == "downloading" }.count
        var payload: [String: Any] = [
            "ok": true,
            "event": event,
            "downloads_dir": downloadsDirectoryURL.path,
            "active_count": activeCount,
            "items": recentEntries.map { $0.toDict() },
        ]
        if let e = entry {
            payload["item"] = e.toDict()
        }
        return payload
    }

    private func emitUpdate(event: String, entry: Entry? = nil) {
        onDownloadsChanged?(statusPayload(event: event, entry: entry))
    }

    func pushFullState() {
        emitUpdate(event: "sync", entry: nil)
    }

    private func entryForLookup(id: String?, path: String?) -> Entry? {
        if let id = id, !id.isEmpty, let hit = recentEntries.first(where: { $0.id == id }) {
            return hit
        }
        if let path = path, !path.isEmpty, let hit = recentEntries.first(where: { $0.destinationURL?.path == path }) {
            return hit
        }
        return nil
    }

    func revealDownload(id: String?, path: String?) {
        if let entry = entryForLookup(id: id, path: path), let url = entry.destinationURL {
            if FileManager.default.fileExists(atPath: url.path) {
                NSWorkspace.shared.activateFileViewerSelecting([url])
                return
            }
        }
        if let path = path, !path.isEmpty {
            let candidate = URL(fileURLWithPath: path).standardizedFileURL
            let dlRoot = downloadsDirectoryURL.standardizedFileURL.path
            if candidate.path.hasPrefix(dlRoot + "/") && FileManager.default.fileExists(atPath: candidate.path) {
                NSWorkspace.shared.activateFileViewerSelecting([candidate])
                return
            }
        }
        openDownloadsFolder()
    }

    func openDownload(id: String?, path: String?) {
        guard let entry = entryForLookup(id: id, path: path),
              let url = entry.destinationURL,
              FileManager.default.fileExists(atPath: url.path) else {
            return
        }
        NSWorkspace.shared.open(url)
    }

    func cancelDownload(id: String) {
        guard let entry = recentEntries.first(where: { $0.id == id }),
              let dl = entry.download else { return }
        entry.state = "cancelled"
        dl.cancel { [weak self] _ in
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.cleanupFinished(download: dl, entry: entry)
                entry.finishedAt = Date().timeIntervalSince1970
                self.emitUpdate(event: "cancelled", entry: entry)
            }
        }
    }

    func clearFinished() {
        recentEntries.removeAll { $0.state != "starting" && $0.state != "downloading" }
        emitUpdate(event: "cleared", entry: nil)
    }

    func openDownloadsFolder() {
        let dir = downloadsDirectoryURL
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        NSWorkspace.shared.open(dir)
    }

    private func cleanupFinished(download: WKDownload, entry: Entry) {
        let oid = ObjectIdentifier(download)
        activeByObjectId.removeValue(forKey: oid)
        entry.observations.removeAll()
        entry.download = nil
        if let p = entry.destinationURL?.path {
            reservedPaths.remove(p)
        }
    }

    // MARK: - WKDownloadDelegate

    func download(
        _ download: WKDownload,
        decideDestinationUsing response: URLResponse,
        suggestedFilename: String,
        completionHandler: @escaping (URL?) -> Void
    ) {
        let oid = ObjectIdentifier(download)
        let entry: Entry
        if let existing = activeByObjectId[oid] {
            entry = existing
        } else {
            let id = "dl-\(nextSeq)"
            nextSeq += 1
            let created = Entry(id: id, download: download, sourceURL: response.url, transientTabId: nil)
            activeByObjectId[oid] = created
            recentEntries.insert(created, at: 0)
            if recentEntries.count > maxRecentEntries {
                recentEntries = Array(recentEntries.prefix(maxRecentEntries))
            }
            entry = created
        }

        let destURL = resolveUniqueDestinationURL(suggestedFilename: suggestedFilename, response: response)
        entry.filename = destURL.lastPathComponent
        entry.destinationURL = destURL
        if entry.sourceURL.isEmpty, let u = response.url?.absoluteString {
            entry.sourceURL = u
        }
        if response.expectedContentLength > 0 {
            entry.totalBytes = response.expectedContentLength
        }
        entry.state = "downloading"
        emitUpdate(event: "started", entry: entry)
        completionHandler(destURL)

        if let tabId = entry.transientTabId {
            entry.transientTabId = nil
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.08) { [weak self] in
                self?.onCloseTransientTab?(tabId)
            }
        }
    }

    func downloadDidFinish(_ download: WKDownload) {
        let oid = ObjectIdentifier(download)
        guard let entry = activeByObjectId[oid] else { return }
        cleanupFinished(download: download, entry: entry)
        if let dest = entry.destinationURL,
           let attrs = try? FileManager.default.attributesOfItem(atPath: dest.path),
           let sz = attrs[.size] as? NSNumber {
            entry.bytesReceived = sz.int64Value
            if entry.totalBytes <= 0 {
                entry.totalBytes = sz.int64Value
            }
        }
        entry.progress = 1.0
        entry.state = "completed"
        entry.finishedAt = Date().timeIntervalSince1970
        if let destPath = entry.destinationURL?.path {
            DistributedNotificationCenter.default().post(
                name: NSNotification.Name("com.apple.DownloadFileFinished"),
                object: destPath
            )
        }
        emitUpdate(event: "completed", entry: entry)
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        let oid = ObjectIdentifier(download)
        guard let entry = activeByObjectId[oid] else { return }
        cleanupFinished(download: download, entry: entry)
        let nsErr = error as NSError
        let isCancelled = entry.state == "cancelled" || (nsErr.domain == NSURLErrorDomain && nsErr.code == NSURLErrorCancelled)
        entry.state = isCancelled ? "cancelled" : "failed"
        entry.errorMessage = isCancelled ? "" : error.localizedDescription
        entry.finishedAt = Date().timeIntervalSince1970
        emitUpdate(event: entry.state, entry: entry)
    }

    func download(
        _ download: WKDownload,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        decisionHandler: @escaping (WKDownload.RedirectPolicy) -> Void
    ) {
        decisionHandler(.allow)
    }

    func download(
        _ download: WKDownload,
        didReceive challenge: URLAuthenticationChallenge,
        completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
    ) {
        completionHandler(.performDefaultHandling, nil)
    }
}

// MARK: - Persistent Multi-Tab Native Real Browser (`WKWebView` + Keychain/Passkeys + `<15ms` Agent Bridge)

final class RealBrowserTab {
    let id: String
    let webView: WKWebView
    let profileId: String
    var openerTabId: String?
    var isBlankNewTab: Bool
    var pendingURL: String?
    var cachedTitle: String? = nil
    var hasCommittedNavigation: Bool = false
    var observations: [NSKeyValueObservation] = []
    var webExtTabAdapterStorage: AnyObject? = nil

    init(
        id: String,
        webView: WKWebView,
        profileId: String = "default",
        openerTabId: String? = nil,
        isBlankNewTab: Bool = false,
        pendingURL: String? = nil
    ) {
        self.id = id
        self.webView = webView
        self.profileId = profileId.isEmpty ? "default" : profileId
        self.openerTabId = openerTabId
        self.isBlankNewTab = isBlankNewTab
        self.pendingURL = pendingURL
    }
}

final class CutoutBrowserContainerView: NSView {
    struct Cutout: Equatable {
        let rect: CGRect
        let radius: CGFloat
    }

    var cutouts: [Cutout] = [] {
        didSet {
            if cutouts != oldValue {
                applyCutoutMask()
            }
        }
    }

    override var frame: NSRect {
        didSet {
            if !cutouts.isEmpty {
                applyCutoutMask()
            }
        }
    }

    override func hitTest(_ point: NSPoint) -> NSView? {
        guard !cutouts.isEmpty else { return super.hitTest(point) }
        let local = convert(point, from: superview)
        for c in cutouts where c.rect.contains(local) {
            return nil
        }
        return super.hitTest(point)
    }

    func applyCutoutMask() {
        guard let layer = self.layer else { return }
        guard !cutouts.isEmpty, bounds.width > 0, bounds.height > 0 else {
            if layer.mask != nil {
                CATransaction.begin()
                CATransaction.setDisableActions(true)
                layer.mask = nil
                CATransaction.commit()
            }
            return
        }
        let path = CGMutablePath()
        let outerR = min(layer.cornerRadius, min(bounds.width, bounds.height) * 0.5)
        path.addRoundedRect(in: bounds, cornerWidth: outerR, cornerHeight: outerR)
        var addedAny = false
        for c in cutouts {
            let clipped = c.rect.intersection(bounds)
            guard !clipped.isNull, clipped.width > 0.5, clipped.height > 0.5 else { continue }
            let r = min(max(0, c.radius), min(c.rect.width, c.rect.height) * 0.5)
            path.addRoundedRect(in: c.rect, cornerWidth: r, cornerHeight: r)
            addedAny = true
        }
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        if !addedAny {
            layer.mask = nil
        } else {
            let mask = (layer.mask as? CAShapeLayer) ?? CAShapeLayer()
            mask.frame = bounds
            mask.fillRule = .evenOdd
            mask.path = path
            if layer.mask !== mask {
                layer.mask = mask
            }
        }
        CATransaction.commit()
    }
}

final class CoPilotCursorOverlayView: NSView {
    override var isFlipped: Bool { true }
    override func hitTest(_ point: NSPoint) -> NSView? { nil }

    private let focusRingLayer = CAShapeLayer()
    private let rippleLayer = CAShapeLayer()
    private let cursorGroupLayer = CALayer()
    private let arrowLayer = CAShapeLayer()
    private let badgeLayer = CALayer()
    private let badgeTextLayer = CATextLayer()
    private var hideWorkItem: DispatchWorkItem?
    private var lastPoint: CGPoint = CGPoint(x: 140, y: 110)
    private var isShown: Bool = false

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        layer?.masksToBounds = true
        setupLayers()
    }

    required init?(coder: NSCoder) {
        super.init(coder: coder)
        wantsLayer = true
        layer?.masksToBounds = true
        setupLayers()
    }

    private func setupLayers() {
        guard let root = self.layer else { return }
        let sky = NSColor(srgbRed: 56.0 / 255.0, green: 189.0 / 255.0, blue: 248.0 / 255.0, alpha: 1.0)
        let skyFill = NSColor(srgbRed: 56.0 / 255.0, green: 189.0 / 255.0, blue: 248.0 / 255.0, alpha: 0.10)
        let darkStroke = NSColor(srgbRed: 11.0 / 255.0, green: 17.0 / 255.0, blue: 24.0 / 255.0, alpha: 0.96)

        focusRingLayer.fillColor = skyFill.cgColor
        focusRingLayer.strokeColor = sky.withAlphaComponent(0.72).cgColor
        focusRingLayer.lineWidth = 1.6
        focusRingLayer.opacity = 0.0
        root.addSublayer(focusRingLayer)

        rippleLayer.bounds = CGRect(x: 0, y: 0, width: 34, height: 34)
        rippleLayer.path = CGPath(ellipseIn: CGRect(x: 1, y: 1, width: 32, height: 32), transform: nil)
        rippleLayer.fillColor = sky.withAlphaComponent(0.18).cgColor
        rippleLayer.strokeColor = sky.withAlphaComponent(0.90).cgColor
        rippleLayer.lineWidth = 1.8
        rippleLayer.opacity = 0.0
        root.addSublayer(rippleLayer)

        cursorGroupLayer.bounds = CGRect(x: 0, y: 0, width: 1, height: 1)
        cursorGroupLayer.anchorPoint = CGPoint(x: 0, y: 0)
        cursorGroupLayer.position = lastPoint
        cursorGroupLayer.opacity = 0.0
        root.addSublayer(cursorGroupLayer)

        let arrowPath = CGMutablePath()
        arrowPath.move(to: CGPoint(x: 1.0, y: 1.0))
        arrowPath.addLine(to: CGPoint(x: 16.5, y: 8.2))
        arrowPath.addLine(to: CGPoint(x: 9.6, y: 10.6))
        arrowPath.addLine(to: CGPoint(x: 7.2, y: 17.5))
        arrowPath.closeSubpath()
        arrowLayer.path = arrowPath
        arrowLayer.fillColor = sky.cgColor
        arrowLayer.strokeColor = darkStroke.cgColor
        arrowLayer.lineWidth = 1.5
        arrowLayer.lineJoin = .round
        arrowLayer.shadowColor = NSColor.black.cgColor
        arrowLayer.shadowOpacity = 0.38
        arrowLayer.shadowRadius = 4.0
        arrowLayer.shadowOffset = CGSize(width: 0, height: 1.5)
        cursorGroupLayer.addSublayer(arrowLayer)

        badgeLayer.backgroundColor = NSColor(srgbRed: 21.0 / 255.0, green: 28.0 / 255.0, blue: 36.0 / 255.0, alpha: 0.94).cgColor
        badgeLayer.borderColor = sky.withAlphaComponent(0.76).cgColor
        badgeLayer.borderWidth = 1.25
        badgeLayer.cornerRadius = 11.5
        badgeLayer.shadowColor = NSColor.black.cgColor
        badgeLayer.shadowOpacity = 0.36
        badgeLayer.shadowRadius = 7.0
        badgeLayer.shadowOffset = CGSize(width: 0, height: 3.0)
        cursorGroupLayer.addSublayer(badgeLayer)

        badgeTextLayer.font = NSFont.systemFont(ofSize: 11.0, weight: .semibold)
        badgeTextLayer.fontSize = 11.0
        badgeTextLayer.foregroundColor = NSColor(srgbRed: 240.0 / 255.0, green: 247.0 / 255.0, blue: 255.0 / 255.0, alpha: 1.0).cgColor
        badgeTextLayer.alignmentMode = .left
        badgeTextLayer.truncationMode = .end
        badgeTextLayer.contentsScale = NSScreen.main?.backingScaleFactor ?? 2.0
        badgeLayer.addSublayer(badgeTextLayer)
    }

    override func viewDidChangeBackingProperties() {
        super.viewDidChangeBackingProperties()
        let scale = window?.backingScaleFactor ?? NSScreen.main?.backingScaleFactor ?? 2.0
        badgeTextLayer.contentsScale = scale
    }

    func updateCursor(_ payload: [String: Any]) {
        let vpW = max(120.0, bounds.width)
        let vpH = max(120.0, bounds.height)
        let reduceMotion = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion

        var targetPt = lastPoint
        var targetRect: CGRect?
        if let rArr = payload["rect"] as? [Any], rArr.count >= 4,
           let rx = (rArr[0] as? NSNumber)?.doubleValue,
           let ry = (rArr[1] as? NSNumber)?.doubleValue,
           let rw = (rArr[2] as? NSNumber)?.doubleValue,
           let rh = (rArr[3] as? NSNumber)?.doubleValue,
           rw >= 2, rh >= 2 {
            targetRect = CGRect(x: rx, y: ry, width: rw, height: rh)
            targetPt = CGPoint(x: rx + rw * 0.5, y: ry + rh * 0.5)
        }
        if let pArr = payload["point"] as? [Any], pArr.count >= 2,
           let px = (pArr[0] as? NSNumber)?.doubleValue,
           let py = (pArr[1] as? NSNumber)?.doubleValue {
            targetPt = CGPoint(x: px, y: py)
        }
        targetPt.x = min(max(10.0, targetPt.x), vpW - 14.0)
        targetPt.y = min(max(10.0, targetPt.y), vpH - 14.0)
        lastPoint = targetPt

        let rawLabel = ((payload["label"] as? String) ?? (payload["action"] as? String) ?? "Co-Pilot")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let stepIdx = (payload["step_index"] as? NSNumber)?.intValue ?? 0
        let stepTot = (payload["step_total"] as? NSNumber)?.intValue ?? 0
        let stepSuffix = (stepTot > 1 && stepIdx >= 1) ? "  \(stepIdx)/\(stepTot)" : ""
        let fullText = (rawLabel.isEmpty ? "Co-Pilot" : String(rawLabel.prefix(40))) + stepSuffix

        let font = NSFont.systemFont(ofSize: 11.0, weight: .semibold)
        let measuredW = ceil((fullText as NSString).size(withAttributes: [.font: font]).width)
        let badgeW = min(260.0, max(58.0, measuredW + 18.0))
        let badgeH: CGFloat = 23.0
        var badgeX: CGFloat = 14.0
        var badgeY: CGFloat = 14.0
        if targetPt.x + badgeX + badgeW > vpW - 8.0 {
            badgeX = max(-badgeW - 6.0, vpW - 8.0 - targetPt.x - badgeW)
        }
        if targetPt.y + badgeY + badgeH > vpH - 8.0 {
            badgeY = -badgeH - 6.0
        }

        let phase = (payload["phase"] as? String) ?? "move"
        let wasShown = isShown
        isShown = true

        CATransaction.begin()
        CATransaction.setDisableActions(true)
        badgeTextLayer.string = fullText
        badgeLayer.frame = CGRect(x: badgeX, y: badgeY, width: badgeW, height: badgeH)
        badgeTextLayer.frame = CGRect(x: 9.0, y: 4.0, width: badgeW - 18.0, height: badgeH - 6.0)
        if let tr = targetRect {
            let insetRect = tr.insetBy(dx: -2.0, dy: -2.0)
            let cr = min(7.0, min(insetRect.width, insetRect.height) * 0.35)
            focusRingLayer.path = CGPath(roundedRect: insetRect, cornerWidth: cr, cornerHeight: cr, transform: nil)
            focusRingLayer.opacity = 1.0
        } else {
            focusRingLayer.opacity = 0.0
        }
        if !wasShown || reduceMotion {
            cursorGroupLayer.position = targetPt
        }
        cursorGroupLayer.opacity = 1.0
        CATransaction.commit()

        if wasShown && !reduceMotion {
            let moveAnim = CABasicAnimation(keyPath: "position")
            moveAnim.fromValue = cursorGroupLayer.presentation()?.position ?? cursorGroupLayer.position
            moveAnim.toValue = targetPt
            moveAnim.duration = 0.145
            moveAnim.timingFunction = CAMediaTimingFunction(controlPoints: 0.22, 1.0, 0.36, 1.0)
            cursorGroupLayer.position = targetPt
            cursorGroupLayer.add(moveAnim, forKey: "glide")
        }

        if phase == "impact" {
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            rippleLayer.position = targetPt
            CATransaction.commit()
            if !reduceMotion {
                let scaleAnim = CABasicAnimation(keyPath: "transform.scale")
                scaleAnim.fromValue = 0.42
                scaleAnim.toValue = 1.75
                let fadeAnim = CABasicAnimation(keyPath: "opacity")
                fadeAnim.fromValue = 0.92
                fadeAnim.toValue = 0.0
                let grp = CAAnimationGroup()
                grp.animations = [scaleAnim, fadeAnim]
                grp.duration = 0.26
                grp.timingFunction = CAMediaTimingFunction(name: .easeOut)
                rippleLayer.opacity = 0.0
                rippleLayer.add(grp, forKey: "impactRipple")

                let tapAnim = CABasicAnimation(keyPath: "transform.scale")
                tapAnim.fromValue = 0.84
                tapAnim.toValue = 1.0
                tapAnim.duration = 0.13
                tapAnim.timingFunction = CAMediaTimingFunction(name: .easeOut)
                arrowLayer.add(tapAnim, forKey: "arrowTap")
            }
        }

        hideWorkItem?.cancel()
        let work = DispatchWorkItem { [weak self] in
            self?.fadeOutCursor()
        }
        hideWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.55, execute: work)
    }

    private func fadeOutCursor() {
        isShown = false
        CATransaction.begin()
        CATransaction.setAnimationDuration(NSWorkspace.shared.accessibilityDisplayShouldReduceMotion ? 0.0 : 0.16)
        cursorGroupLayer.opacity = 0.0
        focusRingLayer.opacity = 0.0
        rippleLayer.opacity = 0.0
        CATransaction.commit()
    }
}

private let blockedExternalURLSchemes: Set<String> = [
    "file", "smb", "afp", "nfs", "ftp", "ssh", "telnet", "vnc",
]

private func confirmAndOpenExternalURL(_ url: URL, window: NSWindow?) {
    guard let scheme = url.scheme?.lowercased(), !scheme.isEmpty else { return }
    if blockedExternalURLSchemes.contains(scheme) { return }
    let runPrompt = {
        let alert = NSAlert()
        alert.alertStyle = .informational
        alert.messageText = "Open External Application?"
        alert.informativeText = "SpareMonitor wants to open:\n\(url.absoluteString)"
        alert.addButton(withTitle: "Open")
        alert.addButton(withTitle: "Cancel")
        if let win = window {
            alert.beginSheetModal(for: win) { resp in
                if resp == .alertFirstButtonReturn {
                    NSWorkspace.shared.open(url)
                }
            }
        } else {
            if alert.runModal() == .alertFirstButtonReturn {
                NSWorkspace.shared.open(url)
            }
        }
    }
    if Thread.isMainThread {
        runPrompt()
    } else {
        DispatchQueue.main.async(execute: runPrompt)
    }
}

final class NativeRealBrowserController: NSObject, WKNavigationDelegate, WKUIDelegate {
    let containerView: CutoutBrowserContainerView
    let copilotCursorView = CoPilotCursorOverlayView(frame: .zero)
    let extensions = BrowserExtensionsManager()
    let profileStore = BrowserProfileStore()
    private var webExtManagerStorage: AnyObject? = nil
    @available(macOS 15.4, *)
    var webExtManager: NativeWebExtensionsManager? {
        webExtManagerStorage as? NativeWebExtensionsManager
    }
    private let agentScriptSource: String
    private let agentContentWorld = WKContentWorld.world(name: "SpareMonitorAgent")
    private let safariUserAgent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.5 Safari/605.1.15"
    private let savedTabsKey = "MindboardRealBrowserTabsV1"
    private let savedTabsV2Key = "MindboardRealBrowserTabsV2"
    private let savedActiveKey = "MindboardRealBrowserActiveUrlV1"

    private(set) var tabs: [RealBrowserTab] = []
    private(set) var activeTabId: String = ""
    private(set) var activeProfileId: String = "default"
    private var nextTabNum: Int = 1
    var isVisibleOnCanvas: Bool = false
    var prefersDarkNewTab: Bool = true
    var serverPort: Int = 8844
    private var isLiveResizing: Bool = false
    private var pendingWebViewCommitWorkItem: DispatchWorkItem?
    private let liveResizeCommitDebounce: TimeInterval = 0.095
    private var emitStateWorkItem: DispatchWorkItem?
    private let emitStateCoalesceInterval: TimeInterval = 0.060
    private var domOverlayCutouts: [(x: Double, y: Double, w: Double, h: Double, r: Double)] = []
    private var lastParentBounds: NSRect = .zero
    private var idleHibernationWorkItem: DispatchWorkItem?
    private let closedBrowserHibernateDelay: TimeInterval = 300.0
    private var pendingUploadURLs: [URL]?
    private var pendingUploadExpiry: Date?
    private var pendingUploadCallback: (([URL]) -> Void)?
    private static let blockedUploadSegments: Set<String> = [
        ".ssh", ".aws", ".gnupg", ".kube", ".docker", "keychains", "cookies"
    ]
    private static let blockedUploadBasenames: Set<String> = [
        ".env", ".npmrc", ".netrc", ".pypirc", "credentials", "id_rsa", "id_ed25519", "id_ecdsa"
    ]
    private static let protectedAudioHosts: Set<String> = [
        "open.spotify.com", "spotify.com",
        "suno.com", "app.suno.ai",
        "soundcloud.com",
        "music.apple.com", "podcasts.apple.com",
        "music.youtube.com",
        "tidal.com", "listen.tidal.com",
    ]

    var onStateChanged: (([String: Any]) -> Void)?
    var onRequestFocusAddressBar: (() -> Void)?
    var onRequestFocusWebView: ((WKWebView) -> Void)?
    var onWebExtensionsChanged: (() -> Void)?
    var onRequestPopoverAnchor: (() -> (hostView: NSView, fallbackContainer: NSView)?)?
    weak var downloadManager: NativeDownloadManager?

    init(agentScriptSource: String) {
        self.agentScriptSource = agentScriptSource
        let box = CutoutBrowserContainerView(frame: .zero)
        box.autoresizesSubviews = false
        box.wantsLayer = true
        box.layer?.cornerRadius = 11
        box.layer?.masksToBounds = true
        box.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor
        box.isHidden = true
        box.addSubview(self.copilotCursorView)
        self.containerView = box
        super.init()
        self.extensions.onUpdated = { [weak self] reloadActive in
            self?.applyExtensionsToAllTabs(reloadActive: reloadActive)
        }
        self.extensions.compileRules(reloadActiveAfter: false)
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                let mgr = NativeWebExtensionsManager(browser: self)
                mgr.onChanged = { [weak self] in
                    self?.onWebExtensionsChanged?()
                    self?.emitState()
                }
                mgr.onRequestPopoverAnchor = { [weak self] in
                    self?.onRequestPopoverAnchor?()
                }
                self.webExtManagerStorage = mgr
                mgr.bootstrap()
            }
        }
    }

    func pluginsStatusPayload() -> [String: Any] {
        var out = extensions.statusPayload()
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                out["supports_web_extensions"] = true
                out["web_extensions"] = self.webExtManager?.statusPayloads() ?? []
            }
        } else {
            out["supports_web_extensions"] = false
            out["web_extensions"] = []
        }
        return out
    }

    func toggleWebExtensionPopup(id: String, domRect: [String: Double]?) {
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                self.webExtManager?.toggleActionPopup(id: id, domRect: domRect)
            }
        }
    }

    func setWebExtensionEnabled(id: String, enabled: Bool) {
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                self.webExtManager?.setExtensionEnabled(id: id, enabled: enabled)
            }
        }
    }

    func openWebExtensionOptions(id: String) {
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                self.webExtManager?.openExtensionOptions(id: id)
            }
        }
    }

    func refreshWebExtensions() {
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                self.webExtManager?.refreshDiscovery(autoLoadEnabled: true)
            }
        }
    }

    func importWebExtension(hostWindow: NSWindow?, completion: @escaping ([String: Any]) -> Void) {
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                if let mgr = self.webExtManager {
                    mgr.importUnpackedExtensionWithPanel(hostWindow: hostWindow, completion: completion)
                } else {
                    completion(["ok": false, "error": "Web Extensions unavailable"])
                }
            }
        } else {
            completion(["ok": false, "error": "Native Web Extensions require macOS 15.4 or newer."])
        }
    }

    func applyExtensionsToController(_ ucc: WKUserContentController) {
        ucc.removeAllContentRuleLists()
        if extensions.adblockEnabled, let rl = extensions.compiledRuleList {
            ucc.add(rl)
        }
        ucc.removeAllUserScripts()
        if let script = makeLocalOnlyAgentScript() {
            ucc.addUserScript(script)
        }
        if let yt = extensions.makeYouTubeSkipperScript() {
            ucc.addUserScript(yt)
        }
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                if let protonAuth = self.webExtManager?.makeProtonAuthBridgeScript() {
                    ucc.addUserScript(protonAuth)
                }
            }
        }
        for custom in extensions.loadEnabledCustomScripts() {
            ucc.addUserScript(custom)
        }
    }

    func applyExtensionsToAllTabs(reloadActive: Bool = false) {
        for tab in tabs {
            applyExtensionsToController(tab.webView.configuration.userContentController)
        }
        if reloadActive, let cur = activeTab, !cur.isBlankNewTab, !isLocalURL(cur.webView.url) {
            cur.webView.reload()
        }
        emitState()
    }

    var activeTab: RealBrowserTab? {
        tabs.first(where: { $0.id == activeTabId }) ?? tabs.first
    }

    private var newTabBaseURL: URL {
        URL(string: "http://127.0.0.1:\(serverPort)/__newtab") ?? URL(string: "about:blank")!
    }

    private func isNewTabSentinelURL(_ urlStr: String) -> Bool {
        urlStr.isEmpty || urlStr == "about:blank" || urlStr == newTabBaseURL.absoluteString
    }

    private func effectiveTabURL(_ tab: RealBrowserTab?) -> String {
        guard let tab = tab, !tab.isBlankNewTab else { return "" }
        if let p = tab.pendingURL, !p.isEmpty, !isNewTabSentinelURL(p) {
            return p
        }
        let live = tab.webView.url?.absoluteString ?? ""
        return isNewTabSentinelURL(live) ? "" : live
    }

    func syncIdleHibernationTimer() {
        if !containerView.isHidden {
            idleHibernationWorkItem?.cancel()
            idleHibernationWorkItem = nil
            return
        }
        guard idleHibernationWorkItem == nil else { return }
        let work = DispatchWorkItem { [weak self] in
            guard let self = self else { return }
            self.idleHibernationWorkItem = nil
            guard self.containerView.isHidden else { return }
            self.hibernateInactiveBackgroundTabs()
        }
        idleHibernationWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + closedBrowserHibernateDelay, execute: work)
    }

    private func hibernateInactiveBackgroundTabs() {
        for tab in tabs {
            guard tab.id != activeTabId,
                  !tab.isBlankNewTab,
                  tab.pendingURL == nil,
                  tab.openerTabId == nil,
                  !tabs.contains(where: { $0.openerTabId == tab.id }),
                  let currentURL = tab.webView.url,
                  let scheme = currentURL.scheme?.lowercased(),
                  (scheme == "http" || scheme == "https") else {
                continue
            }
            let urlStr = currentURL.absoluteString
            guard !isNewTabSentinelURL(urlStr) else { continue }
            let host = (currentURL.host ?? "").lowercased()
            let isProtectedHost = Self.protectedAudioHosts.contains(host)
                || Self.protectedAudioHosts.contains(where: { host.hasSuffix("." + $0) })
            if isProtectedHost { continue }
            if #available(macOS 12.0, *) {
                if tab.webView.cameraCaptureState != .none || tab.webView.microphoneCaptureState != .none {
                    continue
                }
            }
            tab.webView.evaluateJavaScript(
                "Boolean(Array.from(document.querySelectorAll('audio,video')).some(function(m){ return !m.paused && !m.ended; }))"
            ) { [weak self, weak tab] res, _ in
                guard let self = self,
                      let tab = tab,
                      self.containerView.isHidden,
                      tab.id != self.activeTabId,
                      tab.pendingURL == nil else { return }
                if (res as? Bool) == true { return }
                let latestURL = tab.webView.url?.absoluteString ?? urlStr
                guard !self.isNewTabSentinelURL(latestURL) else { return }
                if let ttl = tab.webView.title?.trimmingCharacters(in: .whitespacesAndNewlines), !ttl.isEmpty {
                    tab.cachedTitle = ttl
                }
                tab.pendingURL = latestURL
                tab.hasCommittedNavigation = false
                tab.webView.stopLoading()
                tab.webView.loadHTMLString("", baseURL: nil)
                self.persistTabs()
            }
        }
    }

    private func isLocalURL(_ url: URL?) -> Bool {
        guard let u = url else { return false }
        let host = (u.host ?? "").lowercased()
        return host == "localhost" || host == "127.0.0.1" || host == "::1" || host == "[::1]" || host.hasSuffix(".localhost")
    }

    private func newTabHTML(dark: Bool) -> String {
        let bg = dark ? "#191919" : "#fafaf7"
        let ink = dark ? "rgba(235, 235, 235, 0.86)" : "rgba(24, 24, 27, 0.86)"
        let sub = dark ? "rgba(235, 235, 235, 0.62)" : "rgba(24, 24, 27, 0.72)"
        let ring = dark ? "rgba(255, 255, 255, 0.12)" : "rgba(24, 24, 27, 0.16)"
        let markFill = dark ? "#FFFFFF" : "#141518"
        let fontBase = "http://127.0.0.1:\(serverPort)/fonts"
        return """
        <!doctype html>
        <html>
        <head>
        <meta charset="utf-8">
        <title>New Tab</title>
        <style>
          @font-face {
            font-family: 'Inter';
            font-style: normal;
            font-weight: 400;
            font-display: swap;
            src: url('\(fontBase)/inter-latin-400.woff2') format('woff2');
          }
          @font-face {
            font-family: 'Inter';
            font-style: normal;
            font-weight: 500;
            font-display: swap;
            src: url('\(fontBase)/inter-latin-500.woff2') format('woff2');
          }
          html, body {
            margin: 0; padding: 0; width: 100%; height: 100%;
            background: \(bg); color: \(ink);
            font-family: 'Inter', -apple-system, BlinkMacSystemFont, "SF Pro Text", sans-serif;
            -webkit-font-smoothing: antialiased;
            display: flex; align-items: center; justify-content: center;
            user-select: none; -webkit-user-select: none; overflow: hidden;
          }
          .ntp {
            display: flex; flex-direction: column; align-items: center; gap: 10px;
            text-align: center; padding: 24px;
          }
          .ntp-mark {
            width: 52px; height: 49px; margin-bottom: 4px;
            display: flex; align-items: center; justify-content: center;
          }
          .ntp-mark svg {
            width: 100%; height: 100%; display: block;
          }
          .ntp-title { font-size: 14px; font-weight: 500; letter-spacing: -0.01em; color: \(ink); }
          .ntp-hint { font-size: 12px; color: \(sub); }
          kbd {
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            font-size: 11px; padding: 2px 6px; border-radius: 5px;
            border: 1px solid \(ring); color: \(ink);
          }
        </style>
        </head>
        <body>
          <div class="ntp">
            <div class="ntp-mark" aria-label="SpareMonitor">
              <svg viewBox="6 4 84 79" fill="none" xmlns="http://www.w3.org/2000/svg">
                <defs>
                  <clipPath id="sm-ntp-ch">
                    <path d="M31.4 45.2L33.6 37.5C34.5 34.5 35.9 32.2 37.67 30.64C44.76 23.76 52.39 17.36 60.88 12.27C66.96 8.74 73.63 5.51 80.80 5.38C85.20 4.73 88.70 10.16 85.48 13.59C78.22 22.88 69.30 30.79 59.56 37.39C49.98 43.83 39.54 49.08 28.46 52.35L27.98 50.72C38.89 47.50 49.18 42.32 58.61 35.98C68.20 29.48 76.99 21.70 84.14 12.55C86.48 10.14 83.82 6.54 80.80 7.08C73.94 7.22 67.57 10.36 61.75 13.73C53.38 18.75 45.85 25.07 38.86 31.86L35.6 42.2L31.4 45.2Z"/>
                  </clipPath>
                  <filter id="sm-ntp-ooze" x="0" y="0" width="92" height="60" filterUnits="userSpaceOnUse">
                    <feGaussianBlur stdDeviation="0.38"/>
                  </filter>
                  <mask id="sm-ntp-slit" maskUnits="userSpaceOnUse" x="0" y="0" width="92" height="60">
                    <rect width="92" height="60" fill="#FFFFFF"/>
                    <path d="M50.5 29.2C57.4 24.0 64.6 18.6 71.1 16.5C72.35 16.1 72.65 17.05 71.65 18.55L70.5 19.0C64.6 21.1 57.6 24.9 50.5 29.2Z" fill="#000000"/>
                  </mask>
                </defs>
                <g transform="scale(1 1.5167)">
                  <g clip-path="url(#sm-ntp-ch)">
                    <path d="M32.4 41.8L33.2 37.2C34.1 34.2 35.4 31.8 37.23 30.19C44.36 23.28 52.03 16.84 60.56 11.73C66.74 8.14 73.52 4.87 80.80 4.75C85.70 4.07 89.52 10.17 85.98 13.97C78.68 23.32 69.70 31.28 59.91 37.91C50.28 44.39 39.78 49.67 28.63 52.96L28.63 52.96C39.70 49.50 50.11 44.09 59.64 37.51C69.29 30.79 78.11 22.78 85.40 13.53C88.57 10.16 85.12 4.84 80.80 5.48C73.65 5.61 67.00 8.84 60.94 12.36C52.44 17.41 44.91 23.94 37.88 30.85C36.3 33.2 35.0 35.4 33.9 38.4L32.4 41.8Z" fill="\(markFill)" opacity="0.65" filter="url(#sm-ntp-ooze)"/>
                  </g>
                  <path d="M8 50L15.5 21H25.2L30.8 27.9C32.5 30.0 34.4 31.0 36.78 29.72C43.98 22.83 51.81 16.54 60.37 11.41C66.60 7.79 73.45 4.50 80.80 4.38C86.00 3.68 90.00 10.17 86.28 14.20C78.96 23.59 69.85 31.45 59.95 37.97C50.24 44.29 39.67 49.38 28.47 52.41L28.45 52.34C39.53 49.06 49.97 43.81 59.55 37.38C69.28 30.78 78.20 22.87 85.46 13.58C88.67 10.16 85.18 4.75 80.80 5.40C73.64 5.53 66.97 8.76 60.89 12.29C52.40 17.37 44.77 23.78 37.68 30.65C35.9 32.2 34.5 34.5 33.6 37.5L31.4 45.2C24.2 50.2 16.5 52.5 8 50ZM22.8 30.2L19.5 43.2C23.4 42.2 27.6 39.8 31.2 36.8L22.8 30.2Z" fill-rule="evenodd" fill="\(markFill)"/>
                  <path d="M28 50.8C48.5 44.8 70.5 30.2 84.2 12.6C86.2 10.0 84.8 7.0 80.8 7.0C70.2 7.0 54.5 16.5 38.8 31.8L35.6 42.2C43.5 34.5 50.5 29.2 50.5 29.2C57.4 24.0 64.6 18.6 71.1 16.5C72.35 16.1 72.65 17.05 71.65 18.55C65.0 28.6 50.4 41.0 28 50.8Z" fill="\(markFill)"/>
                  <g mask="url(#sm-ntp-slit)">
                    <path d="M36.5 43.8C50.2 37.2 63.4 27.4 71.4 18.2C72.6 16.8 71.6 15.2 69.2 15.6C62.0 16.8 50.5 23.8 39.8 34.2L36.5 43.8Z" fill="\(markFill)" opacity="0.6"/>
                    <path d="M41.8 39.2C50.8 34.4 59.2 28.0 64.4 22.0C65.1 21.1 64.4 20.1 62.8 20.5C57.8 21.6 50.2 26.2 43.4 33.0L41.8 39.2Z" fill="\(markFill)" opacity="0.32"/>
                  </g>
                </g>
              </svg>
            </div>
            <div class="ntp-title">Type a URL or search in the address bar</div>
            <div class="ntp-hint"><kbd>⌘L</kbd> focus address bar &nbsp;·&nbsp; <kbd>⌘T</kbd> new tab</div>
          </div>
        </body>
        </html>
        """
    }

    func applyTheme(isDark: Bool) {
        prefersDarkNewTab = isDark
        let bg = isDark
            ? NSColor(srgbRed: 25.0 / 255.0, green: 25.0 / 255.0, blue: 25.0 / 255.0, alpha: 1.0)
            : NSColor(srgbRed: 250.0 / 255.0, green: 250.0 / 255.0, blue: 247.0 / 255.0, alpha: 1.0)
        let appearance = NSAppearance(named: isDark ? .darkAqua : .aqua)
        containerView.appearance = appearance
        containerView.layer?.backgroundColor = bg.cgColor
        for tab in tabs {
            tab.webView.appearance = appearance
            if tab.isBlankNewTab {
                if #available(macOS 12.0, *) {
                    tab.webView.underPageBackgroundColor = bg
                }
                tab.webView.loadHTMLString(newTabHTML(dark: isDark), baseURL: newTabBaseURL)
            }
        }
    }

    func restoreTabsIfNeeded(defaultURL: String? = nil) {
        if !tabs.isEmpty { return }
        var restoredSpecs: [(url: String?, profileId: String)] = []
        if let savedV2 = UserDefaults.standard.array(forKey: savedTabsV2Key) as? [[String: String]], !savedV2.isEmpty {
            for item in savedV2.prefix(8) {
                let u = (item["url"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                if u.isEmpty || u == "about:blank" { continue }
                let pid = profileStore.profile(forId: item["profile_id"]).id
                restoredSpecs.append((url: u, profileId: pid))
            }
        }
        if restoredSpecs.isEmpty {
            let saved = (UserDefaults.standard.stringArray(forKey: savedTabsKey) ?? []).filter { !$0.isEmpty && $0 != "about:blank" }
            if !saved.isEmpty {
                restoredSpecs = Array(saved.prefix(8)).map { (url: $0, profileId: "default") }
            } else if let d = defaultURL, !d.isEmpty {
                restoredSpecs = [(url: d, profileId: "default")]
            } else {
                restoredSpecs = [(url: nil, profileId: "default")]
            }
        }
        let lastActive = UserDefaults.standard.string(forKey: savedActiveKey) ?? ""
        var pickId = ""
        for spec in restoredSpecs {
            // Lazy-hydrate background tabs: store pendingURL and only boot WebKit content process on first activation!
            let tab = createTab(
                initialURL: spec.url,
                makeActive: false,
                customConfiguration: nil,
                profileId: spec.profileId,
                deferLoad: true
            )
            if let uStr = spec.url, !lastActive.isEmpty && uStr == lastActive {
                pickId = tab.id
            }
        }
        if let first = tabs.first {
            activateTab(id: pickId.isEmpty ? first.id : pickId, focusWebView: false)
        }
    }

    private func persistTabs() {
        let specs: [[String: String]] = tabs.compactMap { tab -> [String: String]? in
            let raw = effectiveTabURL(tab)
            guard !raw.isEmpty, !raw.lowercased().hasPrefix("webkit-extension://") else { return nil }
            return ["url": raw, "profile_id": tab.profileId]
        }
        if !specs.isEmpty {
            UserDefaults.standard.set(specs, forKey: savedTabsV2Key)
            UserDefaults.standard.set(specs.compactMap { $0["url"] }, forKey: savedTabsKey)
        }
        if let cur = activeTab {
            let curUrl = effectiveTabURL(cur)
            if !curUrl.isEmpty && !curUrl.lowercased().hasPrefix("webkit-extension://") {
                UserDefaults.standard.set(curUrl, forKey: savedActiveKey)
            }
        }
    }

    private func makeLocalOnlyAgentScript() -> WKUserScript? {
        guard !agentScriptSource.isEmpty else { return nil }
        // Inject automatically ONLY on local dev origins; external websites remain 100% pure
        // untouched WebKit (preventing BotGuard/DataDome/2FA interference). Agent commands still
        // lazy-bootstrap __mbAgent on demand when explicitly invoked.
        let guarded = """
        (function() {
          try {
            var h = String((window.location && window.location.hostname) || '').toLowerCase();
            var isLocal = (h === 'localhost' || h === '127.0.0.1' || h === '::1' || h === '[::1]' || h.endsWith('.localhost'));
            if (!isLocal) return;
          } catch (_) { return; }
          \(agentScriptSource)
        })();
        """
        return WKUserScript(source: guarded, injectionTime: .atDocumentEnd, forMainFrameOnly: true, in: agentContentWorld)
    }

    private func makeConfiguration(profileId: String = "default") -> WKWebViewConfiguration {
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = profileStore.dataStore(forProfileId: profileId)
        cfg.mediaTypesRequiringUserActionForPlayback = []
        cfg.preferences.javaScriptCanOpenWindowsAutomatically = true
        cfg.preferences.setValue(true, forKey: "developerExtrasEnabled")
        if #available(macOS 11.0, *) {
            cfg.defaultWebpagePreferences.allowsContentJavaScript = true
        }
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                if let mgr = self.webExtManager {
                    cfg.webExtensionController = mgr.controller
                }
            }
        }
        applyExtensionsToController(cfg.userContentController)
        return cfg
    }

    @discardableResult
    func createTab(
        initialURL: String?,
        makeActive: Bool = true,
        customConfiguration: WKWebViewConfiguration? = nil,
        openerTabId: String? = nil,
        profileId: String? = nil,
        focusWebView: Bool = false,
        deferLoad: Bool = false,
        suppressAddressBarFocus: Bool = false
    ) -> RealBrowserTab {
        let tabId = "wtab-\(nextTabNum)"
        nextTabNum += 1
        let isPopup = (customConfiguration != nil)
        let inheritedProfileId: String
        if let explicit = profileId, !explicit.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            inheritedProfileId = profileStore.profile(forIdOrName: explicit).id
        } else if let oid = openerTabId, let opener = tabs.first(where: { $0.id == oid }) {
            inheritedProfileId = opener.profileId
        } else {
            inheritedProfileId = profileStore.profile(forId: activeProfileId).id
        }
        let cfg = customConfiguration ?? makeConfiguration(profileId: inheritedProfileId)

        let wv = WKWebView(frame: containerView.bounds, configuration: cfg)
        wv.autoresizingMask = []
        wv.customUserAgent = safariUserAgent
        wv.allowsBackForwardNavigationGestures = true
        wv.allowsMagnification = true
        wv.navigationDelegate = self
        wv.uiDelegate = self
        wv.isHidden = true

        let trimmed = (initialURL ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let isBlank = !isPopup && (trimmed.isEmpty || trimmed == "about:blank")
        let deferredURL = (deferLoad && !makeActive && !isBlank && !trimmed.isEmpty) ? normalizeURL(trimmed) : nil
        let tab = RealBrowserTab(
            id: tabId,
            webView: wv,
            profileId: inheritedProfileId,
            openerTabId: openerTabId,
            isBlankNewTab: isBlank,
            pendingURL: deferredURL
        )
        tab.observations = [
            wv.observe(\.title, options: [.new]) { [weak self, weak tab] webView, _ in
                if let tab = tab, tab.pendingURL == nil,
                   let ttl = webView.title?.trimmingCharacters(in: .whitespacesAndNewlines), !ttl.isEmpty {
                    tab.cachedTitle = ttl
                }
                if let self = self, let tab = tab, #available(macOS 15.4, *) {
                    DispatchQueue.main.async {
                        self.webExtManager?.notifyTabPropertiesChanged(.title, for: tab)
                    }
                }
                self?.emitState()
            },
            wv.observe(\.url, options: [.new]) { [weak self, weak tab] webView, _ in
                if let self = self, let tab = tab, let u = webView.url?.absoluteString, !self.isNewTabSentinelURL(u) {
                    tab.isBlankNewTab = false
                    tab.pendingURL = nil
                }
                if let self = self, let tab = tab, #available(macOS 15.4, *) {
                    DispatchQueue.main.async {
                        self.webExtManager?.notifyTabPropertiesChanged(.URL, for: tab)
                    }
                }
                self?.persistTabs()
                self?.emitState()
            },
            wv.observe(\.isLoading, options: [.new]) { [weak self, weak tab] _, _ in
                if let self = self, let tab = tab, #available(macOS 15.4, *) {
                    DispatchQueue.main.async {
                        self.webExtManager?.notifyTabPropertiesChanged(.loading, for: tab)
                    }
                }
                self?.emitState()
            },
            wv.observe(\.canGoBack, options: [.new]) { [weak self] _, _ in self?.emitState() },
            wv.observe(\.canGoForward, options: [.new]) { [weak self] _, _ in self?.emitState() },
            wv.observe(\.estimatedProgress, options: [.new]) { [weak self] _, _ in self?.emitState() },
        ]
        tabs.append(tab)
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                self.webExtManager?.notifyTabOpened(tab)
            }
        }
        containerView.addSubview(wv)
        bringCopilotCursorOverlayToFront()

        wv.appearance = NSAppearance(named: prefersDarkNewTab ? .darkAqua : .aqua)
        if isBlank {
            if #available(macOS 12.0, *) {
                wv.underPageBackgroundColor = prefersDarkNewTab
                    ? NSColor(srgbRed: 25.0 / 255.0, green: 25.0 / 255.0, blue: 25.0 / 255.0, alpha: 1.0)
                    : NSColor(srgbRed: 250.0 / 255.0, green: 250.0 / 255.0, blue: 247.0 / 255.0, alpha: 1.0)
            }
            wv.loadHTMLString(newTabHTML(dark: prefersDarkNewTab), baseURL: newTabBaseURL)
        } else if deferredURL == nil, !trimmed.isEmpty, let u = URL(string: normalizeURL(trimmed)) {
            wv.load(URLRequest(url: u))
        }

        if makeActive {
            activateTab(id: tabId, focusWebView: focusWebView, suppressAddressBarFocus: suppressAddressBarFocus)
        } else {
            emitState()
        }
        return tab
    }

    func activateTab(id: String, focusWebView: Bool = false, suppressAddressBarFocus: Bool = false) {
        guard let target = tabs.first(where: { $0.id == id }) else { return }
        let previousTab = activeTab
        activeTabId = target.id
        activeProfileId = target.profileId
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                self.webExtManager?.notifyTabActivated(target, previous: previousTab)
            }
        }
        if let pending = target.pendingURL, !pending.isEmpty, let u = URL(string: pending) {
            target.pendingURL = nil
            target.webView.load(URLRequest(url: u))
        }
        pendingWebViewCommitWorkItem?.cancel()
        pendingWebViewCommitWorkItem = nil
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        // Keep inactive tabs attached to containerView (hidden, NOT removed) so
        // window.opener OAuth/2FA postMessage callbacks and background audio stay 100% live!
        for t in tabs {
            if t.webView.superview !== containerView {
                containerView.addSubview(t.webView)
            }
            let isTarget = (t.id == target.id)
            t.webView.isHidden = !isTarget
            if isTarget && t.webView.frame != containerView.bounds {
                t.webView.frame = containerView.bounds
            }
        }
        bringCopilotCursorOverlayToFront()
        CATransaction.commit()
        persistTabs()
        emitState(immediate: true)
        if target.isBlankNewTab && !suppressAddressBarFocus {
            onRequestFocusAddressBar?()
        } else if focusWebView {
            onRequestFocusWebView?(target.webView)
        }
    }

    func resetAllTabs() {
        pendingWebViewCommitWorkItem?.cancel()
        pendingWebViewCommitWorkItem = nil
        let oldTabs = tabs
        tabs.removeAll()
        activeTabId = ""
        for removed in oldTabs {
            if #available(macOS 15.4, *) {
                MainActor.assumeIsolated {
                    self.webExtManager?.notifyTabClosed(removed)
                }
            }
            removed.observations.removeAll()
            removed.webView.stopLoading()
            let ucc = removed.webView.configuration.userContentController
            ucc.removeAllUserScripts()
            ucc.removeAllContentRuleLists()
            removed.webView.navigationDelegate = nil
            removed.webView.uiDelegate = nil
            removed.webView.loadHTMLString("", baseURL: nil)
            removed.webView.removeFromSuperview()
        }
        createTab(initialURL: nil, makeActive: true, focusWebView: false, suppressAddressBarFocus: true)
        persistTabs()
        emitState(immediate: true)
    }

    func closeTab(id: String, stopLoading: Bool = true) {
        let targetId = id.isEmpty ? activeTabId : id
        guard let idx = tabs.firstIndex(where: { $0.id == targetId }) else { return }
        let removed = tabs.remove(at: idx)
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                self.webExtManager?.notifyTabClosed(removed)
            }
        }
        let preferredOpenerId = removed.openerTabId
        removed.observations.removeAll()
        if stopLoading {
            removed.webView.stopLoading()
        }
        let ucc = removed.webView.configuration.userContentController
        ucc.removeAllUserScripts()
        ucc.removeAllContentRuleLists()
        removed.webView.navigationDelegate = nil
        removed.webView.uiDelegate = nil
        removed.webView.loadHTMLString("", baseURL: nil)
        removed.webView.removeFromSuperview()

        if tabs.isEmpty {
            createTab(initialURL: nil, makeActive: true, focusWebView: false)
            onRequestFocusAddressBar?()
        } else if activeTabId == targetId {
            if let openerId = preferredOpenerId, tabs.contains(where: { $0.id == openerId }) {
                activateTab(id: openerId, focusWebView: true)
            } else {
                let nextIdx = min(idx, tabs.count - 1)
                activateTab(id: tabs[nextIdx].id, focusWebView: !tabs[nextIdx].isBlankNewTab)
            }
        } else {
            persistTabs()
            emitState(immediate: true)
        }
    }

    func closeTransientDownloadTabIfUncommitted(id: String) {
        guard tabs.count > 1,
              let tab = tabs.first(where: { $0.id == id }),
              tab.openerTabId != nil,
              !tab.hasCommittedNavigation else {
            return
        }
        closeTab(id: id, stopLoading: false)
    }

    func navigate(url raw: String, tabId: String? = nil) {
        let norm = normalizeURL(raw)
        restoreTabsIfNeeded(defaultURL: norm)
        if let tid = tabId, !tid.isEmpty, tabs.contains(where: { $0.id == tid }) {
            activateTab(id: tid, focusWebView: false)
        }
        guard let tab = activeTab else { return }
        tab.isBlankNewTab = false
        if let u = URL(string: norm) {
            tab.webView.load(URLRequest(url: u))
            emitState()
        }
    }

    func reloadExternalTabs(profileId: String? = nil) {
        let filterId = profileId?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        for tab in tabs {
            if !filterId.isEmpty && filterId != "all" && tab.profileId != filterId { continue }
            guard !tab.isBlankNewTab, let u = tab.webView.url, !isLocalURL(u) else { continue }
            tab.webView.reload()
        }
    }

    @discardableResult
    func reopenTabInProfile(tabId: String, profileId rawProfile: String) -> RealBrowserTab? {
        let targetTabId = tabId.isEmpty ? activeTabId : tabId
        guard let existing = tabs.first(where: { $0.id == targetTabId }) else { return nil }
        let nextProf = profileStore.profile(forIdOrName: rawProfile)
        if existing.profileId == nextProf.id {
            activateTab(id: existing.id, focusWebView: false)
            return existing
        }
        let curURL = effectiveTabURL(existing)
        let replacement = createTab(
            initialURL: curURL.isEmpty ? nil : curURL,
            makeActive: true,
            profileId: nextProf.id,
            focusWebView: !curURL.isEmpty,
            suppressAddressBarFocus: !curURL.isEmpty
        )
        closeTab(id: existing.id, stopLoading: true)
        activateTab(id: replacement.id, focusWebView: !curURL.isEmpty, suppressAddressBarFocus: !curURL.isEmpty)
        return replacement
    }

    func closeTabsForProfile(profileId: String) {
        let matching = tabs.filter { $0.profileId == profileId }.map { $0.id }
        if activeProfileId == profileId {
            activeProfileId = "default"
        }
        for tid in matching {
            closeTab(id: tid, stopLoading: true)
        }
    }

    func goBack() { activeTab?.webView.goBack() }
    func goForward() { activeTab?.webView.goForward() }
    func reload() {
        guard let tab = activeTab, !tab.isBlankNewTab else { return }
        tab.webView.reload()
    }

    private func syncContainerBackdropColor(darkHint: Bool?) {
        if #available(macOS 12.0, *),
           let under = activeTab?.webView.underPageBackgroundColor,
           let srgb = under.usingColorSpace(.sRGB),
           srgb.alphaComponent > 0.05 {
            containerView.layer?.backgroundColor = srgb.cgColor
            return
        }
        if let dark = darkHint {
            let color = dark
                ? NSColor(srgbRed: 25.0 / 255.0, green: 25.0 / 255.0, blue: 25.0 / 255.0, alpha: 1.0)
                : NSColor(srgbRed: 250.0 / 255.0, green: 250.0 / 255.0, blue: 247.0 / 255.0, alpha: 1.0)
            containerView.layer?.backgroundColor = color.cgColor
        } else {
            containerView.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor
        }
    }

    private func pinActiveWebViewTopLeft() {
        guard let wv = activeTab?.webView else { return }
        let targetY = containerView.bounds.height - wv.frame.height
        if wv.frame.origin.x != 0 || wv.frame.origin.y != targetY {
            wv.frame.origin = NSPoint(x: 0, y: targetY)
        }
    }

    private func commitActiveWebViewBounds() {
        pendingWebViewCommitWorkItem?.cancel()
        pendingWebViewCommitWorkItem = nil
        guard let wv = activeTab?.webView else { return }
        let target = containerView.bounds
        guard target.width >= 1, target.height >= 1 else { return }
        if wv.frame != target {
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            wv.frame = target
            bringCopilotCursorOverlayToFront()
            CATransaction.commit()
        }
    }

    private func bringCopilotCursorOverlayToFront() {
        let target = containerView.bounds
        if copilotCursorView.frame != target {
            copilotCursorView.frame = target
        }
        if containerView.subviews.last !== copilotCursorView {
            containerView.addSubview(copilotCursorView, positioned: .above, relativeTo: nil)
        }
    }

    func showCopilotCursor(_ payload: [String: Any]) {
        guard !containerView.isHidden else { return }
        bringCopilotCursorOverlayToFront()
        copilotCursorView.updateCursor(payload)
    }

    private func scheduleDebouncedWebViewCommit() {
        pendingWebViewCommitWorkItem?.cancel()
        let work = DispatchWorkItem { [weak self] in
            self?.commitActiveWebViewBounds()
        }
        pendingWebViewCommitWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + liveResizeCommitDebounce, execute: work)
    }

    func setLiveResize(_ active: Bool, darkHint: Bool? = nil) {
        if active {
            isLiveResizing = true
            pendingWebViewCommitWorkItem?.cancel()
            pendingWebViewCommitWorkItem = nil
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            syncContainerBackdropColor(darkHint: darkHint)
            pinActiveWebViewTopLeft()
            CATransaction.commit()
        } else {
            isLiveResizing = false
            commitActiveWebViewBounds()
        }
    }

    func updateViewportFrame(
        domX: Double,
        domY: Double,
        domW: Double,
        domH: Double,
        visible: Bool,
        parentBounds: NSRect,
        liveResize: Bool = false,
        darkHint: Bool? = nil
    ) {
        isVisibleOnCanvas = visible && domW >= 80 && domH >= 80 && domY < Double(parentBounds.height)
        guard isVisibleOnCanvas else {
            pendingWebViewCommitWorkItem?.cancel()
            pendingWebViewCommitWorkItem = nil
            isLiveResizing = false
            if !containerView.isHidden {
                containerView.isHidden = true
                syncIdleHibernationTimer()
                emitState()
            }
            return
        }
        restoreTabsIfNeeded()
        // Never clamp flippedY to >= 0 while preserving full domH: doing so shifts the
        // top edge upward over the browser's tab bar & URL bar whenever the window is dragged down.
        let flippedY = Double(parentBounds.height) - (domY + domH)
        let nextFrame = NSRect(
            x: round(domX),
            y: round(flippedY),
            width: round(domW),
            height: round(domH)
        )
        let effectiveLiveResize = isLiveResizing || liveResize
        let frameChanged = containerView.frame != nextFrame
        let sizeChanged = containerView.frame.size != nextFrame.size

        CATransaction.begin()
        CATransaction.setDisableActions(true)
        if frameChanged {
            containerView.frame = nextFrame
        }
        if let wv = activeTab?.webView {
            if effectiveLiveResize {
                syncContainerBackdropColor(darkHint: darkHint)
                pinActiveWebViewTopLeft()
                if sizeChanged || wv.frame.size != containerView.bounds.size {
                    scheduleDebouncedWebViewCommit()
                }
            } else {
                pendingWebViewCommitWorkItem?.cancel()
                pendingWebViewCommitWorkItem = nil
                if sizeChanged || wv.frame != containerView.bounds {
                    wv.frame = containerView.bounds
                }
            }
        }
        let wasHidden = containerView.isHidden
        if wasHidden {
            containerView.alphaValue = 0.0
            containerView.isHidden = false
            syncIdleHibernationTimer()
        }
        lastParentBounds = parentBounds
        bringCopilotCursorOverlayToFront()
        recomputeOverlayCutouts(parentBounds: parentBounds)
        CATransaction.commit()

        if wasHidden {
            NSAnimationContext.runAnimationGroup { ctx in
                ctx.duration = 0.16
                ctx.timingFunction = CAMediaTimingFunction(name: .easeOut)
                containerView.animator().alphaValue = 1.0
            }
            emitState()
        }
    }

    func updateOverlayCutouts(_ rawRects: [[String: Any]], parentBounds: NSRect) {
        lastParentBounds = parentBounds
        var parsed: [(x: Double, y: Double, w: Double, h: Double, r: Double)] = []
        for item in rawRects {
            let x = (item["x"] as? NSNumber)?.doubleValue ?? 0
            let y = (item["y"] as? NSNumber)?.doubleValue ?? 0
            let w = (item["width"] as? NSNumber)?.doubleValue ?? 0
            let h = (item["height"] as? NSNumber)?.doubleValue ?? 0
            let r = (item["radius"] as? NSNumber)?.doubleValue ?? 14
            if w > 0.5 && h > 0.5 {
                parsed.append((x: x, y: y, w: w, h: h, r: r))
            }
        }
        domOverlayCutouts = parsed
        recomputeOverlayCutouts(parentBounds: parentBounds)
    }

    func clearOverlayCutouts() {
        domOverlayCutouts = []
        containerView.cutouts = []
    }

    private func recomputeOverlayCutouts(parentBounds: NSRect) {
        guard !domOverlayCutouts.isEmpty, parentBounds.height > 0, !containerView.isHidden else {
            containerView.cutouts = []
            return
        }
        let cf = containerView.frame
        var next: [CutoutBrowserContainerView.Cutout] = []
        for c in domOverlayCutouts {
            let cvY = Double(parentBounds.height) - (c.y + c.h)
            let localRect = CGRect(
                x: c.x - Double(cf.origin.x),
                y: cvY - Double(cf.origin.y),
                width: c.w,
                height: c.h
            )
            let clipped = localRect.intersection(containerView.bounds)
            if !clipped.isNull && clipped.width > 0.5 && clipped.height > 0.5 {
                next.append(CutoutBrowserContainerView.Cutout(rect: localRect, radius: CGFloat(c.r)))
            }
        }
        containerView.cutouts = next
    }

    func normalizeURL(_ raw: String) -> String {
        let s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if s.isEmpty { return "https://www.google.com" }
        let low = s.lowercased()
        if low.hasPrefix("http://") || low.hasPrefix("https://") || s.hasPrefix("about:") || low.hasPrefix("webkit-extension://") {
            return s
        }
        if s.hasPrefix("/preview-file/") || s.hasPrefix("/_preview/") {
            return "http://127.0.0.1:\(serverPort)\(s)"
        }
        if s.hasPrefix(":") {
            return "http://127.0.0.1\(s)"
        }
        if low.hasPrefix("localhost") || s.hasPrefix("127.0.0.1") {
            return "http://\(s)"
        }
        let firstSeg = s.split(whereSeparator: { $0 == "/" || $0 == "?" || $0 == "#" }).first.map(String.init) ?? s
        let firstLow = firstSeg.lowercased()
        if !s.contains(" ") && !s.hasPrefix(".") && !s.hasPrefix("/") && firstSeg.contains(".") && !firstLow.hasSuffix(".html") && !firstLow.hasSuffix(".htm") && !firstLow.hasSuffix(".md") {
            return "https://\(s)"
        }
        let encoded = s.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? s
        return "https://www.google.com/search?q=\(encoded)"
    }

    private func hostLabel(_ urlStr: String) -> String {
        guard let u = URL(string: urlStr), var h = u.host?.lowercased(), !h.isEmpty else {
            return "New Tab"
        }
        if h.hasPrefix("www.") { h.removeFirst(4) }
        return h
    }

    func statePayload() -> [String: Any] {
        let cur = activeTab
        let curBlank = cur?.isBlankNewTab ?? false
        let curURL = effectiveTabURL(cur)
        let curTitle: String
        if curBlank || curURL.isEmpty {
            curTitle = "New Tab"
        } else {
            let liveCurTitle = (cur?.pendingURL == nil)
                ? (cur?.webView.title?.trimmingCharacters(in: .whitespacesAndNewlines)).flatMap { $0.isEmpty ? nil : $0 }
                : nil
            curTitle = liveCurTitle ?? cur?.cachedTitle ?? hostLabel(curURL)
        }
        let tabItems: [[String: Any]] = tabs.map { t in
            let isBlank = t.isBlankNewTab
            let u = effectiveTabURL(t)
            let liveTitle = (t.pendingURL == nil)
                ? (t.webView.title?.trimmingCharacters(in: .whitespacesAndNewlines)).flatMap { $0.isEmpty ? nil : $0 }
                : nil
            let ttl = (isBlank || u.isEmpty)
                ? "New Tab"
                : (liveTitle ?? t.cachedTitle ?? hostLabel(u))
            let prof = profileStore.profile(forId: t.profileId)
            return [
                "id": t.id,
                "url": u,
                "title": ttl,
                "domain": (isBlank || u.isEmpty) ? "New Tab" : hostLabel(u),
                "is_blank": isBlank || u.isEmpty,
                "loading": !isBlank && t.webView.isLoading,
                "active": t.id == (cur?.id ?? ""),
                "profile_id": prof.id,
                "profile_name": prof.name,
                "profile_color": prof.color,
            ]
        }
        let curProf = profileStore.profile(forId: cur?.profileId ?? activeProfileId)
        var webExts: [[String: Any]] = []
        var supportsWebExts = false
        if #available(macOS 15.4, *) {
            MainActor.assumeIsolated {
                supportsWebExts = true
                webExts = self.webExtManager?.statusPayloads() ?? []
            }
        }
        return [
            "channel": "web",
            "engine": "macos-wkwebview",
            "has_native_cursor": true,
            "open": isVisibleOnCanvas,
            "url": curURL,
            "title": curTitle,
            "is_blank": curBlank || curURL.isEmpty,
            "loading": !curBlank && (cur?.webView.isLoading ?? false),
            "progress": curBlank ? 1.0 : (cur?.webView.estimatedProgress ?? 1.0),
            "can_go_back": cur?.webView.canGoBack ?? false,
            "can_go_forward": cur?.webView.canGoForward ?? false,
            "active_tab_id": cur?.id ?? "",
            "active_profile_id": curProf.id,
            "active_profile_name": curProf.name,
            "active_profile_color": curProf.color,
            "profiles": profileStore.listPayloads(),
            "supports_isolated_profiles": BrowserProfileStore.supportsIsolatedProfiles,
            "supports_web_extensions": supportsWebExts,
            "web_extensions": webExts,
            "tabs": tabItems,
        ]
    }

    func emitState(immediate: Bool = false) {
        if immediate {
            emitStateWorkItem?.cancel()
            emitStateWorkItem = nil
            onStateChanged?(statePayload())
            return
        }
        // Coalesce high-frequency KVO bursts (estimatedProgress/title/loading) to max 1 JS bridge call per 60ms!
        emitStateWorkItem?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self = self else { return }
            self.emitStateWorkItem = nil
            self.onStateChanged?(self.statePayload())
        }
        emitStateWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + emitStateCoalesceInterval, execute: work)
    }

    private func finishTabLoadWithSnapshot(tab: RealBrowserTab, attachSnapshot: Bool, hydrationRetriesLeft: Int = 3, completion: @escaping ([String: Any]) -> Void) {
        var st = self.statePayload()
        st["ok"] = true
        guard attachSnapshot, !tab.isBlankNewTab else {
            completion(st)
            return
        }
        let bootstrap = agentScriptSource.isEmpty ? "" : "\(agentScriptSource);\n"
        let snapJS = """
        (function() {
          if (!window.__mbAgent || window.__mbAgent._v < 7) { \(bootstrap) }
          if (!window.__mbAgent) return "";
          return JSON.stringify(window.__mbAgent.act({ action: "snapshot", limit: 85 }));
        })();
        """
        tab.webView.evaluateJavaScript(snapJS, in: nil, in: agentContentWorld) { [weak self] result in
            if case .success(let val) = result,
               let s = val as? String, !s.isEmpty,
               let data = s.data(using: .utf8),
               let snap = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                let elems = (snap["elements"] as? [Any]) ?? []
                let heads = (snap["headings"] as? [Any]) ?? []
                let gate = (snap["gate"] as? String) ?? ""
                if elems.isEmpty && heads.isEmpty && gate.isEmpty && hydrationRetriesLeft > 0 {
                    // Empty SPA root shell (<div id="root">): allow up to 360ms total for hydration / Turnstile mount
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.12) { [weak self] in
                        guard let self = self else {
                            completion(st)
                            return
                        }
                        self.finishTabLoadWithSnapshot(
                            tab: tab,
                            attachSnapshot: attachSnapshot,
                            hydrationRetriesLeft: hydrationRetriesLeft - 1,
                            completion: completion
                        )
                    }
                    return
                }
                for k in ["elements", "headings", "gate", "snap_id", "layer_sig", "total_elements", "has_more", "console_errors", "network_failures"] {
                    if let v = snap[k] { st[k] = v }
                }
                if let ttl = snap["title"] as? String, !ttl.isEmpty { st["title"] = ttl }
                if let u = snap["url"] as? String, !u.isEmpty { st["url"] = u }
            }
            completion(st)
        }
    }

    private func waitForActiveTabLoad(maxWait: TimeInterval = 1.8, attachSnapshot: Bool = true, completion: @escaping ([String: Any]) -> Void) {
        let deadline = Date().addingTimeInterval(maxWait)
        var finished = false
        func finish(_ tab: RealBrowserTab?) {
            guard !finished else { return }
            finished = true
            if let tab = tab {
                self.finishTabLoadWithSnapshot(tab: tab, attachSnapshot: attachSnapshot, completion: completion)
            } else {
                var st = self.statePayload()
                st["ok"] = true
                completion(st)
            }
        }
        func poll() {
            guard !finished else { return }
            guard let tab = self.activeTab else {
                finish(nil)
                return
            }
            if !tab.webView.isLoading || Date() >= deadline {
                finish(tab)
                return
            }
            if tab.webView.estimatedProgress >= 0.45 {
                tab.webView.evaluateJavaScript("document.readyState", in: nil, in: self.agentContentWorld) { res in
                    guard !finished else { return }
                    if case .success(let v) = res, let rs = v as? String, (rs == "interactive" || rs == "complete") {
                        finish(tab)
                        return
                    }
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.04) {
                        poll()
                    }
                }
                return
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.04) {
                poll()
            }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.035) {
            poll()
        }
    }

    // Execute an Agent Browser Bridge command directly inside the active native WKWebView
    func executeAgentCommand(_ cmd: [String: Any], completion: @escaping ([String: Any]) -> Void) {
        let action = (cmd["action"] as? String ?? "snapshot").lowercased()
        restoreTabsIfNeeded()

        switch action {
        case "open":
            if let u = cmd["url"] as? String, !u.isEmpty {
                let norm = normalizeURL(u)
                let sameTab = (cmd["same_tab"] as? Bool) == true
                let explicitTabId = cmd["tab_id"] as? String
                let rawProfile = ((cmd["profile_id"] as? String) ?? (cmd["profile"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                let requestedProfileId: String? = rawProfile.isEmpty ? nil : profileStore.profile(forIdOrName: rawProfile).id
                if sameTab || (explicitTabId != nil && !explicitTabId!.isEmpty) {
                    if let pid = requestedProfileId, let targetTab = tabs.first(where: { $0.id == (explicitTabId ?? activeTabId) }), targetTab.profileId != pid {
                        createTab(initialURL: norm, makeActive: true, profileId: pid, focusWebView: false)
                    } else {
                        navigate(url: norm, tabId: explicitTabId)
                    }
                    waitForActiveTabLoad(completion: completion)
                    return
                }
                let stripSlash: (String) -> String = { s in
                    var out = s
                    while out.hasSuffix("/") { out.removeLast() }
                    return out
                }
                if let exact = tabs.first(where: { t in
                    if let pid = requestedProfileId, t.profileId != pid { return false }
                    return stripSlash(effectiveTabURL(t)) == stripSlash(norm)
                }) {
                    activateTab(id: exact.id, focusWebView: false)
                    finishTabLoadWithSnapshot(tab: exact, attachSnapshot: true, completion: completion)
                    return
                }
                if let targetURL = URL(string: norm), isLocalURL(targetURL),
                   let wantHost = targetURL.host?.lowercased() {
                    let wantPort = targetURL.port
                    if let localHit = tabs.first(where: { t in
                        if let pid = requestedProfileId, t.profileId != pid { return false }
                        let rawTU = effectiveTabURL(t)
                        guard !rawTU.isEmpty, let tu = URL(string: rawTU) else { return false }
                        return tu.host?.lowercased() == wantHost && tu.port == wantPort
                    }) {
                        navigate(url: norm, tabId: localHit.id)
                        waitForActiveTabLoad(completion: completion)
                        return
                    }
                }
                if let cur = activeTab, cur.isBlankNewTab, (requestedProfileId == nil || cur.profileId == requestedProfileId) {
                    navigate(url: norm, tabId: cur.id)
                } else {
                    let prevId = activeTabId.isEmpty ? nil : activeTabId
                    createTab(
                        initialURL: norm,
                        makeActive: true,
                        openerTabId: prevId,
                        profileId: requestedProfileId,
                        focusWebView: false
                    )
                }
                waitForActiveTabLoad(completion: completion)
                return
            }
        case "navigate":
            if let u = cmd["url"] as? String, !u.isEmpty {
                navigate(url: u, tabId: cmd["tab_id"] as? String)
                waitForActiveTabLoad(completion: completion)
                return
            }
        case "new_tab":
            let u = (cmd["url"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let prevId = activeTabId.isEmpty ? nil : activeTabId
            let rawProfile = ((cmd["profile_id"] as? String) ?? (cmd["profile"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let requestedProfileId: String? = rawProfile.isEmpty ? nil : profileStore.profile(forIdOrName: rawProfile).id
            createTab(
                initialURL: (u?.isEmpty == false) ? u : nil,
                makeActive: true,
                openerTabId: prevId,
                profileId: requestedProfileId,
                focusWebView: false
            )
            if u?.isEmpty == false {
                waitForActiveTabLoad(completion: completion)
            } else {
                var st = statePayload()
                st["ok"] = true
                completion(st)
            }
            return
        case "profiles":
            completion([
                "ok": true,
                "profiles": profileStore.listPayloads(),
                "active_profile_id": activeProfileId,
                "supports_isolated_profiles": BrowserProfileStore.supportsIsolatedProfiles,
            ])
            return
        case "switch_tab":
            if let tid = cmd["tab_id"] as? String {
                activateTab(id: tid)
            }
            var st = statePayload()
            st["ok"] = true
            completion(st)
            return
        case "close_tab":
            closeTab(id: (cmd["tab_id"] as? String) ?? activeTabId)
            var st = statePayload()
            st["ok"] = true
            completion(st)
            return
        case "back":
            goBack()
            waitForActiveTabLoad(maxWait: 1.2, completion: completion)
            return
        case "forward":
            goForward()
            waitForActiveTabLoad(maxWait: 1.2, completion: completion)
            return
        case "reload":
            let hardReload = (cmd["hard"] as? Bool) == true || (cmd["clear_cache"] as? Bool) == true
            if hardReload, let tab = activeTab, !tab.isBlankNewTab, let host = tab.webView.url?.host?.lowercased(), !host.isEmpty {
                let store = profileStore.dataStore(forProfileId: tab.profileId)
                let cacheTypes: Set<String> = [
                    WKWebsiteDataTypeServiceWorkerRegistrations,
                    WKWebsiteDataTypeFetchCache,
                    WKWebsiteDataTypeDiskCache,
                    WKWebsiteDataTypeMemoryCache,
                ]
                store.fetchDataRecords(ofTypes: cacheTypes) { [weak self] records in
                    let parts = host.split(separator: ".")
                    let baseDom = parts.count >= 2 ? parts.suffix(2).joined(separator: ".") : host
                    let matching = records.filter { rec in
                        let dn = rec.displayName.lowercased()
                        return dn == host || dn == baseDom || host.hasSuffix("." + dn) || dn.hasSuffix("." + baseDom)
                    }
                    let finishReload = {
                        DispatchQueue.main.async {
                            tab.webView.reloadFromOrigin()
                            self?.waitForActiveTabLoad(maxWait: 2.6, completion: completion)
                        }
                    }
                    if matching.isEmpty {
                        finishReload()
                    } else {
                        store.removeData(ofTypes: cacheTypes, for: matching) {
                            finishReload()
                        }
                    }
                }
                return
            }
            reload()
            waitForActiveTabLoad(completion: completion)
            return
        case "tabs":
            var st = statePayload()
            st["ok"] = true
            completion(st)
            return
        case "screenshot":
            guard let tab = activeTab else {
                completion(["ok": false, "error": "No active tab in SpareMonitor Browser"])
                return
            }
            let cfg = WKSnapshotConfiguration()
            tab.webView.takeSnapshot(with: cfg) { [weak self] image, err in
                if let err = err {
                    completion(["ok": false, "error": err.localizedDescription])
                    return
                }
                guard let img = image,
                      let tiff = img.tiffRepresentation,
                      let rep = NSBitmapImageRep(data: tiff),
                      let png = rep.representation(using: .png, properties: [:]) else {
                    completion(["ok": false, "error": "Failed to encode browser screenshot PNG"])
                    return
                }
                let requested = (cmd["path"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                let dir = FileManager.default.homeDirectoryForCurrentUser
                    .appendingPathComponent(".mindboard/screenshots", isDirectory: true)
                try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
                let stamp = Int(Date().timeIntervalSince1970 * 1000)
                var fileName = "shot-\(stamp).png"
                if !requested.isEmpty {
                    let base = URL(fileURLWithPath: requested).lastPathComponent
                        .trimmingCharacters(in: CharacterSet(charactersIn: ". /\\"))
                    if !base.isEmpty {
                        if base.lowercased().hasSuffix(".png") {
                            fileName = base
                        } else {
                            let stem = (base as NSString).deletingPathExtension
                            fileName = (stem.isEmpty ? "shot-\(stamp)" : stem) + ".png"
                        }
                    }
                }
                let destURL = dir.appendingPathComponent(fileName)
                do {
                    try png.write(to: destURL, options: .atomic)
                    try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: destURL.path)
                    var res: [String: Any] = [
                        "ok": true,
                        "path": destURL.path,
                        "width": Int(img.size.width),
                        "height": Int(img.size.height),
                        "url": tab.webView.url?.absoluteString ?? "",
                        "title": tab.webView.title ?? "",
                        "engine": "macos-wkwebview",
                    ]
                    if let self = self {
                        let st = self.statePayload()
                        res["tabs"] = st["tabs"]
                        res["active_tab_id"] = st["active_tab_id"]
                    }
                    completion(res)
                } catch {
                    completion(["ok": false, "error": error.localizedDescription])
                }
            }
            return
        case "upload":
            guard let tab = activeTab else {
                completion(["ok": false, "error": "No active tab in SpareMonitor Browser"])
                return
            }
            let (uploadURLs, uploadErr) = validatedUploadURLs(from: cmd)
            if let uploadErr = uploadErr {
                completion(["ok": false, "status": "upload_blocked", "error": uploadErr])
                return
            }
            var jsCmd: [String: Any] = ["action": "upload"]
            if let ref = cmd["ref"] as? String, !ref.isEmpty { jsCmd["ref"] = ref }
            if let sel = cmd["selector"] as? String, !sel.isEmpty { jsCmd["selector"] = sel }
            if let txt = cmd["text"] as? String, !txt.isEmpty { jsCmd["text"] = txt }
            guard let jsCmdData = try? JSONSerialization.data(withJSONObject: jsCmd),
                  let jsCmdJSON = String(data: jsCmdData, encoding: .utf8) else {
                completion(["ok": false, "error": "Invalid upload command payload"])
                return
            }

            var finished = false
            var jsTarget: String = "input[type=\"file\"]"
            let finishOnce: ([String: Any]) -> Void = { [weak self] payload in
                guard !finished else { return }
                finished = true
                self?.pendingUploadURLs = nil
                self?.pendingUploadExpiry = nil
                self?.pendingUploadCallback = nil
                completion(payload)
            }

            self.pendingUploadURLs = uploadURLs
            self.pendingUploadExpiry = Date().addingTimeInterval(6.0)
            self.pendingUploadCallback = { [weak self] delivered in
                var res: [String: Any] = [
                    "ok": true,
                    "action": "upload",
                    "panel_handled": true,
                    "files": delivered.map { $0.lastPathComponent },
                    "paths": delivered.map { $0.path },
                    "target": jsTarget,
                    "url": tab.webView.url?.absoluteString ?? "",
                    "title": tab.webView.title ?? "",
                    "engine": "macos-wkwebview",
                ]
                if let self = self {
                    let st = self.statePayload()
                    res["tabs"] = st["tabs"]
                    res["active_tab_id"] = st["active_tab_id"]
                }
                finishOnce(res)
            }

            let bootstrap = agentScriptSource.isEmpty ? "" : "\(agentScriptSource);\n"
            let js = """
            (function() {
              if (!window.__mbAgent || window.__mbAgent._v < 7) { \(bootstrap) }
              if (!window.__mbAgent) return JSON.stringify({ ok: false, error: "Page not ready yet" });
              return JSON.stringify(window.__mbAgent.act(\(jsCmdJSON)));
            })();
            """
            tab.webView.evaluateJavaScript(js, in: nil, in: agentContentWorld) { [weak self] result in
                switch result {
                case .failure(let err):
                    finishOnce(["ok": false, "error": err.localizedDescription])
                case .success(let val):
                    if let s = val as? String,
                       let data = s.data(using: .utf8),
                       let parsed = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                        if let t = parsed["target"] as? String, !t.isEmpty {
                            jsTarget = t
                        }
                        if (parsed["ok"] as? Bool) == false {
                            finishOnce(parsed)
                            return
                        }
                    }
                    // Give WKWebView up to 1.6s to invoke runOpenPanelWith after el.click()
                    DispatchQueue.main.asyncAfter(deadline: .now() + 1.6) {
                        guard !finished else { return }
                        var fallback: [String: Any] = [
                            "ok": false,
                            "action": "upload",
                            "panel_handled": false,
                            "target": jsTarget,
                            "error": "Clicked upload target, but the page did not open a native file chooser.",
                            "url": tab.webView.url?.absoluteString ?? "",
                            "title": tab.webView.title ?? "",
                            "engine": "macos-wkwebview",
                        ]
                        if let self = self {
                            let st = self.statePayload()
                            fallback["tabs"] = st["tabs"]
                            fallback["active_tab_id"] = st["active_tab_id"]
                        }
                        finishOnce(fallback)
                    }
                }
            }
            return
        default:
            break
        }

        let actionName = (cmd["action"] as? String ?? "").lowercased()
        let requestedTabId = (cmd["tab_id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let pinnedTab: RealBrowserTab?
        if !requestedTabId.isEmpty, let matchTab = tabs.first(where: { $0.id == requestedTabId }) {
            if ["click", "dblclick", "hover", "fill", "select", "press", "scroll"].contains(actionName), activeTabId != matchTab.id {
                activateTab(id: matchTab.id, focusWebView: false)
            }
            pinnedTab = matchTab
        } else {
            pinnedTab = activeTab
        }
        guard let tab = pinnedTab else {
            completion(["ok": false, "error": "No active tab in SpareMonitor Browser"])
            return
        }
        guard let cmdData = try? JSONSerialization.data(withJSONObject: cmd),
              let cmdJSON = String(data: cmdData, encoding: .utf8) else {
            completion(["ok": false, "error": "Invalid command payload"])
            return
        }

        let targetWorld: WKContentWorld = (actionName == "eval" && isLocalURL(tab.webView.url)) ? .page : agentContentWorld
        let bootstrap = agentScriptSource.isEmpty ? "" : "\(agentScriptSource);\n"
        let js = """
        (function() {
          if (!window.__mbAgent || window.__mbAgent._v < 7) { \(bootstrap) }
          if (!window.__mbAgent) return JSON.stringify({ ok: false, error: "Page not ready yet" });
          return JSON.stringify(window.__mbAgent.act(\(cmdJSON)));
        })();
        """
        tab.webView.evaluateJavaScript(js, in: nil, in: targetWorld) { [weak self] result in
            switch result {
            case .failure(let err):
                completion(["ok": false, "error": err.localizedDescription])
            case .success(let val):
                if let jsonStr = val as? String,
                   let data = jsonStr.data(using: .utf8),
                   var parsed = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                    if let self = self {
                        let st = self.statePayload()
                        parsed["tabs"] = st["tabs"]
                        parsed["active_tab_id"] = st["active_tab_id"]
                        parsed["engine"] = "macos-wkwebview"
                    }
                    completion(parsed)
                    return
                }
                completion(["ok": false, "error": "Unexpected JS evaluation response"])
            }
        }
    }

    // MARK: - WKUIDelegate & WKNavigationDelegate (2-Step Auth, OAuth Popups, JS Dialogs & target="_blank" Tabs)

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        // Use WebKit's exact passed configuration AND keep the opener tab attached in containerView
        // so window.opener OAuth / 2-step callbacks (Google, Apple, Spotify, SoundCloud, GitHub) complete cleanly!
        let openerTab = tabs.first(where: { $0.webView === webView })
        let openerId = openerTab?.id ?? activeTabId
        let newTab = createTab(
            initialURL: nil,
            makeActive: true,
            customConfiguration: configuration,
            openerTabId: openerId,
            profileId: openerTab?.profileId ?? activeProfileId,
            focusWebView: true
        )
        return newTab.webView
    }

    func webViewDidClose(_ webView: WKWebView) {
        if let tab = tabs.first(where: { $0.webView === webView }) {
            closeTab(id: tab.id)
        }
    }

    @available(macOS 11.0, *)
    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        preferences: WKWebpagePreferences,
        decisionHandler: @escaping (WKNavigationActionPolicy, WKWebpagePreferences) -> Void
    ) {
        preferences.allowsContentJavaScript = true
        if let url = navigationAction.request.url, let scheme = url.scheme?.lowercased() {
            let webSchemes: Set<String> = ["http", "https", "about", "data", "blob", "javascript"]
            if !webSchemes.contains(scheme) {
                if !blockedExternalURLSchemes.contains(scheme),
                   navigationAction.navigationType == .linkActivated {
                    confirmAndOpenExternalURL(url, window: containerView.window)
                }
                decisionHandler(.cancel, preferences)
                return
            }
        }
        if #available(macOS 11.3, *), navigationAction.shouldPerformDownload {
            let scheme = navigationAction.request.url?.scheme?.lowercased() ?? ""
            let downloadableSchemes: Set<String> = ["http", "https", "blob", "data"]
            if downloadableSchemes.contains(scheme) {
                decisionHandler(.download, preferences)
                return
            }
            decisionHandler(.cancel, preferences)
            return
        }
        if navigationAction.targetFrame == nil, let url = navigationAction.request.url {
            let scheme = url.scheme?.lowercased() ?? ""
            if scheme == "blob" || scheme == "data" {
                // Let WebKit invoke createWebViewWith so same-process blob/data popups keep their origin access
                decisionHandler(.allow, preferences)
                return
            }
            let openerTab = tabs.first(where: { $0.webView === webView })
            let openerId = openerTab?.id ?? activeTabId
            createTab(
                initialURL: url.absoluteString,
                makeActive: true,
                openerTabId: openerId,
                profileId: openerTab?.profileId ?? activeProfileId,
                focusWebView: true
            )
            decisionHandler(.cancel, preferences)
            return
        }
        decisionHandler(.allow, preferences)
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        if #available(macOS 11.3, *) {
            let resp = navigationResponse.response
            if NativeDownloadManager.isAttachmentDisposition(resp) {
                decisionHandler(.download)
                return
            }
            if !navigationResponse.canShowMIMEType {
                if navigationResponse.isForMainFrame {
                    decisionHandler(.download)
                    return
                }
                let statusCode = (resp as? HTTPURLResponse)?.statusCode ?? 200
                let mime = (resp.mimeType ?? "").lowercased()
                let skipSubframeMimes: Set<String> = [
                    "text/event-stream",
                    "application/x-shockwave-flash",
                    "application/futuresplash",
                ]
                if statusCode >= 200 && statusCode < 300 && statusCode != 204 && !skipSubframeMimes.contains(mime) {
                    decisionHandler(.download)
                    return
                }
            }
        }
        decisionHandler(.allow)
    }

    @available(macOS 11.3, *)
    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        let tab = tabs.first(where: { $0.webView === webView })
        let transientId = (tab != nil && tab!.openerTabId != nil && !tab!.hasCommittedNavigation && tabs.count > 1) ? tab!.id : nil
        downloadManager?.attach(download, sourceURL: navigationAction.request.url, transientTabId: transientId)
    }

    @available(macOS 11.3, *)
    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        let tab = tabs.first(where: { $0.webView === webView })
        let transientId = (tab != nil && tab!.openerTabId != nil && !tab!.hasCommittedNavigation && tabs.count > 1) ? tab!.id : nil
        downloadManager?.attach(download, sourceURL: navigationResponse.response.url, transientTabId: transientId)
    }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        if let tab = tabs.first(where: { $0.webView === webView }),
           let u = webView.url?.absoluteString,
           !isNewTabSentinelURL(u) {
            tab.hasCommittedNavigation = true
        }
    }

    func webView(
        _ webView: WKWebView,
        didReceive challenge: URLAuthenticationChallenge,
        completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
    ) {
        completionHandler(.performDefaultHandling, nil)
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptAlertPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping () -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = frame.securityOrigin.host.isEmpty ? "SpareMonitor Browser" : frame.securityOrigin.host
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        if let win = containerView.window {
            alert.beginSheetModal(for: win) { _ in completionHandler() }
        } else {
            alert.runModal()
            completionHandler()
        }
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptConfirmPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (Bool) -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = frame.securityOrigin.host.isEmpty ? "SpareMonitor Browser" : frame.securityOrigin.host
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        if let win = containerView.window {
            alert.beginSheetModal(for: win) { resp in completionHandler(resp == .alertFirstButtonReturn) }
        } else {
            completionHandler(alert.runModal() == .alertFirstButtonReturn)
        }
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptTextInputPanelWithPrompt prompt: String,
        defaultText: String?,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (String?) -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = frame.securityOrigin.host.isEmpty ? "SpareMonitor Browser" : frame.securityOrigin.host
        alert.informativeText = prompt
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        let input = NSTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
        input.stringValue = defaultText ?? ""
        alert.accessoryView = input
        if let win = containerView.window {
            alert.beginSheetModal(for: win) { resp in
                completionHandler(resp == .alertFirstButtonReturn ? input.stringValue : nil)
            }
        } else {
            let resp = alert.runModal()
            completionHandler(resp == .alertFirstButtonReturn ? input.stringValue : nil)
        }
    }

    private func validatedUploadURLs(from cmd: [String: Any]) -> ([URL], String?) {
        var rawPaths: [String] = []
        if let arr = cmd["paths"] as? [String] {
            rawPaths.append(contentsOf: arr.map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty })
        }
        if let single = (cmd["path"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines), !single.isEmpty {
            if !rawPaths.contains(single) { rawPaths.insert(single, at: 0) }
        }
        if rawPaths.isEmpty {
            return ([], "Missing required `path` (or `paths`) for browser file upload.")
        }

        let fm = FileManager.default
        let homeReal = fm.homeDirectoryForCurrentUser.resolvingSymlinksInPath().path
        let homePrefix = homeReal.hasSuffix("/") ? homeReal : homeReal + "/"
        var urls: [URL] = []

        for raw in rawPaths {
            let expanded = (raw as NSString).expandingTildeInPath
            let url = URL(fileURLWithPath: expanded).resolvingSymlinksInPath()
            let realPath = url.path
            guard realPath.hasPrefix(homePrefix) else {
                return ([], "Upload path outside home directory is blocked: \(raw)")
            }
            let relPath = String(realPath.dropFirst(homePrefix.count))
            let partsLower = relPath.split(separator: "/").map { $0.lowercased() }
            if partsLower.contains(where: { Self.blockedUploadSegments.contains($0) }) {
                return ([], "Upload from sensitive directory is blocked: \(raw)")
            }
            let baseLower = url.lastPathComponent.lowercased()
            if Self.blockedUploadBasenames.contains(baseLower) || baseLower.hasPrefix(".env.") {
                return ([], "Upload of sensitive credential file is blocked: \(raw)")
            }
            var isDir: ObjCBool = false
            guard fm.fileExists(atPath: realPath, isDirectory: &isDir), !isDir.boolValue else {
                return ([], "Upload file not found or not a regular file: \(raw)")
            }
            urls.append(url)
        }
        return (urls, nil)
    }

    func webView(
        _ webView: WKWebView,
        runOpenPanelWith parameters: WKOpenPanelParameters,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping ([URL]?) -> Void
    ) {
        if let queued = pendingUploadURLs,
           let expiry = pendingUploadExpiry,
           Date() < expiry {
            let cb = pendingUploadCallback
            pendingUploadURLs = nil
            pendingUploadExpiry = nil
            pendingUploadCallback = nil
            let delivered = parameters.allowsMultipleSelection ? queued : Array(queued.prefix(1))
            completionHandler(delivered)
            cb?(delivered)
            return
        }
        pendingUploadURLs = nil
        pendingUploadExpiry = nil
        pendingUploadCallback = nil

        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        if let win = containerView.window {
            panel.beginSheetModal(for: win) { resp in
                completionHandler(resp == .OK ? panel.urls : nil)
            }
        } else {
            completionHandler(panel.runModal() == .OK ? panel.urls : nil)
        }
    }

    @available(macOS 12.0, *)
    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin, initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType, decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        if origin.host == "127.0.0.1" || origin.host == "localhost" {
            decisionHandler(.grant)
        } else {
            decisionHandler(.prompt)
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        // Only auto-inject agent telemetry script on localhost/dev origins so external
        // sign-in, 2-step verification, and anti-fraud pages remain 100% pure untouched WebKit.
        if !agentScriptSource.isEmpty && isLocalURL(webView.url) {
            webView.evaluateJavaScript(agentScriptSource, in: nil, in: agentContentWorld, completionHandler: nil)
        }
        persistTabs()
        emitState()
    }
}

final class WeakScriptMessageHandler: NSObject, WKScriptMessageHandler {
    weak var delegate: WKScriptMessageHandler?
    init(_ delegate: WKScriptMessageHandler) {
        self.delegate = delegate
    }
    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        delegate?.userContentController(userContentController, didReceive: message)
    }
}

final class NativeBrowserSSEClient: NSObject, URLSessionDataDelegate {
    private var session: URLSession?
    private var task: URLSessionDataTask?
    private var buffer = Data()
    private var currentEvent: String = ""
    private var currentDataLines: [String] = []
    private var targetURL: URL?
    private var authTokenProvider: (() -> String?)?
    private var isStopped: Bool = true
    var onBrowserCommand: (([String: Any]) -> Void)?

    func connect(to url: URL, tokenProvider: (() -> String?)? = nil) {
        if !isStopped && targetURL == url && task != nil { return }
        stop()
        isStopped = false
        targetURL = url
        authTokenProvider = tokenProvider
        startStream()
    }

    func stop() {
        isStopped = true
        task?.cancel()
        task = nil
        session?.invalidateAndCancel()
        session = nil
        buffer.removeAll(keepingCapacity: false)
        currentEvent = ""
        currentDataLines.removeAll(keepingCapacity: false)
    }

    private func startStream() {
        guard !isStopped, let url = targetURL else { return }
        buffer.removeAll(keepingCapacity: false)
        currentEvent = ""
        currentDataLines.removeAll(keepingCapacity: false)
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        cfg.timeoutIntervalForRequest = 3600
        cfg.timeoutIntervalForResource = 86400 * 7
        let sess = URLSession(configuration: cfg, delegate: self, delegateQueue: nil)
        self.session = sess
        var req = URLRequest(url: url)
        req.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        if let tok = authTokenProvider?(), !tok.isEmpty {
            req.setValue(tok, forHTTPHeaderField: "X-SpareMonitor-Token")
        }
        let t = sess.dataTask(with: req)
        self.task = t
        t.resume()
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        guard !isStopped, session === self.session else { return }
        buffer.append(data)
        var cursor = buffer.startIndex
        let end = buffer.endIndex
        while cursor < end, let nlRange = buffer.range(of: Data([0x0A]), options: [], in: cursor..<end) {
            let lineData = buffer.subdata(in: cursor..<nlRange.lowerBound)
            cursor = nlRange.upperBound
            var line = String(data: lineData, encoding: .utf8) ?? ""
            if line.hasSuffix("\r") { line.removeLast() }
            if line.isEmpty {
                dispatchCurrentEvent()
            } else if line.hasPrefix("event:") {
                currentEvent = line.dropFirst(6).trimmingCharacters(in: .whitespaces)
            } else if line.hasPrefix("data:") {
                var val = String(line.dropFirst(5))
                if val.hasPrefix(" ") { val.removeFirst() }
                currentDataLines.append(val)
            }
        }
        if cursor > buffer.startIndex {
            buffer.removeSubrange(buffer.startIndex..<cursor)
        }
    }

    private func dispatchCurrentEvent() {
        let ev = currentEvent
        let payloadStr = currentDataLines.joined(separator: "\n")
        currentEvent = ""
        currentDataLines.removeAll(keepingCapacity: true)
        guard ev == "browser_cmd", !payloadStr.isEmpty,
              let jsonData = payloadStr.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: jsonData) as? [String: Any] else {
            return
        }
        DispatchQueue.main.async { [weak self] in
            self?.onBrowserCommand?(obj)
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard !isStopped, session === self.session else { return }
        self.task = nil
        self.session?.invalidateAndCancel()
        self.session = nil
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
            guard let self = self, !self.isStopped else { return }
            self.startStream()
        }
    }
}

final class DetachedBrowserWindow: NSWindow {
    var onMiniaturizeIntercept: (() -> Bool)?
    var onZoomIntercept: (() -> Bool)?

    override func performMiniaturize(_ sender: Any?) {
        if onMiniaturizeIntercept?() == true { return }
        super.performMiniaturize(sender)
    }

    override func miniaturize(_ sender: Any?) {
        if onMiniaturizeIntercept?() == true { return }
        super.miniaturize(sender)
    }

    override func performZoom(_ sender: Any?) {
        if onZoomIntercept?() == true { return }
        super.performZoom(sender)
    }
}

final class MindboardDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKScriptMessageHandler, WKNavigationDelegate, WKUIDelegate {
    private var port: Int = 8844
    private let repoRoot: String
    private var serverProcess: Process?
    private var isTerminating: Bool = false
    private var consecutiveHealthFailures: Int = 0
    private var lastServerRespawnAt: Date = .distantPast
    private let browserSSEClient = NativeBrowserSSEClient()
    private var navRetryCount: Int = 0
    private var window: NSWindow!
    private var webView: WKWebView!
    private var realBrowser: NativeRealBrowserController!
    private let downloadManager = NativeDownloadManager()
    private var detachedBrowserWindow: NSWindow?
    private var detachedBrowserWebView: WKWebView?
    private var detachedThreadsWindow: NSWindow?
    private var detachedThreadsWebView: WKWebView?
    private var detachedCalendarWindow: NSWindow?
    private var detachedCalendarWebView: WKWebView?
    private var browserDetached: Bool = false
    private var browserDetachedShaded: Bool = false
    private var detachedBrowserPreShadeFrame: NSRect?
    private let detachedBrowserShadedHeight: CGFloat = 46
    private var threadsDetached: Bool = false
    private var calendarDetached: Bool = false
    private var browserDetachedPinned: Bool = false
    private var threadsDetachedPinned: Bool = false
    private var calendarDetachedPinned: Bool = false
    private var statusItem: NSStatusItem!
    private var autoWakeItem: NSMenuItem!
    private var loginItem: NSMenuItem!
    private var pollTimer: Timer?
    private var backgroundActivityToken: NSObjectProtocol?
    private let voiceEngine = NativeVoiceEngine()
    private var globalKeyMonitor: Any?
    private var localKeyMonitor: Any?
    private var localMouseDownMonitor: Any?
    private var lastLeftMouseDownEvent: NSEvent?
    private var dockedDragLocalMonitor: Any?
    private var dockedDragSize: NSSize = NSSize(width: 980, height: 740)
    private var liveDragWindow: NSWindow?
    private var liveDragGrabOffset: NSPoint = .zero
    private var liveDragStartMouse: NSPoint = .zero
    private var liveDragMoved: Bool = false
    private var liveDragLocalMonitor: Any?
    private var liveDragGlobalMonitor: Any?
    private var liveDragTimer: Timer?

    private var lastActivityMtime: Double = 0
    private var lastBootId: String = ""
    private var lastBrowserSyncSig: String = ""
    private var pollTickCount: Int = 0
    private var lastManualHide: Date = .distantPast
    private var lastIdeInteraction: Date = Date()
    private var sleepStartedAt: Date? = nil
    private let aiIdeNames: Set<String> = [
        "Antigravity", "Cursor", "Devin", "Devin Desktop", "Windsurf", "Code", "Visual Studio Code", "Claude",
    ]
    private let autoWakeKey = "MindboardAutoWakeOnChat"
    private let savedFrameKey = "MindboardBigScreenFrameV2"
    private let detachedBrowserFrameKey = "MindboardDetachedBrowserFrameV1"
    private let detachedThreadsFrameKey = "MindboardDetachedThreadsFrameV1"
    private let detachedCalendarFrameKey = "MindboardDetachedCalendarFrameV1"
    private let detachedBrowserPinKey = "MindboardDetachedBrowserPinV1"
    private let detachedThreadsPinKey = "MindboardDetachedThreadsPinV1"
    private let detachedCalendarPinKey = "MindboardDetachedCalendarPinV1"
    private let preferredExternalBrowserKey = "SpareMonitorPreferredExternalBrowserV1"
    private var openExternalBrowserMenuItem: NSMenuItem? = nil
    private let launchAgentLabel = "ai.mindboard.app"

    private var browserHostWindow: NSWindow? {
        browserDetached ? detachedBrowserWindow : window
    }

    private var browserChromeWebView: WKWebView? {
        browserDetached ? detachedBrowserWebView : webView
    }

    private lazy var directSession: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        cfg.timeoutIntervalForRequest = 2.5
        return URLSession(configuration: cfg)
    }()

    override init() {
        let fm = FileManager.default
        var resolvedRoot = ""
        // Prefer MindboardRepoPath in dev builds (omitted in --release Info.plist) so live web/* edits
        // never require modifying signed Contents/Resources/runtime files; fall back to bundled runtime in release.
        if let plistRoot = Bundle.main.object(forInfoDictionaryKey: "MindboardRepoPath") as? String,
           !plistRoot.isEmpty,
           fm.fileExists(atPath: (plistRoot as NSString).appendingPathComponent("mindboard")) {
            resolvedRoot = plistRoot
        } else if let runtimeURL = Bundle.main.resourceURL?.appendingPathComponent("runtime", isDirectory: true),
                  fm.fileExists(atPath: runtimeURL.appendingPathComponent("mindboard").path) {
            resolvedRoot = runtimeURL.path
        } else {
            resolvedRoot = Bundle.main.resourceURL?.path ?? fm.currentDirectoryPath
        }
        self.repoRoot = resolvedRoot
        super.init()
        if UserDefaults.standard.object(forKey: autoWakeKey) == nil {
            UserDefaults.standard.set(true, forKey: autoWakeKey)
        }
        self.browserDetachedPinned = UserDefaults.standard.bool(forKey: detachedBrowserPinKey)
        self.threadsDetachedPinned = UserDefaults.standard.bool(forKey: detachedThreadsPinKey)
        self.calendarDetachedPinned = UserDefaults.standard.bool(forKey: detachedCalendarPinKey)
    }

    private func readServerToken() -> String? {
        let tokenURL = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".mindboard/server.token")
        guard let raw = try? String(contentsOf: tokenURL, encoding: .utf8) else { return nil }
        let tok = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        return tok.isEmpty ? nil : tok
    }

    private func applyServerAuth(to req: inout URLRequest) {
        if let token = readServerToken() {
            req.setValue(token, forHTTPHeaderField: "X-SpareMonitor-Token")
        }
    }

    private func buildServerURL(path: String = "/", queryItems: [URLQueryItem]? = nil) -> URL {
        var comps = URLComponents()
        comps.scheme = "http"
        comps.host = "127.0.0.1"
        comps.port = port
        comps.path = path.isEmpty ? "/" : path
        if let qi = queryItems, !qi.isEmpty {
            comps.queryItems = qi
        }
        return comps.url ?? URL(string: "http://127.0.0.1:8844/")!
    }

    private var baseURL: URL {
        buildServerURL()
    }

    private var autoWakeEnabled: Bool {
        get { UserDefaults.standard.bool(forKey: autoWakeKey) }
        set { UserDefaults.standard.set(newValue, forKey: autoWakeKey) }
    }

    private var launchAgentURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(launchAgentLabel).plist")
    }

    private func loadAgentScriptSource() -> String {
        if let bundledURL = Bundle.main.url(forResource: "browser_agent", withExtension: "js"),
           let txt = try? String(contentsOf: bundledURL, encoding: .utf8), !txt.isEmpty {
            return txt
        }
        return ""
    }

    private func syncBackgroundActivityAssertion() {
        let anyWindowVisible = (window?.isVisible == true && window?.isMiniaturized == false)
            || (detachedBrowserWindow?.isVisible == true && detachedBrowserWindow?.isMiniaturized == false)
            || (detachedThreadsWindow?.isVisible == true && detachedThreadsWindow?.isMiniaturized == false)
            || (detachedCalendarWindow?.isVisible == true && detachedCalendarWindow?.isMiniaturized == false)
        if anyWindowVisible {
            if backgroundActivityToken == nil && !isTerminating {
                // Prevent macOS App Nap from throttling WKWebView JS timers & SSE while SpareMonitor sits visible on the second monitor.
                backgroundActivityToken = ProcessInfo.processInfo.beginActivity(
                    options: [.userInitiatedAllowingIdleSystemSleep],
                    reason: "SpareMonitor live second-screen SSE stream and agent activity monitor"
                )
            }
        } else if let token = backgroundActivityToken {
            ProcessInfo.processInfo.endActivity(token)
            backgroundActivityToken = nil
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        setupMainMenu()
        setupStatusBar()
        setupWindow()
        syncBackgroundActivityAssertion()
        ensureServerThenLoad(board: nil)
        setupWorkspaceWatchers()
        setupVoiceAndBrowserShortcuts()
        startActivityPolling()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow(focus: true)
        verifyWebViewAliveOrReload()
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        isTerminating = true
        if let token = backgroundActivityToken {
            ProcessInfo.processInfo.endActivity(token)
            backgroundActivityToken = nil
        }
        browserSSEClient.stop()
        pollTimer?.invalidate()
        if let gm = globalKeyMonitor { NSEvent.removeMonitor(gm) }
        if let lm = localKeyMonitor { NSEvent.removeMonitor(lm) }
        if let mm = localMouseDownMonitor { NSEvent.removeMonitor(mm) }
        stopDockedBrowserDragMonitor()
        stopLiveWindowDrag(finalize: false)
        if let proc = serverProcess, proc.isRunning {
            proc.terminate()
        }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if let bw = detachedBrowserWindow, sender === bw {
            redockBrowser(reopenInMain: false)
            return false
        }
        if let tw = detachedThreadsWindow, sender === tw {
            redockThreads(reopenInMain: true)
            return false
        }
        if let cw = detachedCalendarWindow, sender === cw {
            redockCalendar(reopenInMain: true)
            return false
        }
        lastManualHide = Date()
        window.orderOut(nil)
        syncBackgroundActivityAssertion()
        return false
    }

    func windowDidMiniaturize(_ notification: Notification) {
        syncBackgroundActivityAssertion()
    }

    func windowDidDeminiaturize(_ notification: Notification) {
        syncBackgroundActivityAssertion()
    }

    // MARK: - Window, Canvas WebView & Native Real Browser Subview

    private func largestScreen() -> NSScreen? {
        NSScreen.screens.max { a, b in
            (a.frame.width * a.frame.height) < (b.frame.width * b.frame.height)
        } ?? NSScreen.main
    }

    private func makeAppWebViewConfiguration(extraBootJS: String = "") -> WKWebViewConfiguration {
        let cfg = WKWebViewConfiguration()
        cfg.mediaTypesRequiringUserActionForPlayback = []
        cfg.preferences.setValue(true, forKey: "developerExtrasEnabled")
        let baseJS = "window.mindboardNativeBrowserReady = true; window.mindboardNativeDetachReady = true; window.mindboardNativeCalendarDetachReady = true; window.mindboardNativeDictationReady = true; document.documentElement && document.documentElement.classList.add('macos-native'); \(extraBootJS)"
        let bootFlagsScript = WKUserScript(
            source: baseJS,
            injectionTime: .atDocumentStart,
            forMainFrameOnly: true
        )
        let nativeScript = WKUserScript(
            source: baseJS,
            injectionTime: .atDocumentEnd,
            forMainFrameOnly: true
        )
        cfg.userContentController.addUserScript(bootFlagsScript)
        cfg.userContentController.addUserScript(nativeScript)
        let weakSelf = WeakScriptMessageHandler(self)
        cfg.userContentController.add(weakSelf, name: "mindboardVoice")
        cfg.userContentController.add(weakSelf, name: "mindboardBrowser")
        cfg.userContentController.add(weakSelf, name: "mindboardWindow")
        return cfg
    }

    private func setupWindow() {
        let targetScreen = largestScreen()
        let rect = targetScreen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1680, height: 1020)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        window.title = "SpareMonitor"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.isMovableByWindowBackground = false
        window.collectionBehavior = [.fullScreenPrimary, .managed]
        window.minSize = NSSize(width: 900, height: 600)
        window.delegate = self

        if !window.setFrameUsingName(savedFrameKey) || !isFrameVisibleOnAnyScreen(window.frame) {
            window.setFrame(rect, display: true)
        }
        window.setFrameAutosaveName(savedFrameKey)

        let cfg = makeAppWebViewConfiguration()

        let contentView = window.contentView!
        contentView.wantsLayer = true
        contentView.layer?.masksToBounds = true
        webView = WKWebView(frame: contentView.bounds, configuration: cfg)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = self
        webView.uiDelegate = self
        let initialDark = preferredNativeThemeIsDark()
        updateDockIconForTheme(isDark: initialDark)
        configureCanvasWebViewSurface(webView, in: window, isDark: initialDark)
        contentView.addSubview(webView)

        realBrowser = NativeRealBrowserController(agentScriptSource: loadAgentScriptSource())
        realBrowser.serverPort = port
        realBrowser.downloadManager = downloadManager
        realBrowser.applyTheme(isDark: initialDark)
        contentView.addSubview(realBrowser.containerView, positioned: .above, relativeTo: webView)
        downloadManager.onDownloadsChanged = { [weak self] payload in
            self?.pushJSResult("mindboardBrowserDownloadsUpdate", payload: payload)
        }
        downloadManager.onCloseTransientTab = { [weak self] tabId in
            self?.realBrowser?.closeTransientDownloadTabIfUncommitted(id: tabId)
        }
        realBrowser.onStateChanged = { [weak self] state in
            self?.pushNativeBrowserState(state)
        }
        realBrowser.onRequestFocusAddressBar = { [weak self] in
            self?.focusOmniboxFromNative(clear: true)
        }
        realBrowser.onRequestFocusWebView = { [weak self] targetWV in
            self?.browserHostWindow?.makeFirstResponder(targetWV)
        }
        realBrowser.onWebExtensionsChanged = { [weak self] in
            guard let self = self, let rb = self.realBrowser else { return }
            self.pushJSResult("mindboardBrowserPluginsResult", payload: rb.pluginsStatusPayload())
        }
        realBrowser.onRequestPopoverAnchor = { [weak self] in
            guard let self = self,
                  let hostView = self.browserHostWindow?.contentView,
                  let rb = self.realBrowser else { return nil }
            return (hostView: hostView, fallbackContainer: rb.containerView)
        }
        browserSSEClient.onBrowserCommand = { [weak self] cmd in
            guard let self = self, let rb = self.realBrowser else { return }
            let cmdId = (cmd["cmd_id"] as? String) ?? ""
            guard !cmdId.isEmpty else { return }
            let act = ((cmd["action"] as? String) ?? "").lowercased()
            if self.browserDetached && self.browserDetachedShaded && ["open", "navigate", "new_tab"].contains(act) {
                self.setDetachedBrowserShaded(false)
            }
            rb.executeAgentCommand(cmd) { [weak self] res in
                self?.postBrowserCommandResult(cmdId: cmdId, result: res)
            }
        }

        showWindow(focus: true)
    }

    func windowDidMove(_ notification: Notification) {
        guard let sender = notification.object as? NSWindow else { return }
        if sender === window {
            window.saveFrame(usingName: savedFrameKey)
        } else if let bw = detachedBrowserWindow, sender === bw {
            if !browserDetachedShaded {
                bw.saveFrame(usingName: detachedBrowserFrameKey)
            }
        } else if let tw = detachedThreadsWindow, sender === tw {
            tw.saveFrame(usingName: detachedThreadsFrameKey)
        } else if let cw = detachedCalendarWindow, sender === cw {
            cw.saveFrame(usingName: detachedCalendarFrameKey)
        }
    }

    func windowDidResize(_ notification: Notification) {
        guard let sender = notification.object as? NSWindow else { return }
        if sender === window {
            if !window.inLiveResize {
                window.saveFrame(usingName: savedFrameKey)
            }
            if !browserDetached {
                webView?.evaluateJavaScript("window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect();", completionHandler: nil)
            }
        } else if let bw = detachedBrowserWindow, sender === bw {
            if !bw.inLiveResize && !browserDetachedShaded {
                bw.saveFrame(usingName: detachedBrowserFrameKey)
            }
            if browserDetached && !browserDetachedShaded {
                detachedBrowserWebView?.evaluateJavaScript("window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect();", completionHandler: nil)
            }
        } else if let tw = detachedThreadsWindow, sender === tw {
            if !tw.inLiveResize {
                tw.saveFrame(usingName: detachedThreadsFrameKey)
            }
        } else if let cw = detachedCalendarWindow, sender === cw {
            if !cw.inLiveResize {
                cw.saveFrame(usingName: detachedCalendarFrameKey)
            }
        }
    }

    func windowDidEndLiveResize(_ notification: Notification) {
        guard let sender = notification.object as? NSWindow else { return }
        if sender === window {
            window.saveFrame(usingName: savedFrameKey)
            if !browserDetached {
                realBrowser?.setLiveResize(false)
                webView?.evaluateJavaScript("window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect(null, { liveResize: false, force: true });", completionHandler: nil)
            }
        } else if let bw = detachedBrowserWindow, sender === bw {
            if !browserDetachedShaded {
                bw.saveFrame(usingName: detachedBrowserFrameKey)
            }
            if browserDetached && !browserDetachedShaded {
                realBrowser?.setLiveResize(false)
                detachedBrowserWebView?.evaluateJavaScript("window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect(null, { liveResize: false, force: true });", completionHandler: nil)
            }
        } else if let tw = detachedThreadsWindow, sender === tw {
            tw.saveFrame(usingName: detachedThreadsFrameKey)
        } else if let cw = detachedCalendarWindow, sender === cw {
            cw.saveFrame(usingName: detachedCalendarFrameKey)
        }
    }

    func applicationDidChangeScreenParameters(_ notification: Notification) {
        if let mainWin = window, !mainWin.styleMask.contains(.fullScreen), !isFrameVisibleOnAnyScreen(mainWin.frame) {
            let rect = largestScreen()?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
            mainWin.setFrame(rect, display: true)
            mainWin.saveFrame(usingName: savedFrameKey)
        }
        if let bw = detachedBrowserWindow, !isFrameVisibleOnAnyScreen(bw.frame) {
            if browserDetachedShaded {
                let fallback = defaultDetachedRect(width: 520, height: detachedBrowserShadedHeight, offsetX: 60)
                bw.setFrame(fallback, display: true)
            } else {
                bw.setFrame(defaultDetachedRect(width: 980, height: 740, offsetX: 60), display: true)
                bw.saveFrame(usingName: detachedBrowserFrameKey)
            }
        }
        if let tw = detachedThreadsWindow, !isFrameVisibleOnAnyScreen(tw.frame) {
            tw.setFrame(defaultDetachedRect(width: 420, height: 740, offsetX: -220), display: true)
            tw.saveFrame(usingName: detachedThreadsFrameKey)
        }
        if let cw = detachedCalendarWindow, !isFrameVisibleOnAnyScreen(cw.frame) {
            cw.setFrame(defaultDetachedRect(width: 380, height: 540, offsetX: -300), display: true)
            cw.saveFrame(usingName: detachedCalendarFrameKey)
        }
        webView?.evaluateJavaScript(
            "window.mindboardOnDprChange && window.mindboardOnDprChange(); window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect(null, { liveResize: false, force: true });",
            completionHandler: nil
        )
    }

    func windowDidChangeScreen(_ notification: Notification) {
        guard let sender = notification.object as? NSWindow else { return }
        if sender === window {
            window.saveFrame(usingName: savedFrameKey)
            webView?.evaluateJavaScript(
                "window.mindboardOnDprChange && window.mindboardOnDprChange(); window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect(null, { liveResize: false, force: true });",
                completionHandler: nil
            )
        } else if let bw = detachedBrowserWindow, sender === bw {
            if !browserDetachedShaded {
                bw.saveFrame(usingName: detachedBrowserFrameKey)
            }
            if browserDetached && !browserDetachedShaded {
                detachedBrowserWebView?.evaluateJavaScript(
                    "window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect(null, { liveResize: false, force: true });",
                    completionHandler: nil
                )
            }
        } else if let tw = detachedThreadsWindow, sender === tw {
            tw.saveFrame(usingName: detachedThreadsFrameKey)
        } else if let cw = detachedCalendarWindow, sender === cw {
            cw.saveFrame(usingName: detachedCalendarFrameKey)
        }
    }

    func windowDidEnterFullScreen(_ notification: Notification) {
        guard let sender = notification.object as? NSWindow else { return }
        if sender === window {
            webView.evaluateJavaScript("document.documentElement.classList.add('macos-fullscreen'); window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect();", completionHandler: nil)
        } else if let bw = detachedBrowserWindow, sender === bw {
            detachedBrowserWebView?.evaluateJavaScript("document.documentElement.classList.add('macos-fullscreen'); window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect();", completionHandler: nil)
        } else if let tw = detachedThreadsWindow, sender === tw {
            detachedThreadsWebView?.evaluateJavaScript("document.documentElement.classList.add('macos-fullscreen');", completionHandler: nil)
        } else if let cw = detachedCalendarWindow, sender === cw {
            detachedCalendarWebView?.evaluateJavaScript("document.documentElement.classList.add('macos-fullscreen');", completionHandler: nil)
        }
    }

    func windowDidExitFullScreen(_ notification: Notification) {
        guard let sender = notification.object as? NSWindow else { return }
        if sender === window {
            webView.evaluateJavaScript("document.documentElement.classList.remove('macos-fullscreen'); window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect();", completionHandler: nil)
        } else if let bw = detachedBrowserWindow, sender === bw {
            detachedBrowserWebView?.evaluateJavaScript("document.documentElement.classList.remove('macos-fullscreen'); window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect();", completionHandler: nil)
        } else if let tw = detachedThreadsWindow, sender === tw {
            detachedThreadsWebView?.evaluateJavaScript("document.documentElement.classList.remove('macos-fullscreen');", completionHandler: nil)
        } else if let cw = detachedCalendarWindow, sender === cw {
            detachedCalendarWebView?.evaluateJavaScript("document.documentElement.classList.remove('macos-fullscreen');", completionHandler: nil)
        }
    }

    // MARK: - Detachable Native Browser & Threads Windows

    private func defaultDetachedRect(width: CGFloat, height: CGFloat, offsetX: CGFloat = 0) -> NSRect {
        let scr = (window?.screen ?? NSScreen.main ?? largestScreen())?.visibleFrame
            ?? NSRect(x: 120, y: 120, width: 1440, height: 900)
        let w = min(width, scr.width - 40)
        let h = min(height, scr.height - 40)
        let x = scr.midX - w / 2 + offsetX
        let y = scr.midY - h / 2
        return NSRect(x: max(scr.minX + 20, min(scr.maxX - w - 20, x)), y: max(scr.minY + 20, y), width: w, height: h)
    }

    private func isFrameVisibleOnAnyScreen(_ frame: NSRect) -> Bool {
        NSScreen.screens.contains { scr in
            let inter = scr.visibleFrame.intersection(frame)
            return !inter.isNull && inter.width >= 120 && inter.height >= 120
        }
    }

    private func detachedRectAtMouse(width: CGFloat, height: CGFloat) -> NSRect {
        let mouse = NSEvent.mouseLocation
        let targetScreen = NSScreen.screens.first(where: { $0.frame.contains(mouse) })
            ?? window?.screen
            ?? NSScreen.main
            ?? largestScreen()
        let scr = targetScreen?.visibleFrame ?? NSRect(x: 120, y: 120, width: 1440, height: 900)
        let w = min(width, scr.width - 40)
        let h = min(height, scr.height - 40)
        // Anchor top-center of the detached window near the cursor where the user dropped it
        let rawX = mouse.x - w * 0.5
        let rawY = mouse.y - h + 28
        let x = max(scr.minX + 16, min(scr.maxX - w - 16, rawX))
        let y = max(scr.minY + 16, min(scr.maxY - h - 16, rawY))
        return NSRect(x: round(x), y: round(y), width: round(w), height: round(h))
    }

    private func applyAppearance(_ dark: Bool?, to win: NSWindow?) {
        guard let dark = dark, let win = win else { return }
        win.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
    }

    private func preferredNativeThemeIsDark() -> Bool {
        let saved = (UserDefaults.standard.string(forKey: "MindboardThemeV1") ?? "dark").lowercased()
        return saved != "light"
    }

    private func nativeSurfaceColor(isDark: Bool) -> NSColor {
        if isDark {
            return NSColor(srgbRed: 25.0 / 255.0, green: 25.0 / 255.0, blue: 25.0 / 255.0, alpha: 1.0)
        }
        return NSColor(srgbRed: 250.0 / 255.0, green: 250.0 / 255.0, blue: 247.0 / 255.0, alpha: 1.0)
    }

    private func configureCanvasWebViewSurface(_ wv: WKWebView, in win: NSWindow, isDark: Bool) {
        let bg = nativeSurfaceColor(isDark: isDark)
        win.backgroundColor = bg
        applyAppearance(isDark, to: win)
        if let cv = win.contentView {
            cv.wantsLayer = true
            cv.layer?.backgroundColor = bg.cgColor
        }
        wv.setValue(false, forKey: "drawsBackground")
        if #available(macOS 12.0, *) {
            wv.underPageBackgroundColor = bg
        }
    }

    private func updateDockIconForTheme(isDark: Bool) {
        let iconName = isDark ? "AppIconDark" : "AppIconLight"
        if let path = Bundle.main.path(forResource: iconName, ofType: "png"),
           let img = NSImage(contentsOfFile: path) {
            NSApplication.shared.applicationIconImage = img
        }
    }

    private func applyNativeThemeToAllWindows(isDark: Bool) {
        UserDefaults.standard.set(isDark ? "dark" : "light", forKey: "MindboardThemeV1")
        updateDockIconForTheme(isDark: isDark)
        realBrowser?.applyTheme(isDark: isDark)
        if let w = window, let wv = webView {
            configureCanvasWebViewSurface(wv, in: w, isDark: isDark)
        }
        if let w = detachedBrowserWindow, let wv = detachedBrowserWebView {
            configureCanvasWebViewSurface(wv, in: w, isDark: isDark)
        }
        if let w = detachedThreadsWindow, let wv = detachedThreadsWebView {
            configureCanvasWebViewSurface(wv, in: w, isDark: isDark)
        }
        if let w = detachedCalendarWindow, let wv = detachedCalendarWebView {
            configureCanvasWebViewSurface(wv, in: w, isDark: isDark)
        }
    }

    private func stopDockedBrowserDragMonitor() {
        if let m = dockedDragLocalMonitor {
            NSEvent.removeMonitor(m)
            dockedDragLocalMonitor = nil
        }
    }

    private func beginDockedBrowserDragMonitor(width: CGFloat, height: CGFloat) {
        stopDockedBrowserDragMonitor()
        stopLiveWindowDrag(finalize: false)
        guard !browserDetached else { return }
        dockedDragSize = NSSize(
            width: max(640, min(1280, width > 0 ? width : 980)),
            height: max(500, min(920, height > 0 ? height : 740))
        )
        dockedDragLocalMonitor = NSEvent.addLocalMonitorForEvents(matching: [.leftMouseDragged, .leftMouseUp]) { [weak self] ev in
            guard let self = self else { return ev }
            if ev.type == .leftMouseUp || (NSEvent.pressedMouseButtons & 1) == 0 {
                self.stopDockedBrowserDragMonitor()
                return ev
            }
            guard !self.browserDetached, let mainWin = self.window else {
                self.stopDockedBrowserDragMonitor()
                return ev
            }
            let mouse = NSEvent.mouseLocation
            let wf = mainWin.frame
            let mainScr = mainWin.screen
            let mouseScr = NSScreen.screens.first(where: { $0.frame.contains(mouse) })
            let crossedScreen = (mouseScr != nil && mainScr != nil && mouseScr !== mainScr)
            let outsideEdge = (
                mouse.x < wf.minX - 16 ||
                mouse.x > wf.maxX + 16 ||
                mouse.y > wf.maxY + 16 ||
                mouse.y < wf.minY - 16
            )
            if crossedScreen || outsideEdge {
                self.stopDockedBrowserDragMonitor()
                self.detachBrowserForLiveTearOff(at: mouse)
                return nil
            }
            return ev
        }
    }

    private func stopLiveWindowDrag(finalize: Bool = true) {
        if let m = liveDragLocalMonitor {
            NSEvent.removeMonitor(m)
            liveDragLocalMonitor = nil
        }
        if let g = liveDragGlobalMonitor {
            NSEvent.removeMonitor(g)
            liveDragGlobalMonitor = nil
        }
        liveDragTimer?.invalidate()
        liveDragTimer = nil
        let win = liveDragWindow
        let didMove = liveDragMoved
        liveDragWindow = nil
        liveDragMoved = false
        guard finalize, let w = win else { return }
        // Keep the window titlebar safely below the menu bar on whichever screen it landed on
        let mouse = NSEvent.mouseLocation
        let targetScr = NSScreen.screens.first(where: { $0.frame.contains(mouse) }) ?? w.screen
        if let scr = targetScr?.visibleFrame {
            var f = w.frame
            if f.maxY > scr.maxY {
                f.origin.y = round(scr.maxY - f.height)
                w.setFrameOrigin(f.origin)
            }
        }
        if w === detachedBrowserWindow {
            if browserDetachedShaded {
                if !didMove {
                    setDetachedBrowserShaded(false)
                }
            } else {
                w.saveFrame(usingName: detachedBrowserFrameKey)
                if browserDetached {
                    detachedBrowserWebView?.evaluateJavaScript(
                        "window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect(null, { liveResize: false, force: true });",
                        completionHandler: nil
                    )
                }
            }
        } else if w === detachedThreadsWindow {
            w.saveFrame(usingName: detachedThreadsFrameKey)
        } else if w === detachedCalendarWindow {
            w.saveFrame(usingName: detachedCalendarFrameKey)
        }
        w.makeKeyAndOrderFront(nil)
    }

    private func updateLiveWindowDragPosition() {
        guard let win = liveDragWindow else {
            stopLiveWindowDrag(finalize: false)
            return
        }
        if (NSEvent.pressedMouseButtons & 1) == 0 {
            stopLiveWindowDrag(finalize: true)
            return
        }
        let mouse = NSEvent.mouseLocation
        if !liveDragMoved && hypot(mouse.x - liveDragStartMouse.x, mouse.y - liveDragStartMouse.y) >= 4 {
            liveDragMoved = true
        }
        let nextOrigin = NSPoint(
            x: round(mouse.x - liveDragGrabOffset.x),
            y: round(mouse.y - liveDragGrabOffset.y)
        )
        if win.frame.origin != nextOrigin {
            win.setFrameOrigin(nextOrigin)
        }
    }

    private func startLiveWindowDrag(for win: NSWindow, grabOffset: NSPoint) {
        stopLiveWindowDrag(finalize: false)
        guard (NSEvent.pressedMouseButtons & 1) != 0 else { return }
        liveDragWindow = win
        liveDragGrabOffset = grabOffset
        liveDragStartMouse = NSEvent.mouseLocation
        liveDragMoved = false
        liveDragLocalMonitor = NSEvent.addLocalMonitorForEvents(matching: [.leftMouseDragged, .leftMouseUp]) { [weak self] ev in
            guard let self = self else { return ev }
            if ev.type == .leftMouseUp {
                self.stopLiveWindowDrag(finalize: true)
                return ev
            }
            self.updateLiveWindowDragPosition()
            return nil
        }
        liveDragGlobalMonitor = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDragged, .leftMouseUp]) { [weak self] ev in
            DispatchQueue.main.async {
                guard let self = self else { return }
                if ev.type == .leftMouseUp {
                    self.stopLiveWindowDrag(finalize: true)
                } else {
                    self.updateLiveWindowDragPosition()
                }
            }
        }
        let t = Timer.scheduledTimer(withTimeInterval: 1.0 / 60.0, repeats: true) { [weak self] _ in
            self?.updateLiveWindowDragPosition()
        }
        RunLoop.main.add(t, forMode: .common)
        liveDragTimer = t
    }

    private func ensureDetachedBrowserWindow() -> (NSWindow, WKWebView) {
        let targetURL = buildServerURL(path: "/", queryItems: [URLQueryItem(name: "detached", value: "browser")])
        if let win = detachedBrowserWindow, let wv = detachedBrowserWebView {
            if wv.url == nil || wv.url?.absoluteString == "about:blank" {
                wv.load(URLRequest(url: targetURL, cachePolicy: .reloadIgnoringLocalCacheData))
            }
            return (win, wv)
        }
        let rect = defaultDetachedRect(width: 980, height: 740, offsetX: 60)
        // Integrate macOS traffic lights directly into the browser's top chrome bar
        // (.fullSizeContentView + transparent hidden titlebar) with zero extra pane on top.
        // Window dragging across displays uses startLiveWindowDrag, double-click zooms via
        // toggleZoom, and native green-button hover handles Move to Display & Sequoia tiling.
        let win = DetachedBrowserWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        win.onMiniaturizeIntercept = { [weak self] in
            guard let self = self, self.browserDetached else { return false }
            if self.detachedBrowserWindow?.styleMask.contains(.fullScreen) == true { return false }
            self.toggleDetachedBrowserShaded()
            return true
        }
        win.onZoomIntercept = { [weak self] in
            guard let self = self, self.browserDetached, self.browserDetachedShaded else { return false }
            self.setDetachedBrowserShaded(false)
            return true
        }
        win.title = "SpareMonitor Browser"
        win.isReleasedWhenClosed = false
        win.titleVisibility = .hidden
        win.titlebarAppearsTransparent = true
        if #available(macOS 11.0, *) {
            win.titlebarSeparatorStyle = .none
        }
        win.isMovable = true
        win.isMovableByWindowBackground = false
        win.collectionBehavior = [.managed, .fullScreenAuxiliary]
        win.minSize = NSSize(width: 440, height: 420)
        win.level = browserDetachedPinned ? .floating : .normal
        win.delegate = self
        if let rb = realBrowser {
            applyAppearance(rb.prefersDarkNewTab, to: win)
        }
        if !win.setFrameUsingName(detachedBrowserFrameKey) || !isFrameVisibleOnAnyScreen(win.frame) {
            win.setFrame(rect, display: false)
        }
        win.setFrameAutosaveName(detachedBrowserFrameKey)

        let cfg = makeAppWebViewConfiguration(extraBootJS: "window.mindboardDetachedRole = 'browser';")
        let cv = win.contentView!
        cv.wantsLayer = true
        cv.layer?.masksToBounds = true
        let wv = WKWebView(frame: cv.bounds, configuration: cfg)
        wv.autoresizingMask = [.width, .height]
        wv.navigationDelegate = self
        wv.uiDelegate = self
        configureCanvasWebViewSurface(wv, in: win, isDark: preferredNativeThemeIsDark())
        cv.addSubview(wv)

        detachedBrowserWindow = win
        detachedBrowserWebView = wv
        let url = buildServerURL(path: "/", queryItems: [URLQueryItem(name: "detached", value: "browser")])
        wv.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
        return (win, wv)
    }

    private func ensureDetachedThreadsWindow() -> (NSWindow, WKWebView) {
        let targetURL = buildServerURL(path: "/", queryItems: [URLQueryItem(name: "detached", value: "threads")])
        if let win = detachedThreadsWindow, let wv = detachedThreadsWebView {
            if !isFrameVisibleOnAnyScreen(win.frame) {
                win.setFrame(defaultDetachedRect(width: 420, height: 740, offsetX: -220), display: false)
            }
            if wv.url == nil || wv.url?.absoluteString == "about:blank" {
                wv.load(URLRequest(url: targetURL, cachePolicy: .reloadIgnoringLocalCacheData))
            }
            return (win, wv)
        }
        let rect = defaultDetachedRect(width: 420, height: 740, offsetX: -220)
        let win = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        win.title = "SpareMonitor Threads"
        win.isReleasedWhenClosed = false
        win.titleVisibility = .hidden
        win.titlebarAppearsTransparent = true
        win.isMovableByWindowBackground = false
        win.collectionBehavior = [.managed, .fullScreenAuxiliary]
        win.minSize = NSSize(width: 310, height: 380)
        win.level = threadsDetachedPinned ? .floating : .normal
        win.delegate = self
        if !win.setFrameUsingName(detachedThreadsFrameKey) || !isFrameVisibleOnAnyScreen(win.frame) {
            win.setFrame(rect, display: false)
        }
        win.setFrameAutosaveName(detachedThreadsFrameKey)

        let cfg = makeAppWebViewConfiguration(extraBootJS: "window.mindboardDetachedRole = 'threads';")
        let cv = win.contentView!
        let wv = WKWebView(frame: cv.bounds, configuration: cfg)
        wv.autoresizingMask = [.width, .height]
        wv.navigationDelegate = self
        wv.uiDelegate = self
        configureCanvasWebViewSurface(wv, in: win, isDark: preferredNativeThemeIsDark())
        cv.addSubview(wv)

        detachedThreadsWindow = win
        detachedThreadsWebView = wv
        let url = buildServerURL(path: "/", queryItems: [URLQueryItem(name: "detached", value: "threads")])
        wv.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
        return (win, wv)
    }

    private func ensureDetachedCalendarWindow() -> (NSWindow, WKWebView) {
        let targetURL = buildServerURL(path: "/", queryItems: [URLQueryItem(name: "detached", value: "calendar")])
        if let win = detachedCalendarWindow, let wv = detachedCalendarWebView {
            if !isFrameVisibleOnAnyScreen(win.frame) {
                win.setFrame(defaultDetachedRect(width: 380, height: 540, offsetX: -300), display: false)
            }
            if wv.url == nil || wv.url?.absoluteString == "about:blank" {
                wv.load(URLRequest(url: targetURL, cachePolicy: .reloadIgnoringLocalCacheData))
            }
            return (win, wv)
        }
        let rect = defaultDetachedRect(width: 380, height: 540, offsetX: -300)
        let win = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        win.title = "SpareMonitor Calendar"
        win.isReleasedWhenClosed = false
        win.titleVisibility = .hidden
        win.titlebarAppearsTransparent = true
        win.isMovableByWindowBackground = false
        win.collectionBehavior = [.managed, .fullScreenAuxiliary]
        win.minSize = NSSize(width: 320, height: 360)
        win.level = calendarDetachedPinned ? .floating : .normal
        win.delegate = self
        if !win.setFrameUsingName(detachedCalendarFrameKey) || !isFrameVisibleOnAnyScreen(win.frame) {
            win.setFrame(rect, display: false)
        }
        win.setFrameAutosaveName(detachedCalendarFrameKey)

        let cfg = makeAppWebViewConfiguration(extraBootJS: "window.mindboardDetachedRole = 'calendar';")
        let cv = win.contentView!
        let wv = WKWebView(frame: cv.bounds, configuration: cfg)
        wv.autoresizingMask = [.width, .height]
        wv.navigationDelegate = self
        wv.uiDelegate = self
        configureCanvasWebViewSurface(wv, in: win, isDark: preferredNativeThemeIsDark())
        cv.addSubview(wv)

        detachedCalendarWindow = win
        detachedCalendarWebView = wv
        let url = buildServerURL(path: "/", queryItems: [URLQueryItem(name: "detached", value: "calendar")])
        wv.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
        return (win, wv)
    }

    private func attachRealBrowserContainer(to win: NSWindow, chromeWV: WKWebView) {
        if let cv = win.contentView, let rb = realBrowser {
            rb.clearOverlayCutouts()
            if rb.containerView.superview !== cv {
                rb.containerView.removeFromSuperview()
                cv.addSubview(rb.containerView, positioned: .above, relativeTo: chromeWV)
            }
            // Immediately fit containerView below the integrated detached tab/URL bars so it
            // never covers the header controls while /?detached=browser initializes.
            let chromeInset: CGFloat = 80
            let initialFrame = NSRect(
                x: 0,
                y: 0,
                width: max(80, cv.bounds.width),
                height: max(80, cv.bounds.height - chromeInset)
            )
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            rb.containerView.frame = initialFrame
            rb.containerView.isHidden = false
            rb.syncIdleHibernationTimer()
            if let activeWV = rb.activeTab?.webView {
                activeWV.frame = rb.containerView.bounds
            }
            CATransaction.commit()
        }
    }

    private func detachBrowserForLiveTearOff(at mouse: NSPoint) {
        let (win, chromeWV) = ensureDetachedBrowserWindow()
        browserDetached = true
        browserDetachedShaded = false
        detachedBrowserPreShadeFrame = nil
        win.minSize = NSSize(width: 440, height: 420)
        win.maxSize = NSSize(width: 10000, height: 10000)
        if let rb = realBrowser {
            applyAppearance(rb.prefersDarkNewTab, to: win)
        }
        let targetScreen = NSScreen.screens.first(where: { $0.frame.contains(mouse) })
            ?? window?.screen
            ?? NSScreen.main
            ?? largestScreen()
        let scr = targetScreen?.visibleFrame ?? NSRect(x: 120, y: 120, width: 1440, height: 900)
        let w = round(min(max(640, dockedDragSize.width), scr.width - 40))
        let h = round(min(max(500, dockedDragSize.height), scr.height - 40))
        // Place the integrated top chrome bar center right under the cursor on whichever monitor it crossed onto
        let grabOffset = NSPoint(x: round(w * 0.5), y: round(h - 18))
        let origin = NSPoint(x: round(mouse.x - grabOffset.x), y: round(mouse.y - grabOffset.y))
        win.setFrame(NSRect(origin: origin, size: NSSize(width: w, height: h)), display: true)
        attachRealBrowserContainer(to: win, chromeWV: chromeWV)
        win.level = browserDetachedPinned ? .floating : .normal
        win.makeKeyAndOrderFront(nil)
        syncBackgroundActivityAssertion()
        NSApp.activate(ignoringOtherApps: true)
        webView?.evaluateJavaScript(
            "window.mindboardCancelDockedBrowserDrag && window.mindboardCancelDockedBrowserDrag();",
            completionHandler: nil
        )
        broadcastDetachedState()
        realBrowser?.emitState()
        startLiveWindowDrag(for: win, grabOffset: grabOffset)
        for delay in [0.05, 0.2, 0.5] {
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                guard let self = self, self.browserDetached else { return }
                self.detachedBrowserWebView?.evaluateJavaScript(
                    "window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect(null, { force: true });",
                    completionHandler: nil
                )
            }
        }
    }

    private func detachBrowser(atMouseLocation: Bool = false) {
        stopDockedBrowserDragMonitor()
        let (win, chromeWV) = ensureDetachedBrowserWindow()
        browserDetached = true
        browserDetachedShaded = false
        detachedBrowserPreShadeFrame = nil
        win.minSize = NSSize(width: 440, height: 420)
        win.maxSize = NSSize(width: 10000, height: 10000)
        if let rb = realBrowser {
            applyAppearance(rb.prefersDarkNewTab, to: win)
        }
        if atMouseLocation {
            let curSize = win.frame.size
            let targetRect = detachedRectAtMouse(
                width: max(640, curSize.width),
                height: max(520, curSize.height)
            )
            win.setFrame(targetRect, display: true)
            win.saveFrame(usingName: detachedBrowserFrameKey)
        } else if !isFrameVisibleOnAnyScreen(win.frame) {
            let fallback = defaultDetachedRect(width: 980, height: 740, offsetX: 60)
            win.setFrame(fallback, display: true)
        }
        attachRealBrowserContainer(to: win, chromeWV: chromeWV)
        win.level = browserDetachedPinned ? .floating : .normal
        win.makeKeyAndOrderFront(nil)
        syncBackgroundActivityAssertion()
        NSApp.activate(ignoringOtherApps: true)
        broadcastDetachedState()
        realBrowser?.emitState()
        for delay in [0.04, 0.18, 0.45, 0.9] {
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                guard let self = self, self.browserDetached else { return }
                self.detachedBrowserWebView?.evaluateJavaScript(
                    "window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect(null, { force: true });",
                    completionHandler: nil
                )
            }
        }
    }

    private func toggleDetachedBrowserShaded() {
        setDetachedBrowserShaded(!browserDetachedShaded)
    }

    private func setDetachedBrowserShaded(_ shaded: Bool) {
        guard browserDetached, let bw = detachedBrowserWindow else { return }
        if bw.styleMask.contains(.fullScreen) { return }
        if shaded == browserDetachedShaded {
            broadcastDetachedState()
            return
        }
        let targetScreen = bw.screen ?? NSScreen.screens.first(where: { $0.frame.intersects(bw.frame) }) ?? NSScreen.main ?? largestScreen()
        let vis = targetScreen?.visibleFrame ?? NSRect(x: 40, y: 40, width: 1440, height: 900)

        if shaded {
            let fullFrame = bw.frame
            detachedBrowserPreShadeFrame = fullFrame
            bw.saveFrame(usingName: detachedBrowserFrameKey)
            browserDetachedShaded = true
            realBrowser?.containerView.isHidden = true
            realBrowser?.isVisibleOnCanvas = false
            realBrowser?.syncIdleHibernationTimer()

            let barH = detachedBrowserShadedHeight
            let tabCount = max(1, realBrowser?.tabs.count ?? 1)
            let desiredW = min(fullFrame.width, max(360, min(680, CGFloat(220 + tabCount * 145))))
            let barW = round(min(desiredW, max(280, vis.width - 32)))
            let barX = round(max(vis.minX + 8, min(vis.maxX - barW - 8, fullFrame.minX)))
            let barY = round(max(vis.minY + 8, min(vis.maxY - barH, fullFrame.maxY - barH)))
            let barRect = NSRect(x: barX, y: barY, width: barW, height: barH)

            bw.minSize = NSSize(width: 260, height: barH)
            bw.maxSize = NSSize(width: 960, height: barH)
            broadcastDetachedState()
            NSAnimationContext.runAnimationGroup { ctx in
                ctx.duration = 0.16
                ctx.timingFunction = CAMediaTimingFunction(name: .easeOut)
                bw.animator().setFrame(barRect, display: true)
            }
        } else {
            browserDetachedShaded = false
            let barFrame = bw.frame
            let prev = detachedBrowserPreShadeFrame ?? defaultDetachedRect(width: 980, height: 740, offsetX: 60)
            let fullW = round(max(440, min(vis.width - 24, prev.width)))
            let fullH = round(max(420, min(vis.height - 24, prev.height)))
            let nextX = round(max(vis.minX + 8, min(vis.maxX - fullW - 8, barFrame.minX)))
            let nextY = round(max(vis.minY + 8, min(vis.maxY - fullH, barFrame.maxY - fullH)))
            let fullRect = NSRect(x: nextX, y: nextY, width: fullW, height: fullH)

            bw.minSize = NSSize(width: 440, height: 420)
            bw.maxSize = NSSize(width: 10000, height: 10000)
            broadcastDetachedState()
            NSAnimationContext.runAnimationGroup({ ctx in
                ctx.duration = 0.16
                ctx.timingFunction = CAMediaTimingFunction(name: .easeOut)
                bw.animator().setFrame(fullRect, display: true)
            }, completionHandler: { [weak self] in
                DispatchQueue.main.async {
                    guard let self = self, self.browserDetached, !self.browserDetachedShaded else { return }
                    self.detachedBrowserWindow?.saveFrame(usingName: self.detachedBrowserFrameKey)
                    self.detachedBrowserWebView?.evaluateJavaScript(
                        "window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect(null, { force: true });",
                        completionHandler: nil
                    )
                }
            })
            for delay in [0.06, 0.22] {
                DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                    guard let self = self, self.browserDetached, !self.browserDetachedShaded else { return }
                    self.detachedBrowserWebView?.evaluateJavaScript(
                        "window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect(null, { force: true });",
                        completionHandler: nil
                    )
                }
            }
        }
    }

    private func teardownDetachedWebView(_ wv: inout WKWebView?, window win: inout NSWindow?, autosaveKey: String) {
        if let web = wv {
            web.stopLoading()
            let ucc = web.configuration.userContentController
            ucc.removeAllUserScripts()
            ucc.removeAllContentRuleLists()
            ucc.removeScriptMessageHandler(forName: "mindboardVoice")
            ucc.removeScriptMessageHandler(forName: "mindboardBrowser")
            ucc.removeScriptMessageHandler(forName: "mindboardWindow")
            web.navigationDelegate = nil
            web.uiDelegate = nil
            web.loadHTMLString("", baseURL: nil)
            web.removeFromSuperview()
        }
        wv = nil
        if let w = win {
            if !autosaveKey.isEmpty && !(w === detachedBrowserWindow && browserDetachedShaded) {
                w.saveFrame(usingName: autosaveKey)
            }
            w.isReleasedWhenClosed = false
            w.delegate = nil
            w.orderOut(nil)
            w.close()
        }
        win = nil
    }

    private func redockBrowser(reopenInMain: Bool = true) {
        stopDockedBrowserDragMonitor()
        if liveDragWindow === detachedBrowserWindow {
            stopLiveWindowDrag(finalize: false)
        }
        let wasShaded = browserDetachedShaded
        browserDetached = false
        if let mainCV = window?.contentView, let rb = realBrowser {
            if rb.containerView.superview !== mainCV {
                rb.containerView.removeFromSuperview()
                mainCV.addSubview(rb.containerView, positioned: .above, relativeTo: webView)
            }
        }
        teardownDetachedWebView(&detachedBrowserWebView, window: &detachedBrowserWindow, autosaveKey: wasShaded ? "" : detachedBrowserFrameKey)
        browserDetachedShaded = false
        detachedBrowserPreShadeFrame = nil
        broadcastDetachedState()
        if reopenInMain {
            showWindow(focus: true)
            webView?.evaluateJavaScript(
                "window.mindboardRedockFromNative && window.mindboardRedockFromNative('browser');",
                completionHandler: nil
            )
            for delay in [0.05, 0.22] {
                DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                    guard let self = self, !self.browserDetached else { return }
                    self.webView?.evaluateJavaScript(
                        "window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect(null, { force: true });",
                        completionHandler: nil
                    )
                }
            }
        } else {
            realBrowser?.containerView.isHidden = true
            realBrowser?.isVisibleOnCanvas = false
            realBrowser?.syncIdleHibernationTimer()
            webView?.evaluateJavaScript(
                "window.mindboardBrowserClosedFromDetached && window.mindboardBrowserClosedFromDetached();",
                completionHandler: nil
            )
        }
        realBrowser?.emitState()
        syncBackgroundActivityAssertion()
    }

    private func detachThreads() {
        let (win, _) = ensureDetachedThreadsWindow()
        threadsDetached = true
        win.level = threadsDetachedPinned ? .floating : .normal
        win.makeKeyAndOrderFront(nil)
        syncBackgroundActivityAssertion()
        NSApp.activate(ignoringOtherApps: true)
        broadcastDetachedState()
    }

    private func redockThreads(reopenInMain: Bool = true) {
        threadsDetached = false
        teardownDetachedWebView(&detachedThreadsWebView, window: &detachedThreadsWindow, autosaveKey: detachedThreadsFrameKey)
        broadcastDetachedState()
        if reopenInMain {
            showWindow(focus: true)
            webView?.evaluateJavaScript(
                "window.mindboardRedockFromNative && window.mindboardRedockFromNative('threads');",
                completionHandler: nil
            )
        }
        syncBackgroundActivityAssertion()
    }

    private func detachCalendar() {
        let (win, _) = ensureDetachedCalendarWindow()
        calendarDetached = true
        win.level = calendarDetachedPinned ? .floating : .normal
        win.makeKeyAndOrderFront(nil)
        syncBackgroundActivityAssertion()
        NSApp.activate(ignoringOtherApps: true)
        broadcastDetachedState()
    }

    private func redockCalendar(reopenInMain: Bool = true) {
        calendarDetached = false
        teardownDetachedWebView(&detachedCalendarWebView, window: &detachedCalendarWindow, autosaveKey: detachedCalendarFrameKey)
        broadcastDetachedState()
        if reopenInMain {
            showWindow(focus: true)
            webView?.evaluateJavaScript(
                "window.mindboardRedockFromNative && window.mindboardRedockFromNative('calendar');",
                completionHandler: nil
            )
        }
        syncBackgroundActivityAssertion()
    }

    private func setDetachedAlwaysOnTop(target: String, pinned: Bool) {
        if target == "browser" {
            browserDetachedPinned = pinned
            UserDefaults.standard.set(pinned, forKey: detachedBrowserPinKey)
            detachedBrowserWindow?.level = pinned ? .floating : .normal
        } else if target == "threads" {
            threadsDetachedPinned = pinned
            UserDefaults.standard.set(pinned, forKey: detachedThreadsPinKey)
            detachedThreadsWindow?.level = pinned ? .floating : .normal
        } else if target == "calendar" {
            calendarDetachedPinned = pinned
            UserDefaults.standard.set(pinned, forKey: detachedCalendarPinKey)
            detachedCalendarWindow?.level = pinned ? .floating : .normal
        }
        broadcastDetachedState()
    }

    private func broadcastDetachedState() {
        let payload: [String: Any] = [
            "browser": browserDetached,
            "browserShaded": browserDetachedShaded,
            "threads": threadsDetached,
            "calendar": calendarDetached,
            "browserPinned": browserDetachedPinned,
            "threadsPinned": threadsDetachedPinned,
            "calendarPinned": calendarDetachedPinned,
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: payload),
              let json = String(data: data, encoding: .utf8) else { return }
        let js = "window.mindboardDetachedStateSync && window.mindboardDetachedStateSync(\(json));"
        DispatchQueue.main.async {
            self.webView?.evaluateJavaScript(js, completionHandler: nil)
            self.detachedBrowserWebView?.evaluateJavaScript(js, completionHandler: nil)
            self.detachedThreadsWebView?.evaluateJavaScript(js, completionHandler: nil)
            self.detachedCalendarWebView?.evaluateJavaScript(js, completionHandler: nil)
        }
    }

    @objc private func toggleDetachBrowserAction() {
        if browserDetached { redockBrowser(reopenInMain: true) } else { detachBrowser() }
    }

    @objc private func toggleDetachThreadsAction() {
        if threadsDetached { redockThreads(reopenInMain: true) } else { detachThreads() }
    }

    @objc private func toggleDetachCalendarAction() {
        if calendarDetached { redockCalendar(reopenInMain: true) } else { detachCalendar() }
    }

    private func showWindow(focus: Bool) {
        if !focus {
            if window.isVisible || window.isMiniaturized {
                return
            }
            window.orderBack(nil)
            syncBackgroundActivityAssertion()
            return
        }
        if !window.isVisible {
            window.makeKeyAndOrderFront(nil)
        } else if window.isOnActiveSpace {
            window.orderFront(nil)
        } else {
            window.makeKeyAndOrderFront(nil)
        }
        syncBackgroundActivityAssertion()
        NSApp.activate(ignoringOtherApps: true)
    }

    private func loadBoard(_ boardId: String?) {
        let url: URL
        if let b = boardId, !b.isEmpty {
            url = buildServerURL(path: "/", queryItems: [URLQueryItem(name: "board", value: b)])
        } else {
            url = baseURL
        }
        webView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
    }

    // MARK: - Menus

    private func setupMainMenu() {
        let mainMenu = NSMenu()
        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu()
        appItem.submenu = appMenu
        appMenu.addItem(withTitle: "About SpareMonitor", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Settings…", action: #selector(openSettingsAction), keyEquivalent: ",")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Toggle Real Browser", action: #selector(toggleRealBrowserAction), keyEquivalent: "b")
        appMenu.addItem(withTitle: "Detach / Re-dock Browser Window", action: #selector(toggleDetachBrowserAction), keyEquivalent: "")
        appMenu.addItem(withTitle: "Detach / Re-dock Threads Window", action: #selector(toggleDetachThreadsAction), keyEquivalent: "")
        appMenu.addItem(withTitle: "Detach / Re-dock Calendar Window", action: #selector(toggleDetachCalendarAction), keyEquivalent: "")
        appMenu.addItem(withTitle: "Focus Browser Address Bar", action: #selector(focusBrowserUrlAction), keyEquivalent: "l")
        appMenu.addItem(withTitle: "New Browser Tab", action: #selector(newBrowserTabAction), keyEquivalent: "t")
        appMenu.addItem(withTitle: "Pin Browser Tab to Board", action: #selector(pinBrowserTabAction), keyEquivalent: "d")
        let resolvedExt = resolvePreferredExternalBrowser()
        let openChromeItem = NSMenuItem(
            title: "Open Active Tab in \(resolvedExt.shortLabel)",
            action: #selector(openActiveTabInChromeAction),
            keyEquivalent: "o"
        )
        openChromeItem.keyEquivalentModifierMask = [.command, .shift]
        appMenu.addItem(openChromeItem)
        self.openExternalBrowserMenuItem = openChromeItem
        appMenu.addItem(withTitle: "Browser Logins & Pop-Out…", action: #selector(openChromeImportAction), keyEquivalent: "")
        appMenu.addItem(withTitle: "Enable Proton Pass / AutoFill…", action: #selector(openAutoFillSettingsAction), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Close Tab / Hide Window", action: #selector(smartCloseOrHideAction), keyEquivalent: "w")
        appMenu.addItem(withTitle: "Reload Canvas", action: #selector(reloadAction), keyEquivalent: "r")
        let fsItem = NSMenuItem(title: "Toggle Full Screen", action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
        fsItem.keyEquivalentModifierMask = [.command, .control]
        appMenu.addItem(fsItem)
        let briefItem = NSMenuItem(title: "Overnight Review (Where You Left Off)", action: #selector(openOvernightBriefAction), keyEquivalent: "b")
        briefItem.keyEquivalentModifierMask = [.command, .shift]
        appMenu.addItem(briefItem)
        let fillItem = NSMenuItem(title: "Fill Big Screen", action: #selector(fillBigScreenAction), keyEquivalent: "m")
        fillItem.keyEquivalentModifierMask = [.command, .shift]
        appMenu.addItem(fillItem)
        appMenu.addItem(withTitle: "Voice Command (⌃⌥Space)", action: #selector(toggleVoiceCommandAction), keyEquivalent: "")
        appMenu.addItem(withTitle: "Setup & Permissions Guide…", action: #selector(openOnboardingAction), keyEquivalent: "")
        appMenu.addItem(withTitle: "Enable Editor Auto-Send…", action: #selector(openAccessibilitySettingsAction), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Hide SpareMonitor", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        let hideOthersItem = NSMenuItem(title: "Hide Others", action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
        hideOthersItem.keyEquivalentModifierMask = [.command, .option]
        appMenu.addItem(hideOthersItem)
        appMenu.addItem(withTitle: "Show All", action: #selector(NSApplication.unhideAllApplications(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit SpareMonitor", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        let editItem = NSMenuItem()
        mainMenu.addItem(editItem)
        let editMenu = NSMenu(title: "Edit")
        editItem.submenu = editMenu
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        let redoItem = NSMenuItem(title: "Redo", action: Selector(("redo:")), keyEquivalent: "z")
        redoItem.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(redoItem)
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Start Dictation…", action: Selector(("startDictation:")), keyEquivalent: "")

        let windowItem = NSMenuItem()
        mainMenu.addItem(windowItem)
        let windowMenu = NSMenu(title: "Window")
        windowItem.submenu = windowMenu
        windowMenu.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windowMenu.addItem(withTitle: "Zoom", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "")
        windowMenu.addItem(.separator())
        windowMenu.addItem(withTitle: "Bring All to Front", action: #selector(NSApplication.arrangeInFront(_:)), keyEquivalent: "")

        NSApp.mainMenu = mainMenu
        NSApp.windowsMenu = windowMenu
    }

    @objc private func openSettingsAction() {
        showWindow(focus: true)
        webView?.evaluateJavaScript(
            """
            (function(){
              if (typeof window.mindboardOpenSettings === 'function') { window.mindboardOpenSettings(); return; }
              var pop = document.getElementById('settings-popover');
              var btn = document.getElementById('btn-settings') || document.getElementById('settings-btn');
              if (pop && !pop.classList.contains('open') && btn) { btn.click(); }
            })();
            """,
            completionHandler: nil
        )
    }

    private func makeStatusBarIcon() -> NSImage? {
        let targetSize = NSSize(width: 21, height: 19)
        let composed = NSImage(size: targetSize)
        var added = 0
        for resourceName in ["StatusBarIconTemplate@3x", "StatusBarIconTemplate@2x", "StatusBarIconTemplate"] {
            guard let path = Bundle.main.path(forResource: resourceName, ofType: "png"),
                  let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
                  let rep = NSBitmapImageRep(data: data) else {
                continue
            }
            rep.size = targetSize
            composed.addRepresentation(rep)
            added += 1
        }
        if added > 0 {
            composed.isTemplate = true
            composed.accessibilityDescription = "SpareMonitor"
            return composed
        }
        if let fallback = Bundle.main.image(forResource: NSImage.Name("StatusBarIconTemplate")) {
            fallback.size = targetSize
            fallback.isTemplate = true
            fallback.accessibilityDescription = "SpareMonitor"
            return fallback
        }
        return nil
    }

    private func setupStatusBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button {
            if let img = makeStatusBarIcon() {
                button.image = img
                button.imagePosition = .imageOnly
            } else {
                button.title = "SM"
            }
            button.toolTip = "SpareMonitor"
        }

        let menu = NSMenu()
        menu.addItem(withTitle: "Show SpareMonitor", action: #selector(showWindowAction), keyEquivalent: "")
        menu.addItem(withTitle: "Toggle Real Browser (⌘B)", action: #selector(toggleRealBrowserAction), keyEquivalent: "")
        menu.addItem(withTitle: "Voice Command (⌃⌥Space)", action: #selector(toggleVoiceCommandAction), keyEquivalent: "")
        menu.addItem(withTitle: "Overnight Review (Where You Left Off)", action: #selector(openOvernightBriefAction), keyEquivalent: "")
        menu.addItem(withTitle: "Fill Big Monitor", action: #selector(fillBigScreenAction), keyEquivalent: "")
        menu.addItem(withTitle: "Toggle Full Screen", action: #selector(toggleFullScreenAction), keyEquivalent: "")
        menu.addItem(withTitle: "Open Live Chat Context", action: #selector(openLiveContextAction), keyEquivalent: "")
        menu.addItem(withTitle: "Reload Canvas", action: #selector(reloadAction), keyEquivalent: "")
        menu.addItem(.separator())

        autoWakeItem = NSMenuItem(
            title: "Auto-open when in AI chat",
            action: #selector(toggleAutoWake),
            keyEquivalent: ""
        )
        autoWakeItem.state = autoWakeEnabled ? .on : .off
        menu.addItem(autoWakeItem)

        loginItem = NSMenuItem(
            title: "Launch at Login",
            action: #selector(toggleLaunchAtLogin),
            keyEquivalent: ""
        )
        loginItem.state = FileManager.default.fileExists(atPath: launchAgentURL.path) ? .on : .off
        menu.addItem(loginItem)

        menu.addItem(.separator())
        menu.addItem(withTitle: "Setup & Permissions Guide…", action: #selector(openOnboardingAction), keyEquivalent: "")
        menu.addItem(withTitle: "Enable Editor Auto-Send…", action: #selector(openAccessibilitySettingsAction), keyEquivalent: "")
        menu.addItem(withTitle: "Open in External Browser", action: #selector(openInBrowserAction), keyEquivalent: "")
        menu.addItem(withTitle: "Quit SpareMonitor", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        statusItem.menu = menu
    }

    @objc private func showWindowAction() {
        showWindow(focus: true)
        verifyWebViewAliveOrReload()
    }

    // MARK: - Blank / White-Screen Self-Healing (Close/Reopen & WebContent Termination)

    private func verifyWebViewAliveOrReload() {
        guard webView != nil else { return }
        let host = webView.url?.host ?? ""
        if webView.url == nil || (host != "127.0.0.1" && host != "localhost") {
            ensureServerThenLoad(board: nil)
            return
        }
        webView.evaluateJavaScript("Boolean(window.__spareMonitorBooted || document.querySelector('.bubble') || document.querySelector('#drawer-empty-state.open'))") { [weak self] val, err in
            guard let self = self else { return }
            let isAlive = (val as? Bool) ?? false
            if err != nil || !isAlive {
                DispatchQueue.main.async {
                    self.ensureServerThenLoad(board: nil)
                }
            }
        }
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        if let url = navigationAction.request.url, let scheme = url.scheme?.lowercased() {
            if scheme == "file" {
                // Never navigate SpareMonitor's canvas WebView away to a dropped local file:/// URL
                decisionHandler(.cancel)
                return
            }
            let webSchemes: Set<String> = ["http", "https", "about", "data", "blob", "javascript"]
            if !webSchemes.contains(scheme) {
                if !blockedExternalURLSchemes.contains(scheme) {
                    confirmAndOpenExternalURL(url, window: webView.window ?? self.window)
                }
                decisionHandler(.cancel)
                return
            }
        }
        if #available(macOS 11.3, *), navigationAction.shouldPerformDownload {
            let scheme = navigationAction.request.url?.scheme?.lowercased() ?? ""
            let downloadableSchemes: Set<String> = ["http", "https", "blob", "data"]
            if downloadableSchemes.contains(scheme) {
                decisionHandler(.download)
                return
            }
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        if #available(macOS 11.3, *) {
            if NativeDownloadManager.isAttachmentDisposition(navigationResponse.response) || !navigationResponse.canShowMIMEType {
                decisionHandler(.download)
                return
            }
        }
        decisionHandler(.allow)
    }

    @available(macOS 11.3, *)
    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        downloadManager.attach(download, sourceURL: navigationAction.request.url)
    }

    @available(macOS 11.3, *)
    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        downloadManager.attach(download, sourceURL: navigationResponse.response.url)
    }

    func webView(
        _ webView: WKWebView,
        runOpenPanelWith parameters: WKOpenPanelParameters,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping ([URL]?) -> Void
    ) {
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        if let win = webView.window ?? self.window {
            panel.beginSheetModal(for: win) { resp in
                completionHandler(resp == .OK ? panel.urls : nil)
            }
        } else {
            completionHandler(panel.runModal() == .OK ? panel.urls : nil)
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        navRetryCount = 0
        if webView === detachedBrowserWebView {
            broadcastDetachedState()
            realBrowser?.emitState()
            downloadManager.pushFullState()
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.08) { [weak self] in
                guard let self = self, self.browserDetached else { return }
                self.detachedBrowserWebView?.evaluateJavaScript(
                    "window.mindboardSyncNativeBrowserRect && window.mindboardSyncNativeBrowserRect(null, { force: true });",
                    completionHandler: nil
                )
            }
        } else if webView === detachedThreadsWebView || webView === detachedCalendarWebView || webView === self.webView {
            if webView === self.webView {
                let isFS = (self.window?.styleMask.contains(.fullScreen) == true)
                webView.evaluateJavaScript(
                    "document.documentElement.classList.toggle('macos-fullscreen', \(isFS)); if (window.dispatchEvent) window.dispatchEvent(new Event('resize'));",
                    completionHandler: nil
                )
            }
            broadcastDetachedState()
        }
    }

    @available(macOS 12.0, *)
    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin, initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType, decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        if origin.host == "127.0.0.1" || origin.host == "localhost" {
            decisionHandler(.grant)
        } else {
            decisionHandler(.prompt)
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let nsErr = error as NSError
        if nsErr.domain == NSURLErrorDomain && nsErr.code == NSURLErrorCancelled { return }
        guard navRetryCount < 6 else { return }
        navRetryCount += 1
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.9) { [weak self] in
            self?.ensureServerThenLoad(board: nil)
        }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        let nsErr = error as NSError
        if nsErr.domain == NSURLErrorDomain && nsErr.code == NSURLErrorCancelled { return }
        guard navRetryCount < 6 else { return }
        navRetryCount += 1
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.9) { [weak self] in
            self?.ensureServerThenLoad(board: nil)
        }
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        // Recover immediately whenever macOS reclaims WebKit's WebContent process while hidden/closed
        navRetryCount = 0
        DispatchQueue.main.async { [weak self] in
            self?.ensureServerThenLoad(board: nil)
        }
    }

    @objc private func smartCloseOrHideAction() {
        if let tw = detachedThreadsWindow, NSApp.keyWindow === tw {
            redockThreads(reopenInMain: true)
            return
        }
        if let cw = detachedCalendarWindow, NSApp.keyWindow === cw {
            redockCalendar(reopenInMain: true)
            return
        }
        if let bw = detachedBrowserWindow, NSApp.keyWindow === bw {
            if realBrowser != nil && realBrowser.tabs.count > 1 {
                realBrowser.closeTab(id: realBrowser.activeTabId)
                return
            }
            redockBrowser(reopenInMain: false)
            return
        }
        // When Real Browser is open with multiple tabs, ⌘W closes the active browser tab (standard Safari/Chrome feel!)
        if !browserDetached && realBrowser != nil && realBrowser.isVisibleOnCanvas {
            if realBrowser.tabs.count > 1 {
                realBrowser.closeTab(id: realBrowser.activeTabId)
                return
            } else {
                sendBrowserShortcutToCanvas("close")
                return
            }
        }
        lastManualHide = Date()
        window.orderOut(nil)
        syncBackgroundActivityAssertion()
    }

    @objc private func toggleRealBrowserAction() {
        if browserDetached, let bw = detachedBrowserWindow {
            if browserDetachedShaded {
                setDetachedBrowserShaded(false)
            }
            bw.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            return
        }
        showWindow(focus: true)
        sendBrowserShortcutToCanvas("toggle")
    }

    @objc private func focusBrowserUrlAction() {
        if browserDetached, let bw = detachedBrowserWindow, let bwv = detachedBrowserWebView {
            if browserDetachedShaded {
                setDetachedBrowserShaded(false)
            }
            bw.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            bw.makeFirstResponder(bwv)
            sendBrowserShortcutToCanvas("focus_url")
            return
        }
        showWindow(focus: true)
        window.makeFirstResponder(webView)
        sendBrowserShortcutToCanvas("focus_url")
    }

    @objc private func newBrowserTabAction() {
        if browserDetached, let bw = detachedBrowserWindow, let bwv = detachedBrowserWebView {
            if browserDetachedShaded {
                setDetachedBrowserShaded(false)
            }
            bw.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            bw.makeFirstResponder(bwv)
            sendBrowserShortcutToCanvas("new_tab")
            return
        }
        showWindow(focus: true)
        window.makeFirstResponder(webView)
        sendBrowserShortcutToCanvas("new_tab")
    }

    @objc private func pinBrowserTabAction() {
        if browserDetached, let bw = detachedBrowserWindow {
            if browserDetachedShaded {
                setDetachedBrowserShaded(false)
            }
            bw.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            sendBrowserShortcutToCanvas("pin_tab")
            return
        }
        showWindow(focus: true)
        sendBrowserShortcutToCanvas("pin_tab")
    }

    @objc private func openChromeImportAction() {
        if browserDetached, let bw = detachedBrowserWindow, let bwv = detachedBrowserWebView {
            if browserDetachedShaded {
                setDetachedBrowserShaded(false)
            }
            bw.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            bw.makeFirstResponder(bwv)
            sendBrowserShortcutToCanvas("chrome_import")
            return
        }
        showWindow(focus: true)
        window.makeFirstResponder(webView)
        sendBrowserShortcutToCanvas("chrome_import")
    }

    private struct ExternalBrowserTarget {
        let id: String
        let shortLabel: String
        let fullName: String
        let bundleId: String
        let family: String
        let appURL: URL
        let isDefault: Bool
    }

    private func installedExternalBrowsers() -> [ExternalBrowserTarget] {
        let specs: [(id: String, short: String, full: String, bundleId: String, family: String)] = [
            ("vivaldi", "Vivaldi", "Vivaldi", "com.vivaldi.Vivaldi", "chromium"),
            ("chrome", "Chrome", "Google Chrome", "com.google.Chrome", "chromium"),
            ("safari", "Safari", "Safari", "com.apple.Safari", "safari"),
            ("arc", "Arc", "Arc", "company.thebrowser.Browser", "arc"),
            ("dia", "Dia", "Dia", "company.thebrowser.dia", "chromium"),
            ("brave", "Brave", "Brave", "com.brave.Browser", "chromium"),
            ("firefox", "Firefox", "Firefox", "org.mozilla.firefox", "firefox"),
            ("edge", "Edge", "Microsoft Edge", "com.microsoft.edgemac", "chromium"),
            ("zen", "Zen", "Zen", "app.zen-browser.zen", "firefox"),
            ("orion", "Orion", "Orion", "com.kagi.kagimacOS", "safari"),
            ("opera", "Opera", "Opera", "com.operasoftware.Opera", "chromium"),
            ("chrome-canary", "Canary", "Chrome Canary", "com.google.Chrome.canary", "chromium"),
            ("chromium", "Chromium", "Chromium", "org.chromium.Chromium", "chromium"),
        ]
        var sysDefaultBundle = ""
        if let probe = URL(string: "https://example.com"),
           let defURL = NSWorkspace.shared.urlForApplication(toOpen: probe),
           let bid = Bundle(url: defURL)?.bundleIdentifier,
           bid.lowercased() != launchAgentLabel.lowercased() {
            sysDefaultBundle = bid
        }
        var found: [ExternalBrowserTarget] = []
        for s in specs {
            if let appURL = NSWorkspace.shared.urlForApplication(withBundleIdentifier: s.bundleId) {
                let isDef = !sysDefaultBundle.isEmpty && s.bundleId.lowercased() == sysDefaultBundle.lowercased()
                found.append(ExternalBrowserTarget(
                    id: s.id,
                    shortLabel: s.short,
                    fullName: s.full,
                    bundleId: s.bundleId,
                    family: s.family,
                    appURL: appURL,
                    isDefault: isDef
                ))
            }
        }
        if !sysDefaultBundle.isEmpty,
           !found.contains(where: { $0.isDefault }),
           let defURL = NSWorkspace.shared.urlForApplication(withBundleIdentifier: sysDefaultBundle),
           let bnd = Bundle(url: defURL) {
            let disp = (bnd.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String)
                ?? (bnd.object(forInfoDictionaryKey: "CFBundleName") as? String)
                ?? defURL.deletingPathExtension().lastPathComponent
            let short = disp
                .replacingOccurrences(of: "Google ", with: "")
                .replacingOccurrences(of: "Microsoft ", with: "")
                .replacingOccurrences(of: " Browser", with: "")
                .trimmingCharacters(in: .whitespacesAndNewlines)
            found.insert(ExternalBrowserTarget(
                id: sysDefaultBundle.lowercased(),
                shortLabel: short.isEmpty ? disp : short,
                fullName: disp,
                bundleId: sysDefaultBundle,
                family: "generic",
                appURL: defURL,
                isDefault: true
            ), at: 0)
        }
        found.sort { a, b in
            if a.isDefault != b.isDefault { return a.isDefault }
            return false
        }
        return found
    }

    private func resolvePreferredExternalBrowser(overrideId: String? = nil) -> ExternalBrowserTarget {
        let list = installedExternalBrowsers()
        let rawPref = (overrideId ?? UserDefaults.standard.string(forKey: preferredExternalBrowserKey) ?? "auto")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        if !rawPref.isEmpty && rawPref != "auto",
           let hit = list.first(where: { $0.id.lowercased() == rawPref || $0.bundleId.lowercased() == rawPref }) {
            return hit
        }
        if let def = list.first(where: { $0.isDefault }) ?? list.first {
            return def
        }
        return ExternalBrowserTarget(
            id: "safari",
            shortLabel: "Safari",
            fullName: "Safari",
            bundleId: "com.apple.Safari",
            family: "safari",
            appURL: URL(fileURLWithPath: "/Applications/Safari.app"),
            isDefault: true
        )
    }

    private func computePaneQuartzBounds(domPaneRect: [String: Any]? = nil) -> (left: Int, top: Int, right: Int, bottom: Int)? {
        guard let hostWin = browserHostWindow, let contentView = hostWin.contentView else { return nil }
        let primaryHeight = NSScreen.screens.first?.frame.height ?? NSScreen.main?.frame.height ?? 1080.0

        let appKitScreenRect: NSRect
        if browserDetached {
            appKitScreenRect = (browserDetachedShaded ? detachedBrowserPreShadeFrame : nil) ?? hostWin.frame
        } else if let pr = domPaneRect,
                  let dx = (pr["left"] as? NSNumber)?.doubleValue ?? (pr["x"] as? NSNumber)?.doubleValue,
                  let dy = (pr["top"] as? NSNumber)?.doubleValue ?? (pr["y"] as? NSNumber)?.doubleValue,
                  let dw = (pr["width"] as? NSNumber)?.doubleValue,
                  let dh = (pr["height"] as? NSNumber)?.doubleValue,
                  dw >= 160, dh >= 160 {
            let flippedY = Double(contentView.bounds.height) - (dy + dh)
            let viewRect = NSRect(x: dx, y: flippedY, width: dw, height: dh)
            let winRect = contentView.convert(viewRect, to: nil)
            appKitScreenRect = hostWin.convertToScreen(winRect)
        } else if let rb = realBrowser, !rb.containerView.isHidden, rb.containerView.frame.width >= 160 {
            // Native menu-bar Cmd+Shift+O fallback: expand WebKit viewport upward by toolbar/tab-strip height (~86pt)
            var vf = rb.containerView.frame
            let chromeH = min(92.0, Double(contentView.bounds.height) - Double(vf.maxY))
            vf.size.height += max(0.0, chromeH)
            let winRect = contentView.convert(vf, to: nil)
            appKitScreenRect = hostWin.convertToScreen(winRect)
        } else {
            return nil
        }

        let qLeft = Int(round(appKitScreenRect.minX))
        let qTop = Int(round(primaryHeight - appKitScreenRect.maxY))
        let qWidth = max(360, Int(round(appKitScreenRect.width)))
        let qHeight = max(320, Int(round(appKitScreenRect.height)))
        return (qLeft, qTop, qLeft + qWidth, qTop + qHeight)
    }

    @objc private func openActiveTabInChromeAction() {
        guard let uStr = realBrowser?.activeTab?.webView.url?.absoluteString,
              !uStr.isEmpty, uStr != "about:blank",
              let u = URL(string: uStr) else {
            return
        }
        openURLInExternalBrowser(u, domPaneRect: nil, preferredId: nil)
    }

    @objc private func openAutoFillSettingsAction() {
        let candidates = [
            "x-apple.systempreferences:com.apple.Passwords-Settings.extension",
            "x-apple.systempreferences:com.apple.preferences.passwords",
            "x-apple.systempreferences:com.apple.systempreferences.GeneralSettings",
        ]
        for s in candidates {
            if let u = URL(string: s), NSWorkspace.shared.open(u) {
                return
            }
        }
    }

    private func openURLInExternalBrowser(_ url: URL, domPaneRect: [String: Any]? = nil, preferredId: String? = nil) {
        guard let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https" else { return }
        let target = resolvePreferredExternalBrowser(overrideId: preferredId)
        openExternalBrowserMenuItem?.title = "Open Active Tab in \(target.shortLabel)"
        let bounds = computePaneQuartzBounds(domPaneRect: domPaneRect)
        let urlStr = url.absoluteString

        DispatchQueue.global(qos: .userInitiated).async {
            if let b = bounds {
                var script = ""
                if target.family == "chromium" {
                    script = """
                    on run argv
                      set targetURL to item 1 of argv
                      set bid to item 2 of argv
                      set qL to (item 3 of argv) as integer
                      set qT to (item 4 of argv) as integer
                      set qR to (item 5 of argv) as integer
                      set qB to (item 6 of argv) as integer
                      tell application id bid
                        set w to make new window
                        set bounds of w to {qL, qT, qR, qB}
                        set URL of active tab of w to targetURL
                        set bounds of w to {qL, qT, qR, qB}
                        activate
                      end tell
                    end run
                    """
                } else if target.family == "safari" {
                    script = """
                    on run argv
                      set targetURL to item 1 of argv
                      set bid to item 2 of argv
                      set qL to (item 3 of argv) as integer
                      set qT to (item 4 of argv) as integer
                      set qR to (item 5 of argv) as integer
                      set qB to (item 6 of argv) as integer
                      tell application id bid
                        make new document with properties {URL:targetURL}
                        set bounds of front window to {qL, qT, qR, qB}
                        set bounds of front window to {qL, qT, qR, qB}
                        activate
                      end tell
                    end run
                    """
                } else if target.family == "arc" {
                    script = """
                    on run argv
                      set targetURL to item 1 of argv
                      set bid to item 2 of argv
                      set qL to (item 3 of argv) as integer
                      set qT to (item 4 of argv) as integer
                      set qR to (item 5 of argv) as integer
                      set qB to (item 6 of argv) as integer
                      tell application id bid
                        make new window
                        tell front window to make new tab with properties {URL:targetURL}
                        try
                          set bounds of front window to {qL, qT, qR, qB}
                          set bounds of front window to {qL, qT, qR, qB}
                        end try
                        activate
                      end tell
                    end run
                    """
                }
                if !script.isEmpty {
                    let p = Process()
                    p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
                    p.arguments = ["-e", script, urlStr, target.bundleId, "\(b.left)", "\(b.top)", "\(b.right)", "\(b.bottom)"]
                    p.standardOutput = Pipe()
                    p.standardError = Pipe()
                    if (try? p.run()) != nil {
                        p.waitUntilExit()
                        if p.terminationStatus == 0 {
                            return
                        }
                    }
                }
            }
            DispatchQueue.main.async {
                let cfg = NSWorkspace.OpenConfiguration()
                cfg.activates = true
                NSWorkspace.shared.open([url], withApplicationAt: target.appURL, configuration: cfg, completionHandler: nil)
            }
        }
    }

    private func sendBrowserShortcutToCanvas(_ name: String) {
        let targetWV = browserChromeWebView ?? webView
        targetWV?.evaluateJavaScript(
            "window.mindboardBrowserShortcut && window.mindboardBrowserShortcut('\(name)');",
            completionHandler: nil
        )
    }

    @objc private func openLiveContextAction() {
        showWindow(focus: true)
        loadBoard("live")
    }
    @objc private func openOvernightBriefAction() {
        if threadsDetached, let tw = detachedThreadsWindow {
            tw.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            return
        }
        showWindow(focus: true)
        triggerOvernightBriefInWeb()
    }
    private func triggerOvernightBriefInWeb() {
        if threadsDetached {
            detachedThreadsWebView?.evaluateJavaScript("window.refreshBriefing && window.refreshBriefing({ silent: true });", completionHandler: nil)
            return
        }
        webView.evaluateJavaScript("window.openOvernightBrief && window.openOvernightBrief({ silent: true });", completionHandler: nil)
    }
    @objc private func reloadAction() {
        if let tw = detachedThreadsWindow, NSApp.keyWindow === tw {
            detachedThreadsWebView?.reloadFromOrigin()
            return
        }
        if let cw = detachedCalendarWindow, NSApp.keyWindow === cw {
            detachedCalendarWebView?.reloadFromOrigin()
            return
        }
        if let bw = detachedBrowserWindow, NSApp.keyWindow === bw, realBrowser != nil {
            realBrowser.reload()
            return
        }
        if realBrowser != nil && realBrowser.isVisibleOnCanvas,
           let firstResp = browserHostWindow?.firstResponder as? NSView,
           firstResp.isDescendant(of: realBrowser.containerView) {
            realBrowser.reload()
            return
        }
        webView.reloadFromOrigin()
    }
    @objc private func fillBigScreenAction() {
        showWindow(focus: true)
        if let screen = largestScreen() {
            window.setFrame(screen.visibleFrame, display: true, animate: true)
        }
    }
    @objc private func toggleFullScreenAction() {
        showWindow(focus: true)
        window.toggleFullScreen(nil)
    }
    @objc private func openOnboardingAction() {
        showWindow(focus: true)
        webView?.evaluateJavaScript(
            "window.mindboardOpenOnboarding && window.mindboardOpenOnboarding({ manual: true });",
            completionHandler: nil
        )
    }

    @objc private func openAccessibilitySettingsAction() {
        let promptKey = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
        let opts = [promptKey: true] as CFDictionary
        _ = AXIsProcessTrustedWithOptions(opts)
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility") {
            NSWorkspace.shared.open(url)
        }
    }

    private func currentNativePermissionsPayload() -> [String: Any] {
        let axTrusted = AXIsProcessTrusted()
        let micStatus: String
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: micStatus = "authorized"
        case .denied: micStatus = "denied"
        case .restricted: micStatus = "restricted"
        case .notDetermined: micStatus = "not_determined"
        @unknown default: micStatus = "unknown"
        }
        let speechStatus: String
        switch SFSpeechRecognizer.authorizationStatus() {
        case .authorized: speechStatus = "authorized"
        case .denied: speechStatus = "denied"
        case .restricted: speechStatus = "restricted"
        case .notDetermined: speechStatus = "not_determined"
        @unknown default: speechStatus = "unknown"
        }
        return [
            "accessibility": axTrusted,
            "microphone": micStatus,
            "speech": speechStatus,
            "voice_ready": (micStatus == "authorized" && speechStatus == "authorized"),
        ]
    }

    private func pushNativePermissionsStatus(to targetWebView: WKWebView?) {
        let wv = targetWebView ?? self.webView
        let payload = currentNativePermissionsPayload()
        guard let data = try? JSONSerialization.data(withJSONObject: payload),
              let json = String(data: data, encoding: .utf8) else { return }
        DispatchQueue.main.async {
            wv?.evaluateJavaScript(
                "window.__onNativePermissionsStatus && window.__onNativePermissionsStatus(\(json));",
                completionHandler: nil
            )
        }
    }

    @objc private func openInBrowserAction() { NSWorkspace.shared.open(baseURL) }

    @objc private func toggleAutoWake() {
        autoWakeEnabled.toggle()
        autoWakeItem.state = autoWakeEnabled ? .on : .off
    }

    @objc private func toggleLaunchAtLogin() {
        let fm = FileManager.default
        if fm.fileExists(atPath: launchAgentURL.path) {
            try? fm.removeItem(at: launchAgentURL)
            loginItem.state = .off
        } else {
            let appExec = Bundle.main.executablePath ?? "/Applications/SpareMonitor.app/Contents/MacOS/SpareMonitor"
            let plist: [String: Any] = [
                "Label": launchAgentLabel,
                "ProgramArguments": [appExec],
                "RunAtLoad": true,
                "KeepAlive": false,
            ]
            try? fm.createDirectory(at: launchAgentURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            if let data = try? PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0) {
                try? data.write(to: launchAgentURL)
                loginItem.state = .on
            }
        }
    }

    // MARK: - Local Server Lifecycle

    private func isLoopbackPortFree(_ candidatePort: Int) -> Bool {
        let fd = Darwin.socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { Darwin.close(fd) }
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = UInt16(candidatePort).bigEndian
        addr.sin_addr = in_addr(s_addr: UInt32(INADDR_LOOPBACK).bigEndian)
        let res = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        return res == 0
    }

    private func isSpareMonitorHealthJSON(_ data: Data) -> [String: Any]? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        if let svc = obj["service"] as? String {
            return svc == "sparemonitor" ? obj : nil
        }
        // Backward compatibility with an already-running local SpareMonitor server
        if (obj["ok"] as? Bool) == true,
           let bid = obj["boot_id"] as? String, !bid.isEmpty,
           obj["boards"] is Int {
            return obj
        }
        return nil
    }

    private func serverErrorHTML(reason: String) -> String {
        let safeReason = reason
            .replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
            .replacingOccurrences(of: ">", with: "&gt;")
        return """
        <!doctype html>
        <html>
        <head>
        <meta charset="utf-8">
        <title>SpareMonitor</title>
        <style>
          html, body {
            margin: 0; padding: 0; width: 100%; height: 100%;
            background: #191919; color: #ebebeb;
            font-family: 'Inter', -apple-system, BlinkMacSystemFont, "SF Pro Text", sans-serif;
            -webkit-font-smoothing: antialiased;
            display: flex; align-items: center; justify-content: center;
          }
          .card {
            max-width: 440px; padding: 32px; border-radius: 14px;
            background: #202020; border: 1px solid rgba(255, 255, 255, 0.09);
            text-align: center;
          }
          h2 {
            margin: 0 0 10px 0; font-size: 17px; font-weight: 600;
            letter-spacing: -0.015em; color: #ebebeb;
          }
          p {
            margin: 0 0 20px 0; font-size: 13px; line-height: 1.55;
            color: rgba(235, 235, 235, 0.72); word-break: break-word;
          }
          code {
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            font-size: 12px; padding: 2px 6px; border-radius: 5px;
            background: #262626; color: #ebebeb;
          }
          button {
            appearance: none; border: 1px solid rgba(255, 255, 255, 0.14);
            background: #ebebeb; color: #141518;
            font-family: inherit; font-size: 13px; font-weight: 600;
            padding: 9px 20px; border-radius: 8px; cursor: pointer;
          }
          button:hover { background: #ffffff; }
        </style>
        </head>
        <body>
          <div class="card">
            <h2>Could not start SpareMonitor server</h2>
            <p>\(safeReason)</p>
            <button id="retry-btn" type="button">Retry</button>
          </div>
          <script>
            document.getElementById('retry-btn').addEventListener('click', function() {
              try {
                if (window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.mindboardWindow) {
                  window.webkit.messageHandlers.mindboardWindow.postMessage({ action: 'retryServer' });
                  return;
                }
              } catch (_) {}
              window.location.href = 'http://127.0.0.1:\(port)/';
            });
          </script>
        </body>
        </html>
        """
    }

    private func connectNativeBrowserStream() {
        let eventsURL = buildServerURL(path: "/api/events", queryItems: [URLQueryItem(name: "events", value: "browser_cmd")])
        browserSSEClient.connect(to: eventsURL) { [weak self] in
            self?.readServerToken()
        }
    }

    private func ensureServerThenLoad(board: String?) {
        checkHealth(port: port) { [weak self] healthy in
            guard let self = self else { return }
            if healthy {
                DispatchQueue.main.async {
                    self.consecutiveHealthFailures = 0
                    self.realBrowser?.serverPort = self.port
                    self.connectNativeBrowserStream()
                    self.loadBoard(board)
                }
                return
            }
            self.resolvePortAndBootServer(board: board)
        }
    }

    private func resolvePortAndBootServer(board: String?) {
        let candidates = Array(8844...8854)
        func probeNext(_ idx: Int, firstFree: Int?) {
            if idx >= candidates.count {
                let chosen = firstFree ?? self.port
                DispatchQueue.main.async {
                    self.port = chosen
                    self.realBrowser?.serverPort = chosen
                    let started = self.startLocalServer()
                    if !started {
                        self.webView.loadHTMLString(
                            self.serverErrorHTML(reason: "No compatible Python 3 runtime was found. Checked app bundle and system paths for runtime at <code>\(self.repoRoot)</code>."),
                            baseURL: self.baseURL
                        )
                        return
                    }
                    self.waitForServer(attempts: 25) { ready in
                        DispatchQueue.main.async {
                            if ready {
                                self.consecutiveHealthFailures = 0
                                self.connectNativeBrowserStream()
                                self.loadBoard(board)
                            } else {
                                self.webView.loadHTMLString(
                                    self.serverErrorHTML(reason: "Local server on port <code>\(self.port)</code> did not become ready. Runtime root: <code>\(self.repoRoot)</code>."),
                                    baseURL: self.baseURL
                                )
                            }
                        }
                    }
                }
                return
            }
            let p = candidates[idx]
            checkHealth(port: p) { [weak self] isSM in
                guard let self = self else { return }
                if isSM {
                    DispatchQueue.main.async {
                        self.port = p
                        self.realBrowser?.serverPort = p
                        self.consecutiveHealthFailures = 0
                        self.connectNativeBrowserStream()
                        self.loadBoard(board)
                    }
                    return
                }
                var nextFree = firstFree
                if nextFree == nil && self.isLoopbackPortFree(p) {
                    nextFree = p
                }
                probeNext(idx + 1, firstFree: nextFree)
            }
        }
        probeNext(0, firstFree: nil)
    }

    private func hasXcodeCommandLineTools() -> Bool {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/xcode-select")
        proc.arguments = ["-p"]
        proc.standardOutput = Pipe()
        proc.standardError = Pipe()
        do {
            try proc.run()
            proc.waitUntilExit()
            return proc.terminationStatus == 0
        } catch {
            return false
        }
    }

    private func resolvedPythonPath() -> String? {
        let fm = FileManager.default
        let home = fm.homeDirectoryForCurrentUser.path
        let bundleURL = Bundle.main.bundleURL
        var candidates: [String] = [
            bundleURL.appendingPathComponent("Contents/Frameworks/Python.framework/Versions/Current/bin/python3").path,
            bundleURL.appendingPathComponent("Contents/Resources/python/bin/python3").path,
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
            "\(home)/.local/bin/python3",
            "\(home)/.pyenv/shims/python3",
            "\(home)/anaconda3/bin/python3",
            "\(home)/miniconda3/bin/python3",
        ]
        // Check uv-managed Python installs if present
        let uvPyDir = URL(fileURLWithPath: "\(home)/.local/share/uv/python", isDirectory: true)
        if let uvEntries = try? fm.contentsOfDirectory(at: uvPyDir, includingPropertiesForKeys: nil, options: [.skipsHiddenFiles]) {
            for entry in uvEntries.sorted(by: { $0.lastPathComponent > $1.lastPathComponent }) {
                candidates.append(entry.appendingPathComponent("bin/python3").path)
            }
        }
        for path in candidates where fm.isExecutableFile(atPath: path) {
            return path
        }
        // Only touch /usr/bin/python3 after verifying CLT are installed so macOS never pops an install dialog
        if hasXcodeCommandLineTools() && fm.isExecutableFile(atPath: "/usr/bin/python3") {
            return "/usr/bin/python3"
        }
        return nil
    }

    private func prepareSecureServerLogHandle() -> FileHandle? {
        let fm = FileManager.default
        let logsDir = fm.homeDirectoryForCurrentUser
            .appendingPathComponent(".mindboard/logs", isDirectory: true)
        try? fm.createDirectory(at: logsDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        try? fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: logsDir.path)

        let logURL = logsDir.appendingPathComponent("server.log")
        let rotatedURL = logsDir.appendingPathComponent("server.log.1")
        let maxLogBytes: UInt64 = 5 * 1024 * 1024
        if let attrs = try? fm.attributesOfItem(atPath: logURL.path),
           let size = attrs[.size] as? UInt64,
           size >= maxLogBytes {
            try? fm.removeItem(at: rotatedURL)
            try? fm.moveItem(at: logURL, to: rotatedURL)
        }
        if !fm.fileExists(atPath: logURL.path) {
            fm.createFile(atPath: logURL.path, contents: nil, attributes: [.posixPermissions: 0o600])
        } else {
            try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: logURL.path)
        }
        guard let handle = try? FileHandle(forWritingTo: logURL) else { return nil }
        _ = handle.seekToEndOfFile()
        return handle
    }

    @discardableResult
    private func startLocalServer() -> Bool {
        if let proc = serverProcess, proc.isRunning { return true }
        guard let pyPath = resolvedPythonPath() else { return false }
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let bundledPyBin = Bundle.main.bundleURL.appendingPathComponent("Contents/Resources/python/bin").path
        let isBundledPy = pyPath.hasPrefix(Bundle.main.bundleURL.path + "/")
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pyPath)
        // Always pass -B (PYTHONDONTWRITEBYTECODE) so Python NEVER writes __pycache__/*.pyc inside
        // Contents/Resources/runtime (which would break Apple's notarized code signature seal!),
        // and pass -s on bundled Python so ~/.local user site-packages cannot trigger Library Validation crashes.
        var pyArgs = ["-B"]
        if isBundledPy {
            pyArgs.append("-s")
        }
        pyArgs.append(contentsOf: ["-m", "mindboard", "serve", "--host", "127.0.0.1", "--port", "\(port)"])
        proc.arguments = pyArgs
        proc.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
        var env = ProcessInfo.processInfo.environment
        let extraPath = "\(bundledPyBin):\(home)/.local/bin:/opt/homebrew/bin:/usr/local/bin:\(home)/anaconda3/bin:/usr/bin:/bin"
        env["PATH"] = extraPath + ":" + (env["PATH"] ?? "")
        env["PYTHONPATH"] = repoRoot
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPYCACHEPREFIX"] = "\(home)/.cache/mindboard/pycache"
        if isBundledPy {
            env["PYTHONNOUSERSITE"] = "1"
        }
        env["NO_PROXY"] = "127.0.0.1,localhost"
        proc.environment = env

        let logHandle = prepareSecureServerLogHandle()
        if let handle = logHandle {
            proc.standardOutput = handle
            proc.standardError = handle
        }
        proc.terminationHandler = { [weak self] _ in
            DispatchQueue.main.async {
                guard let self = self, !self.isTerminating else { return }
                self.serverProcess = nil
                guard Date().timeIntervalSince(self.lastServerRespawnAt) >= 2.0 else { return }
                self.lastServerRespawnAt = Date()
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) { [weak self] in
                    guard let self = self, !self.isTerminating else { return }
                    self.ensureServerThenLoad(board: nil)
                }
            }
        }
        do {
            try proc.run()
            try? logHandle?.close()
            serverProcess = proc
            return true
        } catch {
            try? logHandle?.close()
            return false
        }
    }

    private func checkHealth(port checkPort: Int? = nil, completion: @escaping (Bool) -> Void) {
        var comps = URLComponents()
        comps.scheme = "http"
        comps.host = "127.0.0.1"
        comps.port = checkPort ?? port
        comps.path = "/api/health"
        guard let url = comps.url else {
            completion(false)
            return
        }
        directSession.dataTask(with: url) { [weak self] data, resp, _ in
            guard let self = self,
                  (resp as? HTTPURLResponse)?.statusCode == 200,
                  let data = data,
                  self.isSpareMonitorHealthJSON(data) != nil else {
                completion(false)
                return
            }
            completion(true)
        }.resume()
    }

    private func waitForServer(attempts: Int, completion: @escaping (Bool) -> Void) {
        if attempts <= 0 {
            completion(false)
            return
        }
        checkHealth { [weak self] healthy in
            if healthy {
                completion(true)
            } else {
                DispatchQueue.global().asyncAfter(deadline: .now() + 0.2) {
                    self?.waitForServer(attempts: attempts - 1, completion: completion)
                }
            }
        }
    }

    // MARK: - Instant AI IDE Auto-Launch & Sleep-Wake Overnight Review

    private func setupWorkspaceWatchers() {
        let nc = NSWorkspace.shared.notificationCenter
        nc.addObserver(
            self,
            selector: #selector(handleIdeLaunch(_:)),
            name: NSWorkspace.didLaunchApplicationNotification,
            object: nil
        )
        nc.addObserver(
            self,
            selector: #selector(handleIdeActivate(_:)),
            name: NSWorkspace.didActivateApplicationNotification,
            object: nil
        )
        nc.addObserver(
            self,
            selector: #selector(handleWillSleep(_:)),
            name: NSWorkspace.willSleepNotification,
            object: nil
        )
        nc.addObserver(
            self,
            selector: #selector(handleDidWake(_:)),
            name: NSWorkspace.didWakeNotification,
            object: nil
        )
    }

    private func isAiIde(_ app: NSRunningApplication?) -> Bool {
        guard let name = app?.localizedName else { return false }
        return aiIdeNames.contains(name)
    }

    @objc private func handleIdeLaunch(_ note: Notification) {
        guard autoWakeEnabled else { return }
        let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
        guard isAiIde(app) else { return }
        DispatchQueue.main.async {
            self.ensureServerThenLoad(board: nil)
            if !self.window.isVisible && !self.window.isMiniaturized {
                self.showWindow(focus: false)
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) {
                self.triggerOvernightBriefInWeb()
            }
            self.lastIdeInteraction = Date()
        }
    }

    @objc private func handleIdeActivate(_ note: Notification) {
        guard autoWakeEnabled else { return }
        let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
        guard isAiIde(app) else { return }
        let awaySecs = Date().timeIntervalSince(lastIdeInteraction)
        lastIdeInteraction = Date()
        let wokeAfterAway = (awaySecs >= 1200)
        DispatchQueue.main.async {
            if !self.window.isVisible && !self.window.isMiniaturized && Date().timeIntervalSince(self.lastManualHide) >= 180 {
                self.showWindow(focus: false)
            }
            if wokeAfterAway {
                self.triggerOvernightBriefInWeb()
            }
        }
    }

    @objc private func handleWillSleep(_ note: Notification) {
        sleepStartedAt = Date()
    }

    @objc private func handleDidWake(_ note: Notification) {
        let sleptSecs = sleepStartedAt.map { Date().timeIntervalSince($0) } ?? 0
        sleepStartedAt = nil
        guard autoWakeEnabled else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
            self.ensureServerThenLoad(board: nil)
            if sleptSecs >= 600 {
                DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) {
                    self.triggerOvernightBriefInWeb()
                }
            }
        }
    }

    // MARK: - Native On-Device Voice Control (Global ⌃⌥Space) & Real Browser Bridge

    private func setupVoiceAndBrowserShortcuts() {
        voiceEngine.onPartial = { [weak self] partial, mode in
            if mode == .dictation {
                self?.pushDictationEventToWeb(["type": "partial", "text": partial])
            } else {
                self?.pushVoiceHudToWeb(state: "listening", text: "\"\(partial)\"", actionLabel: "Listening…")
            }
        }
        voiceEngine.onSegmentFinal = { [weak self] segment, mode in
            if mode == .dictation {
                self?.pushDictationEventToWeb(["type": "segment", "text": segment])
            }
        }
        voiceEngine.onAudioLevel = { [weak self] level, mode in
            if mode == .dictation {
                self?.pushDictationEventToWeb(["type": "level", "level": level])
            }
        }
        voiceEngine.onFinal = { [weak self] transcript, mode in
            guard let self = self else { return }
            if mode == .dictation {
                self.pushDictationEventToWeb(["type": "final", "text": transcript])
                return
            }
            if transcript.isEmpty {
                self.pushVoiceHudToWeb(state: "idle", text: "", actionLabel: "")
                return
            }
            self.pushVoiceHudToWeb(state: "routing", text: "\"\(transcript)\"", actionLabel: "Routing…")
            self.postVoiceCommand(transcript)
        }
        voiceEngine.onError = { [weak self] msg, mode in
            if mode == .dictation {
                self?.pushDictationEventToWeb(["type": "error", "error": msg])
            } else {
                self?.pushVoiceHudToWeb(state: "error", text: "Voice", actionLabel: msg)
            }
        }

        let isVoiceCombo: (NSEvent) -> Bool = { ev in
            let mods = ev.modifierFlags.intersection([.control, .option, .command, .shift])
            return ev.keyCode == 49 && mods == [.control, .option]
        }
        globalKeyMonitor = NSEvent.addGlobalMonitorForEvents(matching: .keyDown) { [weak self] ev in
            if isVoiceCombo(ev) {
                DispatchQueue.main.async { self?.toggleVoiceCommandAction() }
            }
        }
        localKeyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] ev in
            if isVoiceCombo(ev) {
                DispatchQueue.main.async { self?.toggleVoiceCommandAction() }
                return nil
            }
            // Route ⌃− / ⌃+ / ⌃0 and ⌘− / ⌘+ / ⌘0 straight to the active pane (Right Pane or Threads)
            // without AppKit system beep whenever the main window or detached Threads window is key
            // and focus is NOT inside the native Real Browser webview.
            if let self = self {
                let targetWV: WKWebView? = {
                    if let mainWin = self.window,
                       mainWin.isKeyWindow,
                       !self.isRealBrowserFirstResponder(in: mainWin) {
                        return self.webView
                    }
                    if let threadsWin = self.detachedThreadsWindow,
                       threadsWin.isKeyWindow {
                        return self.detachedThreadsWebView
                    }
                    return nil
                }()
                if let wv = targetWV {
                    let mods = ev.modifierFlags.intersection([.control, .option, .command])
                    if (mods == [.control] || mods == [.command]) {
                        let zoomDir: Int? = {
                            switch ev.keyCode {
                            case 24, 69: return 1   // '=' / '+' or Numpad '+'
                            case 27, 78: return -1  // '-' or Numpad '-'
                            case 29, 82: return 0   // '0' or Numpad '0'
                            default: return nil
                            }
                        }()
                        if let dir = zoomDir {
                            DispatchQueue.main.async {
                                wv.evaluateJavaScript(
                                    "window.mindboardHandleZoomShortcut && window.mindboardHandleZoomShortcut(\(dir));",
                                    completionHandler: nil
                                )
                            }
                            return nil
                        }
                    }
                }
            }
            return ev
        }
        localMouseDownMonitor = NSEvent.addLocalMonitorForEvents(matching: .leftMouseDown) { [weak self] ev in
            self?.lastLeftMouseDownEvent = ev
            return ev
        }
    }

    private func isRealBrowserFirstResponder(in win: NSWindow) -> Bool {
        guard let rb = realBrowser, !rb.containerView.isHidden, rb.containerView.window === win else {
            return false
        }
        guard let responder = win.firstResponder as? NSView else { return false }
        return responder === rb.containerView || responder.isDescendant(of: rb.containerView)
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame,
              message.frameInfo.securityOrigin.`protocol` == "http",
              (message.frameInfo.securityOrigin.host == "127.0.0.1" || message.frameInfo.securityOrigin.host == "localhost"),
              message.frameInfo.securityOrigin.port == self.port else { return }

        if message.name == "mindboardVoice" {
            guard let body = message.body as? [String: Any],
                  let action = body["action"] as? String else { return }
            let modeStr = (body["mode"] as? String) ?? "command"
            let targetMode: NativeVoiceEngine.Mode = (modeStr == "dictate" || modeStr == "dictation") ? .dictation : .command
            DispatchQueue.main.async {
                if action == "start" {
                    if targetMode == .dictation {
                        self.pushDictationEventToWeb(["type": "state", "state": "listening"])
                        self.voiceEngine.start(mode: .dictation)
                    } else {
                        self.pushVoiceHudToWeb(state: "listening", text: "Listening…", actionLabel: "Speak a command")
                        self.voiceEngine.start(mode: .command)
                    }
                } else if action == "stop" {
                    let wasListening = self.voiceEngine.isListening
                    let wasDict = (self.voiceEngine.mode == .dictation)
                    self.voiceEngine.stopAndCommit()
                    if !wasListening && (wasDict || targetMode == .dictation) {
                        self.pushDictationEventToWeb(["type": "state", "state": "idle"])
                    }
                } else if action == "cancel" {
                    let wasDict = (self.voiceEngine.mode == .dictation)
                    self.voiceEngine.cancel()
                    if wasDict || targetMode == .dictation {
                        self.pushDictationEventToWeb(["type": "state", "state": "idle"])
                    } else {
                        self.pushVoiceHudToWeb(state: "idle", text: "", actionLabel: "")
                    }
                } else {
                    self.toggleVoiceCommandAction()
                }
            }
            return
        }

        if message.name == "mindboardWindow" {
            guard let body = message.body as? [String: Any],
                  let action = body["action"] as? String else { return }
            let senderWV = message.webView
            if Thread.isMainThread {
                self.handleWindowBridgeMessage(action: action, body: body, senderWebView: senderWV)
            } else {
                DispatchQueue.main.async {
                    self.handleWindowBridgeMessage(action: action, body: body, senderWebView: senderWV)
                }
            }
            return
        }

        if message.name == "mindboardBrowser" {
            guard let body = message.body as? [String: Any],
                  let action = body["action"] as? String else { return }
            let senderWV = message.webView
            if Thread.isMainThread {
                self.handleBrowserBridgeMessage(action: action, body: body, senderWebView: senderWV)
            } else {
                DispatchQueue.main.async {
                    self.handleBrowserBridgeMessage(action: action, body: body, senderWebView: senderWV)
                }
            }
        }
    }

    private func handleWindowBridgeMessage(action: String, body: [String: Any], senderWebView: WKWebView?) {
        let target = (body["target"] as? String) ?? ""
        switch action {
        case "detach":
            let atMouse = (body["atMouse"] as? Bool) ?? false
            if target == "browser" { detachBrowser(atMouseLocation: atMouse) }
            else if target == "threads" { detachThreads() }
            else if target == "calendar" { detachCalendar() }
        case "redock":
            let reopen = (body["reopen"] as? Bool) ?? true
            if target == "browser" { redockBrowser(reopenInMain: reopen) }
            else if target == "threads" { redockThreads(reopenInMain: reopen) }
            else if target == "calendar" { redockCalendar(reopenInMain: reopen) }
        case "focusDetached":
            if target == "browser", let bw = detachedBrowserWindow, browserDetached {
                if browserDetachedShaded {
                    setDetachedBrowserShaded(false)
                }
                bw.makeKeyAndOrderFront(nil)
                NSApp.activate(ignoringOtherApps: true)
            } else if target == "threads", let tw = detachedThreadsWindow, threadsDetached {
                tw.makeKeyAndOrderFront(nil)
                NSApp.activate(ignoringOtherApps: true)
            } else if target == "calendar", let cw = detachedCalendarWindow, calendarDetached {
                cw.makeKeyAndOrderFront(nil)
                NSApp.activate(ignoringOtherApps: true)
            }
        case "setDetachedBrowserShaded":
            let shaded = (body["shaded"] as? Bool) ?? !browserDetachedShaded
            setDetachedBrowserShaded(shaded)
        case "setAlwaysOnTop":
            let pinned = (body["pinned"] as? Bool) ?? false
            setDetachedAlwaysOnTop(target: target, pinned: pinned)
        case "focusMain":
            showWindow(focus: true)
        case "focusThread":
            if let data = try? JSONSerialization.data(withJSONObject: body),
               let json = String(data: data, encoding: .utf8) {
                webView?.evaluateJavaScript(
                    "window.mindboardFocusFromDetachedThread && window.mindboardFocusFromDetachedThread(\(json));",
                    completionHandler: nil
                )
            }
        case "beginDockedBrowserDrag":
            let w = CGFloat((body["width"] as? NSNumber)?.doubleValue ?? 980)
            let h = CGFloat((body["height"] as? NSNumber)?.doubleValue ?? 740)
            beginDockedBrowserDragMonitor(width: w, height: h)
        case "endDockedBrowserDrag":
            stopDockedBrowserDragMonitor()
        case "startWindowDrag":
            if let win = senderWebView?.window, (NSEvent.pressedMouseButtons & 1) != 0 {
                let mouse = NSEvent.mouseLocation
                let grabOffset = NSPoint(
                    x: mouse.x - win.frame.minX,
                    y: mouse.y - win.frame.minY
                )
                startLiveWindowDrag(for: win, grabOffset: grabOffset)
            }
        case "toggleZoom":
            senderWebView?.window?.performZoom(nil)
        case "syncDetachState":
            broadcastDetachedState()
        case "setTheme":
            let isDark = ((body["theme"] as? String) ?? "dark").lowercased() != "light"
            applyNativeThemeToAllWindows(isDark: isDark)
        case "pickFolder":
            let panel = NSOpenPanel()
            panel.canChooseDirectories = true
            panel.canChooseFiles = false
            panel.allowsMultipleSelection = false
            panel.canCreateDirectories = false
            panel.prompt = "Select Folder"
            let hostWin = senderWebView?.window ?? self.window
            let deliver: (String?) -> Void = { [weak self] picked in
                guard let self = self else { return }
                let jsArg: String
                if let p = picked,
                   let data = try? JSONSerialization.data(withJSONObject: [p]),
                   let arr = String(data: data, encoding: .utf8) {
                    jsArg = "(\(arr))[0]"
                } else {
                    jsArg = "null"
                }
                DispatchQueue.main.async {
                    self.webView?.evaluateJavaScript(
                        "window.__onNativeFolderPicked && window.__onNativeFolderPicked(\(jsArg));",
                        completionHandler: nil
                    )
                }
            }
            if let win = hostWin {
                panel.beginSheetModal(for: win) { resp in
                    deliver(resp == .OK ? panel.url?.path : nil)
                }
            } else {
                deliver(panel.runModal() == .OK ? panel.url?.path : nil)
            }
        case "focusApp":
            let rawName = ((body["appName"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let allowedApps: Set<String> = [
                "antigravity", "cursor", "devin", "devin desktop", "windsurf", "visual studio code", "code",
                "claude", "terminal", "iterm2", "iterm", "warp", "ghostty", "zed", "xcode"
            ]
            if !rawName.isEmpty && allowedApps.contains(rawName.lowercased()) {
                DispatchQueue.main.async {
                    if let target = NSWorkspace.shared.runningApplications.first(where: {
                        let ln = ($0.localizedName ?? "").lowercased()
                        let bn = ($0.bundleURL?.deletingPathExtension().lastPathComponent ?? "").lowercased()
                        return ln == rawName.lowercased() || bn == rawName.lowercased()
                    }) {
                        target.unhide()
                        if #available(macOS 14.0, *) {
                            NSApp.yieldActivation(to: target)
                            target.activate()
                        } else {
                            target.activate(options: [.activateAllWindows, .activateIgnoringOtherApps])
                        }
                    } else {
                        let p = Process()
                        p.executableURL = URL(fileURLWithPath: "/usr/bin/open")
                        p.arguments = ["-a", rawName]
                        try? p.run()
                    }
                }
            }
        case "getPermissionsStatus":
            pushNativePermissionsStatus(to: senderWebView)
        case "requestAccessibility":
            openAccessibilitySettingsAction()
            pushNativePermissionsStatus(to: senderWebView)
        case "requestVoicePermissions":
            SFSpeechRecognizer.requestAuthorization { [weak self] _ in
                AVCaptureDevice.requestAccess(for: .audio) { [weak self] _ in
                    DispatchQueue.main.async {
                        self?.pushNativePermissionsStatus(to: senderWebView)
                    }
                }
            }
        case "retryServer":
            ensureServerThenLoad(board: nil)
        default:
            break
        }
    }

    private func handleBrowserBridgeMessage(action: String, body: [String: Any], senderWebView: WKWebView?) {
        guard let rb = realBrowser, let hostWin = browserHostWindow, let contentView = hostWin.contentView else { return }
        switch action {
        case "setLiveResize":
            if let s = senderWebView, let activeChrome = browserChromeWebView, s !== activeChrome { return }
            let active = (body["active"] as? Bool) ?? false
            let darkHint = body["dark"] as? Bool
            rb.setLiveResize(active, darkHint: darkHint)
        case "setFrame":
            if let s = senderWebView, let activeChrome = browserChromeWebView, s !== activeChrome { return }
            let x = (body["x"] as? NSNumber)?.doubleValue ?? 0
            let y = (body["y"] as? NSNumber)?.doubleValue ?? 0
            let w = (body["width"] as? NSNumber)?.doubleValue ?? 0
            let h = (body["height"] as? NSNumber)?.doubleValue ?? 0
            let vis = (body["visible"] as? Bool) ?? false
            let liveResize = (body["liveResize"] as? Bool) ?? false
            let darkHint = body["dark"] as? Bool
            if let dark = darkHint {
                rb.prefersDarkNewTab = dark
                if browserDetached {
                    applyAppearance(dark, to: detachedBrowserWindow)
                }
            }
            rb.updateViewportFrame(
                domX: x,
                domY: y,
                domW: w,
                domH: h,
                visible: vis,
                parentBounds: contentView.bounds,
                liveResize: liveResize,
                darkHint: darkHint
            )
        case "setOverlayCutouts":
            if let s = senderWebView, let activeChrome = browserChromeWebView, s !== activeChrome { return }
            let rects = (body["rects"] as? [[String: Any]]) ?? []
            rb.updateOverlayCutouts(rects, parentBounds: contentView.bounds)
        case "copilotCursor":
            rb.showCopilotCursor(body)
        case "navigate":
            if let u = body["url"] as? String {
                rb.navigate(url: u, tabId: body["tabId"] as? String)
                if (body["focusPage"] as? Bool) == true, let targetWV = rb.activeTab?.webView {
                    hostWin.makeFirstResponder(targetWV)
                }
            }
        case "newTab":
            let rawUrl = (body["url"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let focusAddr = (body["focusAddressBar"] as? Bool) ?? rawUrl.isEmpty
            let reqProfileId = (body["profileId"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            if let dark = body["dark"] as? Bool {
                rb.prefersDarkNewTab = dark
            }
            rb.createTab(
                initialURL: rawUrl.isEmpty ? nil : rawUrl,
                makeActive: true,
                profileId: (reqProfileId?.isEmpty == false) ? reqProfileId : nil,
                focusWebView: !focusAddr
            )
            if focusAddr {
                focusOmniboxFromNative(clear: rawUrl.isEmpty)
            }
        case "listBrowserProfiles":
            pushJSResult("mindboardBrowserProfilesResult", payload: [
                "ok": true,
                "profiles": rb.profileStore.listPayloads(),
                "active_profile_id": rb.activeProfileId,
                "supports_isolated_profiles": BrowserProfileStore.supportsIsolatedProfiles,
            ])
        case "createBrowserProfile":
            let name = (body["name"] as? String) ?? ""
            let color = body["color"] as? String
            let created = rb.profileStore.createProfile(name: name, color: color)
            if (body["openTab"] as? Bool) == true {
                let rawUrl = (body["url"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                rb.createTab(
                    initialURL: rawUrl.isEmpty ? nil : rawUrl,
                    makeActive: true,
                    profileId: created.id,
                    focusWebView: !rawUrl.isEmpty
                )
            } else {
                rb.emitState(immediate: true)
            }
            pushJSResult("mindboardBrowserProfilesResult", payload: [
                "ok": true,
                "created_id": created.id,
                "profiles": rb.profileStore.listPayloads(),
                "active_profile_id": rb.activeProfileId,
                "supports_isolated_profiles": BrowserProfileStore.supportsIsolatedProfiles,
            ])
        case "renameBrowserProfile":
            let pid = (body["profileId"] as? String) ?? ""
            let name = body["name"] as? String
            let color = body["color"] as? String
            _ = rb.profileStore.renameProfile(id: pid, name: name, color: color)
            rb.emitState(immediate: true)
            pushJSResult("mindboardBrowserProfilesResult", payload: [
                "ok": true,
                "profiles": rb.profileStore.listPayloads(),
                "active_profile_id": rb.activeProfileId,
                "supports_isolated_profiles": BrowserProfileStore.supportsIsolatedProfiles,
            ])
        case "deleteBrowserProfile":
            let pid = (body["profileId"] as? String) ?? ""
            rb.closeTabsForProfile(profileId: pid)
            rb.profileStore.deleteProfile(id: pid) { [weak self] _ in
                guard let self = self else { return }
                rb.emitState(immediate: true)
                self.pushJSResult("mindboardBrowserProfilesResult", payload: [
                    "ok": true,
                    "deleted_id": pid,
                    "profiles": rb.profileStore.listPayloads(),
                    "active_profile_id": rb.activeProfileId,
                    "supports_isolated_profiles": BrowserProfileStore.supportsIsolatedProfiles,
                ])
            }
        case "reopenTabInProfile":
            let tid = (body["tabId"] as? String) ?? ""
            let pid = (body["profileId"] as? String) ?? "default"
            rb.reopenTabInProfile(tabId: tid, profileId: pid)
        case "focusOmnibox":
            let clear = (body["clear"] as? Bool) ?? false
            focusOmniboxFromNative(clear: clear)
        case "focusPage":
            if let targetWV = rb.activeTab?.webView {
                hostWin.makeFirstResponder(targetWV)
            }
        case "listChromeProfiles":
            let requestedContainerId = ((body["targetProfileId"] as? String) ?? rb.activeProfileId).trimmingCharacters(in: .whitespacesAndNewlines)
            let container = rb.profileStore.profile(forId: requestedContainerId)
            let containerProfiles = rb.profileStore.listPayloads()
            let activeProfId = rb.activeProfileId
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                let profiles = ChromeSessionImporter.listProfiles()
                DispatchQueue.main.async {
                    guard let self = self else { return }
                    self.pushJSResult("mindboardChromeProfilesResult", payload: [
                        "ok": true,
                        "profiles": profiles,
                        "last_sync": container.lastSync,
                        "target_profile_id": container.id,
                        "container_profiles": containerProfiles,
                        "active_profile_id": activeProfId,
                        "supports_isolated_profiles": BrowserProfileStore.supportsIsolatedProfiles,
                    ])
                }
            }
        case "autoSyncChromeCookies":
            let requestedContainerId = ((body["targetProfileId"] as? String) ?? rb.activeProfileId).trimmingCharacters(in: .whitespacesAndNewlines)
            let container = rb.profileStore.profile(forId: requestedContainerId)
            let lastSync = container.lastSync
            let hasPriorOptIn = !((lastSync["browser_id"] as? String) ?? "").isEmpty || !((lastSync["synced_at"] as? String) ?? "").isEmpty
            guard hasPriorOptIn else {
                // Respect user privacy & EDR trust: never access Chrome Safe Storage Keychain automatically before explicit user opt-in!
                pushJSResult("mindboardChromeImportResult", payload: [
                    "ok": false,
                    "silent": true,
                    "skipped_reason": "opt_in_required",
                    "target_profile_id": container.id,
                ])
                return
            }
            let browserId = (body["browserId"] as? String) ?? "auto"
            let profileDir = (body["profileDir"] as? String) ?? ""
            let domains = body["domains"] as? [String]
            let force = (body["force"] as? Bool) ?? false
            var targetBrowser = (lastSync["browser_id"] as? String) ?? ""
            var targetProfile = (lastSync["profile_dir"] as? String) ?? ""
            if targetBrowser.isEmpty || (browserId != "auto" && !browserId.isEmpty && browserId == targetBrowser && !profileDir.isEmpty) {
                targetBrowser = browserId
                targetProfile = profileDir
            }
            guard !targetBrowser.isEmpty && targetBrowser != "auto" else {
                pushJSResult("mindboardChromeImportResult", payload: [
                    "ok": false,
                    "silent": true,
                    "skipped_reason": "opt_in_required",
                    "target_profile_id": container.id,
                ])
                return
            }
            let latestMtime = ChromeSessionImporter.cookiesMtime(browserId: targetBrowser, profileDir: targetProfile)
            let lastMtime = container.lastCookieMtime
            if !force && lastMtime > 0 && latestMtime > 0 && abs(latestMtime - lastMtime) < 2.0 {
                var cached = lastSync
                cached["ok"] = true
                cached["up_to_date"] = true
                cached["silent"] = true
                cached["target_profile_id"] = container.id
                cached["container_profiles"] = rb.profileStore.listPayloads()
                pushJSResult("mindboardChromeImportResult", payload: cached)
                return
            }
            let targetStore = rb.profileStore.dataStore(forProfileId: container.id)
            ChromeSessionImporter.importCookies(
                browserId: targetBrowser,
                profileDir: targetProfile,
                domains: domains,
                targetStore: targetStore,
                targetProfileId: container.id,
                clearBeforeImport: false
            ) { [weak self] res in
                guard let self = self else { return }
                var out = res
                out["silent"] = true
                out["target_profile_id"] = container.id
                if (res["ok"] as? Bool) == true {
                    let syncMeta: [String: Any] = [
                        "browser_id": res["browser_id"] ?? targetBrowser,
                        "browser": res["browser"] ?? "Google Chrome",
                        "profile_dir": res["profile_dir"] ?? targetProfile,
                        "profile_name": res["profile_name"] ?? targetProfile,
                        "email": res["email"] ?? "",
                        "emails": res["emails"] ?? [],
                        "gmail_slots": res["gmail_slots"] ?? 0,
                        "x_multi_account": res["x_multi_account"] ?? false,
                        "imported": res["imported"] ?? 0,
                        "domains": res["domains"] ?? 0,
                        "cookies_mtime": res["cookies_mtime"] ?? latestMtime,
                        "synced_at": ISO8601DateFormatter().string(from: Date()),
                    ]
                    let mt = (res["cookies_mtime"] as? Double) ?? latestMtime
                    rb.profileStore.recordSync(profileId: container.id, syncMeta: syncMeta, cookiesMtime: mt)
                    out["container_profiles"] = rb.profileStore.listPayloads()
                    rb.emitState(immediate: true)
                }
                self.pushJSResult("mindboardChromeImportResult", payload: out)
            }
        case "importChromeCookies":
            let browserId = (body["browserId"] as? String) ?? "auto"
            let profileDir = (body["profileDir"] as? String) ?? ""
            let domains = body["domains"] as? [String]
            let reloadActive = (body["reloadActive"] as? Bool) ?? true
            let createName = ((body["createContainerName"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let createColor = body["createContainerColor"] as? String
            let openNewTabInContainer = (body["openTab"] as? Bool) ?? !createName.isEmpty
            let container: BrowserProfileContainer
            let isBrandNewContainer: Bool
            if !createName.isEmpty {
                container = rb.profileStore.createProfile(name: createName, color: createColor)
                isBrandNewContainer = true
            } else {
                let reqPid = ((body["targetProfileId"] as? String) ?? rb.activeProfileId).trimmingCharacters(in: .whitespacesAndNewlines)
                container = rb.profileStore.profile(forId: reqPid)
                isBrandNewContainer = false
            }
            let prevBrowser = (container.lastSync["browser_id"] as? String) ?? ""
            let prevProfile = (container.lastSync["profile_dir"] as? String) ?? ""
            let switchingSource = !prevBrowser.isEmpty && (prevBrowser != browserId || (!profileDir.isEmpty && prevProfile != profileDir))
            let explicitClear = body["clearBeforeImport"] as? Bool
            let shouldClear = explicitClear ?? switchingSource
            let targetStore = rb.profileStore.dataStore(forProfileId: container.id)
            ChromeSessionImporter.importCookies(
                browserId: browserId,
                profileDir: profileDir,
                domains: domains,
                targetStore: targetStore,
                targetProfileId: container.id,
                clearBeforeImport: shouldClear
            ) { [weak self] res in
                guard let self = self else { return }
                var out = res
                out["target_profile_id"] = container.id
                out["target_profile_name"] = container.name
                out["created_container"] = isBrandNewContainer
                if (res["ok"] as? Bool) == true {
                    let mt = (res["cookies_mtime"] as? Double) ?? 0
                    let syncMeta: [String: Any] = [
                        "browser_id": res["browser_id"] ?? browserId,
                        "browser": res["browser"] ?? "Google Chrome",
                        "profile_dir": res["profile_dir"] ?? profileDir,
                        "profile_name": res["profile_name"] ?? profileDir,
                        "email": res["email"] ?? "",
                        "emails": res["emails"] ?? [],
                        "gmail_slots": res["gmail_slots"] ?? 0,
                        "x_multi_account": res["x_multi_account"] ?? false,
                        "imported": res["imported"] ?? 0,
                        "domains": res["domains"] ?? 0,
                        "cookies_mtime": mt,
                        "synced_at": ISO8601DateFormatter().string(from: Date()),
                    ]
                    rb.profileStore.recordSync(profileId: container.id, syncMeta: syncMeta, cookiesMtime: mt)
                    out["container_profiles"] = rb.profileStore.listPayloads()
                    if openNewTabInContainer {
                        rb.createTab(initialURL: nil, makeActive: true, profileId: container.id, focusWebView: false)
                    } else if reloadActive {
                        rb.reloadExternalTabs(profileId: container.id)
                    }
                    rb.emitState(immediate: true)
                }
                self.pushJSResult("mindboardChromeImportResult", payload: out)
            }
        case "clearBrowserSessions":
            let rawPid = ((body["targetProfileId"] as? String) ?? rb.activeProfileId).trimmingCharacters(in: .whitespacesAndNewlines)
            if rawPid == "all" {
                let allProfs = rb.profileStore.allProfiles()
                let group = DispatchGroup()
                for p in allProfs {
                    group.enter()
                    ChromeSessionImporter.clearAllSessions(targetStore: rb.profileStore.dataStore(forProfileId: p.id)) { _ in
                        group.leave()
                    }
                }
                group.notify(queue: .main) { [weak self] in
                    guard let self = self else { return }
                    rb.profileStore.clearSyncMeta(profileId: "all")
                    rb.reloadExternalTabs(profileId: "all")
                    rb.emitState(immediate: true)
                    self.pushJSResult("mindboardChromeClearResult", payload: [
                        "ok": true,
                        "target_profile_id": "all",
                        "container_profiles": rb.profileStore.listPayloads(),
                    ])
                }
            } else {
                let container = rb.profileStore.profile(forId: rawPid)
                ChromeSessionImporter.clearAllSessions(targetStore: rb.profileStore.dataStore(forProfileId: container.id)) { [weak self] res in
                    guard let self = self else { return }
                    rb.profileStore.clearSyncMeta(profileId: container.id)
                    rb.reloadExternalTabs(profileId: container.id)
                    rb.emitState(immediate: true)
                    var out = res
                    out["target_profile_id"] = container.id
                    out["target_profile_name"] = container.name
                    out["container_profiles"] = rb.profileStore.listPayloads()
                    self.pushJSResult("mindboardChromeClearResult", payload: out)
                }
            }
        case "getBrowserPlugins":
            pushJSResult("mindboardBrowserPluginsResult", payload: rb.pluginsStatusPayload())
        case "setAdBlockEnabled":
            let en = (body["enabled"] as? Bool) ?? true
            let rel = (body["reload"] as? Bool) ?? true
            rb.extensions.adblockEnabled = en
            rb.applyExtensionsToAllTabs(reloadActive: rel)
            pushJSResult("mindboardBrowserPluginsResult", payload: rb.pluginsStatusPayload())
        case "togglePauseDomain":
            let dom = ((body["domain"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            let rel = (body["reload"] as? Bool) ?? true
            if !dom.isEmpty {
                var list = rb.extensions.pausedDomains
                if let idx = list.firstIndex(of: dom) {
                    list.remove(at: idx)
                } else {
                    list.append(dom)
                }
                rb.extensions.pausedDomains = list
                rb.extensions.compileRules(reloadActiveAfter: rel) { [weak self] in
                    guard let self = self else { return }
                    self.pushJSResult("mindboardBrowserPluginsResult", payload: rb.pluginsStatusPayload())
                }
            } else {
                pushJSResult("mindboardBrowserPluginsResult", payload: rb.pluginsStatusPayload())
            }
        case "setYouTubeSkipperEnabled":
            let en = (body["enabled"] as? Bool) ?? true
            let rel = (body["reload"] as? Bool) ?? true
            rb.extensions.youtubeSkipperEnabled = en
            rb.applyExtensionsToAllTabs(reloadActive: rel)
            pushJSResult("mindboardBrowserPluginsResult", payload: rb.pluginsStatusPayload())
        case "toggleCustomPlugin":
            let pid = ((body["id"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let en = (body["enabled"] as? Bool) ?? true
            let rel = (body["reload"] as? Bool) ?? true
            if !pid.isEmpty {
                rb.extensions.setPluginEnabled(id: pid, enabled: en)
                rb.applyExtensionsToAllTabs(reloadActive: rel)
            }
            pushJSResult("mindboardBrowserPluginsResult", payload: rb.pluginsStatusPayload())
        case "reloadAdBlockRules":
            rb.extensions.compileRules(reloadActiveAfter: true, forceRecompile: true) { [weak self] in
                guard let self = self else { return }
                self.pushJSResult("mindboardBrowserPluginsResult", payload: rb.pluginsStatusPayload())
            }
        case "openPluginsFolder":
            rb.extensions.openPluginsFolder()
        case "toggleWebExtensionPopup":
            let extId = ((body["id"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if !extId.isEmpty {
                var rectMap: [String: Double]? = nil
                if let r = body["rect"] as? [String: Any],
                   let x = (r["x"] as? NSNumber)?.doubleValue,
                   let y = (r["y"] as? NSNumber)?.doubleValue,
                   let w = (r["width"] as? NSNumber)?.doubleValue,
                   let h = (r["height"] as? NSNumber)?.doubleValue {
                    rectMap = ["x": x, "y": y, "width": w, "height": h]
                }
                rb.toggleWebExtensionPopup(id: extId, domRect: rectMap)
            }
        case "setWebExtensionEnabled":
            let extId = ((body["id"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let en = (body["enabled"] as? Bool) ?? true
            if !extId.isEmpty {
                rb.setWebExtensionEnabled(id: extId, enabled: en)
            }
            pushJSResult("mindboardBrowserPluginsResult", payload: rb.pluginsStatusPayload())
        case "openWebExtensionOptions":
            let extId = ((body["id"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if !extId.isEmpty {
                rb.openWebExtensionOptions(id: extId)
            }
        case "refreshWebExtensions":
            rb.refreshWebExtensions()
            pushJSResult("mindboardBrowserPluginsResult", payload: rb.pluginsStatusPayload())
        case "importWebExtension":
            rb.importWebExtension(hostWindow: hostWin) { [weak self] res in
                guard let self = self else { return }
                var payload = rb.pluginsStatusPayload()
                if let err = res["error"] as? String {
                    payload["webext_import_error"] = err
                } else if let name = res["name"] as? String {
                    payload["webext_import_ok"] = name
                }
                self.pushJSResult("mindboardBrowserPluginsResult", payload: payload)
            }
        case "getDownloads":
            downloadManager.pushFullState()
        case "revealDownload":
            downloadManager.revealDownload(id: body["id"] as? String, path: body["path"] as? String)
        case "openDownload":
            downloadManager.openDownload(id: body["id"] as? String, path: body["path"] as? String)
        case "cancelDownload":
            if let did = body["id"] as? String, !did.isEmpty {
                downloadManager.cancelDownload(id: did)
            }
        case "openDownloadsFolder":
            downloadManager.openDownloadsFolder()
        case "clearDownloads":
            downloadManager.clearFinished()
        case "switchTab":
            if let tid = body["tabId"] as? String {
                let target = rb.tabs.first(where: { $0.id == tid })
                let isBlank = target?.isBlankNewTab ?? false
                rb.activateTab(id: tid, focusWebView: !isBlank)
            }
        case "closeTab":
            rb.closeTab(id: (body["tabId"] as? String) ?? rb.activeTabId)
        case "resetTabs":
            rb.resetAllTabs()
        case "back":
            rb.goBack()
        case "forward":
            rb.goForward()
        case "reload":
            rb.reload()
        case "openExternal":
            if let uStr = body["url"] as? String {
                let low = uStr.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                let targetStr = low.hasPrefix("mailto:") ? uStr : rb.normalizeURL(uStr)
                if let u = URL(string: targetStr),
                   let scheme = u.scheme?.lowercased(),
                   ["http", "https", "mailto"].contains(scheme) {
                    NSWorkspace.shared.open(u)
                }
            }
        case "openInChrome", "openInExternalBrowser":
            let raw = (body["url"] as? String) ?? (rb.activeTab?.webView.url?.absoluteString ?? "")
            let prefId = (body["browserId"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            if let p = prefId, !p.isEmpty, (body["savePreference"] as? Bool) == true {
                UserDefaults.standard.set(p, forKey: preferredExternalBrowserKey)
            }
            let paneRect = body["paneRect"] as? [String: Any]
            if !raw.isEmpty, raw != "about:blank", let u = URL(string: rb.normalizeURL(raw)) {
                openURLInExternalBrowser(u, domPaneRect: paneRect, preferredId: prefId)
            }
        case "setPreferredExternalBrowser":
            let prefId = ((body["browserId"] as? String) ?? "auto").trimmingCharacters(in: .whitespacesAndNewlines)
            UserDefaults.standard.set(prefId.isEmpty ? "auto" : prefId, forKey: preferredExternalBrowserKey)
            let resolved = resolvePreferredExternalBrowser()
            openExternalBrowserMenuItem?.title = "Open Active Tab in \(resolved.shortLabel)"
        case "openAutoFillSettings":
            openAutoFillSettingsAction()
        case "syncState":
            rb.emitState()
        default:
            break
        }
    }

    private func focusOmniboxFromNative(clear: Bool) {
        DispatchQueue.main.async { [weak self] in
            guard let self = self, let win = self.browserHostWindow, let wv = self.browserChromeWebView else { return }
            win.makeFirstResponder(wv)
            let clearFlag = clear ? "true" : "false"
            let focusJS = "window.mindboardFocusWebOmnibox && window.mindboardFocusWebOmnibox({ clear: \(clearFlag), selectAll: true, onlyIfUnfocused: false, preserveTyped: true });"
            let settleJS = "window.mindboardFocusWebOmnibox && window.mindboardFocusWebOmnibox({ clear: false, selectAll: false, onlyIfUnfocused: true });"
            wv.evaluateJavaScript(focusJS, completionHandler: nil)
            for delay in [0.05, 0.14] {
                DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                    guard let self = self, let win = self.browserHostWindow, let wv = self.browserChromeWebView else { return }
                    if clear && self.realBrowser?.activeTab?.isBlankNewTab != true { return }
                    if win.firstResponder !== wv {
                        win.makeFirstResponder(wv)
                    }
                    wv.evaluateJavaScript(settleJS, completionHandler: nil)
                }
            }
        }
    }

    private func pushJSResult(_ fnName: String, payload: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: payload),
              let json = String(data: data, encoding: .utf8) else { return }
        let js = "window.\(fnName) && window.\(fnName)(\(json));"
        DispatchQueue.main.async {
            self.webView?.evaluateJavaScript(js, completionHandler: nil)
            self.detachedBrowserWebView?.evaluateJavaScript(js, completionHandler: nil)
        }
    }

    private func pushNativeBrowserState(_ state: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: state),
              let json = String(data: data, encoding: .utf8) else { return }
        let js = "window.mindboardNativeBrowserSync && window.mindboardNativeBrowserSync(\(json));"
        DispatchQueue.main.async {
            self.webView?.evaluateJavaScript(js, completionHandler: nil)
            self.detachedBrowserWebView?.evaluateJavaScript(js, completionHandler: nil)
        }
        // Only POST /api/browser/sync when structural tab/URL/loading state changes (never on estimatedProgress ticks!)
        let openFlag = (state["open"] as? Bool) ?? false
        let activeId = (state["active_tab_id"] as? String) ?? ""
        let curUrl = (state["url"] as? String) ?? ""
        let curTitle = (state["title"] as? String) ?? ""
        if browserDetached {
            let trimmed = curTitle.trimmingCharacters(in: .whitespacesAndNewlines)
            let winTitle = trimmed.isEmpty ? "SpareMonitor Browser" : "\(trimmed) — SpareMonitor Browser"
            DispatchQueue.main.async {
                if self.detachedBrowserWindow?.title != winTitle {
                    self.detachedBrowserWindow?.title = winTitle
                }
            }
        }
        let isLoading = (state["loading"] as? Bool) ?? false
        let tabCount = (state["tabs"] as? [Any])?.count ?? 0
        let sig = "\(openFlag)|\(activeId)|\(curUrl)|\(curTitle)|\(isLoading)|\(tabCount)"
        guard sig != lastBrowserSyncSig else { return }
        lastBrowserSyncSig = sig

        // Keep Python server's `/api/browser/status` cache warm in the background
        let syncURL = baseURL.appendingPathComponent("api/browser/sync")
        var req = URLRequest(url: syncURL)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        applyServerAuth(to: &req)
        req.httpBody = data
        directSession.dataTask(with: req).resume()
    }

    private func postBrowserCommandResult(cmdId: String, result: [String: Any]) {
        let url = baseURL.appendingPathComponent("api/browser/cmd-result")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        applyServerAuth(to: &req)
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["cmd_id": cmdId, "result": result])
        directSession.dataTask(with: req).resume()
    }

    @objc private func toggleVoiceCommandAction() {
        if voiceEngine.isListening {
            voiceEngine.stopAndCommit()
        } else {
            pushVoiceHudToWeb(state: "listening", text: "Listening…", actionLabel: "Speak a command")
            voiceEngine.start(mode: .command)
        }
    }

    private func pushDictationEventToWeb(_ event: [String: Any]) {
        guard let payload = try? JSONSerialization.data(withJSONObject: event),
              let json = String(data: payload, encoding: .utf8) else { return }
        DispatchQueue.main.async {
            self.webView?.evaluateJavaScript(
                "window.mindboardDictationEvent && window.mindboardDictationEvent(\(json));",
                completionHandler: nil
            )
        }
    }

    private func pushVoiceHudToWeb(state: String, text: String, actionLabel: String) {
        guard let payload = try? JSONSerialization.data(withJSONObject: [state, text, actionLabel]),
              let json = String(data: payload, encoding: .utf8) else { return }
        DispatchQueue.main.async {
            self.webView?.evaluateJavaScript(
                "window.mindboardVoiceUpdate && window.mindboardVoiceUpdate.apply(null, \(json));",
                completionHandler: nil
            )
        }
    }

    private func postVoiceCommand(_ transcript: String) {
        let url = baseURL.appendingPathComponent("api/voice-command")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        applyServerAuth(to: &req)
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["transcript": transcript, "board_id": "universe"])
        directSession.dataTask(with: req) { [weak self] data, _, _ in
            guard let self = self,
                  let data = data,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
            let ok = (obj["ok"] as? Bool) ?? false
            let label = (obj["label"] as? String) ?? ""
            if ok, let rawJson = String(data: data, encoding: .utf8) {
                DispatchQueue.main.async {
                    self.webView?.evaluateJavaScript(
                        "window.mindboardVoiceAction && window.mindboardVoiceAction(\(rawJson));",
                        completionHandler: nil
                    )
                }
            } else {
                self.pushVoiceHudToWeb(state: "error", text: "\"\(transcript)\"", actionLabel: label.isEmpty ? "No match" : label)
            }
        }.resume()
    }

    // MARK: - Ambient Chat Auto-Wake

    private func startActivityPolling() {
        let timer = Timer.scheduledTimer(withTimeInterval: 4.0, repeats: true) { [weak self] _ in
            self?.pollChatActivity()
        }
        timer.tolerance = 1.5
        pollTimer = timer
    }

    private func pollChatActivity() {
        pollTickCount += 1
        let healthURL = baseURL.appendingPathComponent("api/health")
        directSession.dataTask(with: healthURL) { [weak self] data, resp, _ in
            guard let self = self else { return }
            guard (resp as? HTTPURLResponse)?.statusCode == 200,
                  let data = data,
                  let obj = self.isSpareMonitorHealthJSON(data),
                  let bootId = obj["boot_id"] as? String, !bootId.isEmpty else {
                DispatchQueue.main.async {
                    guard !self.isTerminating else { return }
                    self.consecutiveHealthFailures += 1
                    if self.consecutiveHealthFailures >= 2 {
                        self.consecutiveHealthFailures = 0
                        if Date().timeIntervalSince(self.lastServerRespawnAt) >= 4.0 {
                            self.lastServerRespawnAt = Date()
                            self.ensureServerThenLoad(board: nil)
                        }
                    }
                }
                return
            }
            DispatchQueue.main.async {
                self.consecutiveHealthFailures = 0
                let host = self.webView.url?.host ?? ""
                if self.webView.url == nil || (host != "127.0.0.1" && host != "localhost") {
                    self.loadBoard(nil)
                } else if !self.lastBootId.isEmpty && self.lastBootId != bootId {
                    if let bootData = try? JSONSerialization.data(withJSONObject: [bootId]),
                       let bootArr = String(data: bootData, encoding: .utf8) {
                        self.webView.evaluateJavaScript(
                            "Boolean(window.__mindboardOnNativeBootChange && window.__mindboardOnNativeBootChange((\(bootArr))[0]))"
                        ) { [weak self] val, err in
                            let handled = (val as? Bool) ?? false
                            if err != nil || !handled {
                                DispatchQueue.main.async {
                                    self?.webView.reloadFromOrigin()
                                }
                            }
                        }
                    }
                }
                self.lastBootId = bootId
            }
        }.resume()

        // While the window is already visible, SSE streams live activity directly; throttle /api/activity tooltip refresh to every 12s
        if window.isVisible && (pollTickCount % 3 != 0) {
            return
        }

        var actReq = URLRequest(url: baseURL.appendingPathComponent("api/activity"))
        applyServerAuth(to: &actReq)
        directSession.dataTask(with: actReq) { [weak self] data, _, _ in
            guard let self = self,
                  let data = data,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                return
            }
            let active = (obj["active"] as? Bool) ?? false
            let mtime = (obj["mtime"] as? Double) ?? 0
            let repoName = (obj["repo_name"] as? String) ?? ""

            DispatchQueue.main.async {
                if !repoName.isEmpty {
                    self.statusItem.button?.toolTip = "SpareMonitor · active in \(repoName)"
                }
                if self.lastActivityMtime == 0 && mtime > 0 {
                    self.lastActivityMtime = mtime
                    return
                }
                guard self.autoWakeEnabled, active, mtime > self.lastActivityMtime else { return }
                self.lastActivityMtime = mtime

                if Date().timeIntervalSince(self.lastManualHide) < 180 { return }

                if !self.window.isVisible {
                    self.showWindow(focus: false)
                }
            }
        }.resume()
    }
}

let app = NSApplication.shared
let delegate = MindboardDelegate()
app.delegate = delegate
app.run()
