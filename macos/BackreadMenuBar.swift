import AppKit
import Foundation
import SwiftUI

// MARK: - Models

struct Intervention: Decodable, Identifiable, Sendable {
    enum Kind: String, Decodable { case permission, input, question }
    enum Status: String, Decodable, Sendable { case waiting, unverified }
    enum Section: Hashable {
        case waiting, unverified, questions

        func title(zh: Bool) -> String {
            switch self {
            case .waiting: return zh ? "需要你介入" : "Needs your input"
            case .unverified: return zh ? "待核实" : "Needs verification"
            case .questions: return zh ? "近期提问" : "Recent questions"
            }
        }

        var symbol: String {
            switch self {
            case .waiting: return "exclamationmark.bubble.fill"
            case .unverified: return "clock"
            case .questions: return "questionmark.bubble"
            }
        }
    }
    let id: String
    let sessionId: String
    let turn: Int
    let kind: Kind
    let agent: String
    let tool: String
    let workspaceLabel: String
    let title: String
    let observedAt: TimeInterval
    let turnUnavailable: Bool?
    // For observed prompts only the badge expires. Log-only questions have no open/close signal.
    let expiresAt: TimeInterval
    var status: Status?

    struct Warning: Decodable, Sendable {
        let highestRisk: String
        let parseStatus: String
        let truncated: Bool

        var isDangerous: Bool { highestRisk == "danger" }

        func label(zh: Bool) -> String {
            var notes: [String] = []
            switch highestRisk {
            case "danger": notes.append(zh ? "高危命令" : "High risk")
            case "write": notes.append(zh ? "涉及写入" : "Writes data")
            case "unknown": notes.append(zh ? "未完全解析" : "Unparsed")
            default: break
            }
            if parseStatus != "complete" && highestRisk != "unknown" {
                notes.append(zh ? "解析不完整" : "Incomplete parse")
            }
            if truncated { notes.append(zh ? "已截断" : "Truncated") }
            return notes.joined(separator: " · ")
        }
    }

    let commandRisk: Warning?

    var canIgnore: Bool { kind != .question && status == .unverified }

    var section: Section {
        if kind == .question { return .questions }
        return status == .waiting && turnUnavailable != true ? .waiting : .unverified
    }

    func atTime(_ now: TimeInterval) -> Intervention? {
        guard turn > 0, !id.isEmpty, !sessionId.isEmpty, observedAt > 0, observedAt <= now else { return nil }
        guard expiresAt <= now else { return self }
        guard kind != .question else { return nil }
        var row = self
        row.status = .unverified
        return row
    }

    var agentName: String {
        switch agent {
        case "claude": return "Claude Code"
        case "antigravity": return "Antigravity"
        default: return agent.capitalized
        }
    }

    func label(zh: Bool) -> String {
        switch kind {
        case .permission:
            if section == .unverified {
                if tool.isEmpty { return zh ? "权限请求" : "Permission request" }
                return zh ? "\(tool) 权限请求" : "\(tool) permission request"
            }
            if tool.isEmpty { return zh ? "确认权限" : "Review permission" }
            return zh ? "确认 \(tool) 权限" : "Review \(tool) permission"
        case .input:
            if section == .unverified { return zh ? "输入请求" : "Input request" }
            return zh ? "等待输入" : "Input requested"
        case .question: return zh ? "仅有提问记录" : "Question in log"
        }
    }
}

// Keep the summary bounded without conflating a log question, an old prompt,
// and a request that is eligible for the status icon.
struct MenuQueue {
    let waiting: [Intervention]
    let reviews: [Intervention]
    let questions: [Intervention]
    let repeatedTurns: Set<String>
    let warningCount: Int

    init(_ rows: [Intervention]) {
        var active: [Intervention] = [], ordinary: [Intervention] = []
        var dangerous: [Intervention] = [], warnings: [Intervention] = []
        var questions: [Intervention] = []
        var turns = Set<String>(), repeated = Set<String>()
        for row in rows {
            if !turns.insert(row.turnKey).inserted { repeated.insert(row.turnKey) }
            switch row.section {
            case .waiting: active.append(row)
            case .unverified:
                if row.commandRisk?.isDangerous == true { dangerous.append(row) }
                else if row.commandRisk != nil { warnings.append(row) }
                else { ordinary.append(row) }
            case .questions: questions.append(row)
            }
        }
        self.waiting = active
        // Preserve newest-first ordering within each level, including after local expiry.
        self.reviews = dangerous + warnings + ordinary
        self.questions = questions
        self.repeatedTurns = repeated
        self.warningCount = dangerous.count + warnings.count
    }

    var preview: Intervention? {
        if !waiting.isEmpty { return nil }
        return reviews.first ?? questions.first
    }

    // The sticky title doubles as the group heading when nothing else competes for it.
    var singleGroupCount: Int? {
        guard waiting.isEmpty, warningCount == 0 else { return nil }
        if reviews.isEmpty { return questions.count }
        if questions.isEmpty { return reviews.count }
        return nil
    }

    func header(zh: Bool) -> String {
        if waiting.count > 1 {
            return zh ? "\(waiting.count) 条请求需介入" : "\(waiting.count) need your input"
        }
        if let first = waiting.first ?? preview { return first.section.title(zh: zh) }
        return zh ? "暂未收到提醒" : "No reminders"
    }
}

extension Intervention {
    var turnKey: String { "\(sessionId):\(turn)" }

    func matchesSearch(_ term: String) -> Bool {
        if [String(turn), "第 \(turn) 轮", "第\(turn)轮", "turn \(turn)"].contains(term.lowercased()) { return true }
        let words = [title, workspaceLabel, tool, agentName, label(zh: true), label(zh: false)]
        return words.contains { $0.localizedCaseInsensitiveContains(term) }
    }

    func stamp(precise: Bool, zh: Bool) -> String {
        let date = Date(timeIntervalSince1970: observedAt)
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: zh ? "zh_CN" : "en_US_POSIX")
        let calendar = Calendar.current
        let day: String
        if calendar.isDateInToday(date) { day = "" }
        else if calendar.isDate(date, equalTo: Date(), toGranularity: .year) { day = zh ? "M月d日 " : "MMM d " }
        else { day = zh ? "yyyy年M月d日 " : "MMM d, yyyy " }
        formatter.dateFormat = day + (precise ? "HH:mm:ss" : "HH:mm")
        return formatter.string(from: date)
    }

    func matches(_ row: Intervention) -> Bool {
        id == row.id && sessionId == row.sessionId && turn == row.turn
    }
}

struct MenuAttention: Decodable, Sendable {
    let ok: Bool
    let requests: [Intervention]
    let hasLiveEvents: Bool
}

// Keep only the identity for Undo. Restoring always reads fresh evidence.
struct RequestVisibility: Encodable, Sendable {
    let id: String
    let sessionId: String
    let turn: Int
    var ignored: Bool
}

struct UsageSummaryMetrics: Decodable, Sendable {
    let totalCostUsd: Double
    let totalRequests: Int
    let inputTokens: Int
    let outputTokens: Int
    let cacheReadTokens: Int
    let cacheWriteTokens: Int
    let reasoningTokens: Int
    let totalTokens: Int
    let cacheHitRate: Double
    let activeSessions: Int
    let activeDays: Int
    let avgEffectiveTps: Double?
    let timedRequests: Int?
}

struct UsageLiveSummary: Decodable, Sendable {
    let runningCount: Int
    let recentCount: Int
    let liveEffectiveTps: Double?
}

struct UsageLiveSession: Decodable, Identifiable, Sendable {
    var id: String { sessionId }
    let sessionId: String
    let agent: String
    let agentLabel: String
    let model: String
    let workspaceId: String
    let workspaceLabel: String
    let title: String
    let status: String
    let phase: String
    let lastActivityIso: String
    let ageSeconds: Int
    let requests: Int
    let totalTokens: Int
    let outputTokens: Int
    let costUsd: Double
    let recentTps: Double?
}

struct UsageQuotaItem: Decodable, Identifiable, Sendable {
    let id: String
    let agent: String
    let agentLabel: String
    let windowLabel: String
    let usedPercent: Double
    let remainingPercent: Double
    let resetsAtIso: String?
    let resetsInSeconds: Int?
    let observedAtIso: String?
    let stale: Bool
}

struct UsageActiveBlock: Decodable, Sendable {
    let id: String
    let startIso: String
    let endIso: String
    let isActive: Bool
    let remainingMinutes: Int
    let progressPct: Double
    let requests: Int
    let totalTokens: Int
    let cacheHitRate: Double
    let costUsd: Double
    let burnRateTokensPerHour: Int
    let burnRateCostPerHour: Double
    let avgEffectiveTps: Double?
    let models: [String]
    let agents: [String]
}

struct DailyPoint: Decodable, Identifiable, Sendable {
    var id: String { date }
    let date: String
    let label: String
    let tokens: Int
    let costUsd: Double
    let requests: Int
}

struct AgentBreakdown: Decodable, Identifiable, Sendable {
    var id: String { agent }
    let agent: String
    let label: String
    let requests: Int
    let sessions: Int
    let totalTokens: Int
    let cacheHitRate: Double
    let avgEffectiveTps: Double?
    let costUsd: Double
    let shareCost: Double
    let topModel: String
}

struct ModelBreakdown: Decodable, Identifiable, Sendable {
    var id: String { model }
    let model: String
    let agent: String
    let requests: Int
    let totalTokens: Int
    let cacheHitRate: Double
    let avgEffectiveTps: Double?
    let costUsd: Double
    let shareCost: Double
}

struct UsageSummaryPayload: Decodable, Sendable {
    let ok: Bool
    let scannedAt: String
    let currency: String
    let exchangeRates: [String: Double]
    let today: UsageSummaryMetrics
    let last7d: UsageSummaryMetrics
    let last30d: UsageSummaryMetrics
    let liveSummary: UsageLiveSummary?
    let liveSessions: [UsageLiveSession]?
    let quotas: [UsageQuotaItem]
    let activeBlock: UsageActiveBlock?
    let daily7: [DailyPoint]
    let byAgentToday: [AgentBreakdown]
    let byAgent7d: [AgentBreakdown]
    let byAgent30d: [AgentBreakdown]
    let topModelsToday: [ModelBreakdown]
    let topModels7d: [ModelBreakdown]
    let topModels30d: [ModelBreakdown]
}

