function formatDay(d) {
    return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0")
}
function parseDay(key) {
    const parts = key.split("-").map(Number)
    return new Date(parts[0], parts[1] - 1, parts[2], 12)
}
function offsetDay(key, distance) {
    const d = parseDay(key)
    d.setDate(d.getDate() + distance)
    return formatDay(d)
}
function monthStart(key, offset) {
    const d = parseDay(key)
    return formatDay(new Date(d.getFullYear(), d.getMonth() + offset, 1, 12))
}
function range(first, count) {
    return Array.from({length: count}, (_, i) => offsetDay(first, i))
}
function monthDays(key) {
    const first = monthStart(key, 0)
    const last = offsetDay(monthStart(key, 1), -1)
    return range(first, parseDay(last).getDate())
}
function calendarCells(first, weekday) {
    const blank = (parseDay(first).getDay() - weekday + 7) % 7
    return Array(blank).fill("").concat(monthDays(first))
}
function scaleTop(value) {
    if (value <= 0) return 1
    const unit = Math.pow(10, Math.floor(Math.log10(value)))
    return ([1, 2, 2.5, 5, 10].find(n => n * unit >= value) || 10) * unit
}

function weekOffset(today, picked) {
    // UTC midnight ordinals keep calendar-day distances stable across DST.
    return Math.floor((Date.parse(picked + "T00:00:00Z") - Date.parse(today + "T00:00:00Z") + 6 * 86400000) / (7 * 86400000))
}
