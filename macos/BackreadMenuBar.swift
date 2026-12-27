import AppKit
import Foundation
import SwiftUI

// MARK: - Models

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
    case today, week, month
    var id: String { rawValue }
    func label(zh: Bool) -> String {
        switch self {
        case .today: return zh ? "今日" : "Today"
        case .week: return zh ? "7 天" : "7d"
        case .month: return zh ? "30 天" : "30d"
        }
    }
}

enum StatusDisplayMode: String, CaseIterable, Identifiable {
    case liveCostQuota
    case liveAndSpeed
    case costOnly
    case tokensOnly
    case iconOnly

    var id: String { rawValue }
    func label(zh: Bool) -> String {
        switch self {
        case .liveCostQuota: return zh ? "在跑 + 费用 + 配额" : "Live + Cost + Quota"
        case .liveAndSpeed: return zh ? "在跑 + tok/s + 费用" : "Live + tok/s + Cost"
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
        if sec < 60 { return zh ? "\(sec)秒前" : "\(sec)s" }
        return zh ? "\(sec / 60)分前" : "\(sec / 60)m"
    }

    static func phase(_ p: String, zh: Bool) -> String {
        switch p {
        case "bg_task": return zh ? "后台任务" : "Bg task"
        case "reasoning": return zh ? "思考" : "Thinking"
        case "tool_use": return zh ? "工具" : "Tool"
        case "responding": return zh ? "生成" : "Reply"
        default: return zh ? "活跃" : "Live"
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

    static func hhmm(_ iso: String?) -> String {
        guard let iso = iso else { return "—" }
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        var dt = parser.date(from: iso)
        if dt == nil {
            parser.formatOptions = [.withInternetDateTime]
            dt = parser.date(from: iso)
        }
        guard let date = dt else { return "—" }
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
    let pythonBin: String
}

@MainActor
final class UsageMenuStore: ObservableObject {
    @Published var payload: UsageSummaryPayload?
    @Published var isLoading: Bool = false
    @Published var errorMessage: String?
    @Published var lastUpdated: Date?
    @Published var period: UsagePeriod = .today
    @Published var showSettings: Bool = false
    @Published var hoveredDay: DailyPoint?

    @Published var currencyOverride: String {
        didSet { UserDefaults.standard.set(currencyOverride, forKey: "backread.menubar.currency") }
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
        didSet { UserDefaults.standard.set(isZh, forKey: "backread.menubar.isZh") }
    }

    let config: AppLaunchConfig
    var onStatusBarTextChanged: (() -> Void)?
    private var timer: Timer?

    init(config: AppLaunchConfig) {
        self.config = config
        self.currencyOverride = UserDefaults.standard.string(forKey: "backread.menubar.currency") ?? ""
        let rawMode = UserDefaults.standard.string(forKey: "backread.menubar.displayMode") ?? StatusDisplayMode.liveCostQuota.rawValue
        self.displayMode = StatusDisplayMode(rawValue: rawMode) ?? .liveCostQuota
        let savedSec = UserDefaults.standard.integer(forKey: "backread.menubar.refreshSec")
        self.refreshIntervalSec = savedSec > 0 ? savedSec : 30
        if UserDefaults.standard.object(forKey: "backread.menubar.isZh") != nil {
            self.isZh = UserDefaults.standard.bool(forKey: "backread.menubar.isZh")
        } else {
            let lang = Locale.preferredLanguages.first ?? "en"
            self.isZh = lang.lowercased().hasPrefix("zh")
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

    var liveSessions: [UsageLiveSession] {
        payload?.liveSessions ?? []
    }

    var runningCount: Int {
        payload?.liveSummary?.runningCount ?? 0
    }

    func statusBarLabel() -> String {
        guard let p = payload else {
            return displayMode == .iconOnly ? "" : "…"
        }
        let costTxt = UsageFmt.cost(p.today.totalCostUsd, currency: effectiveCurrency, rates: exchangeRates, compact: true)
        let livePrefix = runningCount > 0 ? "●\(runningCount) · " : ""

        switch displayMode {
        case .iconOnly:
            return ""
        case .costOnly:
            return costTxt
        case .tokensOnly:
            return UsageFmt.tokens(p.today.totalTokens)
        case .liveAndSpeed:
            if let tps = p.liveSummary?.liveEffectiveTps ?? p.today.avgEffectiveTps {
                return "\(livePrefix)\(Int(tps.rounded())) t/s · \(costTxt)"
            }
            return "\(livePrefix)\(costTxt)"
        case .liveCostQuota:
            if let q = p.quotas.first {
                return "\(livePrefix)\(costTxt) · \(Int(q.usedPercent.rounded()))%"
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
        if let last = lastUpdated, Date().timeIntervalSince(last) < 8.0 {
            return
        }
        refresh(force: false)
    }

    func refresh(force: Bool) {
        if isLoading { return }
        isLoading = true
        let cfg = config
        Task.detached(priority: .utility) {
            let result = Self.fetchUsageBlocking(config: cfg, force: force)
            await MainActor.run {
                self.isLoading = false
                switch result {
                case .success(let decoded):
                    withAnimation(.snappy(duration: 0.28)) {
                        self.payload = decoded
                        self.errorMessage = nil
                        self.lastUpdated = Date()
                    }
                    self.onStatusBarTextChanged?()
                case .failure(let err):
                    self.errorMessage = err.localizedDescription
                }
            }
        }
    }

    func openDashboardUrl(pathAndQuery: String) {
        let cfg = config
        let urlString = "http://\(cfg.host):\(cfg.port)\(pathAndQuery)"
        guard let targetUrl = URL(string: urlString) else { return }

        Task.detached(priority: .userInitiated) {
            let alive = Self.isLocalServerAlive(host: cfg.host, port: cfg.port)
            if !alive {
                let proc = Process()
                proc.executableURL = URL(fileURLWithPath: "/bin/bash")
                proc.arguments = [
                    "\(cfg.repoRoot)/scripts/dev.sh",
                    "--prod",
                    "--host", cfg.host,
                    "--port", String(cfg.port),
                ]
                proc.currentDirectoryURL = URL(fileURLWithPath: cfg.repoRoot)
                proc.standardOutput = FileHandle.nullDevice
                proc.standardError = FileHandle.nullDevice
                try? proc.run()
                for _ in 0..<20 {
                    try? await Task.sleep(nanoseconds: 200_000_000)
                    if Self.isLocalServerAlive(host: cfg.host, port: cfg.port) {
                        break
                    }
                }
            }
            await MainActor.run {
                _ = NSWorkspace.shared.open(targetUrl)
            }
        }
    }

    func openFullDashboard() {
        openDashboardUrl(pathAndQuery: "/?view=usage\(isZh ? "&lang=zh-CN" : "")")
    }

    func openSession(_ sessionId: String) {
        var allowed = CharacterSet.urlQueryAllowed
        allowed.remove(charactersIn: "&=+#")
        let encoded = sessionId.addingPercentEncoding(withAllowedCharacters: allowed) ?? sessionId
        openDashboardUrl(pathAndQuery: "/sessions?session=\(encoded)\(isZh ? "&lang=zh-CN" : "")")
    }

    private nonisolated static func isLocalServerAlive(host: String, port: Int) -> Bool {
        guard let url = URL(string: "http://\(host):\(port)/api/health") else { return false }
        let sessionCfg = URLSessionConfiguration.ephemeral
        sessionCfg.connectionProxyDictionary = [:]
        sessionCfg.timeoutIntervalForRequest = 0.6
        let session = URLSession(configuration: sessionCfg)
        let sem = DispatchSemaphore(value: 0)
        final class BoolBox: @unchecked Sendable { var value = false }
        let ok = BoolBox()
        let task = session.dataTask(with: url) { _, resp, _ in
            if let http = resp as? HTTPURLResponse, (200..<300).contains(http.statusCode) {
                ok.value = true
            }
            sem.signal()
        }
        task.resume()
        _ = sem.wait(timeout: .now() + 0.8)
        session.invalidateAndCancel()
        return ok.value
    }

    private nonisolated static func fetchUsageBlocking(config: AppLaunchConfig, force: Bool) -> Result<UsageSummaryPayload, Error> {
        let q = force ? "?refresh=1" : ""
        if let url = URL(string: "http://\(config.host):\(config.port)/api/usage/summary\(q)") {
            let sessionCfg = URLSessionConfiguration.ephemeral
            sessionCfg.connectionProxyDictionary = [:]
            sessionCfg.timeoutIntervalForRequest = 1.8
            let session = URLSession(configuration: sessionCfg)
            let sem = DispatchSemaphore(value: 0)
            final class DataBox: @unchecked Sendable { var data: Data? }
            let box = DataBox()
            let task = session.dataTask(with: url) { data, resp, _ in
                if let http = resp as? HTTPURLResponse, http.statusCode == 200 {
                    box.data = data
                }
                sem.signal()
            }
            task.resume()
            _ = sem.wait(timeout: .now() + 2.0)
            session.invalidateAndCancel()
            if let data = box.data, let decoded = try? JSONDecoder().decode(UsageSummaryPayload.self, from: data) {
                return .success(decoded)
            }
        }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: config.pythonBin)
        var args = ["-B", "-m", "lens_data.usage_stats", "--summary-json"]
        if force { args.append("--refresh") }
        proc.arguments = args
        proc.currentDirectoryURL = URL(fileURLWithPath: config.repoRoot)
        var env = ProcessInfo.processInfo.environment
        let prevPyPath = env["PYTHONPATH"] ?? ""
        env["PYTHONPATH"] = prevPyPath.isEmpty ? config.repoRoot : "\(config.repoRoot):\(prevPyPath)"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc.environment = env

        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe

        do {
            try proc.run()
            let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
            let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
            proc.waitUntilExit()
            if proc.terminationStatus != 0 {
                let errText = String(data: errData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? "Python exited with \(proc.terminationStatus)"
                return .failure(NSError(domain: "BackreadMenuBar", code: Int(proc.terminationStatus), userInfo: [NSLocalizedDescriptionKey: errText]))
            }
            let decoded = try JSONDecoder().decode(UsageSummaryPayload.self, from: outData)
            return .success(decoded)
        } catch {
            return .failure(error)
        }
    }
}

// MARK: - SwiftUI Popover View (CodexBar × cc-switch × Live Sessions)

struct UsagePopoverView: View {
    @ObservedObject var store: UsageMenuStore
    let onQuit: () -> Void

    private var zh: Bool { store.isZh }

    var body: some View {
        VStack(spacing: 0) {
            headerBar
            Divider()
            ScrollView {
                VStack(spacing: 11) {
                    if let err = store.errorMessage {
                        HStack(spacing: 6) {
                            Image(systemName: "exclamationmark.triangle.fill")
                                .foregroundStyle(.orange)
                            Text(err)
                                .font(.caption)
                                .lineLimit(2)
                        }
                        .padding(8)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(Color.orange.opacity(0.12), in: RoundedRectangle(cornerRadius: 8))
                    }

                    if store.showSettings {
                        settingsPanel
                    }

                    if !store.liveSessions.isEmpty {
                        liveSessionsCard
                    }

                    if let summary = store.activeSummary {
                        heroGrid(summary)
                        if let quotas = store.payload?.quotas, !quotas.isEmpty {
                            quotaCard(quotas)
                        }
                        if let block = store.payload?.activeBlock {
                            blockCard(block)
                        }
                        if let daily = store.payload?.daily7, !daily.isEmpty {
                            sparklineCard(daily)
                        }
                        agentsSection(store.activeAgents)
                        if !store.activeModels.isEmpty {
                            modelsSection(store.activeModels)
                        }
                    } else if store.isLoading {
                        VStack(spacing: 8) {
                            ProgressView()
                            Text(zh ? "正在扫描本机 Agent 日志…" : "Scanning local agent logs…")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 36)
                    } else {
                        Text(zh ? "暂无本地用量数据" : "No local usage data yet")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .padding(.vertical, 32)
                    }
                }
                .padding(12)
            }
            .frame(maxHeight: 540)

            Divider()
            footerBar
        }
        .frame(width: 372)
    }

    private var headerBar: some View {
        HStack(spacing: 8) {
            Circle()
                .fill(store.runningCount > 0 ? Color.green : Color.secondary.opacity(0.5))
                .frame(width: 7, height: 7)
            Text(zh ? "Backread · 用量" : "Backread · Usage")
                .font(.system(size: 13, weight: .semibold))

            Spacer()

            Picker("", selection: $store.period) {
                ForEach(UsagePeriod.allCases) { p in
                    Text(p.label(zh: zh)).tag(p)
                }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            .frame(width: 124)

            Button {
                store.refresh(force: true)
            } label: {
                Image(systemName: "arrow.clockwise")
                    .font(.system(size: 12, weight: .medium))
                    .rotationEffect(.degrees(store.isLoading ? 360 : 0))
                    .animation(store.isLoading ? .linear(duration: 0.9).repeatForever(autoreverses: false) : .default, value: store.isLoading)
            }
            .buttonStyle(.borderless)
            .help(zh ? "立即刷新" : "Refresh now")

            Button {
                withAnimation(.easeInOut(duration: 0.15)) {
                    store.showSettings.toggle()
                }
            } label: {
                Image(systemName: store.showSettings ? "gearshape.fill" : "gearshape")
                    .font(.system(size: 12, weight: .medium))
            }
            .buttonStyle(.borderless)
            .help(zh ? "显示设置" : "Display settings")
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
    }

    private var liveSessionsCard: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Circle()
                    .fill(store.runningCount > 0 ? Color.green : Color.secondary)
                    .frame(width: 6, height: 6)
                Text(zh ? "当前在跑会话" : "Live Sessions")
                    .font(.system(size: 11, weight: .semibold))
                Text(zh ? "\(store.runningCount) 运行中" : "\(store.runningCount) live")
                    .font(.system(size: 10, weight: .medium, design: .monospaced))
                    .padding(.horizontal, 5)
                    .padding(.vertical, 1.5)
                    .background(Color.green.opacity(0.14), in: Capsule())
                    .foregroundStyle(.green)
                Spacer()
                if let tps = store.payload?.liveSummary?.liveEffectiveTps {
                    Text(UsageFmt.tps(tps))
                        .font(.system(size: 10, weight: .semibold, design: .monospaced))
                        .foregroundStyle(.green)
                        .contentTransition(.numericText())
                }
            }

            ForEach(store.liveSessions.prefix(6)) { s in
                Button {
                    store.openSession(s.sessionId)
                } label: {
                    VStack(alignment: .leading, spacing: 3) {
                        HStack(spacing: 5) {
                            Circle()
                                .fill(UsageFmt.agentColor(s.agent))
                                .frame(width: 6, height: 6)
                            Text(s.agentLabel)
                                .font(.system(size: 11, weight: .semibold))
                            Text(s.workspaceLabel)
                                .font(.system(size: 10))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                            Spacer()
                            Text(s.status == "running" ? UsageFmt.phase(s.phase, zh: zh) : UsageFmt.age(s.ageSeconds, zh: zh))
                                .font(.system(size: 9, weight: .medium, design: .monospaced))
                                .padding(.horizontal, 5)
                                .padding(.vertical, 1)
                                .background((s.status == "running" ? Color.green : Color.secondary).opacity(0.14), in: Capsule())
                                .foregroundStyle(s.status == "running" ? .green : .secondary)
                        }
                        Text(s.title)
                            .font(.system(size: 11))
                            .foregroundStyle(.primary)
                            .lineLimit(1)
                            .truncationMode(.tail)
                        HStack(spacing: 6) {
                            Text(s.model)
                                .font(.system(size: 10, design: .monospaced))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                            Spacer()
                            if let tps = s.recentTps {
                                Text(UsageFmt.tps(tps))
                                    .font(.system(size: 10, weight: .medium, design: .monospaced))
                                    .foregroundStyle(.green)
                            }
                            Text(UsageFmt.cost(s.costUsd, currency: store.effectiveCurrency, rates: store.exchangeRates))
                                .font(.system(size: 10, weight: .semibold, design: .monospaced))
                                .foregroundStyle(.primary)
                        }
                    }
                    .padding(7)
                    .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 8))
                }
                .buttonStyle(.plain)
            }
        }
        .padding(10)
        .background(Color.primary.opacity(0.045), in: RoundedRectangle(cornerRadius: 10))
        .overlay(
            RoundedRectangle(cornerRadius: 10)
                .stroke(store.runningCount > 0 ? Color.green.opacity(0.32) : Color.primary.opacity(0.08), lineWidth: 0.75)
        )
    }

    private var settingsPanel: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text(zh ? "状态栏显示" : "Menu Bar")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Spacer()
                Picker("", selection: $store.displayMode) {
                    ForEach(StatusDisplayMode.allCases) { m in
                        Text(m.label(zh: zh)).tag(m)
                    }
                }
                .labelsHidden()
                .frame(width: 168)
            }

            HStack {
                Text(zh ? "币种 / 语言" : "Currency / Lang")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Spacer()
                Picker("", selection: Binding(
                    get: { store.effectiveCurrency },
                    set: {
                        store.currencyOverride = $0
                        store.onStatusBarTextChanged?()
                    }
                )) {
                    ForEach(["USD", "CNY", "EUR", "JPY"], id: \.self) { c in
                        Text(c).tag(c)
                    }
                }
                .labelsHidden()
                .frame(width: 76)

                Button(zh ? "EN" : "中文") {
                    store.isZh.toggle()
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
            }

            HStack {
                Text(zh ? "自动刷新" : "Auto Refresh")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Spacer()
                Picker("", selection: $store.refreshIntervalSec) {
                    Text("15s").tag(15)
                    Text("30s").tag(30)
                    Text("60s").tag(60)
                    Text("5m").tag(300)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .frame(width: 162)
            }
        }
        .padding(10)
        .background(Color.primary.opacity(0.05), in: RoundedRectangle(cornerRadius: 10))
    }

    private func heroGrid(_ s: UsageSummaryMetrics) -> some View {
        LazyVGrid(columns: [GridItem(.flexible(), spacing: 8), GridItem(.flexible(), spacing: 8)], spacing: 8) {
            kpiTile(
                title: zh ? "预估成本" : "Est. Cost",
                value: UsageFmt.cost(s.totalCostUsd, currency: store.effectiveCurrency, rates: store.exchangeRates),
                sub: "\(store.effectiveCurrency) · \(store.period.label(zh: zh))"
            )
            kpiTile(
                title: zh ? "真实 Tokens" : "Real Tokens",
                value: UsageFmt.tokens(s.totalTokens),
                sub: "\(zh ? "入" : "In") \(UsageFmt.tokens(s.inputTokens)) · \(zh ? "出" : "Out") \(UsageFmt.tokens(s.outputTokens))"
            )
            kpiTile(
                title: zh ? "调用 / 均速" : "Requests / Rate",
                value: UsageFmt.count(s.totalRequests),
                sub: s.avgEffectiveTps != nil
                    ? "\(UsageFmt.tps(s.avgEffectiveTps)) · \(s.activeSessions) \(zh ? "会话" : "sess")"
                    : (zh ? "\(s.activeSessions) 个会话" : "\(s.activeSessions) sessions")
            )
            kpiTile(
                title: zh ? "缓存命中率" : "Cache Hit",
                value: String(format: "%.1f%%", s.cacheHitRate),
                sub: "\(zh ? "命中" : "Read") \(UsageFmt.tokens(s.cacheReadTokens))"
            )
        }
    }

    private func kpiTile(title: String, value: String, sub: String) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(title)
                .font(.system(size: 11, weight: .medium))
                .foregroundStyle(.secondary)
            Text(value)
                .font(.system(size: 17, weight: .semibold, design: .monospaced))
                .contentTransition(.numericText())
                .lineLimit(1)
                .minimumScaleFactor(0.8)
            Text(sub)
                .font(.system(size: 10))
                .foregroundStyle(.secondary)
                .lineLimit(1)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10)
        .background(Color.primary.opacity(0.045), in: RoundedRectangle(cornerRadius: 10))
        .overlay(
            RoundedRectangle(cornerRadius: 10)
                .stroke(Color.primary.opacity(0.08), lineWidth: 0.75)
        )
    }

    private func quotaCard(_ quotas: [UsageQuotaItem]) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(quotas) { q in
                let barColor: Color = q.usedPercent >= 85 ? .red : (q.usedPercent >= 65 ? .orange : .green)
                VStack(alignment: .leading, spacing: 5) {
                    HStack {
                        Text("\(q.agentLabel) · \(q.windowLabel)")
                            .font(.system(size: 12, weight: .semibold))
                        Spacer()
                        Text(zh ? "剩余 \(Int(q.remainingPercent.rounded()))%" : "\(Int(q.remainingPercent.rounded()))% left")
                            .font(.system(size: 11, weight: .semibold, design: .monospaced))
                            .foregroundStyle(barColor)
                            .contentTransition(.numericText())
                    }
                    GeometryReader { geo in
                        ZStack(alignment: .leading) {
                            Capsule().fill(Color.primary.opacity(0.1))
                            Capsule()
                                .fill(barColor)
                                .frame(width: max(4, geo.size.width * CGFloat(min(100, max(0, q.usedPercent)) / 100.0)))
                        }
                    }
                    .frame(height: 6)

                    HStack {
                        Text(zh ? "\(UsageFmt.countdown(q.resetsInSeconds, zh: true))后重置" : "Resets in \(UsageFmt.countdown(q.resetsInSeconds, zh: false))")
                            .font(.system(size: 10))
                            .foregroundStyle(.secondary)
                        Spacer()
                        Text(zh ? "已用 \(Int(q.usedPercent.rounded()))% · \(UsageFmt.hhmm(q.observedAtIso))" : "\(Int(q.usedPercent.rounded()))% used · \(UsageFmt.hhmm(q.observedAtIso))")
                            .font(.system(size: 10, design: .monospaced))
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
                    .font(.system(size: 10, weight: .medium, design: .monospaced))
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
                    .font(.system(size: 11, weight: .medium, design: .monospaced))
                    .contentTransition(.numericText())
                Spacer()
                Text("\(UsageFmt.tokens(block.burnRateTokensPerHour))/h")
                    .font(.system(size: 10, design: .monospaced))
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
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                if let f = focus {
                    Text("\(f.label) · \(UsageFmt.cost(f.costUsd, currency: store.effectiveCurrency, rates: store.exchangeRates)) · \(UsageFmt.tokens(f.tokens))")
                        .font(.system(size: 10, design: .monospaced))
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
                .font(.system(size: 11, weight: .semibold))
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
                                    .font(.system(size: 10, design: .monospaced))
                                    .foregroundStyle(.secondary)
                            }
                            Text(UsageFmt.cost(ag.costUsd, currency: store.effectiveCurrency, rates: store.exchangeRates))
                                .font(.system(size: 11, weight: .semibold, design: .monospaced))
                                .frame(width: 62, alignment: .trailing)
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
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                Text(zh ? "~t/s 为本地回合均速" : "~t/s = local turn avg")
                    .font(.system(size: 9))
                    .foregroundStyle(.tertiary)
            }
            ForEach(models.prefix(4)) { m in
                HStack(spacing: 6) {
                    Circle()
                        .fill(UsageFmt.agentColor(m.agent))
                        .frame(width: 6, height: 6)
                    Text(m.model)
                        .font(.system(size: 11, design: .monospaced))
                        .lineLimit(1)
                        .truncationMode(.middle)
                    Spacer()
                    if let tps = m.avgEffectiveTps {
                        Text(UsageFmt.tps(tps))
                            .font(.system(size: 10, design: .monospaced))
                            .foregroundStyle(.secondary)
                    }
                    Text(UsageFmt.cost(m.costUsd, currency: store.effectiveCurrency, rates: store.exchangeRates))
                        .font(.system(size: 11, weight: .semibold, design: .monospaced))
                        .frame(width: 58, alignment: .trailing)
                }
            }
        }
        .padding(10)
        .background(Color.primary.opacity(0.03), in: RoundedRectangle(cornerRadius: 10))
    }

    private var footerBar: some View {
        HStack {
            Button {
                store.openFullDashboard()
            } label: {
                Label(zh ? "打开完整用量看板" : "Open Usage Dashboard", systemImage: "arrow.up.right.square")
                    .font(.system(size: 12, weight: .medium))
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.small)

            Spacer()

            if let updated = store.lastUpdated {
                Text(updated, style: .time)
                    .font(.system(size: 10, design: .monospaced))
                    .foregroundStyle(.secondary)
            }

            Button(zh ? "退出" : "Quit", action: onQuit)
                .buttonStyle(.borderless)
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 9)
    }
}

// MARK: - AppKit Status Bar Controller

@MainActor
final class MenuBarDelegate: NSObject, NSApplicationDelegate {
    private let store: UsageMenuStore
    private var statusItem: NSStatusItem!
    private let popover = NSPopover()

    init(config: AppLaunchConfig) {
        self.store = UsageMenuStore(config: config)
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)

        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button {
            let img = NSImage(systemSymbolName: "chart.bar.fill", accessibilityDescription: "Backread Usage")
            img?.isTemplate = true
            button.image = img
            button.imagePosition = .imageLeading
            button.font = NSFont.monospacedDigitSystemFont(ofSize: 12, weight: .medium)
            button.title = " …"
            button.target = self
            button.action = #selector(handleStatusClick(_:))
            button.sendAction(on: [.leftMouseUp, .rightMouseUp])
        }

        popover.contentSize = NSSize(width: 372, height: 560)
        popover.behavior = .transient
        popover.animates = true
        popover.contentViewController = NSHostingController(
            rootView: UsagePopoverView(store: store, onQuit: { NSApp.terminate(nil) })
        )

        store.onStatusBarTextChanged = { [weak self] in
            self?.updateStatusTitle()
        }
        store.refresh(force: false)
    }

    private func updateStatusTitle() {
        guard let button = statusItem?.button else { return }
        let label = store.statusBarLabel()
        button.title = label.isEmpty ? "" : " \(label)"
    }

    @objc private func handleStatusClick(_ sender: NSStatusBarButton) {
        guard let event = NSApp.currentEvent else {
            togglePopover(sender)
            return
        }
        if event.type == .rightMouseUp {
            let menu = NSMenu()
            menu.addItem(withTitle: store.isZh ? "立即刷新" : "Refresh Now", action: #selector(menuRefresh), keyEquivalent: "r")
            menu.addItem(withTitle: store.isZh ? "打开完整用量看板" : "Open Usage Dashboard", action: #selector(menuOpenDashboard), keyEquivalent: "o")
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
        ?? env["AGENT_LENS_HOST"]
        ?? (plist["BackreadHost"] as? String)
        ?? "127.0.0.1"
    let portStr = argVal("--port")
        ?? env["AGENT_LENS_PORT"]
        ?? (plist["BackreadPort"] as? String)
        ?? "4318"
    let port = Int(portStr) ?? 4318
    let py = argVal("--python")
        ?? env["LENS_PYTHON"]
        ?? (plist["BackreadPython"] as? String)
        ?? "/usr/bin/python3"

    return AppLaunchConfig(repoRoot: repo, host: host, port: port, pythonBin: py)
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