// MARK: - Formatting Helpers

enum UsagePeriod: String, CaseIterable, Identifiable {
    case today, week = "7d", month = "30d"
    var id: String { rawValue }
    func label(zh: Bool) -> String {
        switch self {
        case .today: return zh ? "今天" : "Today"
        case .week: return zh ? "近 7 天" : "7d"
        case .month: return zh ? "近 30 天" : "30d"
        }
    }
}

enum StatusDisplayMode: String, CaseIterable, Identifiable {
    case activity
    case liveCostQuota
    case liveAndSpeed
    case costOnly
    case tokensOnly
    case iconOnly

    var id: String { rawValue }
    func label(zh: Bool) -> String {
        switch self {
        case .activity: return zh ? "活跃会话数" : "Active sessions"
        case .liveCostQuota: return zh ? "活跃数、费用、剩余额度" : "Live + cost + left"
        case .liveAndSpeed: return zh ? "活跃数、速度、费用" : "Live + tok/s + Cost"
        case .costOnly: return zh ? "仅今日费用" : "Cost only"
        case .tokensOnly: return zh ? "仅今日 Tokens" : "Tokens only"
        case .iconOnly: return zh ? "仅图标" : "Icon only"
        }
    }
}

enum UsageFmt {
    static func currencySymbol(_ code: String) -> String {
        switch code.uppercased() {
        case "CNY": return "¥"
        case "EUR": return "€"
        case "JPY": return "¥"
        default: return "$"
        }
    }

    static func cost(_ usd: Double, currency: String, rates: [String: Double], compact: Bool = false) -> String {
        let code = currency.uppercased()
        let fx = rates[code] ?? 1.0
        let val = usd * fx
        let sym = currencySymbol(code)
        if code == "JPY" {
            return "\(sym)\(Int(val.rounded()))"
        }
        if compact && val >= 100.0 {
            return String(format: "%@%.0f", sym, val)
        }
        if val > 0 && val < 0.01 {
            return String(format: "%@%.4f", sym, val)
        }
        return String(format: "%@%.2f", sym, val)
    }

    static func tokens(_ n: Int) -> String {
        let v = Double(max(0, n))
        if v >= 1_000_000_000 { return String(format: "%.2fB", v / 1_000_000_000) }
        if v >= 1_000_000 { return String(format: v >= 100_000_000 ? "%.1fM" : "%.2fM", v / 1_000_000) }
        if v >= 1_000 { return String(format: v >= 100_000 ? "%.0fK" : "%.1fK", v / 1_000) }
        return "\(max(0, n))"
    }

    static func count(_ n: Int) -> String {
        let f = NumberFormatter()
        f.numberStyle = .decimal
        return f.string(from: NSNumber(value: max(0, n))) ?? "\(n)"
    }

    static func tps(_ val: Double?) -> String {
        guard let v = val, v > 0 else { return "—" }
        return String(format: "~%.1f t/s", v)
    }

    static func age(_ sec: Int, zh: Bool) -> String {
        if sec <= 2 { return zh ? "刚刚" : "now" }
        if sec < 60 { return zh ? "\(sec) 秒前" : "\(sec)s ago" }
        if sec < 3600 { return zh ? "\(sec / 60) 分钟前" : "\(sec / 60)m ago" }
        if sec < 86400 { return zh ? "\(sec / 3600) 小时前" : "\(sec / 3600)h ago" }
        return zh ? "\(sec / 86400) 天前" : "\(sec / 86400)d ago"
    }

    static func phase(_ p: String, zh: Bool) -> String {
        switch p {
        case "bg_task": return zh ? "后台任务" : "Bg task"
        case "reasoning": return zh ? "思考中" : "Reasoning"
        case "tool_use": return zh ? "执行工具" : "Running tool"
        case "responding": return zh ? "生成中" : "Generating"
        default: return zh ? "活跃" : "Active"
        }
    }

    static func countdown(_ sec: Int?, zh: Bool) -> String {
        guard let s = sec else { return "—" }
        if s <= 0 { return zh ? "已重置" : "now" }
        let d = s / 86400
        let h = (s % 86400) / 3600
        let m = (s % 3600) / 60
        if d > 0 { return zh ? "\(d)天 \(h)时" : "\(d)d \(h)h" }
        if h > 0 { return zh ? "\(h)时 \(m)分" : "\(h)h \(m)m" }
        return zh ? "\(max(1, m))分" : "\(max(1, m))m"
    }

    static func parseDate(_ iso: String) -> Date? {
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        var dt = parser.date(from: iso)
        if dt == nil {
            parser.formatOptions = [.withInternetDateTime]
            dt = parser.date(from: iso)
        }
        return dt
    }

    static func hhmm(_ iso: String?) -> String {
        guard let iso, let date = parseDate(iso) else { return "—" }
        let out = DateFormatter()
        out.dateFormat = "HH:mm"
        return out.string(from: date)
    }

    static func agentColor(_ agent: String) -> Color {
        switch agent {
        case "antigravity": return Color.primary
        case "claude": return Color.orange
        case "codex": return Color.green
        default: return Color.blue
        }
    }
}

// MARK: - Store & Data Loader

struct AppLaunchConfig: Sendable {
    let repoRoot: String
    let host: String
    let port: Int
    let webPort: Int
    let pythonBin: String
    let serverPID: pid_t?
    let preferChinese: Bool
    let useChrome: Bool

    func url(_ path: String, web: Bool = false, query: [URLQueryItem] = []) -> URL? {
        guard ["127.0.0.1", "localhost"].contains(host),
              (1...65535).contains(port), (1...65535).contains(webPort) else { return nil }
        var parts = URLComponents()
        parts.scheme = "http"
        parts.host = host
        parts.port = web ? webPort : port
        parts.path = path
        if !query.isEmpty {
            parts.queryItems = query
            parts.percentEncodedQuery = parts.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
        }
        return parts.url
    }
}

private final class LocalRequests: NSObject, URLSessionTaskDelegate {
    static let session: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        cfg.urlCache = nil
        cfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        return URLSession(configuration: cfg, delegate: LocalRequests(), delegateQueue: nil)
    }()

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    static func get(_ url: URL?, timeout: Double = 2) async throws -> Data {
        guard let url else { throw URLError(.badURL) }
        let (data, response) = try await session.data(for: URLRequest(url: url, timeoutInterval: timeout))
        guard (response as? HTTPURLResponse)?.statusCode == 200 else { throw URLError(.badServerResponse) }
        return data
    }

    static func changeVisibility(_ change: RequestVisibility, config: AppLaunchConfig) async throws -> Bool {
        guard let url = config.url("/api/attention/ignore") else { throw URLError(.badURL) }
        var request = URLRequest(url: url, timeoutInterval: 8)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue("http://\(config.host):\(config.port)", forHTTPHeaderField: "Origin")
        request.httpBody = try JSONEncoder().encode(change)
        let (data, response) = try await session.data(for: request)
        let status = (response as? HTTPURLResponse)?.statusCode
        if status == 409 { return false }
        struct Result: Decodable {
            let ok: Bool
            let id: String
            let ignored: Bool
        }
        guard status == 200, let result = try? JSONDecoder().decode(Result.self, from: data),
              result.ok, result.id == change.id, result.ignored == change.ignored else {
            throw URLError(.badServerResponse)
        }
        return true
    }

    static func ready(_ config: AppLaunchConfig) async throws -> Bool {
        let data = try await get(config.url("/api/health", web: true))
        guard let health = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              health["ok"] as? Bool == true, health["schemaVersion"] != nil,
              health["sessionCount"] is Int else { return false }
        let html = try await get(config.url("/", web: true))
        return String(decoding: html, as: UTF8.self).contains("<title>Backread</title>")
    }
}

@MainActor
final class UsageMenuStore: ObservableObject {
    @Published private(set) var requests: [Intervention] = []
    @Published private(set) var attentionFailed = false
    @Published private(set) var hasLiveEvents: Bool?
    @Published var requestChanged = false
    @Published private(set) var changingRequest: String?
    @Published private(set) var ignoreFailed = false
    @Published private(set) var undoTarget: RequestVisibility?
    private var undoTimer: Timer?
    private var attentionTimer: Timer?
    private var priorityTimer: Timer?
    private var attentionRevision = 0

    var needsInput: Int {
        Set(requests.filter { $0.section == .waiting }.map(\.sessionId)).count
    }

    func checkAttention() {
        Task { await readAttention() }
    }

