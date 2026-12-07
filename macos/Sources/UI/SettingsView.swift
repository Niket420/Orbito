import AVFoundation
import ServiceManagement
import SwiftUI

struct SettingsView: View {
    @Environment(AssistantController.self) private var assistant
    @AppStorage("backendPort") private var port = BackendManager.defaultPort
    @AppStorage("autoSendShortcut") private var autoSendShortcut = true
    @State private var accessibilityTrusted = AccessibilityController.isTrusted
    @State private var micStatus = AVCaptureDevice.authorizationStatus(for: .audio)
    @State private var launchAtLogin = LaunchAtLogin()

    var body: some View {
        @Bindable var assistant = assistant
        @Bindable var themeStore = ThemeStore.shared
        Form {
            Section("Appearance") {
                Picker("Theme", selection: $themeStore.theme) {
                    ForEach(AppTheme.allCases) { theme in
                        Text(theme.title).tag(theme)
                    }
                }
                .pickerStyle(.segmented)
            }

            Section("Voice shortcut") {
                @Bindable var shortcut = assistant.shortcut
                Picker("Start Orbito", selection: $shortcut.preset) {
                    ForEach(ShortcutPreset.allCases) { preset in
                        Text(preset.label).tag(preset)
                    }
                }
                Text("Hold both keys while you speak and let go to send. "
                     + "Or tap them: Orbito listens and sends your command when you stop talking.")
                    .font(.caption).foregroundStyle(.secondary)
                Toggle("Send automatically after speaking", isOn: $autoSendShortcut)
                Toggle("Launch Orbito at login", isOn: Binding(get: { launchAtLogin.isOn },
                                                               set: { launchAtLogin.set($0) }))
                if let error = launchAtLogin.error {
                    Text(error).font(.caption).foregroundStyle(Theme.danger)
                }
            }

            AIProviderSection(backend: assistant.backend)

            Section("Backend") {
                LabeledContent("Status", value: assistant.backend.connection.label)
                if case .offline(let reason) = assistant.backend.connection {
                    Text(reason).font(.caption).foregroundStyle(Theme.danger)
                }
                if let health = assistant.backend.health {
                    LabeledContent("Planner", value: Self.plannerLabel(health.llmProvider))
                    LabeledContent("Speech", value: Self.speechLabel(health.speechProvider))
                }
                LabeledContent("Address", value: assistant.backend.client.baseURL.absoluteString)
                TextField("Port (applies after relaunch)", value: $port, format: .number.grouping(.never))
                LabeledContent("Folder", value: assistant.backend.backendDirectory?.path ?? "Not found")
                HStack {
                    Button("Restart backend") { assistant.backend.restart() }
                    Button("Show log") { NSWorkspace.shared.activateFileViewerSelecting([AppPaths.backendLog]) }
                }
            }

            Section("Permissions") {
                LabeledContent("Microphone") {
                    HStack {
                        PermissionBadge(granted: micStatus == .authorized)
                        if micStatus == .notDetermined {
                            Button("Allow") {
                                Task {
                                    _ = await AudioCapture.requestPermission()
                                    micStatus = AVCaptureDevice.authorizationStatus(for: .audio)
                                }
                            }
                        }
                    }
                }
                LabeledContent("Accessibility (typing & keys)") {
                    HStack {
                        PermissionBadge(granted: accessibilityTrusted)
                        if !accessibilityTrusted {
                            Button("Open Settings") { AccessibilityController.openAccessibilitySettings() }
                        }
                    }
                }
                Text("Permissions are requested only when a feature first needs them.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            Section("Animation preview") {
                Picker("Bot state", selection: $assistant.previewState) {
                    Text("Live (follow the assistant)").tag(AssistantState?.none)
                    ForEach(AssistantState.allCases) { state in
                        Text(state.previewLabel).tag(AssistantState?.some(state))
                    }
                }
            }
        }
        .formStyle(.grouped)
        .frame(width: 520, height: 680)
        .tint(Theme.accent)
        .onReceive(Timer.publish(every: 2, on: .main, in: .common).autoconnect()) { _ in
            accessibilityTrusted = AccessibilityController.isTrusted
            micStatus = AVCaptureDevice.authorizationStatus(for: .audio)
        }
    }

    static func plannerLabel(_ provider: String) -> String {
        switch provider {
        case "mock": "Mock (not configured)"
        case "bedrock": "AWS Bedrock"
        case "custom": "Your model server"
        default: PlannerChoice(rawValue: provider)?.label ?? provider
        }
    }

    static func speechLabel(_ provider: String) -> String {
        switch provider {
        case "mock": "Mock (not configured)"
        case "groq-whisper": "Groq Whisper (on-device when offline)"
        case "openai-transcribe": "OpenAI (on-device when offline)"
        default: "Cactus Whistle (on-device)"
        }
    }
}

/// Bring your own key: pick the AI provider, paste a key (stored in the Keychain), apply.
private struct AIProviderSection: View {
    let backend: BackendManager
    @State private var ai = AIProviderSettings.shared
    @State private var plannerKey = ""
    @State private var speechKey = ""
    @State private var applied = false

