import AppKit
import AVFoundation
import Carbon
import Combine
import ServiceManagement
import SwiftUI

final class HUDWindow: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

final class JarvisController: NSObject, ObservableObject {
    @Published private(set) var status = "Gestopt"
    @Published private(set) var transcript = ""
    @Published private(set) var answer = ""
    @Published private(set) var activity = ""
    @Published private(set) var isRunning = false
    @Published private(set) var isListening = false
    @Published private(set) var serviceState = "idle"
    @Published private(set) var microphoneStatus: AVAuthorizationStatus = AVCaptureDevice.authorizationStatus(for: .audio)
    @Published private(set) var questionId = ""
    @Published private(set) var questionText = ""
    @Published var draft = ""
    var onQuestionPresented: (() -> Void)?

    private var process: Process?
    private var outPipe: Pipe?
    private var errPipe: Pipe?
    private var inPipe: Pipe?
    private var outBuffer = ""
    private var errBuffer = ""
    private var manualStop = false
    private var pendingListenOnce = false
    private var restartWorkItem: DispatchWorkItem?
    private var restartAttempts = 0
    private let maxRestartAttempts = 3

    private let pythonPath = ProcessInfo.processInfo.environment["JARVIS_PYTHON"]
        ?? "\(NSHomeDirectory())/.dsh/speech-to-text/whisper/venv2/bin/python"
    private let workspacePath = ProcessInfo.processInfo.environment["JARVIS_WORKSPACE"]
        ?? "\(NSHomeDirectory())/Library/Application Support/Jarvis/Workspace"
    private let servicePath = ProcessInfo.processInfo.environment["JARVIS_SERVICE_PATH"]
        ?? Bundle.main.path(forResource: "service", ofType: "py", inDirectory: "backend")
        ?? "\(FileManager.default.currentDirectoryPath)/service.py"
    private let textOnlyMode: Bool
    private var autoListen: Bool
    private var devAskText: String?

    let logFileURL = URL(fileURLWithPath: "\(NSHomeDirectory())/Library/Logs/Jarvis/backend.log")

    override init() {
        let args = CommandLine.arguments
        self.textOnlyMode = args.contains("--text-only")
        self.autoListen = !args.contains("--text-only")
        if let index = args.firstIndex(of: "--dev-ask"), index + 1 < args.count {
            self.devAskText = args[index + 1]
        }
        super.init()
    }

    func refreshMicrophoneStatus() {
        microphoneStatus = AVCaptureDevice.authorizationStatus(for: .audio)
    }

