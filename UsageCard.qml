import QtQuick
import QtQuick.Layouts
import qs.Commons
import qs.Commons as Commons
import qs.Ui as Ui
import "Dates.js" as Dates

Column {
    id: root
    required property var history
    required property bool ready
    required property bool failed
    property string mode: "week"
    property int shift: 0
    property string picked: ""
    property string hoveredDay: ""
    readonly property string today: history.today || Dates.formatDay(new Date())
    readonly property string month: Dates.monthStart(today, shift)
    readonly property string weekEnd: Dates.offsetDay(today, shift * 7)
    readonly property var dates: mode === "week" ? Dates.range(Dates.offsetDay(weekEnd, -6), 7) : Dates.monthDays(month)
    readonly property string first: dates[0]
    readonly property string last: dates[dates.length - 1]
    readonly property string selection: picked >= first && picked <= last ? picked : (last < today ? last : today)
    readonly property string detail: hoveredDay || selection
    readonly property real total: dates.reduce((sum, day) => sum + value(day), 0)
    readonly property real axis: Dates.scaleTop(Math.max(0, ...dates.map(value)))
    readonly property var locale: Qt.locale(Commons.I18n.formatLocale)
    readonly property bool calendar: mode === "calendar"
    readonly property bool uncertainDay: history.approx.some(r => detail >= r[0] && detail <= r[1])
    readonly property bool uncertainPeriod: history.approx.some(r =>
        (r[0] < first && r[1] >= first) || (r[0] <= last && r[1] > last))
    readonly property bool canGoBack: ready && first > history.first
    spacing: Style.space(10)

    function value(day) { return Number(history.days[day] || 0) }
    function number(n) { return Number(n).toLocaleString(locale, "f", 0) }
    function tokens(n) { return strings.tn("tokens", n).arg(number(n)) }
    function compact(n) {
        for (const pair of [[1e9, "billions"], [1e6, "millions"], [1e3, "thousands"]]) {
            if (n >= pair[0]) {
                const v = n / pair[0]
                return strings.t(pair[1]).arg(Commons.I18n.formatNumber(v, Number.isInteger(v) ? 0 : 1))
            }
        }
        return number(n)
    }
    function dayText(day, format) { return Dates.parseDay(day).toLocaleDateString(locale, format) }
    function switchMode(next) {
        if (mode === next) return
        const current = selection
        mode = next
        shift = next === "week" ? Dates.weekOffset(today, current) : 0
        hoveredDay = ""
        if (next !== "week") {
            const d = Dates.parseDay(current), now = Dates.parseDay(today)
            shift = (d.getFullYear() - now.getFullYear()) * 12 + d.getMonth() - now.getMonth()
        }
        picked = current
    }
    function move(by) {
        if ((by < 0 && !canGoBack) || (by > 0 && shift >= 0)) return
        shift += by
        picked = ""
        hoveredDay = ""
    }
    Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }
    component Label: Text {
        textFormat: Text.PlainText
        font.family: Style.font.family
        font.pixelSize: Style.font.body
        color: Commons.Color.popups.text
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
    }
    component Choice: Ui.Button {
        focusable: true
        fontSize: Style.font.body
        horizontalPadding: Style.space(7)
    }

    RowLayout {
        width: parent.width
        spacing: Style.space(2)
        Label {
            Layout.fillWidth: true
            text: strings.t("title")
            font.pixelSize: Style.font.subtitle
            font.bold: true
        }
        Repeater {
            model: ["week", "month", "calendar"]
            Choice {
                required property string modelData
                objectName: "mode_" + modelData
                text: strings.t(modelData)
                selected: root.mode === modelData
                onClicked: root.switchMode(modelData)
            }
        }
    }

    RowLayout {
        width: parent.width
        spacing: Style.space(3)
        Choice {
            objectName: "previous"
            text: Commons.I18n.rightToLeft ? "›" : "‹"
            tooltipText: strings.t("previous")
            enabled: root.canGoBack
            opacity: enabled ? 1 : 0.28
            onClicked: root.move(-1)
        }
        Label {
            Layout.fillWidth: true
            horizontalAlignment: Text.AlignHCenter
            font.bold: true
            text: root.mode === "week"
                ? strings.t("range").arg(root.dayText(root.first, "MMM d")).arg(root.dayText(root.last, "MMM d, yyyy"))
                : root.dayText(root.month, "MMMM yyyy")
        }
        Choice {
            objectName: "next"
            text: Commons.I18n.rightToLeft ? "‹" : "›"
            tooltipText: strings.t("next")
            enabled: root.shift < 0
            opacity: enabled ? 1 : 0.28
            onClicked: root.move(1)
        }
    }

    RowLayout {
        width: parent.width
        visible: !root.calendar && root.ready
        Label { text: strings.t("periodTotal"); opacity: 0.75; Layout.fillWidth: true }
        Label { text: root.uncertainPeriod ? strings.t("estimate").arg(root.tokens(root.total)) : root.tokens(root.total); font.bold: true; font.pixelSize: Style.font.subtitle }
    }
    Item {
        id: chart
        objectName: "chart"
        visible: !root.calendar && root.ready
        width: parent.width
        height: Style.space(126)
        readonly property real labelWidth: Style.space(43)
        readonly property real plotHeight: height - Style.space(22)
        Repeater {
            model: [1, 0.5, 0]
            Item {
                required property real modelData
                width: chart.width
                y: (1 - modelData) * chart.plotHeight
                Label {
                    width: chart.labelWidth - Style.space(5)
                    y: -height / 2 + (parent.modelData === 1 ? height / 2 : 0)
                    horizontalAlignment: Text.AlignRight
                    text: root.compact(Math.round(root.axis * parent.modelData))
                    font.pixelSize: Style.font.body * 0.86
                    opacity: 0.7
                }
                Rectangle {
                    x: chart.labelWidth
                    width: chart.width - x
                    height: 1
                    color: Commons.Color.popups.text
                    opacity: parent.modelData === 0 ? 0.35 : 0.13
                }
            }
        }
        Row {
            x: chart.labelWidth
            width: chart.width - x
            height: chart.height
            Repeater {
                model: root.dates
                Item {
                    id: slot
                    required property string modelData
                    required property int index
                    objectName: "bar_" + modelData
                    width: parent.width / root.dates.length
                    height: parent.height
                    readonly property real amount: root.value(modelData)
                    readonly property bool available: modelData <= root.today && modelData >= root.history.first
                    readonly property bool highlighted: modelData === root.detail
                    Rectangle {
                        width: Math.max(1, Math.floor(slot.width * (root.mode === "week" ? 0.58 : 0.72)))
                        height: slot.amount > 0 ? Math.max(1, chart.plotHeight * slot.amount / root.axis) : 0
                        anchors.horizontalCenter: parent.horizontalCenter
                        y: chart.plotHeight - height
                        color: slot.highlighted ? Commons.Color.accent : Commons.Color.popups.text
                        opacity: slot.highlighted ? 1 : 0.68
                    }
                    Label {
                        anchors.horizontalCenter: parent.horizontalCenter
                        y: chart.plotHeight + Style.space(3)
                        text: root.dayText(slot.modelData, root.mode === "week" ? "ddd" : "d")
                        visible: root.mode === "week" || [0,6,13,20,27].includes(slot.index)
                        font.pixelSize: Style.font.body * 0.84
                        opacity: slot.available ? 0.8 : 0.35
                    }
                    MouseArea {
                        anchors.fill: parent
                        enabled: slot.available
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onEntered: root.hoveredDay = slot.modelData
                        onExited: if (root.hoveredDay === slot.modelData) root.hoveredDay = ""
                        onClicked: root.picked = slot.modelData
                    }
                }
            }
        }
    }
    Column {
        id: picker
        objectName: "calendarGrid"
        width: parent.width
        visible: root.calendar && root.ready
        readonly property int startWeekday: root.locale.firstDayOfWeek % 7
        Row {
            width: parent.width
            Repeater {
                model: 7
                Label {
                    required property int index
                    width: picker.width / 7
                    height: Style.space(23)
                    horizontalAlignment: Text.AlignHCenter
                    text: root.dayText(Dates.offsetDay("2024-01-07", (picker.startWeekday + index) % 7), "ddd")
                    opacity: 0.7
                }
            }
        }
        Grid {
            width: parent.width
            columns: 7
            Repeater {
                model: Dates.calendarCells(root.month, picker.startWeekday)
                Choice {
                    required property string modelData
                    objectName: "day_" + modelData
                    width: picker.width / 7
                    height: Style.space(29)
                    text: modelData ? root.dayText(modelData, "d") : ""
                    enabled: modelData !== "" && modelData <= root.today
                    opacity: !modelData ? 0 : (enabled ? 1 : 0.32)
                    selected: modelData === root.selection
                    bordered: modelData === root.today && !selected
                    onClicked: root.picked = modelData
                }
            }
        }
    }
    Rectangle { width: parent.width; height: 1; color: Commons.Color.popups.text; opacity: 0.18 }
    RowLayout {
        width: parent.width
        visible: root.ready
        Label {
            Layout.fillWidth: true
            text: root.dayText(root.detail, "ddd, MMM d")
        }
        Label {
            objectName: "dayTotal"
            text: root.detail < root.history.first ? strings.t("before") : root.tokens(root.value(root.detail))
            font.bold: true
            color: Commons.Color.accent
        }
    }
    Label {
        width: parent.width
        visible: !root.ready || root.failed || root.history.partial || root.uncertainDay
        wrapMode: Text.WordWrap
        text: root.failed ? strings.t("error") : !root.ready ? strings.t("loading")
            : root.history.partial ? strings.t("partial") : strings.t("approx")
        opacity: 0.78
    }
}