    var body: some View {
        @Bindable var ai = ai
        Section("AI provider (your own key)") {
            Picker("Planner", selection: $ai.planner) {
                ForEach(PlannerChoice.allCases) { Text($0.label).tag($0) }
            }
            if ai.planner != .builtIn {
                keyRow(for: ai.planner, draft: $plannerKey, optional: ai.planner == .custom)
                TextField("Model", text: $ai.model, prompt: Text(ai.planner.defaultModel))
                if ai.planner == .custom {
                    TextField("Server address", text: $ai.baseURL, prompt: Text("http://localhost:11434/v1"))
                }
            }
            Picker("Speech to text", selection: $ai.speech) {
                ForEach(SpeechChoice.allCases) { Text($0.label).tag($0) }
            }
            if let provider = ai.speech.keyProvider, provider != ai.planner {
                keyRow(for: provider, draft: $speechKey, optional: false)
            }
            if let problem = ai.problem {
                Text(problem).font(.caption).foregroundStyle(Theme.danger)
            }
            HStack {
                Button("Apply and restart backend") {
                    backend.restart()
                    applied = true
                }
                .disabled(ai.problem != nil)
                if applied && backend.connection == .connected, let health = backend.health {
                    Text("Now using \(SettingsView.plannerLabel(health.llmProvider))")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
            Text(backend.ownsProcess || backend.connection != .connected
                 ? "Keys are stored in your Mac's Keychain and only sent to the provider you choose."
                 : "A backend you started yourself is running, so these settings won't apply to it. "
                   + "Stop it (or use its backend/.env) to use them.")
                .font(.caption).foregroundStyle(.secondary)
        }
        .onChange(of: ai.planner) { _, _ in
            ai.model = ""
            applied = false
        }
    }

    @ViewBuilder
    private func keyRow(for provider: PlannerChoice, draft: Binding<String>, optional: Bool) -> some View {
        LabeledContent("\(provider.label) API key" + (optional ? " (optional)" : "")) {
            HStack(spacing: 8) {
                SecureField("API key", text: draft,
                            prompt: Text(ai.hasKey(provider) ? "Saved ✓ (paste a new one to replace)" : "Paste your key here"))
                    .labelsHidden()
                    .textFieldStyle(.roundedBorder)
                    .frame(minWidth: 200)
                    .onSubmit { save(draft, for: provider) }
                Button(ai.hasKey(provider) && draft.wrappedValue.isEmpty ? "Remove" : "Save") {
                    save(draft, for: provider)  // empty removes it
                }
                .disabled(!ai.hasKey(provider) && draft.wrappedValue.isEmpty)
            }
        }
        if let url = provider.keyURL {
            HStack {
                Text(ai.hasKey(provider) ? "Key saved in your Keychain." : "Don't have one?")
                    .font(.caption).foregroundStyle(.secondary)
                Spacer()
                Link("Get a \(provider.label) key ↗", destination: url).font(.caption)
            }
        }
    }

    private func save(_ draft: Binding<String>, for provider: PlannerChoice) {
        ai.setKey(draft.wrappedValue, for: provider)
        draft.wrappedValue = ""
    }
}

/// Wraps the system's login-item registration for this app.
@Observable @MainActor
private final class LaunchAtLogin {
    private(set) var isOn = SMAppService.mainApp.status == .enabled
    private(set) var error: String?

    func set(_ on: Bool) {
        do {
            if on { try SMAppService.mainApp.register() } else { try SMAppService.mainApp.unregister() }
            error = nil
        } catch {
            self.error = "Only works for the packaged app (scripts/package.sh), not when run from the terminal."
        }
        isOn = SMAppService.mainApp.status == .enabled
    }
}

private struct PermissionBadge: View {
    let granted: Bool

    var body: some View {
        Label(granted ? "Granted" : "Not granted", systemImage: granted ? "checkmark.circle.fill" : "circle.dashed")
            .foregroundStyle(granted ? Theme.success : Theme.secondaryInk)
    }
}