    func requestMicrophonePermission() {
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] _ in
                DispatchQueue.main.async { self?.refreshMicrophoneStatus() }
            }
        default:
            refreshMicrophoneStatus()
        }
    }

    func start() {
        guard process == nil else { return }
        manualStop = false
        restartAttempts = 0
        restartWorkItem?.cancel()
        restartWorkItem = nil
        if textOnlyMode {
            autoListen = false
            launchBackend()
            return
        }
        autoListen = true
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized:
            launchBackend()
        case .notDetermined:
            status = "Wacht op microfoontoestemming..."
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                DispatchQueue.main.async {
                    self?.refreshMicrophoneStatus()
                    if granted {
                        self?.launchBackend()
                    } else {
                        self?.pendingListenOnce = false
                        self?.status = "Microfoon geblokkeerd"
                        self?.activity = "Zet microfoon aan in Systeeminstellingen → Privacy en beveiliging → Microfoon."
                    }
                }
            }
        case .denied, .restricted:
            pendingListenOnce = false
            status = "Microfoon geblokkeerd"
            activity = "Zet microfoon aan in Systeeminstellingen → Privacy en beveiliging → Microfoon."
        @unknown default:
            launchBackend()
        }
    }

    func startTextOnly() {
        guard process == nil else { return }
        manualStop = false
        restartAttempts = 0
        restartWorkItem?.cancel()
        restartWorkItem = nil
        autoListen = false
        launchBackend()
    }

    var canTakeCommand: Bool {
        isRunning && (serviceState == "listening" || serviceState == "follow_up" || serviceState == "idle")
    }

    func listenOnce() {
        guard canTakeCommand, microphoneStatus == .authorized else { return }
        sendCommand(["command": "listen_once"])
    }

    func triggerListenOnce() {
        guard microphoneStatus != .denied, microphoneStatus != .restricted else { return }
        if !isRunning {
            pendingListenOnce = true
            start()
            return
        }
        listenOnce()
    }

    func toggleListening() {
        guard isRunning else { return }
        if isListening {
            sendCommand(["command": "stop_listening"])
        } else {
            sendCommand(["command": "start_listening"])
        }
    }

    private func launchBackend() {
        guard process == nil else { return }
        try? FileManager.default.createDirectory(atPath: workspacePath, withIntermediateDirectories: true)
        guard FileManager.default.fileExists(atPath: servicePath) else {
            status = "Fout: backend ontbreekt"
            activity = servicePath
            return
        }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: pythonPath)
        p.arguments = [servicePath, "--session-id", "jarvis-desktop"]
        p.currentDirectoryURL = URL(fileURLWithPath: workspacePath)
        var env = ProcessInfo.processInfo.environment
        env["PYTHONUNBUFFERED"] = "1"
        p.environment = env

        let out = Pipe()
        let err = Pipe()
        let input = Pipe()
        p.standardOutput = out
        p.standardError = err
        p.standardInput = input
        out.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty, let text = String(data: data, encoding: .utf8) else { return }
            self?.append(text, isError: false)
        }
        err.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty, let text = String(data: data, encoding: .utf8) else { return }
            self?.append(text, isError: true)
        }
        p.terminationHandler = { [weak self] finished in
            DispatchQueue.main.async { self?.processDidExit(finished) }
        }

        do {
            try p.run()
        } catch {
            status = "Fout: kan Jarvis-backend niet starten"
            return
        }
        process = p
        outPipe = out
        errPipe = err
        inPipe = input
        isRunning = true
        status = "Starten..."
        transcript = ""
        answer = ""
        activity = ""
    }

    func sendCommand(_ command: [String: Any]) {
        guard let pipe = inPipe,
              let data = try? JSONSerialization.data(withJSONObject: command),
              let line = String(data: data, encoding: .utf8) else { return }
        try? pipe.fileHandleForWriting.write(contentsOf: Data((line + "\n").utf8))
    }

    func askText(_ text: String) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, isRunning else { return }
        sendCommand(["command": "ask", "text": trimmed, "speak": false])
    }

    func answerQuestion(_ decision: String) {
        guard !questionId.isEmpty, decision == "approve" || decision == "reject" else { return }
        let id = questionId
        questionId = ""
        questionText = ""
        sendCommand(["command": "answer_question", "question_id": id, "decision": decision])
    }

    func stop() {
        guard let p = process else { return }
        manualStop = true
        pendingListenOnce = false
        restartWorkItem?.cancel()
        restartWorkItem = nil
        status = "Stoppen..."
        sendCommand(["command": "quit"])
        DispatchQueue.main.asyncAfter(deadline: .now() + 5.0) {
            if p.isRunning {
                p.interrupt()
                kill(p.processIdentifier, SIGKILL)
            }
        }
    }

    private func append(_ text: String, isError: Bool) {
        DispatchQueue.main.async {
            if isError {
                self.errBuffer += text
                self.drainError()
            } else {
                self.outBuffer += text
                self.drainOutput()
            }
        }
    }

    private func drainError() {
        while let newline = errBuffer.firstIndex(of: "\n") {
            let line = String(errBuffer[..<newline]).trimmingCharacters(in: .whitespacesAndNewlines)
            errBuffer.removeSubrange(errBuffer.startIndex...newline)
            if !line.isEmpty { handle(line, isError: true) }
        }
    }

    private func drainOutput() {
        while let newline = outBuffer.firstIndex(of: "\n") {
            let line = String(outBuffer[..<newline]).trimmingCharacters(in: .whitespacesAndNewlines)
            outBuffer.removeSubrange(outBuffer.startIndex...newline)
            if !line.isEmpty { handle(line, isError: false) }
        }
    }

    private func handle(_ line: String, isError: Bool) {
        logLine(line)
        if isError { return }
        guard let data = line.data(using: .utf8) else { return }
        let parsed = try? JSONSerialization.jsonObject(with: data)
        guard let event = parsed as? [String: Any],
              let name = event["event"] as? String else { return }
        handleEvent(name, event)
    }

    private func handleEvent(_ event: String, _ object: [String: Any]) {
        switch event {
        case "ready":
            isRunning = true
            status = "Gereed"
            if autoListen {
                sendCommand(["command": "start_listening"])
            }
            if pendingListenOnce {
                pendingListenOnce = false
                sendCommand(["command": "listen_once"])
            }
            if let text = devAskText {
                devAskText = nil
                askText(text)
            }
        case "state":
            if let state = object["state"] as? String {
                handleServiceState(state)
            }
        case "transcript":
            transcript = object["text"] as? String ?? ""
            answer = ""
            activity = ""
        case "activity":
            let name = object["name"] as? String ?? ""
            let arguments = object["arguments"] as? String ?? ""
            activity = arguments.isEmpty ? name : "\(name) \(arguments)"
        case "response":
            answer = object["text"] as? String ?? ""
        case "error":
            status = "Fout"
            activity = object["message"] as? String ?? "Onbekende fout"
        case "question":
            questionId = object["id"] as? String ?? ""
            questionText = object["text"] as? String ?? ""
            onQuestionPresented?()
        case "question_closed":
            if let id = object["id"] as? String, id == questionId {
                questionId = ""
                questionText = ""
            }
        case "status":
            break
        default:
            break
        }
    }

    private func handleServiceState(_ state: String) {
        serviceState = state
        switch state {
        case "listening":
            isListening = true
            status = "Wacht op 'Hey Jarvis'"
        case "follow_up":
            isListening = true
            status = "Luistert naar vervolg..."
        case "recording":
            isListening = true
            status = "Luistert naar opdracht"
        case "thinking": status = "Denkt"
        case "acting": status = "Voert uit"
        case "speaking": status = "Spreekt"
        case "waiting_permission": status = "Vraagt toestemming"
        case "idle":
            isListening = false
            status = "Gereed"
        case "error":
            isListening = false
            status = "Fout"
        default: break
        }
    }

    func logLine(_ line: String) {
        let directory = logFileURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let stamp = ISO8601DateFormatter().string(from: Date())
        guard let data = "[\(stamp)] \(line)\n".data(using: .utf8) else { return }
        if FileManager.default.fileExists(atPath: logFileURL.path) {
            if let handle = try? FileHandle(forWritingTo: logFileURL) {
                handle.seekToEndOfFile()
                handle.write(data)
                try? handle.close()
            }
        } else {
            try? data.write(to: logFileURL)
        }
    }

    private func processDidExit(_ finished: Process) {
        guard finished === process else { return }
        process = nil
        outPipe?.fileHandleForReading.readabilityHandler = nil
        errPipe?.fileHandleForReading.readabilityHandler = nil
        outPipe = nil
        errPipe = nil
        inPipe = nil
        isRunning = false
        isListening = false
        questionId = ""
        questionText = ""
        serviceState = "idle"
        status = "Gestopt"

        guard !manualStop, process == nil else { return }
        guard restartAttempts < maxRestartAttempts else {
            status = "Fout"
            activity = "Backend stopt herhaaldelijk; automatisch herstarten gestopt."
            logLine("Backend stopt herhaaldelijk; automatisch herstarten gestopt.")
            return
        }
        restartAttempts += 1
        status = "Starten..."
        logLine("Backend onverwacht gestopt; herstartpoging \(restartAttempts).")
        let work = DispatchWorkItem { [weak self] in
            guard let self = self, !self.manualStop, self.process == nil else { return }
            self.launchBackend()
        }
        restartWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.0, execute: work)
    }

    func forceStop() {
        manualStop = true
        pendingListenOnce = false
        restartWorkItem?.cancel()
        restartWorkItem = nil
        if let p = process {
            p.interrupt()
            if p.isRunning { kill(p.processIdentifier, SIGKILL) }
        }
    }
}

