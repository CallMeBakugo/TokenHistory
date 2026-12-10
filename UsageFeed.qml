pragma Singleton
import QtQuick
import Quickshell.Io

QtObject {
    id: root
    property var history: ({days: {}, approx: [], first: "", today: "", partial: false})
    property bool ready: false
    property bool failed: false

    function refresh() { if (worker.running) worker.write("refresh\n") }

    property Process worker: Process {
        running: true
        stdinEnabled: true
        command: ["/usr/bin/python", decodeURIComponent(Qt.resolvedUrl("usage.py").toString().slice(7)), "--watch"]
        stdout: SplitParser {
            onRead: function(line) {
                try {
                    if (line.length > 8192) throw Error("History reply too large")
                    const next = JSON.parse(line)
                    if (!next.days || !Array.isArray(next.approx) || !/^\d{4}-\d{2}-\d{2}$/.test(next.today))
                        return
                    root.history = next
                    root.ready = true
                    root.failed = false
                } catch (error) {
                    root.failed = true
                }
            }
        }
        onExited: {
            root.failed = true
            root.retry.restart()
        }
    }
    property Timer retry: Timer {
        interval: 30000
        onTriggered: root.worker.running = true
    }
}