    @discardableResult
    private func readAttention() async -> Bool {
        attentionRevision += 1
        let revision = attentionRevision
        attentionTimer?.invalidate()
        let url = config.url("/api/attention", query: [URLQueryItem(name: "view", value: "menu")])
        do {
            let data = try await LocalRequests.get(url, timeout: 5)
            let result = try JSONDecoder().decode(MenuAttention.self, from: data)
            guard revision == attentionRevision else { return false }
            guard result.ok else { throw URLError(.badServerResponse) }
            updateRequests(result.requests)
            hasLiveEvents = result.hasLiveEvents
            attentionFailed = false
        } catch {
            guard revision == attentionRevision else { return false }
            updateRequests([])
            hasLiveEvents = nil
            attentionFailed = true
        }
        onStatusBarTextChanged?()
        let interval = requests.isEmpty ? 15.0 : 5.0
        attentionTimer = Timer.scheduledTimer(withTimeInterval: interval, repeats: false) { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                await self.readAttention()
            }
        }
        return !attentionFailed
    }

    // Independent of network polling so a slow response cannot prolong or re-light a badge.
    private func updateRequests(_ rows: [Intervention]) {
        priorityTimer?.invalidate()
        let now = Date().timeIntervalSince1970
        var ids = Set<String>()
        requests = rows.compactMap { $0.atTime(now) }.filter { ids.insert($0.id).inserted }
        guard let next = requests.filter({ $0.section != .unverified }).map(\.expiresAt).min() else { return }
        let timer = Timer(timeInterval: max(0.05, next - now), repeats: false) { [weak self] _ in
            Task { @MainActor in self?.refreshRequestAges() }
        }
        priorityTimer = timer
        RunLoop.main.add(timer, forMode: .common)
    }

    func refreshRequestAges() {
        updateRequests(requests)
        onStatusBarTextChanged?()
    }

    func openIntervention(_ request: Intervention) {
        guard changingRequest == nil, request.turnUnavailable != true else { return }
        openWeb("/sessions", query: [
            URLQueryItem(name: "session", value: request.sessionId),
            URLQueryItem(name: "turn", value: String(request.turn)),
            URLQueryItem(name: "attention", value: request.id)
        ], verifying: request)
    }

    func ignoreOnce(_ request: Intervention) {
        guard request.canIgnore, requests.contains(where: { $0.matches(request) && $0.canIgnore }) else { return }
        changeVisibility(RequestVisibility(id: request.id, sessionId: request.sessionId,
                                           turn: request.turn, ignored: true))
    }

    func undoIgnore() {
        guard var change = undoTarget else { return }
        change.ignored = false
        changeVisibility(change)
    }

    private func changeVisibility(_ change: RequestVisibility) {
        guard changingRequest == nil, !opening else { return }
        changingRequest = change.id
        ignoreFailed = false
        requestChanged = false
        Task {
            defer { changingRequest = nil }
            do {
                let applied = try await LocalRequests.changeVisibility(change, config: config)
                undoTimer?.invalidate()
                undoTarget = nil
                if !applied {
                    requestChanged = true
                } else if change.ignored {
                    updateRequests(requests.filter { $0.id != change.id })
                    undoTarget = change
                    let timer = Timer(timeInterval: 10, repeats: false) { [weak self] _ in
                        Task { @MainActor in
                            if self?.undoTarget?.id == change.id { self?.undoTarget = nil }
                        }
                    }
                    undoTimer = timer
                    RunLoop.main.add(timer, forMode: .common)
                }
                // Invalidate older GETs. Undo must never recreate a closed row locally.
                await readAttention()
            } catch {
                ignoreFailed = true
            }
        }
    }

    @Published var payload: UsageSummaryPayload?
    @Published var isLoading: Bool = false
    @Published var refreshFailed = false
    @Published var usingLocalLogs = false
    @Published var opening = false
    @Published var openFailed = false
    @Published var lastUpdated: Date?
    @Published var period: UsagePeriod {
        didSet { UserDefaults.standard.set(period.rawValue, forKey: "backread.menubar.period") }
    }
    @Published var showSettings: Bool = false
    @Published var hoveredDay: DailyPoint?

    @Published var currencyOverride: String {
        didSet {
            UserDefaults.standard.set(currencyOverride, forKey: "backread.menubar.currency")
            onStatusBarTextChanged?()
        }
    }
    @Published var displayMode: StatusDisplayMode {
        didSet {
            UserDefaults.standard.set(displayMode.rawValue, forKey: "backread.menubar.displayMode")
            onStatusBarTextChanged?()
        }
    }
    @Published var refreshIntervalSec: Int {
        didSet {
            UserDefaults.standard.set(refreshIntervalSec, forKey: "backread.menubar.refreshSec")
            rescheduleTimer()
        }
    }
    @Published var isZh: Bool {
        didSet {
            UserDefaults.standard.set(isZh, forKey: "backread.menubar.isZh")
            onStatusBarTextChanged?()
        }
    }

    let config: AppLaunchConfig
    var onStatusBarTextChanged: (() -> Void)?
    private var timer: Timer?

    init(config: AppLaunchConfig) {
        self.config = config
        self.period = UsagePeriod(rawValue: UserDefaults.standard.string(forKey: "backread.menubar.period") ?? "") ?? .today
        self.currencyOverride = UserDefaults.standard.string(forKey: "backread.menubar.currency") ?? ""
        let rawMode = UserDefaults.standard.string(forKey: "backread.menubar.displayMode") ?? StatusDisplayMode.activity.rawValue
        self.displayMode = StatusDisplayMode(rawValue: rawMode) ?? .activity
        let savedSec = UserDefaults.standard.integer(forKey: "backread.menubar.refreshSec")
        self.refreshIntervalSec = savedSec > 0 ? savedSec : 30
        if UserDefaults.standard.object(forKey: "backread.menubar.isZh") != nil {
            self.isZh = UserDefaults.standard.bool(forKey: "backread.menubar.isZh")
        } else {
            self.isZh = config.preferChinese
        }
        rescheduleTimer()
    }

    var effectiveCurrency: String {
        if !currencyOverride.isEmpty { return currencyOverride }
        return payload?.currency ?? "USD"
    }

    var exchangeRates: [String: Double] {
        payload?.exchangeRates ?? ["USD": 1.0, "CNY": 7.25, "EUR": 0.92, "JPY": 152.0]
    }

    var activeSummary: UsageSummaryMetrics? {
        guard let p = payload else { return nil }
        switch period {
        case .today: return p.today
        case .week: return p.last7d
        case .month: return p.last30d
        }
    }

    var activeAgents: [AgentBreakdown] {
        guard let p = payload else { return [] }
        switch period {
        case .today: return p.byAgentToday
        case .week: return p.byAgent7d
        case .month: return p.byAgent30d
        }
    }

    var activeModels: [ModelBreakdown] {
        guard let p = payload else { return [] }
        switch period {
        case .today: return p.topModelsToday
        case .week: return p.topModels7d
        case .month: return p.topModels30d
        }
    }

    // An old reminder is not evidence that the session is still blocked.
    // Offer the latest activity separately only when its timestamp is newer.
    var liveSessions: [UsageLiveSession] {
        let sessions = payload?.liveSessions ?? []
        guard !requests.isEmpty else { return sessions }
        let bySession = Dictionary(grouping: requests, by: \.sessionId)
        return sessions.filter { session in
            guard let rows = bySession[session.id] else { return true }
            guard !rows.contains(where: { $0.section == .waiting }),
                  let last = UsageFmt.parseDate(session.lastActivityIso),
                  let latestPrompt = rows.map(\.observedAt).max() else { return false }
            return last.timeIntervalSince1970 > latestPrompt
        }
    }

    var runningCount: Int {
        let count = payload?.liveSummary?.runningCount ?? 0
        guard count > 0, !requests.isEmpty else { return count }
        let visible = Set(liveSessions.map(\.id))
        let hidden = (payload?.liveSessions ?? []).filter { $0.status == "running" && !visible.contains($0.id) }
        return max(0, count - hidden.count)
    }

    func openActivity() {
        openWeb("/", query: [URLQueryItem(name: "view", value: "activity")])
    }

    func statusBarLabel() -> String {
        if needsInput > 0 { return displayMode == .iconOnly ? "" : String(needsInput) }
        if refreshFailed { return displayMode == .iconOnly ? "" : "—" }
        guard let p = payload else {
            return displayMode == .iconOnly ? "" : "…"
        }
        let costTxt = UsageFmt.cost(p.today.totalCostUsd, currency: effectiveCurrency, rates: exchangeRates, compact: true)
        let livePrefix = runningCount > 0 ? "●\(runningCount) · " : ""

        switch displayMode {
        case .activity:
            return runningCount > 0 ? String(runningCount) : ""
        case .iconOnly:
            return ""
        case .costOnly:
            return costTxt
        case .tokensOnly:
            return UsageFmt.tokens(p.today.totalTokens)
        case .liveAndSpeed:
            if runningCount > 0, let tps = p.liveSummary?.liveEffectiveTps {
                return "\(livePrefix)\(Int(tps.rounded())) t/s · \(costTxt)"
            }
            return "\(livePrefix)\(costTxt)"
        case .liveCostQuota:
            if let q = p.quotas.first(where: { !$0.stale }) {
                let left = Int(q.remainingPercent.rounded())
                return "\(livePrefix)\(costTxt) · " + (isZh ? "余\(left)%" : "\(left)% left")
            }
            return "\(livePrefix)\(costTxt)"
        }
    }

    func rescheduleTimer() {
        timer?.invalidate()
        let interval = TimeInterval(max(10, refreshIntervalSec))
        timer = Timer.scheduledTimer(withTimeInterval: interval, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.refresh(force: false)
            }
        }
    }

    func refreshIfStale() {
        requestChanged = false
        ignoreFailed = false
        refreshRequestAges()
        checkAttention()
        if let last = lastUpdated, Date().timeIntervalSince(last) < 8.0 {
            return
        }
        refresh(force: false)
    }

    func refresh(force: Bool) {
        if force { checkAttention() }
        guard !isLoading else { return }
        isLoading = true
        Task {
            defer {
                isLoading = false
                onStatusBarTextChanged?()
            }
            do {
                let query = force ? [URLQueryItem(name: "refresh", value: "1")] : []
                let data = try await LocalRequests.get(config.url("/api/usage/summary", query: query), timeout: 10)
                let result = try JSONDecoder().decode(UsageSummaryPayload.self, from: data)
                guard result.ok else { throw URLError(.badServerResponse) }
                payload = result
                usingLocalLogs = false
            } catch {
                // Only a manually launched monitor may scan the default home independently.
                guard config.serverPID == nil, (error as? URLError)?.code == .cannotConnectToHost else {
                    refreshFailed = true
                    return
                }
                let cfg = config
                do {
                    payload = try await Task.detached(priority: .utility) {
                        try Self.readLocalUsage(config: cfg, force: force)
                    }.value
                    usingLocalLogs = true
                } catch {
                    refreshFailed = true
                    return
                }
            }
            refreshFailed = false
            lastUpdated = Date()
        }
    }

    func openWeb(_ path: String, query: [URLQueryItem] = [], verifying request: Intervention? = nil) {
        guard !opening else { return }
        let lang = URLQueryItem(name: "lang", value: isZh ? "zh-CN" : "en")
        guard let url = config.url(path, web: true, query: query + [lang]) else {
            openFailed = true
            return
        }
        opening = true
        openFailed = false
        requestChanged = false
        Task {
            defer { opening = false }
            do {
                guard try await ensureWebReady() else {
                    openFailed = true
                    return
                }
                if let request {
                    guard await readAttention(), requests.contains(where: {
                        $0.matches(request) && $0.turnUnavailable != true
                    }) else {
                        requestChanged = !attentionFailed
                        return
                    }
                }
                if config.useChrome, let chrome = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.google.Chrome") {
                    _ = try await NSWorkspace.shared.open([url], withApplicationAt: chrome, configuration: .init())
                } else {
                    openFailed = !NSWorkspace.shared.open(url)
                }
            } catch {
                openFailed = true
            }
        }
    }

    private func ensureWebReady() async throws -> Bool {
        do {
            return try await LocalRequests.ready(config)
        } catch let error as URLError where error.code == .cannotConnectToHost
            && config.serverPID == nil && config.port == config.webPort {
            // A standalone monitor can start the dashboard on an explicit click.
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: "/bin/bash")
            proc.arguments = ["\(config.repoRoot)/scripts/dev.sh", "--prod", "--no-menubar",
                              "--host", config.host, "--port", String(config.port)]
            proc.currentDirectoryURL = URL(fileURLWithPath: config.repoRoot)
            proc.standardOutput = FileHandle.nullDevice
            proc.standardError = FileHandle.nullDevice
            try proc.run()
            for _ in 0..<100 {
                guard proc.isRunning else { return false }
                try await Task.sleep(nanoseconds: 250_000_000)
                if (try? await LocalRequests.ready(config)) == true { return true }
            }
            return false
        }
    }

    func openFullDashboard() {
        openWeb("/", query: [
            URLQueryItem(name: "view", value: "usage"),
            URLQueryItem(name: "range", value: period.rawValue),
            URLQueryItem(name: "currency", value: effectiveCurrency)
        ])
    }

    func openSession(_ sessionId: String) {
        openWeb("/sessions", query: [URLQueryItem(name: "session", value: sessionId),
                                    URLQueryItem(name: "turn", value: "latest")])
    }

    private nonisolated static func readLocalUsage(config: AppLaunchConfig, force: Bool) throws -> UsageSummaryPayload {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: config.pythonBin)
        proc.arguments = ["-B", "-m", "lens_data.usage_stats", "--summary-json"] + (force ? ["--refresh"] : [])
        proc.currentDirectoryURL = URL(fileURLWithPath: config.repoRoot)
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = FileHandle.nullDevice
        try proc.run()
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        proc.waitUntilExit()
        guard proc.terminationStatus == 0 else { throw URLError(.cannotLoadFromNetwork) }
        return try JSONDecoder().decode(UsageSummaryPayload.self, from: data)
    }
}

