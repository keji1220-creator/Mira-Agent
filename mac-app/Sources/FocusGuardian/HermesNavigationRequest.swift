import Foundation

struct HermesPromptAttachment: Equatable {
    let path: String
    let label: String?
}

enum HermesNavigationRequest: Equatable {
    case openSession(id: String, storageRef: String?, resume: Bool)
    case newChat
    case newChatDraft
    case prompt(String, attachments: [HermesPromptAttachment])
}

struct HermesNavigationSlot: Equatable {
    private(set) var pending: HermesNavigationRequest?

    mutating func openSession(id: String, storageRef: String? = nil, resume: Bool = false) {
        pending = .openSession(id: id, storageRef: storageRef, resume: resume)
    }

    mutating func requestNewChat() {
        pending = .newChat
    }

    mutating func requestNewChatDraft() {
        pending = .newChatDraft
    }

    mutating func requestPrompt(_ raw: String, attachments: [HermesPromptAttachment] = []) {
        let prompt = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !prompt.isEmpty else {
            pending = nil
            return
        }
        pending = .prompt(prompt, attachments: attachments)
    }

    mutating func consume() -> HermesNavigationRequest? {
        let request = pending
        pending = nil
        return request
    }
}
