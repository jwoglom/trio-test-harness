// THPermissions: loaded into the app under test by `th permissions grant` (harness/permissions.py), never shipped in it.
//
// A simulator cannot be told to grant an app notification or AlarmKit permission (`simctl privacy` has neither), and
// an app whose onboarding the harness pre-seeds never asks for them. So this shim asks in the app's name, once it is
// active: UNUserNotificationCenter.requestAuthorization with the options the config names, then
// AlarmManager.requestAuthorization (iOS 26). iOS shows its usual prompts, which the harness answers with "Allow";
// what is granted is a real grant, kept by the simulator until the app is uninstalled.
//
// It is inert without its config file: $TH_PERMISSIONS_CONFIG, else <app home>/Library/th-permissions/config.json.
// It writes what iOS answered to status.json next to the config (again every second for two minutes, so a prompt the
// app raised itself shows up too), and logs to NSLog with the prefix [th-permissions].
//
// Config: {"notifications": ["alert", "sound", "badge", "criticalAlert"], "alarmkit": true}
//   an empty or missing "notifications" asks for none; "alarmkit": false skips AlarmKit.
//
// Loading: simctl launch with SIMCTL_CHILD_DYLD_INSERT_LIBRARIES. THPermissionsInit.c calls th_permissions_init when
// the library loads.

import Foundation
import UserNotifications
#if canImport(AlarmKit)
import AlarmKit
#endif

private let thPrefix = "[th-permissions]"
// UIApplication.didBecomeActiveNotification by its name, which keeps UIKit (and its main actor) out of the shim
private let didBecomeActive = Notification.Name("UIApplicationDidBecomeActiveNotification")

private final class THPermissions: @unchecked Sendable {
    static let shared = THPermissions()

    private var dir = URL(fileURLWithPath: NSTemporaryDirectory())
    private var notificationOptions: [String] = []
    private var alarmKit = true
    private var observer: NSObjectProtocol?
    private var started = false
    private var errors: [String] = []
    private let lock = NSLock()

    func start(config: [String: Any], dir: URL) {
        self.dir = dir
        notificationOptions = (config["notifications"] as? [String]) ?? []
        alarmKit = (config["alarmkit"] as? Bool) ?? true
        NSLog("%@ loaded: notifications %@, alarmkit %@", thPrefix, notificationOptions.joined(separator: ","),
              alarmKit ? "yes" : "no")
        observer = NotificationCenter.default.addObserver(forName: didBecomeActive,
                                                          object: nil, queue: .main) { [weak self] _ in
            self?.becameActive()
        }
    }

    private func becameActive() {
        guard !started else { return }
        started = true
        Task {
            await self.request()
            for _ in 0..<120 {
                try? await Task.sleep(nanoseconds: 1_000_000_000)
                await self.writeStatus()
            }
        }
    }

    private func request() async {
        await writeStatus()
        var options: UNAuthorizationOptions = []
        for name in notificationOptions {
            switch name {
            case "alert": options.insert(.alert)
            case "sound": options.insert(.sound)
            case "badge": options.insert(.badge)
            case "criticalAlert": options.insert(.criticalAlert)
            case "provisional": options.insert(.provisional)
            default: note("unknown notification option \(name)")
            }
        }
        if !options.isEmpty {
            do {
                let granted = try await UNUserNotificationCenter.current().requestAuthorization(options: options)
                NSLog("%@ notifications: granted %@", thPrefix, granted ? "yes" : "no")
            } catch {
                note("notifications: \(error)")
            }
            await writeStatus()
        }
        if alarmKit {
            #if canImport(AlarmKit)
                if #available(iOS 26.0, *) {
                    // AlarmKit stops an app that asks without a usage description; such an app has no alarms to allow
                    if Bundle.main.object(forInfoDictionaryKey: "NSAlarmKitUsageDescription") == nil {
                        note("alarmkit: the app has no NSAlarmKitUsageDescription; not asking")
                    } else if AlarmManager.shared.authorizationState == .notDetermined {
                        do {
                            let state = try await AlarmManager.shared.requestAuthorization()
                            NSLog("%@ alarmkit: %@", thPrefix, Self.alarmName(state))
                        } catch {
                            note("alarmkit: \(error)")
                        }
                    }
                }
            #endif
            await writeStatus()
        }
    }

    private func note(_ message: String) {
        NSLog("%@ %@", thPrefix, message)
        lock.lock()
        errors.append(message)
        lock.unlock()
    }

    private func writeStatus() async {
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        var status: [String: Any] = [
            "t": ISO8601DateFormatter().string(from: Date()),
            "notifications": Self.authorizationName(settings.authorizationStatus),
            "alert": Self.settingName(settings.alertSetting),
            "sound": Self.settingName(settings.soundSetting),
            "badge": Self.settingName(settings.badgeSetting),
            "lock_screen": Self.settingName(settings.lockScreenSetting),
            "critical_alert": Self.settingName(settings.criticalAlertSetting),
            "alarmkit": Self.alarmKitState(),
            "requested": ["notifications": notificationOptions, "alarmkit": alarmKit],
        ]
        lock.lock()
        status["errors"] = errors
        lock.unlock()
        guard let data = try? JSONSerialization.data(withJSONObject: status, options: [.sortedKeys]) else { return }
        try? data.write(to: dir.appendingPathComponent("status.json"), options: .atomic)
    }

    private static func authorizationName(_ s: UNAuthorizationStatus) -> String {
        switch s {
        case .notDetermined: return "notDetermined"
        case .denied: return "denied"
        case .authorized: return "authorized"
        case .provisional: return "provisional"
        case .ephemeral: return "ephemeral"
        @unknown default: return "unknown(\(s.rawValue))"
        }
    }

    private static func settingName(_ s: UNNotificationSetting) -> String {
        switch s {
        case .notSupported: return "notSupported"
        case .disabled: return "disabled"
        case .enabled: return "enabled"
        @unknown default: return "unknown(\(s.rawValue))"
        }
    }

    private static func alarmKitState() -> String {
        #if canImport(AlarmKit)
            if #available(iOS 26.0, *) {
                return alarmName(AlarmManager.shared.authorizationState)
            }
        #endif
        return "unavailable"
    }

    #if canImport(AlarmKit)
        @available(iOS 26.0, *)
        private static func alarmName(_ s: AlarmManager.AuthorizationState) -> String {
            switch s {
            case .notDetermined: return "notDetermined"
            case .denied: return "denied"
            case .authorized: return "authorized"
            @unknown default: return "unknown"
            }
        }
    #endif
}

@_cdecl("th_permissions_init")
public func thPermissionsInit() {
    let env = ProcessInfo.processInfo.environment["TH_PERMISSIONS_CONFIG"]
    let config = env.map { URL(fileURLWithPath: $0) }
        ?? URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Library/th-permissions/config.json")
    guard let data = try? Data(contentsOf: config),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    else { return }
    THPermissions.shared.start(config: obj, dir: config.deletingLastPathComponent())
}