// MARK: - Menu bar overview

struct UsagePopoverView: View {
    @ObservedObject var store: UsageMenuStore
    let onQuit: () -> Void
    @State private var showAll = false
    @State private var showDetails = false
    @State private var hoveredSession: String?

    private var zh: Bool { store.isZh }

    @State private var expanded: Intervention.Section?
    @State private var query = ""
    @State private var limit = 6
    @State private var showUsage = false
    @State private var bodyHeight: CGFloat = 210
    @State private var scrolledDown = false

    var body: some View {
        let queue = MenuQueue(store.requests)
        let expandedIsEmpty = (expanded == .unverified && queue.reviews.isEmpty)
            || (expanded == .questions && queue.questions.isEmpty)
        VStack(spacing: 0) {
            headerBar
            Divider()
            feedback
            ScrollViewReader { scroll in
                if !store.showSettings {
                    attentionBar(queue, scroll: scroll)
                }
                ScrollView {
                    VStack(alignment: .leading, spacing: store.showSettings ? 16 : 10) {
                        if store.showSettings {
                            settingsPanel
                        } else {
                            requestList(queue)
                            if store.refreshFailed {
                                Label(store.payload == nil
                                      ? (zh ? "无法读取用量，请重试。" : "Usage unavailable. Try refreshing.")
                                      : (zh ? "用量刷新失败，以下是上次的记录。" : "Usage unavailable. Showing the last snapshot."),
                                      systemImage: "exclamationmark.triangle")
                                    .foregroundStyle(.secondary)
                            }
                            if let summary = store.activeSummary {
                                let sessions = store.liveSessions
                                if !sessions.isEmpty {
                                    liveSessionsCard(sessions)
                                    Divider()
                                }
                                usageOverview(summary)
                                    .id("usage")
                            } else if store.isLoading {
                                ProgressView(zh ? "正在读取本机用量…" : "Reading local usage…")
                                    .controlSize(.small)
                                    .frame(maxWidth: .infinity)
                                    .padding(.vertical, 12)
                            } else {
                                Button(zh ? "重试" : "Retry") { store.refresh(force: true) }
                            }
                        }
                    }
                    .font(.system(size: 12))
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 16)
                    .padding(.top, store.showSettings ? 16 : 2)
                    .padding(.bottom, 12)
                    .id("top")
                    .onGeometryChange(for: CGFloat.self, of: { ceil($0.size.height) }) { height in
                        bodyHeight = height
                    }
                    .onGeometryChange(for: Bool.self, of: { $0.frame(in: .named("menu")).minY < -32 }) {
                        scrolledDown = $0
                    }
                }
                .coordinateSpace(name: "menu")
                .frame(height: min(bodyHeight, store.showSettings ? 416 : 378))
                .onChange(of: expanded) { if expanded == nil { scroll.scrollTo("top", anchor: .top) } }
                .onChange(of: store.showSettings) { scroll.scrollTo("top", anchor: .top) }
                .onChange(of: showUsage) { if showUsage { scroll.scrollTo("usage", anchor: .top) } }
                // AppKit keeps the hosting view alive when a transient popover closes.
                // Reset only this popover, not a picker or another child popover.
                .onReceive(NotificationCenter.default.publisher(for: NSPopover.didCloseNotification)) { note in
                    guard let controller = (note.object as? NSPopover)?.contentViewController
                            as? NSHostingController<UsagePopoverView>, controller.rootView.store === store else { return }
                    display(nil)
                    showUsage = false
                    showDetails = false
                    showAll = false
                    hoveredSession = nil
                    store.showSettings = false
                    scroll.scrollTo("top", anchor: .top)
                }
            }
            if store.openFailed {
                Label(zh ? "网页暂时不可用。请检查本机服务后重试。" : "Page unavailable. Check the local server and try again.",
                      systemImage: "exclamationmark.triangle")
                    .font(.callout)
                    .padding(12)
            }
            Divider()
            footerBar
        }
        .frame(width: 380)
        .fixedSize(horizontal: false, vertical: true)
        .background(Color(nsColor: .windowBackgroundColor))
        .onChange(of: expandedIsEmpty) { if expandedIsEmpty { display(nil) } }
    }

    @ViewBuilder private var feedback: some View {
        if store.undoTarget != nil || store.ignoreFailed || store.requestChanged {
            HStack(spacing: 8) {
                if store.ignoreFailed {
                    Text(zh ? "未能更新提醒，请重试。" : "Couldn’t update this reminder. Try again.")
                } else if store.requestChanged {
                    Text(zh ? "请求状态已变化，或暂时无法核实原轮次。" : "The request changed or its turn could not be verified.")
                } else if let target = store.undoTarget {
                    Text(zh ? "已忽略第 \(target.turn) 轮的这次请求。" : "Ignored this request on turn \(target.turn).")
                }
                Spacer(minLength: 0)
                if store.undoTarget != nil {
                    Button(zh ? "撤销" : "Undo") { store.undoIgnore() }
                        .buttonStyle(.link)
                        .fixedSize()
                        .disabled(store.changingRequest != nil || store.opening)
                }
            }
            .font(.callout)
            .padding(.horizontal, 16)
            .padding(.vertical, 10)
            Divider()
        }
    }

    private func attentionBar(_ queue: MenuQueue, scroll: ScrollViewProxy) -> some View {
        let failed = store.attentionFailed
        let checking = !failed && store.hasLiveEvents == nil
        let first = queue.waiting.first ?? queue.preview
        let heading = failed ? (zh ? "暂时无法核对提醒" : "Reminders unavailable")
            : checking ? (zh ? "正在核对提醒…" : "Checking reminders…") : queue.header(zh: zh)
        let symbol = failed ? "antenna.radiowaves.left.and.right.slash" : first?.section.symbol ?? "tray"
        let count = expanded != nil ? queue.singleGroupCount : nil
        return HStack(spacing: 8) {
            if let active = queue.waiting.first {
                Button { scroll.scrollTo(active.id, anchor: .top) } label: {
                    Label(heading, systemImage: scrolledDown ? "arrow.up" : symbol)
                        .font(.body.weight(.semibold))
                        .padding(.vertical, 4)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .help(zh ? "回到需要介入的请求" : "Jump to requests needing your input")
            } else {
                Label(heading + (count.map { " \($0)" } ?? ""), systemImage: symbol)
                    .font(.body.weight(first == nil ? .regular : .medium))
                    .foregroundStyle(.secondary)
            }
            Spacer(minLength: 0)
            if failed {
                Button(zh ? "重试" : "Retry") { store.checkAttention() }.buttonStyle(.link)
            } else if let expanded {
                Button { display(nil) } label: {
                    Label(zh ? "收起" : "Collapse", systemImage: "chevron.up")
                        .padding(.vertical, 4)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .foregroundStyle(.secondary)
                .help(zh ? "收起\(expanded.title(zh: true))" : "Collapse \(expanded.title(zh: false))")
                Divider().frame(height: 13)
            }
            Button { store.openActivity() } label: {
                HStack(spacing: 3) {
                    Text(zh ? "活动记录" : "Activity")
                    Image(systemName: "arrow.up.right").accessibilityHidden(true)
                }
                .fixedSize()
                .padding(.vertical, 4)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .foregroundStyle(.secondary)
            .disabled(store.opening)
        }
        .font(.system(size: 12))
        .padding(.horizontal, 16)
        .padding(.vertical, 8)
    }

    private func display(_ group: Intervention.Section?) {
        expanded = group
        query = ""
        limit = 6
    }

    @ViewBuilder private func requestList(_ queue: MenuQueue) -> some View {
        let preview = queue.preview?.section == expanded ? nil : queue.preview
        let hasMore = queue.reviews.count + queue.questions.count > (preview == nil ? 0 : 1)
        let needsGroupButtons = hasMore && (expanded == nil || queue.singleGroupCount == nil)
        if !store.requests.isEmpty {
            VStack(alignment: .leading, spacing: 4) {
                ForEach(queue.waiting) { request in
                    requestRow(request, precise: queue.repeatedTurns.contains(request.turnKey))
                        .id(request.id)
                }
                if let preview {
                    requestRow(preview, precise: queue.repeatedTurns.contains(preview.turnKey))
                }
                if needsGroupButtons {
                    ViewThatFits(in: .horizontal) {
                        HStack(spacing: 14) {
                            groupButtons(queue, preview: preview)
                        }.fixedSize()
                        VStack(alignment: .leading, spacing: 2) {
                            groupButtons(queue, preview: preview)
                        }
                    }
                }
                if let expanded {
                    let rows = expanded == .questions ? queue.questions : queue.reviews
                    reviewList(rows, queue: queue)
                }
            }
            Divider()
        }
    }

    @ViewBuilder private func groupButtons(_ queue: MenuQueue, preview: Intervention?) -> some View {
        let reviews = queue.reviews.dropFirst(preview?.section == .unverified ? 1 : 0)
        let questions = queue.questions.count - (preview?.section == .questions ? 1 : 0)
        if !reviews.isEmpty {
            groupButton(.unverified, count: reviews.count, hasPreview: preview?.section == .unverified,
                        warnings: queue.warningCount - (preview?.commandRisk != nil ? 1 : 0),
                        danger: reviews.first?.commandRisk?.isDangerous == true)
        }
        if questions > 0 {
            groupButton(.questions, count: questions, hasPreview: preview?.section == .questions)
        }
    }

    private func groupButton(_ section: Intervention.Section, count: Int, hasPreview: Bool,
                             warnings: Int = 0, danger: Bool = false) -> some View {
        let opened = expanded == section
        let label = hasPreview ? (zh ? "另有 \(count) 条\(section.title(zh: true))" : "\(count) more")
            : "\(section.title(zh: zh)) \(count)"
        let warning = danger ? (zh ? "含高危命令" : "Includes high risk")
            : (zh ? "风险提示 \(warnings)" : "\(warnings) flagged")
        return Button {
            display(opened ? nil : section)
        } label: {
            HStack(spacing: 5) {
                Image(systemName: opened ? "chevron.down" : "chevron.right")
                    .font(.system(size: 10, weight: .medium))
                Text(label)
                if warnings > 0 {
                    Text("· " + warning)
                }
            }
            .font(.system(size: 12, weight: .medium))
            .padding(.vertical, 6)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .foregroundStyle(.secondary)
        .accessibilityLabel((hasPreview && !zh ? section.title(zh: false) + " · " : "") + label
            + (warnings > 0 ? " · " + warning : ""))
        .accessibilityValue(opened ? (zh ? "已展开" : "Expanded") : (zh ? "已收起" : "Collapsed"))
    }

    @ViewBuilder private func reviewList(_ rows: [Intervention], queue: MenuQueue) -> some View {
        let term = query.trimmingCharacters(in: .whitespacesAndNewlines)
        let filtered = term.isEmpty ? rows : rows.filter { $0.matchesSearch(term) }
        if rows.count > 6 || !query.isEmpty {
            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                TextField(zh ? "搜索标题、项目、工具或轮次" : "Search title, project, tool or turn", text: $query)
                    .textFieldStyle(.plain)
                    .onChange(of: query) { limit = 6 }
                if !query.isEmpty {
                    Text(String(filtered.count)).foregroundStyle(.secondary)
                    Button { query = "" } label: {
                        Label(zh ? "清除搜索" : "Clear search", systemImage: "xmark.circle.fill")
                    }
                    .buttonStyle(.plain)
                    .labelStyle(.iconOnly)
                }
            }
            .padding(7)
            .background(Color.primary.opacity(0.05), in: RoundedRectangle(cornerRadius: 7))
        }
        if filtered.isEmpty {
            Text(zh ? "没有匹配的记录" : "No matching records").foregroundStyle(.secondary)
                .padding(.vertical, 8)
        }
        ForEach(filtered.prefix(limit)) { row in
            requestRow(row, precise: queue.repeatedTurns.contains(row.turnKey))
        }
        if filtered.count > limit {
            Button(zh ? "显示更多 · 还剩 \(filtered.count - limit) 条" : "Show more · \(filtered.count - limit) left") {
                limit += 12
            }
            .buttonStyle(.borderless)
            .padding(.vertical, 4)
        }
    }

    private var headerBar: some View {
        HStack(spacing: 12) {
            Image(nsImage: backreadMark)
                .accessibilityHidden(true)
            Text("Backread").font(.system(size: 15, weight: .semibold))
            Spacer()
            if store.isLoading {
                ProgressView().controlSize(.small)
            } else if let updated = store.lastUpdated {
                HStack(spacing: 4) {
                    Text(store.usingLocalLogs ? (zh ? "本机日志" : "Local logs") : (zh ? "用量更新" : "Usage"))
                    Text(updated, style: .time)
                }
                .font(.system(size: 12))
                .foregroundStyle(.secondary)
            }
            Button { store.refresh(force: true) } label: {
                Label(zh ? "立即同步" : "Sync logs", systemImage: "arrow.clockwise")
                    .frame(width: 20, height: 22)
            }
            .disabled(store.isLoading)
            .help(zh ? "立即同步" : "Sync logs")
            Button { store.showSettings.toggle() } label: {
                Label(store.showSettings ? (zh ? "返回" : "Back") : (zh ? "显示设置" : "Display settings"),
                      systemImage: store.showSettings ? "xmark" : "gearshape")
                    .frame(width: 20, height: 22)
            }
            .help(store.showSettings ? (zh ? "返回" : "Back") : (zh ? "显示设置" : "Display settings"))
        }
        .labelStyle(.iconOnly)
        .buttonStyle(.borderless)
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
    }

    private func requestRow(_ request: Intervention, precise: Bool) -> some View {
        let active = request.section == .waiting
        let turn = zh ? "第 \(request.turn) 轮" : "Turn \(request.turn)"
        let stamp = request.stamp(precise: precise, zh: zh)
        let workspace = request.workspaceLabel == "Unbound workspace" ? "" : request.workspaceLabel
        let context = [request.agentName, workspace].filter { !$0.isEmpty }.joined(separator: " · ")
        let purpose = request.label(zh: zh)
        let title = request.title.isEmpty ? purpose : request.title
        let details = [context, purpose == title ? "" : purpose, stamp].filter { !$0.isEmpty }.joined(separator: " · ")
        let warning = request.commandRisk?.label(zh: zh) ?? ""
        return HStack(spacing: 6) {
            if request.turnUnavailable == true {
                VStack(alignment: .leading, spacing: 3) {
                    Text(zh ? "原轮次无法核实" : "Original turn unavailable").font(.body.weight(.medium))
                    Text("\(request.agentName) · \(turn) · \(stamp)").foregroundStyle(.secondary)
                    Text(zh ? "请在原应用核对" : "Check the agent app").foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.vertical, 6)
                .accessibilityElement(children: .combine)
            } else {
                Button { store.openIntervention(request) } label: {
                    HStack(spacing: 9) {
                        VStack(alignment: .leading, spacing: 3) {
                            HStack(alignment: .firstTextBaseline, spacing: 5) {
                                Text(title)
                                    .font(.body.weight(active ? .semibold : .medium))
                                    .lineLimit(1)
                                Spacer(minLength: 0)
                                if !active {
                                    HStack(spacing: 3) {
                                        Text(turn)
                                        Image(systemName: "arrow.up.right").font(.system(size: 10))
                                    }
                                    .foregroundStyle(.secondary)
                                    .fixedSize()
                                }
                            }
                            ViewThatFits(in: .horizontal) {
                                Text(details).fixedSize()
                                VStack(alignment: .leading, spacing: 3) {
                                    Text(context).lineLimit(1).truncationMode(.middle)
                                    HStack(spacing: 6) {
                                        if purpose != title {
                                            Text(purpose).lineLimit(1).truncationMode(.middle)
                                        }
                                        Text(stamp).monospacedDigit().fixedSize()
                                    }
                                }
                            }
                            .foregroundStyle(.secondary)
                            if !warning.isEmpty {
                                Label(warning, systemImage: "exclamationmark.triangle")
                                    .fontWeight(.medium)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        if active {
                            HStack(spacing: 4) {
                                Text(zh ? "查看\(turn)" : "View turn \(request.turn)")
                                Image(systemName: "arrow.up.right").font(.system(size: 10))
                            }
                            .fontWeight(.medium)
                            .fixedSize()
                            .padding(.horizontal, 10)
                            .padding(.vertical, 6)
                            .foregroundStyle(Color(nsColor: .windowBackgroundColor))
                            .background(Color.primary, in: Capsule())
                        }
                    }
                    .padding(.vertical, 6)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .background(Color.primary.opacity(hoveredSession == request.id ? 0.075 : 0),
                            in: RoundedRectangle(cornerRadius: 7))
                .onHover { hoveredSession = $0 ? request.id : nil }
                .help("\(title)\n\(details)")
                .accessibilityLabel([title, details, turn, warning].filter { !$0.isEmpty }.joined(separator: " · "))
                .accessibilityHint(zh ? "打开原轮次，回原应用处理" : "Open original turn. Respond in the agent app.")
            }
            if request.canIgnore {
                Divider().frame(height: 22)
                Button { store.ignoreOnce(request) } label: {
                    Text(zh ? "忽略本次" : "Ignore once")
                        .fixedSize()
                        .padding(.horizontal, 4)
                        .padding(.vertical, 9)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .foregroundStyle(.secondary)
                .help(zh ? "仅隐藏这条提醒，不影响后续请求。" :
                    "Hide this reminder. Future requests will still appear.")
                .accessibilityLabel((zh ? "忽略本次" : "Ignore once") + " · \(context) · \(turn) · \(request.tool) · \(stamp)")
            }
        }
        .padding(.horizontal, 8)
        .disabled(store.opening || store.changingRequest != nil)
    }

    private func liveSessionsCard(_ sessions: [UsageLiveSession]) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 8) {
                Text(zh ? "最近会话" : "Recent sessions").font(.body.weight(.semibold))
                if !store.refreshFailed && store.runningCount > 0 {
                    Text(zh ? "\(store.runningCount) 个活跃" : "\(store.runningCount) active")
                        .foregroundStyle(.secondary)
                }
                Spacer()
                if sessions.count > 3 {
                    Button { showAll.toggle() } label: {
                        Text(showAll ? (zh ? "收起" : "Show less") :
                            (zh ? "查看全部 \(sessions.count)" : "Show all \(sessions.count)"))
                            .frame(minWidth: zh ? 64 : 80, alignment: .trailing)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .foregroundStyle(.secondary)
                }
            }
            .padding(.bottom, 4)
            ForEach(sessions.prefix(showAll ? sessions.count : 3)) { session in
                sessionButton(session)
            }
        }
    }

    private func sessionButton(_ s: UsageLiveSession) -> some View {
        let active = s.status == "running" && !store.refreshFailed
        let status = store.refreshFailed ? (zh ? "上次记录" : "Snapshot") :
            (active ? UsageFmt.phase(s.phase, zh: zh) : UsageFmt.age(s.ageSeconds, zh: zh))
        return Button {
            store.openSession(s.sessionId)
        } label: {
            HStack(spacing: 8) {
                VStack(alignment: .leading, spacing: 3) {
                    Text(s.title.isEmpty ? s.agentLabel : s.title)
                        .font(.body.weight(.medium)).lineLimit(1)
                    Text("\(s.agentLabel) · \(s.workspaceLabel)")
                        .foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
                }
                Spacer(minLength: 0)
                Text(status)
                    .foregroundStyle(active ? Color.primary : Color.secondary)
                    .fixedSize()
                Image(systemName: "arrow.up.right")
                    .foregroundStyle(.secondary)
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 6)
            .background(Color.primary.opacity(hoveredSession == s.id ? 0.075 : 0),
                        in: RoundedRectangle(cornerRadius: 6))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(store.opening)
        .onHover { hovering in hoveredSession = hovering ? s.id : nil }
        .help("\(s.title)\n\(s.model) · \(UsageFmt.tokens(s.totalTokens)) · \(UsageFmt.cost(s.costUsd, currency: store.effectiveCurrency, rates: store.exchangeRates))")
        .accessibilityHint(zh ? "在浏览器中查看最新一轮" : "Open latest turn in browser")
    }

    private func usageOverview(_ summary: UsageSummaryMetrics) -> some View {
        let cost = UsageFmt.cost(summary.totalCostUsd, currency: store.effectiveCurrency, rates: store.exchangeRates)
        let period = store.period.label(zh: zh)
        let title = zh ? (store.period == .today ? "今日用量" : "\(period)用量") : "Usage · \(period)"
        let low = store.payload?.quotas.filter { !$0.stale && $0.usedPercent >= 85 }
            .min { $0.remainingPercent < $1.remainingPercent }
        return VStack(alignment: .leading, spacing: 10) {
            Button { showUsage.toggle() } label: {
                HStack(spacing: 6) {
                    Image(systemName: showUsage ? "chevron.down" : "chevron.right")
                        .font(.system(size: 10, weight: .medium))
                    Text(title).font(.body.weight(.medium))
                    Spacer(minLength: 4)
                    if !showUsage {
                        Text("≈ \(cost) · \(UsageFmt.tokens(summary.totalTokens)) Tokens")
                            .foregroundStyle(.secondary)
                            .monospacedDigit()
                            .lineLimit(1)
                    }
                }
                .padding(.vertical, 5)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityValue(showUsage ? (zh ? "已展开" : "Expanded") : (zh ? "已收起" : "Collapsed"))
            if let low, !store.refreshFailed, !showUsage {
                let left = Int(low.remainingPercent.rounded())
                Text("\(low.agentLabel) · \(low.windowLabel) " + (zh ? "剩余 \(left)%" : "\(left)% left"))
                    .foregroundStyle(.secondary)
            }
            if showUsage {
                usageSection(summary)
                if let quotas = store.payload?.quotas, !quotas.isEmpty {
                    quotaCard(quotas)
                }
                DisclosureGroup(isExpanded: $showDetails) {
                    VStack(spacing: 12) {
                        if !store.refreshFailed, let block = store.payload?.activeBlock { blockCard(block) }
                        if let daily = store.payload?.daily7, !daily.isEmpty { sparklineCard(daily) }
                        agentsSection(store.activeAgents)
                        if !store.activeModels.isEmpty { modelsSection(store.activeModels) }
                    }
                    .padding(.top, 8)
                } label: {
                    Text(zh ? "趋势与用量明细" : "Trends and breakdown")
                        .font(.body.weight(.medium))
                }
            }
        }
    }

    private func usageSection(_ s: UsageSummaryMetrics) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text(zh ? "时间范围" : "Date range").foregroundStyle(.secondary)
                Spacer()
                Picker(zh ? "时间范围" : "Date range", selection: $store.period) {
                    ForEach(UsagePeriod.allCases) { p in
                        Text(p.label(zh: zh)).tag(p)
                    }
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .frame(width: 204)
            }
            HStack(spacing: 12) {
                metric(zh ? "预估成本" : "Est. cost",
                       UsageFmt.cost(s.totalCostUsd, currency: store.effectiveCurrency, rates: store.exchangeRates))
                metric(zh ? "请求数" : "Requests", UsageFmt.count(s.totalRequests))
                metric("Tokens", UsageFmt.tokens(s.totalTokens))
            }
            HStack {
                Text(zh ? "\(s.activeSessions) 个会话" : "\(s.activeSessions) sessions")
                Spacer()
                Text((zh ? "缓存命中率 " : "Cache hit ") + String(format: "%.1f%%", s.cacheHitRate))
                if let tps = s.avgEffectiveTps {
                    Spacer()
                    Text(UsageFmt.tps(tps))
                        .help(zh ? "所选时段的回合均速" : "Average turn speed for this period")
                }
            }
            .foregroundStyle(.secondary)
        }
    }

    private func metric(_ label: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(label).foregroundStyle(.secondary)
            Text(value).font(.system(size: 17, weight: .semibold)).monospacedDigit()
                .lineLimit(1).minimumScaleFactor(0.75)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .combine)
    }

    private var settingsPanel: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(zh ? "显示设置" : "Display settings").font(.body.weight(.semibold))
            LabeledContent(zh ? "菜单栏" : "Menu bar") {
                Picker(zh ? "菜单栏显示" : "Menu bar display", selection: $store.displayMode) {
                    ForEach(StatusDisplayMode.allCases) { m in Text(m.label(zh: zh)).tag(m) }
                }
                .labelsHidden()
                .frame(width: 190)
            }
            Text(zh ? "空间不足时仅显示图标。悬停可查看摘要。" :
                "When space is tight, hover over the icon for a summary.")
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Divider()
            LabeledContent(zh ? "显示币种" : "Currency") {
                Picker(zh ? "显示币种" : "Currency", selection: $store.currencyOverride) {
                    Text(zh ? "跟随服务" : "Server default").tag("")
                    ForEach(["USD", "CNY", "EUR", "JPY"], id: \.self) { c in Text(c).tag(c) }
                }
                .labelsHidden()
                .frame(width: 160)
            }
            LabeledContent(zh ? "语言" : "Language") {
                Picker(zh ? "语言" : "Language", selection: $store.isZh) {
                    Text("English").tag(false)
                    Text("简体中文").tag(true)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .frame(width: 190)
            }
            LabeledContent(zh ? "自动刷新" : "Auto refresh") {
                Picker(zh ? "自动刷新" : "Auto refresh", selection: $store.refreshIntervalSec) {
                    Text("15s").tag(15)
                    Text("30s").tag(30)
                    Text("60s").tag(60)
                    Text("5m").tag(300)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .frame(width: 190)
            }
            Divider()
            Text(zh ? "待处理请求" : "Requests").font(.body.weight(.semibold))
            Text(store.attentionFailed ? (zh ? "暂时无法核对" : "Check unavailable") :
                 store.hasLiveEvents == true ? (zh ? "等待 6 秒后提醒。3 分钟后转入「待核实」，不再计入角标。收到结束信号后自动移除。" :
                    "Alerts start after 6 seconds. After 3 minutes, requests move to Needs verification without a badge until a closing event arrives.") :
                 (zh ? "近期未读到观察事件。可在网页「配置 → Hooks」检查。" :
                    "No recent observer events. Check Config → Hooks in the web app."))
                .foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            Text(zh ? "本机服务" : "Local server").font(.body.weight(.semibold))
            Text("localhost:\(String(store.config.webPort))")
                .monospacedDigit()
            Text(store.config.serverPID != nil ?
                 (zh ? "菜单栏随服务启动和关闭。单独退出菜单栏不影响网页。" :
                    "The menu bar follows the server. Quitting it leaves the web app running.") :
                 (zh ? "独立模式下，服务关闭后仍可读取本机用量。" :
                    "This standalone monitor can read local usage while the server is offline."))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private func quotaCard(_ quotas: [UsageQuotaItem]) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(quotas) { q in
                let barColor: Color = q.stale || store.refreshFailed ? .secondary : q.usedPercent >= 85 ? .red : (q.usedPercent >= 65 ? .orange : .green)
                VStack(alignment: .leading, spacing: 5) {
                    HStack {
                        Text("\(q.agentLabel) · \(q.windowLabel)")
                            .font(.system(size: 12, weight: .semibold))
                        Spacer()
                        let percent = Int(q.remainingPercent.rounded())
                        Text(zh ? "剩余 \(percent)%" : "\(percent)% left")
                            .font(.system(size: 12, weight: .semibold, design: .monospaced))
                            .foregroundStyle(.primary)
                            .contentTransition(.numericText())
                    }
                    GeometryReader { geo in
                        ZStack(alignment: .leading) {
                            Capsule().fill(Color.primary.opacity(0.1))
                            Capsule()
                                .fill(barColor)
                                .frame(width: geo.size.width * CGFloat(min(100, max(0, q.remainingPercent)) / 100.0))
                        }
                    }
                    .frame(height: 6)

                    HStack {
                        if q.stale || store.refreshFailed {
                            Text(zh ? "快照较旧" : "Stale snapshot").foregroundStyle(.secondary)
                        } else if let seconds = q.resetsInSeconds, seconds > 0 {
                            Text(zh ? "\(UsageFmt.countdown(seconds, zh: true))后重置" : "Resets in \(UsageFmt.countdown(seconds, zh: false))")
                                .foregroundStyle(.secondary)
                        }
                        Spacer()
                        Text(zh ? "已用 \(Int(q.usedPercent.rounded()))% · \(UsageFmt.hhmm(q.observedAtIso))" : "\(Int(q.usedPercent.rounded()))% used · \(UsageFmt.hhmm(q.observedAtIso))")
                            .font(.system(size: 12, design: .monospaced))
                            .foregroundStyle(.secondary)
                    }
                }
            }
        }
        .padding(10)
        .background(Color.primary.opacity(0.045), in: RoundedRectangle(cornerRadius: 10))
        .overlay(
            RoundedRectangle(cornerRadius: 10)
                .stroke(Color.primary.opacity(0.08), lineWidth: 0.75)
        )
    }

    private func blockCard(_ block: UsageActiveBlock) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack {
                Label(zh ? "5 小时活跃周期" : "Active 5h Block", systemImage: "flame.fill")
                    .font(.system(size: 12, weight: .semibold))
                Spacer()
                Text(zh ? "余 \(UsageFmt.countdown(block.remainingMinutes * 60, zh: true))" : "\(UsageFmt.countdown(block.remainingMinutes * 60, zh: false)) left")
                    .font(.system(size: 12, weight: .medium, design: .monospaced))
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(Color.green.opacity(0.14), in: Capsule())
                    .foregroundStyle(.green)
            }
            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    Capsule().fill(Color.primary.opacity(0.1))
                    Capsule()
                        .fill(Color.primary)
                        .frame(width: max(4, geo.size.width * CGFloat(min(100, max(0, block.progressPct)) / 100.0)))
                }
            }
            .frame(height: 5)
            HStack {
                Text("\(UsageFmt.cost(block.costUsd, currency: store.effectiveCurrency, rates: store.exchangeRates)) · \(UsageFmt.tokens(block.totalTokens))")
                    .font(.system(size: 12, weight: .medium, design: .monospaced))
                    .contentTransition(.numericText())
                Spacer()
                Text("\(UsageFmt.tokens(block.burnRateTokensPerHour))/h")
                    .font(.system(size: 12, design: .monospaced))
                    .foregroundStyle(.secondary)
            }
        }
        .padding(10)
        .background(Color.primary.opacity(0.045), in: RoundedRectangle(cornerRadius: 10))
        .overlay(
            RoundedRectangle(cornerRadius: 10)
                .stroke(Color.primary.opacity(0.08), lineWidth: 0.75)
        )
    }

    private func sparklineCard(_ daily: [DailyPoint]) -> some View {
        let maxCost = max(0.0001, daily.map(\.costUsd).max() ?? 1.0)
        let focus = store.hoveredDay ?? daily.last
        return VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(zh ? "近 7 天趋势" : "7-Day Activity")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                if let f = focus {
                    Text("\(f.label) · \(UsageFmt.cost(f.costUsd, currency: store.effectiveCurrency, rates: store.exchangeRates)) · \(UsageFmt.tokens(f.tokens))")
                        .font(.system(size: 12, design: .monospaced))
                        .foregroundStyle(.secondary)
                }
            }
            HStack(alignment: .bottom, spacing: 6) {
                ForEach(Array(daily.enumerated()), id: \.element.id) { idx, pt in
                    let ratio = CGFloat(pt.costUsd / maxCost)
                    let isLast = idx == daily.count - 1
                    VStack(spacing: 3) {
                        RoundedRectangle(cornerRadius: 3)
                            .fill(pt.costUsd <= 0 ? Color.primary.opacity(0.1) : (isLast ? Color.green : Color.primary.opacity(0.55)))
                            .frame(height: max(3, 38 * ratio))
                        Text(String(pt.label.suffix(2)))
                            .font(.system(size: 9, design: .monospaced))
                            .foregroundStyle(.secondary)
                    }
                    .frame(maxWidth: .infinity)
                    .contentShape(Rectangle())
                    .onHover { hovering in
                        store.hoveredDay = hovering ? pt : nil
                    }
                }
            }
            .frame(height: 54)
        }
        .padding(10)
        .background(Color.primary.opacity(0.045), in: RoundedRectangle(cornerRadius: 10))
        .overlay(
            RoundedRectangle(cornerRadius: 10)
                .stroke(Color.primary.opacity(0.08), lineWidth: 0.75)
        )
    }

    private func agentsSection(_ agents: [AgentBreakdown]) -> some View {
        let active = agents.filter { $0.requests > 0 }
        return VStack(alignment: .leading, spacing: 6) {
            Text(zh ? "按 Agent 分布" : "By Local Agent")
                .font(.system(size: 12, weight: .semibold))
                .foregroundStyle(.secondary)
            if active.isEmpty {
                Text(zh ? "该时段无记录" : "No activity in period")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else {
                ForEach(active) { ag in
                    VStack(spacing: 3) {
                        HStack(spacing: 6) {
                            Circle()
                                .fill(UsageFmt.agentColor(ag.agent))
                                .frame(width: 7, height: 7)
                            Text(ag.label)
                                .font(.system(size: 12, weight: .medium))
                            Spacer()
                            if let tps = ag.avgEffectiveTps {
                                Text(UsageFmt.tps(tps))
                                    .font(.system(size: 12, design: .monospaced))
                                    .foregroundStyle(.secondary)
                            }
                            Text(UsageFmt.cost(ag.costUsd, currency: store.effectiveCurrency, rates: store.exchangeRates))
                                .font(.system(size: 12, weight: .semibold, design: .monospaced))
                                .frame(alignment: .trailing)
                        }
                        GeometryReader { geo in
                            ZStack(alignment: .leading) {
                                Capsule().fill(Color.primary.opacity(0.08))
                                Capsule()
                                    .fill(UsageFmt.agentColor(ag.agent).opacity(0.75))
                                    .frame(width: max(3, geo.size.width * CGFloat(min(100, max(0, ag.shareCost)) / 100.0)))
                            }
                        }
                        .frame(height: 3.5)
                    }
                }
            }
        }
        .padding(10)
        .background(Color.primary.opacity(0.03), in: RoundedRectangle(cornerRadius: 10))
    }

    private func modelsSection(_ models: [ModelBreakdown]) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack {
                Text(zh ? "热门模型" : "Top Models")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                Text(zh ? "~t/s 为本地回合均速" : "~t/s = local turn avg")
                    .font(.system(size: 12))
                    .foregroundStyle(.tertiary)
            }
            ForEach(models.prefix(4)) { m in
                HStack(spacing: 6) {
                    Circle()
                        .fill(UsageFmt.agentColor(m.agent))
                        .frame(width: 6, height: 6)
                    Text(m.model)
                        .font(.system(size: 12, design: .monospaced))
                        .lineLimit(1)
                        .truncationMode(.middle)
                    Spacer()
                    if let tps = m.avgEffectiveTps {
                        Text(UsageFmt.tps(tps))
                            .font(.system(size: 12, design: .monospaced))
                            .foregroundStyle(.secondary)
                    }
                    Text(UsageFmt.cost(m.costUsd, currency: store.effectiveCurrency, rates: store.exchangeRates))
                        .font(.system(size: 12, weight: .semibold, design: .monospaced))
                        .frame(alignment: .trailing)
                }
            }
        }
        .padding(10)
        .background(Color.primary.opacity(0.03), in: RoundedRectangle(cornerRadius: 10))
    }

    private var footerBar: some View {
        HStack(spacing: 12) {
            if store.showSettings {
                Button(zh ? "退出菜单栏" : "Quit Menu Bar", action: onQuit)
                    .buttonStyle(.borderless)
                Spacer()
                Button(zh ? "完成" : "Done") { store.showSettings = false }
                    .keyboardShortcut(.defaultAction)
            } else if store.opening {
                ProgressView().controlSize(.small)
                Text(zh ? "正在打开 Backread…" : "Opening Backread…")
                Spacer()
            } else {
                Button { store.openWeb("/") } label: {
                    Label(zh ? "工作概览" : "Overview", systemImage: "arrow.up.right")
                }
                .buttonStyle(.borderless)
                Spacer()
                Button { store.openFullDashboard() } label: {
                    Label(zh ? "查看用量明细" : "Open usage", systemImage: "arrow.up.right.square")
                }
                .buttonStyle(.borderless)
                .keyboardShortcut("o", modifiers: .command)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
    }
}

// Template version of the three strokes and return notch in web/public/backread.svg.
private let backreadMark: NSImage = {
    let image = NSImage(size: NSSize(width: 18, height: 18), flipped: true) { _ in
        NSColor.black.setFill()
        for (y, width) in [(2, 17), (12, 14)] {
            NSBezierPath(roundedRect: NSRect(x: 0, y: y, width: width, height: 3), xRadius: 1.5, yRadius: 1.5).fill()
        }
        let middle = NSBezierPath(roundedRect: NSRect(x: 0, y: 7, width: 18, height: 3), xRadius: 1.5, yRadius: 1.5)
        let notch = NSBezierPath()
        notch.move(to: NSPoint(x: 7, y: 7))
        notch.line(to: NSPoint(x: 5.5, y: 8.5))
        notch.line(to: NSPoint(x: 7, y: 10))
        notch.line(to: NSPoint(x: 9, y: 10))
        notch.line(to: NSPoint(x: 7.5, y: 8.5))
        notch.line(to: NSPoint(x: 9, y: 7))
        notch.close()
        middle.append(notch)
        middle.windingRule = .evenOdd
        middle.fill()
        return true
    }
    image.isTemplate = true
    return image
}()

// MARK: - AppKit Status Bar Controller

@MainActor
final class MenuBarDelegate: NSObject, NSApplicationDelegate {
    private let store: UsageMenuStore
    private var statusItem: NSStatusItem!
    private let popover = NSPopover()
    private var serverExit: DispatchSourceProcess?

    init(config: AppLaunchConfig) {
        self.store = UsageMenuStore(config: config)
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        if let pid = store.config.serverPID {
            let watcher = DispatchSource.makeProcessSource(identifier: pid, eventMask: .exit, queue: .main)
            watcher.setEventHandler { NSApp.terminate(nil) }
            watcher.resume()
            serverExit = watcher
            if kill(pid, 0) != 0 {
                NSApp.terminate(nil)
                return
            }
        }

        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button {
            button.image = backreadMark
            button.imagePosition = .imageLeading
            button.font = NSFont.monospacedDigitSystemFont(ofSize: 12, weight: .medium)
            button.title = ""
            if let window = button.window {
                NotificationCenter.default.addObserver(self, selector: #selector(scheduleFitCheck),
                    name: NSWindow.didMoveNotification, object: window)
            }
            NotificationCenter.default.addObserver(self, selector: #selector(scheduleFitCheck),
                name: NSApplication.didChangeScreenParametersNotification, object: nil)
            button.target = self
            button.action = #selector(handleStatusClick(_:))
            button.sendAction(on: [.leftMouseUp, .rightMouseUp])
        }

        popover.behavior = .transient
        popover.animates = true
        let content = NSHostingController(
            rootView: UsagePopoverView(store: store, onQuit: { NSApp.terminate(nil) })
        )
        content.sizingOptions = [.preferredContentSize]
        popover.contentViewController = content

        store.onStatusBarTextChanged = { [weak self] in
            self?.updateStatusTitle()
        }
        statusItem.button?.setAccessibilityLabel("Backread")
        NSWorkspace.shared.notificationCenter.addObserver(self, selector: #selector(woke),
            name: NSWorkspace.didWakeNotification, object: nil)
        store.checkAttention()
        store.refresh(force: false)
    }

    @objc private func woke() {
        store.refreshRequestAges()
        store.checkAttention()
    }

    private func updateStatusTitle() {
        guard let button = statusItem?.button else { return }
        let label = store.statusBarLabel()
        let zh = store.isZh
        var description = "Backread"
        if store.refreshFailed {
            description += zh ? " · 刷新失败" : " · Refresh failed"
        } else if let summary = store.payload?.today {
            let amount = UsageFmt.cost(summary.totalCostUsd, currency: store.effectiveCurrency, rates: store.exchangeRates)
            description += zh ? " · \(store.runningCount) 个活跃会话 · 今日预估 \(amount)" :
                " · \(store.runningCount) active · Est. today \(amount)"
        }
        if !label.isEmpty && store.displayMode != .activity && !store.refreshFailed {
            description = "Backread · \(label)"
        }
        if store.needsInput > 0 {
            description = zh ? "Backread · \(store.needsInput) 个会话需要你介入" :
                (store.needsInput == 1 ? "Backread · 1 session needs your input" :
                    "Backread · \(store.needsInput) sessions need your input")
            button.image = NSImage(systemSymbolName: "exclamationmark.bubble.fill", accessibilityDescription: description)
                ?? backreadMark
        } else {
            button.image = backreadMark
            if store.attentionFailed {
                description += zh ? " · 暂时无法核对提醒" : " · Reminders unavailable"
            }
        }
        button.toolTip = description
        button.setAccessibilityLabel(description)
        if button.title.isEmpty && label.isEmpty { return }
        fitTitle()
    }

    @objc private func scheduleFitCheck() {
        NSObject.cancelPreviousPerformRequests(withTarget: self, selector: #selector(fitTitle), object: nil)
        perform(#selector(fitTitle), with: nil, afterDelay: 0.3)
    }

    @objc private func fitTitle() {
        guard let button = statusItem?.button, let window = button.window,
              let screen = window.screen ?? NSScreen.main else { return }
        let label = store.statusBarLabel()
        var title = label.isEmpty ? "" : " \(label)"
        if !title.isEmpty, let safe = screen.auxiliaryTopRightArea {
            // AppKit may move a neighbour under the camera instead of hiding our item.
            // Measure only the occupied strip, without reading window names or pixels.
            let top = (NSScreen.screens.first?.frame.maxY ?? screen.frame.maxY) - screen.frame.maxY
            let windows = CGWindowListCopyWindowInfo(.optionOnScreenOnly, kCGNullWindowID) as? [[String: Any]] ?? []
            let left = windows.compactMap { info -> CGFloat? in
                guard info[kCGWindowLayer as String] as? Int == Int(CGWindowLevelForKey(.statusWindow)),
                      let bounds = info[kCGWindowBounds as String] as? NSDictionary,
                      let frame = CGRect(dictionaryRepresentation: bounds),
                      abs(frame.minY - top) < 2, frame.height <= safe.height + 2,
                      frame.minX >= screen.frame.minX, frame.minX < screen.frame.maxX else { return nil }
                return frame.minX
            }.min() ?? window.frame.minX
            let font = button.font ?? NSFont.menuBarFont(ofSize: 12)
            func textWidth(_ value: String) -> CGFloat {
                ceil((value as NSString).size(withAttributes: [.font: font]).width)
            }
            let extra = textWidth(title) - textWidth(button.title) + (button.title.isEmpty ? 6 : 0)
            if min(left, window.frame.minX) - extra < safe.minX + 4 { title = "" }
        }
        if button.title != title { button.title = title }
    }

    @objc private func handleStatusClick(_ sender: NSStatusBarButton) {
        guard let event = NSApp.currentEvent else {
            togglePopover(sender)
            return
        }
        if event.type == .rightMouseUp {
            let menu = NSMenu()
            menu.addItem(withTitle: store.isZh ? "立即刷新" : "Refresh Now", action: #selector(menuRefresh), keyEquivalent: "r")
            menu.addItem(withTitle: store.isZh ? "查看用量明细" : "Open Usage", action: #selector(menuOpenDashboard), keyEquivalent: "o")
            menu.addItem(NSMenuItem.separator())
            menu.addItem(withTitle: store.isZh ? "退出 Backread 菜单栏" : "Quit Backread Menu Bar", action: #selector(menuQuit), keyEquivalent: "q")
            for item in menu.items { item.target = self }
            statusItem.menu = menu
            statusItem.button?.performClick(nil)
            statusItem.menu = nil
            return
        }
        togglePopover(sender)
    }

    private func togglePopover(_ sender: NSStatusBarButton) {
        if popover.isShown {
            popover.performClose(sender)
        } else {
            store.refreshIfStale()
            NSApp.activate(ignoringOtherApps: true)
            popover.show(relativeTo: sender.bounds, of: sender, preferredEdge: .minY)
        }
    }

    @objc private func menuRefresh() {
        store.refresh(force: true)
    }

    @objc private func menuOpenDashboard() {
        store.openFullDashboard()
    }

    @objc private func menuQuit() {
        NSApp.terminate(nil)
    }
}

// MARK: - Entry Point

func parseLaunchConfig() -> AppLaunchConfig {
    let args = CommandLine.arguments
    let env = ProcessInfo.processInfo.environment
    let plist = Bundle.main.infoDictionary ?? [:]

    func argVal(_ flag: String) -> String? {
        if let idx = args.firstIndex(of: flag), idx + 1 < args.count {
            return args[idx + 1]
        }
        return nil
    }

    let repo = argVal("--repo")
        ?? env["BACKREAD_REPO_ROOT"]
        ?? (plist["BackreadRepoRoot"] as? String)
        ?? FileManager.default.currentDirectoryPath
    let host = argVal("--host")
        ?? (plist["BackreadHost"] as? String)
        ?? env["AGENT_LENS_HOST"]
        ?? "127.0.0.1"
    let portStr = argVal("--port")
        ?? (plist["BackreadPort"] as? String)
        ?? env["AGENT_LENS_PORT"]
        ?? "4318"
    let port = Int(portStr) ?? 4318
    let py = argVal("--python")
        ?? env["LENS_PYTHON"]
        ?? (plist["BackreadPython"] as? String)
        ?? "/usr/bin/python3"

    let defaultWebPort = argVal("--port") == nil ? plist["BackreadWebPort"] as? String : nil
    let webPort = Int(argVal("--web-port") ?? defaultWebPort ?? "") ?? port
    let serverPID = argVal("--server-pid").flatMap { pid_t($0) }
    let preferChinese = argVal("--lang").map { $0 == "zh-CN" }
        ?? (Locale.preferredLanguages.first?.lowercased().hasPrefix("zh") == true)
    return AppLaunchConfig(repoRoot: repo, host: host, port: port, webPort: webPort,
                           pythonBin: py, serverPID: serverPID, preferChinese: preferChinese,
                           useChrome: args.contains("--open-chrome"))
}

@main
struct BackreadMenuBarMain {
    static func main() {
        let config = parseLaunchConfig()
        let app = NSApplication.shared
        let delegate = MenuBarDelegate(config: config)
        app.delegate = delegate
        withExtendedLifetime(delegate) {
            app.run()
        }
    }
}
