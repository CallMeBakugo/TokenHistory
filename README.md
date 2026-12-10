# TokenHistory

TokenHistory adds seven small bars to your Omarchy bar, one for each of the last seven days. Click them to see how many tokens you used with Codex and Hermes on this machine. Both agents contribute to the same daily total.

![TokenHistory showing a week of daily token usage with sample data](preview.png)

## Using the widget

| View | What you can do |
| --- | --- |
| **Week** | Opens on the seven days ending today. Hover over a bar for that date’s count, or click to keep it selected. The number above the chart is the period total. |
| **Month** | Shows one bar per day of the calendar month. Use the arrows to compare earlier months. |
| **Calendar** | Pick a date in a plain month grid to see its total. The outlined date is today when another date is selected. |

The bar itself always shows the trailing week. Its tooltip gives today’s count. The popup follows your Omarchy theme and uses the desktop’s date and number formats.

| Month | Calendar |
| --- | --- |
| ![Monthly view with one bar per day](docs/month.png) | ![A selected calendar date with its token count below](docs/calendar.png) |

All screenshots use fictional usage records.

## Install

Tested on Omarchy 4.6 with its Quickshell bar. The collector uses system Python 3.14 or newer, including its standard SQLite and zstd modules, and Qt for Python. On Arch, the Qt bindings come from the `pyside6` package. Install it if needed.

```sh
omarchy pkg add pyside6
```

Add the plugin and enable the widget.

```sh
omarchy plugin add https://github.com/CallMeBakugo/TokenHistory --enable
```

It defaults to the right side of the bar. The first open may take a moment while the collector reads existing sessions. Users who already have the earlier **Token Usage** widget can keep its bar position and saved days. Both versions use the plugin ID `bakugo.token-usage` and the same history database.

## How the count works

**Codex desktop and CLI.** TokenHistory reads response usage records in `$CODEX_HOME/sessions` and `$CODEX_HOME/archived_sessions`, including compressed rollouts. The default home is `~/.codex`. It uses each response’s reported total, or its input plus output when a total is absent. That already includes cached input and reasoning. Older rollouts use the last request’s usage from token-count events. The collector recognizes repeated records and stores its read position between scans. It skips records over 256 KiB and scans both plain and compressed logs in bounded batches. The decoder continues from its current frame between batches. A collector restart can replay an interrupted archive safely because each event has a stable identifier.

**Hermes Agent.** The collector opens local `state.db` files read-only in the default home, the configured Hermes home and named profiles. It reads at most 256 rows per batch, with a SQLite execution deadline. It saves its position and counter changes together so an interrupted import can resume. It tracks increases in model counters, with session totals as a fallback for sessions without model rows. Hermes reports input, output, cache reads and cache writes separately, so the widget adds those four fields.

**Dates and estimates.** TokenHistory assigns Codex usage to the response’s local date. A Hermes counter can accumulate several calls between observations. If that batch crosses midnight and individual call times are unavailable, the widget books the increase on its last activity date and marks the affected dates as approximate. A chart total displays **≈** when such a batch spans the edge of the period.

Coverage depends on the usage records available locally. Requests from a different machine, calls made directly to a provider and missing or previously deleted logs can leave gaps. A date before the earliest available history is labeled **No recorded history**.

## Storage and privacy

TokenHistory runs locally without accounts, API keys or network access. It watches the source files, refreshes after changes and checks again when you open the popup. One collector serves all monitors. The bar receives the trailing week, and each popup reads its selected week or month from the local database.

History is stored in `$XDG_STATE_HOME/omarchy/token-usage/history.sqlite3`, usually `~/.local/state/omarchy/token-usage/history.sqlite3`. It contains token counts, dates, read positions and identifiers used to recognize records already counted. Prompts, responses and credentials are excluded. Once imported, usage remains available after its original session file is removed.

## Update or remove

To update an installation made through Omarchy:

```sh
omarchy plugin update bakugo.token-usage
```

To uninstall:

```sh
omarchy plugin remove bakugo.token-usage
```

Removing the plugin stops collection and preserves the history database. To erase the history as well, remove the `omarchy/token-usage` directory under your XDG state directory after uninstalling. Reinstalling the widget can import any source logs still on disk.

## Development

The bar and popup are implemented in QML. `Dates.js` handles calendar navigation. `UsageFeed.qml` starts the Python collector and passes daily totals to the views. `usage.py` discovers usage records, maintains the SQLite database and watches for changes.

From the repository root, run the collector tests and Omarchy manifest validator.

```sh
python -m unittest discover -s tests -v
omarchy plugin validate .
```

The tests create temporary homes and synthetic logs and databases. They cover local midnight boundaries, repeated responses, archived rollouts, partial writes, Hermes counter increases and recovery from an unreadable source.

## License

TokenHistory is distributed under the [MIT License](LICENSE).