struct HUDView: View {
    @ObservedObject var controller: JarvisController
    var onClose: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 10) {
                Circle()
                    .fill(statusColor)
                    .frame(width: 9, height: 9)
                Text("Jarvis")
                    .font(.system(size: 18, weight: .semibold))
                Text(controller.status)
                    .font(.system(size: 13))
                    .foregroundStyle(.secondary)
                if ["thinking", "acting", "waiting_permission"].contains(controller.serviceState) {
                    ProgressView()
                        .controlSize(.small)
                        .scaleEffect(0.7)
                }
                Spacer()
                if controller.isRunning && controller.microphoneStatus == .authorized {
                    Button(action: { controller.toggleListening() }) {
                        Image(systemName: controller.isListening ? "mic.fill" : "mic.slash.fill")
                            .font(.system(size: 13))
                    }
                    .buttonStyle(.plain)
                    .foregroundStyle(controller.isListening ? .green : .secondary)
                    .help(controller.isListening ? "Pauzeer luisteren" : "Begin met luisteren")
                }
                if controller.isRunning {
                    Button("Stop") { controller.stop() }
                        .buttonStyle(.bordered)
                } else {
                    Button("Start") { controller.start() }
                        .buttonStyle(.borderedProminent)
                }
                Button(action: onClose) {
                    Image(systemName: "xmark")
                }
                .buttonStyle(.plain)
                .foregroundStyle(.secondary)
                .help("HUD sluiten")
            }

            Text(controller.transcript.isEmpty ? "Zeg 'Hey Jarvis' of druk Control+Space om te praten. Je kunt ook typen." : controller.transcript)
                .font(.system(size: 14))
                .foregroundStyle(controller.transcript.isEmpty ? .secondary : .primary)
                .lineLimit(4)
                .frame(maxWidth: .infinity, alignment: .leading)

            if !controller.answer.isEmpty {
                ScrollView {
                    Text(controller.answer)
                        .font(.system(size: 15))
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 110)
            }

            if !controller.activity.isEmpty {
                Text(controller.activity)
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                    .lineLimit(3)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }

            if !controller.questionText.isEmpty {
                VStack(alignment: .leading, spacing: 8) {
                    Text("Toestemming nodig")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(.orange)
                    Text(controller.questionText)
                        .font(.system(size: 13))
                        .fixedSize(horizontal: false, vertical: true)
                        .lineLimit(6)
                    HStack(spacing: 8) {
                        Button("Weiger") { controller.answerQuestion("reject") }
                            .buttonStyle(.bordered)
                        Button("Toestaan") { controller.answerQuestion("approve") }
                            .buttonStyle(.borderedProminent)
                    }
                }
                .padding(10)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.orange.opacity(0.12), in: RoundedRectangle(cornerRadius: 10))
            }

            Spacer(minLength: 0)

            HStack(spacing: 8) {
                TextField(
                    "Typ een opdracht…",
                    text: Binding(
                        get: { controller.draft },
                        set: { controller.draft = $0 }
                    )
                )
                    .textFieldStyle(.roundedBorder)
                    .disabled(!controller.isRunning)
                    .onSubmit(submitDraft)
                Button(action: submitDraft) {
                    Image(systemName: "arrow.up.circle.fill")
                        .font(.system(size: 20))
                }
                .buttonStyle(.plain)
                .disabled(controller.draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || !controller.isRunning)
                .help("Verstuur")
                Button("Praat") { controller.listenOnce() }
                    .buttonStyle(.bordered)
                    .disabled(!controller.canTakeCommand || controller.microphoneStatus != .authorized)
                    .help("Praat nu (ook Control+Space)")
            }
        }
        .padding(18)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 18, style: .continuous)
                .strokeBorder(Color.white.opacity(0.18), lineWidth: 1)
        )
        .shadow(color: .black.opacity(0.28), radius: 18, x: 0, y: 8)
        .padding(8)
    }

    private func submitDraft() {
        let text = controller.draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, controller.isRunning else { return }
        controller.askText(text)
        controller.draft = ""
    }

    private var statusColor: Color {
        switch controller.status {
        case "Wacht op 'Hey Jarvis'", "Luistert naar vervolg...", "Luistert naar opdracht", "Wakker":
            return .green
        case "Denkt", "Voert uit", "Spreekt", "Vraagt toestemming", "Gaat verder", "Starten...", "Stoppen...":
            return .orange
        case "Fout", "Geweigerd":
            return .red
        default:
            return .gray
        }
    }
}

