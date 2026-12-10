import QtQuick
import Quickshell.Io
import "." as Local
import "Dates.js" as Dates

Local.UsageCard {
    id: card
    required property var latest
    required property bool active
    required property bool feedReady
    required property bool feedFailed
    readonly property bool recentPage: first === latest.start && last === latest.end
    property var page: ({})
    property bool pageFailed: false
    property int revision: 0
    function requestPage() {
        revision++
        pageFailed = false
        if (active && !recentPage && feedReady) loadPage.restart()
    }
    onFirstChanged: requestPage()
    onLastChanged: requestPage()
    onLatestChanged: requestPage()
    onActiveChanged: requestPage()
    onFeedReadyChanged: requestPage()
    Timer {
        id: loadPage
        interval: 25
        onTriggered: {
            if (archive.running) return
            archive.revision = card.revision
            archive.command = ["/usr/bin/python", decodeURIComponent(Qt.resolvedUrl("usage.py").toString().slice(7)),
                               "--period", card.first, card.last]
            archive.running = true
        }
    }
    Process {
        id: archive
        property int revision: 0
        stdout: SplitParser {
            onRead: function(line) {
                if (archive.revision !== card.revision) return
                try {
                    if (line.length > 8192) throw Error("History reply too large")
                    card.page = JSON.parse(line)
                } catch (e) { card.pageFailed = true }
            }
        }
        onExited: function(code) {
            if (revision !== card.revision) card.requestPage()
            else if (code !== 0) card.pageFailed = true
        }
    }
    history: recentPage ? latest : Object.assign({}, latest, {
        days: page.start === first && page.end === last ? page.days : {},
        approx: page.start === first && page.end === last ? page.approx : []
    })
    // Keep calendar navigation anchored to the live feed even while loading.
    today: latest.today || Dates.formatDay(new Date())
    ready: feedReady && (recentPage || (page.start === first && page.end === last))
    failed: feedFailed || pageFailed
}
