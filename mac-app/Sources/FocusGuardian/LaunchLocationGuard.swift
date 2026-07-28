import Cocoa

enum LaunchLocationGuard {
    static func shouldBlockLaunch(bundlePath: String, volumeIsReadOnly: Bool?) -> Bool {
        let normalizedPath = URL(fileURLWithPath: bundlePath).standardizedFileURL.path
        guard normalizedPath.hasPrefix("/Volumes/") else { return false }
        guard normalizedPath.hasSuffix(".app") || normalizedPath.contains(".app/") else { return false }
        return volumeIsReadOnly ?? true
    }

    static func enforceBeforeAppLaunch(
        bundleURL: URL = Bundle.main.bundleURL,
        bundlePath: String = Bundle.main.bundlePath
    ) {
        let volumeIsReadOnly = try? bundleURL
            .resourceValues(forKeys: [.volumeIsReadOnlyKey])
            .volumeIsReadOnly

        guard shouldBlockLaunch(bundlePath: bundlePath, volumeIsReadOnly: volumeIsReadOnly) else {
            return
        }

        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "请先安装 Mira"
        alert.informativeText = "请先把 Mira 拖到“应用程序”后再打开。直接从 DMG 运行可能会在更新或卸载镜像时崩溃。"
        alert.addButton(withTitle: "退出")
        alert.runModal()
        NSApp.terminate(nil)
        exit(0)
    }
}
