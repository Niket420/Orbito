import Foundation
import Observation
import Security

/// Bring your own key: which AI service plans the user's commands and which transcribes
/// their speech. Keys live in the macOS Keychain and reach only the backend this app
/// launches, through its environment. They're never written to disk or logged.
enum PlannerChoice: String, CaseIterable, Identifiable {
    case builtIn, openai, anthropic, gemini, groq, openrouter, custom

    var id: String { rawValue }

    var label: String {
        switch self {
        case .builtIn: "Built-in (backend/.env)"
        case .openai: "OpenAI"
        case .anthropic: "Anthropic (Claude)"
        case .gemini: "Google Gemini"
        case .groq: "Groq"
        case .openrouter: "OpenRouter (many models)"
        case .custom: "Custom server (OpenAI-compatible)"
        }
    }

    /// Shown as the model field's placeholder; matches the backend's defaults.
    var defaultModel: String {
        switch self {
        case .builtIn: ""
        case .openai: "gpt-4.1-mini"
        case .anthropic: "claude-haiku-5-5"
        case .gemini: "gemini-2.5-flash"
        case .groq, .openrouter: "openai/gpt-oss-120b"
        case .custom: "llama3.1"
        }
    }

    var keyURL: URL? {
        switch self {
        case .openai: URL(string: "https://platform.openai.com/api-keys")
        case .anthropic: URL(string: "https://console.anthropic.com/settings/keys")
        case .gemini: URL(string: "https://aistudio.google.com/apikey")
        case .groq: URL(string: "https://console.groq.com/keys")
        case .openrouter: URL(string: "https://openrouter.ai/keys")
        case .builtIn, .custom: nil
        }
    }

    /// The environment variable the backend reads this provider's key from.
    var keyVariable: String? {
        switch self {
        case .builtIn: nil
        case .openai: "OPENAI_API_KEY"
        case .anthropic: "ANTHROPIC_API_KEY"
        case .gemini: "GEMINI_API_KEY"
        case .groq: "GROQ_API_KEY"
        case .openrouter: "OPENROUTER_API_KEY"
        case .custom: "ORBITO_CUSTOM_API_KEY"
        }
    }
}

enum SpeechChoice: String, CaseIterable, Identifiable {
    case builtIn, groq, openai, onDevice

    var id: String { rawValue }

    var label: String {
        switch self {
        case .builtIn: "Built-in (backend/.env)"
        case .groq: "Groq Whisper (fast, accurate)"
        case .openai: "OpenAI"
        case .onDevice: "On this Mac (private, less accurate)"
        }
    }

    /// Cloud speech reuses that provider's planner key.
    var keyProvider: PlannerChoice? {
        switch self {
        case .groq: .groq
        case .openai: .openai
        case .builtIn, .onDevice: nil
        }
    }
}

@Observable @MainActor
final class AIProviderSettings {
    static let shared = AIProviderSettings()

    var planner: PlannerChoice {
        didSet { UserDefaults.standard.set(planner.rawValue, forKey: "aiPlanner") }
    }
    var model: String {
        didSet { UserDefaults.standard.set(model, forKey: "aiModel") }
    }
    var baseURL: String {
        didSet { UserDefaults.standard.set(baseURL, forKey: "aiBaseURL") }
    }
    var speech: SpeechChoice {
        didSet { UserDefaults.standard.set(speech.rawValue, forKey: "aiSpeech") }
    }
    /// Bumped when a key changes, so views re-read `hasKey`.
    private(set) var keysVersion = 0

    private init() {
        let defaults = UserDefaults.standard
        planner = defaults.string(forKey: "aiPlanner").flatMap(PlannerChoice.init(rawValue:)) ?? .builtIn
        model = defaults.string(forKey: "aiModel") ?? ""
        baseURL = defaults.string(forKey: "aiBaseURL") ?? ""
        speech = defaults.string(forKey: "aiSpeech").flatMap(SpeechChoice.init(rawValue:)) ?? .builtIn
    }

    func hasKey(_ provider: PlannerChoice) -> Bool {
        _ = keysVersion
        return KeychainStore.read(provider.rawValue) != nil
    }

    func setKey(_ key: String, for provider: PlannerChoice) {
        let trimmed = key.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { KeychainStore.delete(provider.rawValue) } else { KeychainStore.save(trimmed, for: provider.rawValue) }
        keysVersion += 1
    }

    /// What's missing before the chosen setup can work, if anything.
    var problem: String? {
        if planner == .custom && URL(string: baseURL.trimmingCharacters(in: .whitespaces))?.host == nil {
            return "Enter your server's address, e.g. http://localhost:11434/v1"
        }
        if planner == .custom && model.trimmingCharacters(in: .whitespaces).isEmpty {
            return "Enter the model name your server runs."
        }
        if planner != .builtIn && planner != .custom && !hasKey(planner) {
            return "Add your \(planner.label) API key."
        }
        if let provider = speech.keyProvider, !hasKey(provider) {
            return "Speech uses your \(provider.label) key. Add it below."
        }
        return nil
    }

    /// Environment for the backend process. Empty for the built-in choices, so
    /// backend/.env keeps working for development.
    func backendEnvironment() -> [String: String] {
        var env: [String: String] = [:]
        if planner != .builtIn {
            env["ORBITO_LLM_PROVIDER"] = planner.rawValue
            let model = model.trimmingCharacters(in: .whitespaces)
            if !model.isEmpty { env["ORBITO_LLM_MODEL"] = model }
            if planner == .custom { env["ORBITO_LLM_BASE_URL"] = baseURL.trimmingCharacters(in: .whitespaces) }
            if let variable = planner.keyVariable, let key = KeychainStore.read(planner.rawValue) {
                env[variable] = key
            }
        }
        switch speech {
        case .builtIn:
            break
        case .onDevice:
            env["ORBITO_SPEECH_PROVIDER"] = "whistle"
        case .groq, .openai:
            env["ORBITO_SPEECH_PROVIDER"] = speech.rawValue
            if let provider = speech.keyProvider, let variable = provider.keyVariable,
               let key = KeychainStore.read(provider.rawValue) {
                env[variable] = key
            }
        }
        return env
    }
}

/// API keys in the login Keychain, one item per provider.
enum KeychainStore {
    private static let service = "dev.orbito.assistant.api-key"

    private static func query(_ account: String) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service,
         kSecAttrAccount as String: account]
    }

    static func read(_ account: String) -> String? {
        var q = query(account)
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &item) == errSecSuccess,
              let data = item as? Data, let value = String(data: data, encoding: .utf8), !value.isEmpty
        else { return nil }
        return value
    }

    static func save(_ value: String, for account: String) {
        let data = Data(value.utf8)
        let update = [kSecValueData as String: data]
        if SecItemUpdate(query(account) as CFDictionary, update as CFDictionary) == errSecItemNotFound {
            var add = query(account)
            add[kSecValueData as String] = data
            add[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
            let status = SecItemAdd(add as CFDictionary, nil)
            if status != errSecSuccess { Log.backend.error("Keychain save failed (\(status))") }
        }
    }

    static func delete(_ account: String) {
        SecItemDelete(query(account) as CFDictionary)
    }
}
