import SwiftUI

/// 可用宽度分档。阈值按 iPhone 逻辑点（pt）：
///  · compact < 380：iPhone SE 3（375）、13 mini（375）等；
///  · regular 380…429：iPhone 15/16/17（393）、Pro（402）等主流尺寸；
///  · wide ≥ 430：Pro Max（430/440）、iPhone Air（约 420~430）、以及**任何 iPhone 横屏**。
enum AdaptiveWidthClass {
    case compact
    case regular
    case wide
}

/// 一页（或一个子区域）的可用尺寸，以及由它推导出来的常用数值。
///
/// 按苹果官方指南：
struct AdaptiveMetrics {
    let size: CGSize
    let horizontalSizeClass: UserInterfaceSizeClass?

    init(size: CGSize, horizontalSizeClass: UserInterfaceSizeClass? = nil) {
        self.size = size
        self.horizontalSizeClass = horizontalSizeClass
    }

    var width: CGFloat { size.width }
    var height: CGFloat { size.height }

    /// 内屏（iPhone Duo 展开）/ iPad / 大屏横屏 → regular。
    var isRegularWidth: Bool { horizontalSizeClass == .regular }

    var widthClass: AdaptiveWidthClass {
        // regular 一律按「宽屏」处理（Duo 内屏 626pt、iPad、Pro Max 横屏）：
        // 这类空间够放两栏，且苹果明确要求给侧栏留位置。
        if isRegularWidth { return .wide }
        // compact（含 iPhone Duo 外屏 466pt）一律按手机布局：不改两栏、不缩小气泡。
        if width >= 380 { return .regular }
        return .compact
    }

    /// 横屏（宽 > 高）。**不作为 Duo 内屏的布局依据**，只用于「高度是否吃紧」的判断。
    var isLandscape: Bool { width > height }

    /// 高度吃紧：横屏，或小屏被键盘顶掉一大截时都算。
    /// 这类情况一律允许滚动，不跟系统硬顶。
    var isShort: Bool { height < 600 }

    /// 更极端的高度吃紧（用于拨号盘/通话控制键的尺寸收缩）。
    var isVeryShort: Bool { height < 460 }

    /// 易读宽度：大屏上不要把一行字拉成 900pt 长。
    var readableWidth: CGFloat {
        switch widthClass {
        case .compact: return width
        case .regular: return min(width, 560)
        case .wide: return min(width, 680)
        }
    }

    /// 宽屏居中时左右该留的空白。
    var contentInset: CGFloat { max(0, (width - readableWidth) / 2) }

    /// 把某个尺寸夹到 [lower, upper]。
    func clamped(_ value: CGFloat, _ lower: CGFloat, _ upper: CGFloat) -> CGFloat {
        min(max(value, lower), upper)
    }

    /// 会话气泡的最大宽度。
    /// compact：约占 80%（留出对侧空白，能看出左右方向）；regular 78%；
    /// 宽屏（Duo 内屏 / iPad）：62% 且不超过 560pt。内屏不遵循方向，所以不按横竖屏切换。
    var bubbleMaxWidth: CGFloat {
        let ratio: CGFloat
        switch widthClass {
        case .compact: ratio = 0.80
        case .regular: ratio = 0.78
        case .wide:    ratio = 0.62
        }
        let cap: CGFloat = widthClass == .wide ? 560 : 420
        return min(width * ratio, cap)
    }

    /// 常用边距：小屏 12、主流 16、大屏 20。
    var pageInset: CGFloat {
        switch widthClass {
        case .compact: return 12
        case .regular: return 16
        case .wide: return 20
        }
    }

    var usesSplitLayout: Bool { isRegularWidth && width >= 560 }
}

/// 把子视图放进「按容器宽度算出来」的上下文里。
/// 只给本来就会撑满屏幕的页用（拨号、通话中）；List / Form 不需要。
struct AdaptiveReader<Content: View>: View {
    @Environment(\.horizontalSizeClass) private var hSize
    @ViewBuilder var content: (AdaptiveMetrics) -> Content

    var body: some View {
        GeometryReader { proxy in
            content(AdaptiveMetrics(size: proxy.size, horizontalSizeClass: hSize))
        }
    }
}

extension View {
    /// 宽屏上把内容夹到易读宽度并居中；窄屏与原样完全一致。
    func readableWidth(_ maxWidth: CGFloat = 680) -> some View {
        frame(maxWidth: maxWidth).frame(maxWidth: .infinity)
    }

    /// 读取当前容器宽度（用于按比例分配分栏宽度）。
    /// 用 background + preference 而不是把内容包进 GeometryReader：
    /// 后者会改变 NavigationSplitView 的布局语义（撑满/挤压）。
    func onContainerWidthChange(_ handler: @escaping (CGFloat) -> Void) -> some View {
        background(
            GeometryReader { proxy in
                Color.clear.preference(key: ContainerWidthKey.self, value: proxy.size.width)
            }
        )
        .onPreferenceChange(ContainerWidthKey.self, perform: handler)
    }
}

private struct ContainerWidthKey: PreferenceKey {
    static var defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
        value = max(value, nextValue())
    }
}

struct AdaptiveLabeledValue<Value: View>: View {
    let title: String
    /// 两行模式下是否让值保持右对齐（默认左对齐）。
    var trailingInStack: Bool = false

    @ViewBuilder var value: Value

    var body: some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: 8) {
                Text(title)
                Spacer(minLength: 8)
                value
            }
            VStack(alignment: trailingInStack ? .trailing : .leading, spacing: 4) {
                Text(title)
                value
            }
            .frame(maxWidth: .infinity, alignment: trailingInStack ? .trailing : .leading)
        }
    }
}

struct AdaptiveStatusRow<Nodes: View, Status: View>: View {
    @ViewBuilder var nodes: Nodes
    @ViewBuilder var status: Status

    var body: some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: 6) {
                nodes
                Spacer(minLength: 6)
                status
            }
            VStack(alignment: .leading, spacing: 6) {
                nodes
                status
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

/// 列表空着时的统一占位：图标 + 标题 + 一行说明，居中、不画分隔线。
struct EmptyState: View {
    let icon: String
    let title: String
    var detail: String = ""
    var body: some View {
        VStack(spacing: 10) {
            Image(systemName: icon).font(.system(size: 34, weight: .light)).foregroundStyle(Color("AccentColor"))
            Text(title).font(.headline)
            if !detail.isEmpty {
                Text(detail).font(.footnote).foregroundStyle(.secondary).multilineTextAlignment(.center)
            }
        }
        .frame(maxWidth: .infinity).padding(.vertical, 28)
        .listRowSeparator(.hidden)
        .listRowBackground(Color.clear)
    }
}

extension View {
    /// 列表块之间的间距收紧（iOS 17 起有效）。
    /// 内容不满一屏时贴着底部排（像系统短信），iOS 17 起有效。
    @ViewBuilder func bottomAnchored() -> some View {
        if #available(iOS 17.0, *) { self.defaultScrollAnchor(.bottom) } else { self }
    }
    @ViewBuilder func compactSections() -> some View {
        if #available(iOS 17.0, *) { self.listSectionSpacing(.compact) } else { self }
    }
}
