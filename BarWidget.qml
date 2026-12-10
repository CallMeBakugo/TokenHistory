import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui as Ui
import "." as Local
import "Dates.js" as Dates

Ui.BarWidget {
    id: root
    moduleName: "bakugo.token-usage"
    implicitWidth: button.implicitWidth
    implicitHeight: button.implicitHeight
    property bool popupOpen: false
    readonly property bool opened: popupOpen
    readonly property var feed: Local.UsageFeed
    readonly property var recent: feed.ready ? Dates.range(Dates.offsetDay(feed.history.today, -6), 7).map(k => feed.history.days[k] || 0) : []
    readonly property real peak: Math.max(1, ...recent)

    onPopupOpenChanged: if (popupOpen) feed.refresh()

    function open() { popupOpen = true }
    function close() { popupOpen = false }
    Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }
    Ui.WidgetButton {
        id: button
        anchors.fill: parent
        bar: root.bar
        text: " "
        fixedWidth: root.vertical ? root.barSize : Style.space(36)
        tooltipText: {
            if (root.feed.failed || !root.feed.ready) return strings.t(root.feed.failed ? "error" : "loading")
            const n = root.feed.history.days[root.feed.history.today] || 0
            return strings.t("today").arg(strings.tn("tokens", n).arg(Number(n).toLocaleString(Qt.locale(Commons.I18n.formatLocale), "f", 0)))
        }
        onPressed: function(mouseButton) { if (mouseButton === Qt.LeftButton) root.popupOpen = !root.popupOpen }
        Row {
            anchors.centerIn: parent
            spacing: Style.space(1)
            height: Style.space(13)
            Repeater {
                model: 7
                Rectangle {
                    required property int index
                    width: Style.space(2.5)
                    anchors.bottom: parent.bottom
                    height: Math.max(Style.space(2), Math.round((root.recent[index] || 0) / root.peak * parent.height))
                    color: root.bar ? root.bar.foreground : Commons.Color.foreground
                    opacity: index === 6 ? 1 : 0.72
                }
            }
        }
    }
    Ui.PopupCard {
        id: popup
        owner: root
        anchorItem: root
        bar: root.bar
        open: root.popupOpen
        contentWidth: fittedContentWidth(Style.space(415))
        contentHeight: fittedContentHeight(card.implicitHeight)
        Flickable {
            anchors.fill: parent
            clip: true
            contentHeight: card.implicitHeight
            boundsBehavior: Flickable.StopAtBounds
            Local.PagedUsageCard {
                id: card
                width: parent.width
                latest: root.feed.history
                active: root.popupOpen
                feedReady: root.feed.ready
                feedFailed: root.feed.failed
            }
        }
    }
}