struct OnboardingView: View {
    @ObservedObject var controller: JarvisController
    var onStart: () -> Void
    var onTextOnly: () -> Void
    var onLater: () -> Void
    var onOpenSettings: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(alignment: .top, spacing: 16) {
                Image(systemName: "waveform.circle.fill")
                    .font(.system(size: 48))
                    .foregroundStyle(Color.accentColor)
                VStack(alignment: .leading, spacing: 4) {
                    Text("Welkom bij Jarvis")
                        .font(.system(size: 30, weight: .bold, design: .rounded))
                    Text("Je spraakassistent op deze Mac.")
                        .font(.system(size: 14))
                        .foregroundStyle(.secondary)
                }
            }

            Divider()

            HStack(alignment: .top, spacing: 14) {
                Image(systemName: microphoneSymbol)
                    .font(.system(size: 24))
                    .foregroundStyle(microphoneColor)
                    .frame(width: 32)
                VStack(alignment: .leading, spacing: 6) {
                    Text("Microfoon")
                        .font(.headline)
                    Text(microphoneDescription)
                        .font(.system(size: 13))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                    if controller.microphoneStatus == .notDetermined {
                        Button("Microfoon toestaan") {
                            controller.requestMicrophonePermission()
                        }
                    } else if controller.microphoneStatus == .denied || controller.microphoneStatus == .restricted {
                        Button("Open Systeeminstellingen") {
                            onOpenSettings()
                        }
                    }
                }
            }

            Divider()

            VStack(alignment: .leading, spacing: 6) {
                Text("Zo gebruik je Jarvis")
                    .font(.headline)
                Text("Zeg “Hey Jarvis” en geef je opdracht, of druk op Control+Space om direct te praten. De HUD toont wat Jarvis hoort, denkt en doet. Jarvis gebruikt de microfoon lokaal en spreekt via de macOS-stem.")
                    .font(.system(size: 13))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }

            Spacer(minLength: 0)

            HStack {
                Button("Later") { onLater() }
                Button("Zonder microfoon") { onTextOnly() }
                    .buttonStyle(.borderless)
                Spacer()
                Button(primaryTitle) {
                    switch controller.microphoneStatus {
                    case .authorized:
                        onStart()
                    case .notDetermined:
                        controller.requestMicrophonePermission()
                    default:
                        onOpenSettings()
                    }
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
            }
        }
        .padding(28)
        .frame(width: 540, height: 420, alignment: .topLeading)
    }

    private var microphoneSymbol: String {
        switch controller.microphoneStatus {
        case .authorized: return "checkmark.circle.fill"
        case .denied, .restricted: return "xmark.circle.fill"
        default: return "mic.fill"
        }
    }

    private var microphoneColor: Color {
        switch controller.microphoneStatus {
        case .authorized: return .green
        case .denied, .restricted: return .red
        default: return .secondary
        }
    }

    private var microphoneDescription: String {
        switch controller.microphoneStatus {
        case .authorized:
            return "Toegestaan. Jarvis kan naar “Hey Jarvis” luisteren en je opdracht opnemen."
        case .denied, .restricted:
            return "Geblokkeerd. Open Systeeminstellingen → Privacy en beveiliging → Microfoon en zet Jarvis aan."
        default:
            return "Nog niet ingesteld. macOS vraagt één keer om toestemming wanneer je op “Microfoon toestaan” klikt."
        }
    }

    private var primaryTitle: String {
        switch controller.microphoneStatus {
        case .authorized: return "Aan de slag"
        case .notDetermined: return "Microfoon toestaan"
        default: return "Open Systeeminstellingen"
        }
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    let controller = JarvisController()
    var statusItem: NSStatusItem!
    var statusMenuItem: NSMenuItem!
    var startMenuItem: NSMenuItem!
    var stopMenuItem: NSMenuItem!
    var textOnlyStartMenuItem: NSMenuItem!
    var loginItemMenuItem: NSMenuItem!
    var hudPanel: HUDWindow!
    var onboardingWindow: NSWindow?
    var hotKeyRef: EventHotKeyRef?
    var eventHandlerRef: EventHandlerRef?
    private var activationObserver: NSObjectProtocol?
    private var cancellables = Set<AnyCancellable>()

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        setupStatusItem()
        setupHUD()
        setupHotKey()
        controller.onQuestionPresented = { [weak self] in
            DispatchQueue.main.async { self?.showHUD() }
        }

        controller.objectWillChange
            .sink { [weak self] _ in
                DispatchQueue.main.async { self?.updateStatusIcon() }
            }
            .store(in: &cancellables)

        activationObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didBecomeActiveNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.controller.refreshMicrophoneStatus()
        }

        let arguments = CommandLine.arguments
        let skipOnboarding = arguments.contains("--skip-onboarding")
            || arguments.contains("--show-hud")
            || arguments.contains("--start")
        if !skipOnboarding && !UserDefaults.standard.bool(forKey: "jarvisOnboardingComplete") {
            showOnboarding()
        }
        if arguments.contains("--show-onboarding") {
            showOnboarding()
        }
        if arguments.contains("--start") {
            controller.start()
        }
        let isSpecialLaunch = arguments.contains("--skip-onboarding")
            || arguments.contains("--show-hud")
            || arguments.contains("--show-onboarding")
            || arguments.contains("--text-only")
            || arguments.contains("--start")
        if !isSpecialLaunch,
           UserDefaults.standard.bool(forKey: "jarvisOnboardingComplete"),
           controller.microphoneStatus == .authorized {
            controller.start()
        }
        if arguments.contains("--show-hud") || arguments.contains("--start") {
            showHUD()
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        controller.forceStop()
    }

    private func setupStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let button = statusItem.button {
            button.image = NSImage(systemSymbolName: "waveform", accessibilityDescription: "Jarvis")
            button.image?.isTemplate = true
            button.toolTip = "Jarvis"
        }

        let menu = NSMenu()
        menu.delegate = self

        statusMenuItem = NSMenuItem(title: "Status: Gestopt", action: nil, keyEquivalent: "")
        statusMenuItem.isEnabled = false
        menu.addItem(statusMenuItem)
        menu.addItem(.separator())

        startMenuItem = NSMenuItem(title: "Start Jarvis", action: #selector(startJarvis), keyEquivalent: "")
        startMenuItem.target = self
        menu.addItem(startMenuItem)

        stopMenuItem = NSMenuItem(title: "Stop Jarvis", action: #selector(stopJarvis), keyEquivalent: "")
        stopMenuItem.target = self
        menu.addItem(stopMenuItem)

        textOnlyStartMenuItem = NSMenuItem(title: "Start in tekstmodus", action: #selector(startTextOnlyAction), keyEquivalent: "")
        textOnlyStartMenuItem.target = self
        menu.addItem(textOnlyStartMenuItem)

        let hudItem = NSMenuItem(title: "Toon Jarvis-HUD", action: #selector(showHUD), keyEquivalent: "j")
        hudItem.target = self
        menu.addItem(hudItem)

        let setupItem = NSMenuItem(title: "Instellen...", action: #selector(openOnboarding), keyEquivalent: ",")
        setupItem.target = self
        menu.addItem(setupItem)

        loginItemMenuItem = NSMenuItem(title: "Start bij inloggen", action: #selector(toggleLoginItem), keyEquivalent: "")
        loginItemMenuItem.target = self
        menu.addItem(loginItemMenuItem)

        let logItem = NSMenuItem(title: "Open logboek", action: #selector(openLog), keyEquivalent: "")
        logItem.target = self
        menu.addItem(logItem)

        menu.addItem(.separator())

        let quitItem = NSMenuItem(title: "Afsluiten", action: #selector(quitJarvis), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)

        statusItem.menu = menu
    }

    private func setupHUD() {
        hudPanel = HUDWindow(
            contentRect: NSRect(x: 0, y: 0, width: 500, height: 340),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        hudPanel.isFloatingPanel = true
        hudPanel.level = .floating
        hudPanel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        hudPanel.hidesOnDeactivate = false
        hudPanel.isOpaque = false
        hudPanel.backgroundColor = .clear
        hudPanel.hasShadow = true
        hudPanel.isMovableByWindowBackground = true
        hudPanel.becomesKeyOnlyIfNeeded = true

        let view = HUDView(controller: controller, onClose: { [weak self] in
            self?.hideHUD()
        })
        let hosting = NSHostingView(rootView: view)
        hosting.autoresizingMask = [.width, .height]
        hudPanel.contentView = hosting
    }

    private func setupHotKey() {
        var eventType = EventTypeSpec(
            eventClass: OSType(kEventClassKeyboard),
            eventKind: UInt32(kEventHotKeyPressed)
        )
        let installStatus = InstallEventHandler(
            GetApplicationEventTarget(),
            jarvisHotKeyHandler,
            1,
            &eventType,
            Unmanaged.passUnretained(self).toOpaque(),
            &eventHandlerRef
        )

        let hotKeyID = EventHotKeyID(signature: OSType(0x4A415256), id: 1) // "JARV"
        let registerStatus = RegisterEventHotKey(
            UInt32(kVK_Space),
            UInt32(controlKey),
            hotKeyID,
            GetApplicationEventTarget(),
            0,
            &hotKeyRef
        )
        controller.logLine("Hotkey: install=\(installStatus) register=\(registerStatus)")
    }

    @objc func startJarvis() {
        controller.start()
        showHUD()
    }

    @objc func stopJarvis() {
        controller.stop()
    }

    @objc func startTextOnlyAction() {
        controller.startTextOnly()
        showHUD()
    }

    @objc func quitJarvis() {
        controller.forceStop()
        NSApp.terminate(nil)
    }

    @objc func openOnboarding() {
        showOnboarding()
    }

    private func showOnboarding() {
        controller.refreshMicrophoneStatus()
        if onboardingWindow == nil {
            let view = OnboardingView(
                controller: controller,
                onStart: { [weak self] in self?.startAfterOnboarding() },
                onTextOnly: { [weak self] in self?.startTextOnlyAfterOnboarding() },
                onLater: { [weak self] in self?.finishOnboarding() },
                onOpenSettings: { [weak self] in self?.openMicrophoneSettings() }
            )
            let window = NSWindow(
                contentRect: NSRect(x: 0, y: 0, width: 540, height: 420),
                styleMask: [.titled, .closable],
                backing: .buffered,
                defer: false
            )
            window.title = "Jarvis instellen"
            window.titleVisibility = .hidden
            window.titlebarAppearsTransparent = true
            window.isMovableByWindowBackground = true
            window.isReleasedWhenClosed = false
            window.contentView = NSHostingView(rootView: view)
            window.center()
            onboardingWindow = window
        }
        NSApp.activate(ignoringOtherApps: true)
        onboardingWindow?.makeKeyAndOrderFront(nil)
    }

    private func finishOnboarding() {
        UserDefaults.standard.set(true, forKey: "jarvisOnboardingComplete")
        onboardingWindow?.close()
    }

    private func startAfterOnboarding() {
        UserDefaults.standard.set(true, forKey: "jarvisOnboardingComplete")
        onboardingWindow?.close()
        controller.start()
        showHUD()
    }

    private func startTextOnlyAfterOnboarding() {
        UserDefaults.standard.set(true, forKey: "jarvisOnboardingComplete")
        onboardingWindow?.close()
        controller.startTextOnly()
        showHUD()
    }

    private func openMicrophoneSettings() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc func openLog() {
        NSWorkspace.shared.open(controller.logFileURL)
    }

    @objc func showHUD() {
        positionHUD()
        hudPanel.orderFrontRegardless()
    }

    @objc func hideHUD() {
        hudPanel.orderOut(nil)
    }

    func handleHotKey() {
        showHUD()
        controller.triggerListenOnce()
    }

    private func positionHUD() {
        guard let screen = NSScreen.main?.visibleFrame else { return }
        let size = hudPanel.frame.size
        let origin = NSPoint(
            x: screen.midX - size.width / 2,
            y: screen.maxY - size.height - 24
        )
        hudPanel.setFrameOrigin(origin)
    }

    func updateStatusIcon() {
        let busyStatuses: Set<String> = [
            "Denkt", "Voert uit", "Spreekt", "Vraagt toestemming",
            "Gaat verder", "Starten...", "Stoppen...",
        ]
        let symbol: String
        if controller.status == "Fout" {
            symbol = "exclamationmark.triangle"
        } else if busyStatuses.contains(controller.status) {
            symbol = "hourglass"
        } else {
            symbol = "waveform"
        }
        if let image = NSImage(systemSymbolName: symbol, accessibilityDescription: "Jarvis") {
            image.isTemplate = true
            statusItem.button?.image = image
        }
        statusItem.button?.toolTip = "Jarvis — \(controller.status)"
    }

    func menuNeedsUpdate(_ menu: NSMenu) {
        statusMenuItem.title = "Status: \(controller.status)"
        startMenuItem.isEnabled = !controller.isRunning
        textOnlyStartMenuItem.isEnabled = !controller.isRunning
        stopMenuItem.isEnabled = controller.isRunning
        loginItemMenuItem.state = SMAppService.mainApp.status == .enabled ? .on : .off
    }

    @objc func toggleLoginItem() {
        let service = SMAppService.mainApp
        do {
            if service.status == .enabled {
                try service.unregister()
            } else {
                try service.register()
                if service.status == .requiresApproval {
                    SMAppService.openSystemSettingsLoginItems()
                }
            }
        } catch {
            controller.logLine("Start bij inloggen mislukt: \(error.localizedDescription)")
            if service.status == .requiresApproval {
                SMAppService.openSystemSettingsLoginItems()
            }
        }
    }
}

private func jarvisHotKeyHandler(
    _ nextHandler: EventHandlerCallRef?,
    _ event: EventRef?,
    _ userData: UnsafeMutableRawPointer?
) -> OSStatus {
    guard let userData = userData else { return noErr }
    let delegate = Unmanaged<AppDelegate>.fromOpaque(userData).takeUnretainedValue()
    DispatchQueue.main.async {
        delegate.handleHotKey()
    }
    return noErr
}

let app = NSApplication.shared
let appDelegate = AppDelegate()
app.delegate = appDelegate
app.setActivationPolicy(.accessory)
app.run()
