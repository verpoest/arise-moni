#!/usr/bin/env python3
"""Check the White Rabbit timestamps in a TAXI .bin file.

Each TAXI file carries two kinds of timestamp: the free-running RTC counter
(8.4211 ns/tick, not wall-clock) and the absolute White Rabbit timestamps in
0x8000 blocks, which encode day-of-year and second-of-day. Both are present in
every WR block, sampled at the same instant.

Two independent things are checked:

1. START:  the first WR blocks must agree with the day/time in the filename
           (e.g. s6_eventData_1770292829_2026-02-05_12-00-29.bin -> day 36,
           43229 s). This catches a WR that has lost lock or sits on the wrong
           date. Note the filename marks the START of the file, so only the
           first blocks can be compared with it.
2. SPAN:   across the whole file the WR seconds must keep step with the RTC,
           which free-runs regardless of what the WR does. For every block,
           (WR - WR_first) - (RTC - RTC_first) must stay near zero. This
           catches a WR that stalls or jumps partway through a file, which the
           start check alone cannot see.

WR blocks sit roughly every 5 MB, so reading them all means reading the whole
file: about 27 s of CPU plus the disk I/O for an 18 GiB hourly file, on the
machine that is busy writing that data. The span check only needs a long lever
arm, so by default 20 blocks are sampled from each END of the file, which costs
well under a second. --full reads every block instead, for investigating a file
by hand; it additionally catches an excursion that comes back before the end of
the file, which end sampling by design does not. Individual blocks are occasionally corrupt -- a garbled day
or second-of-day word shows up as a wild outlier -- so both verdicts use MEDIAN
drift plus a minimum count AND fraction of out-of-tolerance blocks. A handful of
bad blocks never raises an alert. The default 300 s tolerance is also far above
the known nightly ~15-25 s WR re-sync stall, which is not a DAQ fault and must
not page anyone.

Exit codes (so the health monitors can branch on it):
    0  WR timestamps present, match the filename and keep step with the RTC
    1  WR timestamps present but wrong (unsynced clock, or stalled/jumped)
    2  could not evaluate -- unparseable filename or unreadable/missing file;
       the caller should treat this as neutral, not an alert
    3  the file contains no WR (0x8000) blocks at all. In a file that is still
       being written this can be normal; in a closed, fully written file it
       means the WR is not delivering timestamps, and the caller should alert.
    4  the checker crashed (unexpected exception); neutral, like 2, so a
       checker bug is never reported as a wrong clock
"""

import argparse
import calendar
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import utils

# ============================ SETTINGS ============================
# Edit these and run `python3 check_wr_timestamps.py` -- no arguments needed.
# A path given on the command line overrides BIN_FILE (the health monitors
# always pass one).

BIN_FILE = None      # path to the .bin file to check
TOLERANCE_S = 300    # max allowed drift in seconds
FULL = False         # True = read every WR block instead of sampling both ends

# ==================================================================

RTC_TICK_S = 8.4211e-9  # TAXI free-running counter period
N_START_BLOCKS = 5      # blocks compared against the filename
N_EDGE_BLOCKS = 20      # blocks sampled from each end of the file


def secs_into_year(day_of_year, second_of_day):
    """Seconds since the start of the (1-indexed) year; lets us diff WR vs
    filename across day/month boundaries with a single subtraction."""
    return (day_of_year - 1) * 86400 + second_of_day


def seconds_in_year(year):
    return (366 if calendar.isleap(year) else 365) * 86400


def unwrap_year_boundary(drift, year):
    """Fold a drift that straddles New Year back into a sane range.

    The WR blocks carry a day-of-year but no year, so a file opened in the last
    seconds of December whose first WR block already belongs to January reads as
    a ~365 day drift (and vice versa at a New Year DAQ restart). Anything beyond
    half a year is really such a wrap; a genuine fault of that size stays far
    outside tolerance after folding, so this cannot mask one.
    """
    if drift < -seconds_in_year(year) / 2:
        return drift + seconds_in_year(year)
    if drift > seconds_in_year(year) / 2:
        return drift - seconds_in_year(year - 1)
    return drift


def human_duration(seconds):
    """Signed duration in the largest sensible unit, e.g. '+3600 s' -> '+1.0 h'."""
    size = abs(seconds)
    if size < 120:
        return f"{seconds:+.0f} s"
    if size < 3600:
        return f"{seconds / 60:+.1f} min"
    if size < 2 * 86400:
        return f"{seconds / 3600:+.1f} h"
    return f"{seconds / 86400:+.1f} days"


def median(values):
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def count_bad(deviations, tol_s, max_bad_frac, min_bad_count):
    """(n_bad, verdict) for a list of deviations from the expected value.

    A verdict of True needs both a minimum count and a minimum fraction, so
    neither a couple of corrupt words in a long file nor a short sample of a
    just-opened file can raise an alert on its own.
    """
    n_bad = sum(1 for d in deviations if abs(d) > tol_s)
    bad = (n_bad >= min_bad_count
           and n_bad / len(deviations) > max_bad_frac)
    return n_bad, bad


def check(path, full=False, tol_s=300, max_bad_frac=0.05, min_bad_count=3):
    meta = utils.parse_filename_info(path)
    if not meta:
        print(f"{os.path.basename(path)}: unparseable filename", file=sys.stderr)
        return 2

    dt = meta['datetime']
    file_ref = secs_into_year(
        int(dt.strftime('%j')), dt.hour * 3600 + dt.minute * 60 + dt.second
    )

    if full:
        blocks = utils.get_wr_blocks(path, max_bytes_per_end=None)
    else:
        blocks = utils.get_wr_blocks(path, n=N_EDGE_BLOCKS, tail_n=N_EDGE_BLOCKS)
    if blocks is None:
        print(f"{os.path.basename(path)}: file unreadable", file=sys.stderr)
        return 2
    if not blocks:
        print(f"{meta['station']} {os.path.basename(path)}: "
              f"no WR (0x8000) timestamps in file")
        return 3

    # Data words equal 0x8000 often enough to matter: across an 18 GiB file a
    # few dozen land on the record grid by chance. They decode to nonsense, so
    # drop anything outside a real calendar before judging -- otherwise a
    # station whose WR has gone silent reports a drift instead of "no blocks".
    good = [(day, sod, ticks) for day, sod, ticks in blocks
            if 1 <= day <= 366 and 0 <= sod < 86400]
    n_implausible = len(blocks) - len(good)
    if not good:
        print(f"{meta['station']} {os.path.basename(path)}: no valid WR blocks "
              f"({n_implausible} 0x8000 words decoded as nonsense)")
        return 3
    blocks = good

    wr_secs = [secs_into_year(day, sod) for day, sod, _ in blocks]
    rtc = [ticks for _, _, ticks in blocks]

    # 1. START: first blocks vs the filename (median guards one corrupt word).
    #    Each block's own RTC offset is subtracted so that the seconds elapsed
    #    since the file opened do not count as drift -- otherwise the sampled
    #    blocks carry a bias of one WR cadence each, which at the slowest DAQ
    #    cadence (48 s) would eat a third of the tolerance.
    head = [unwrap_year_boundary(sec - file_ref - (t - rtc[0]) * RTC_TICK_S,
                                 dt.year)
            for sec, t in zip(wr_secs[:N_START_BLOCKS], rtc[:N_START_BLOCKS])]
    start_drift = median(head)
    start_bad = abs(start_drift) > tol_s

    # 2. SPAN: WR must advance with the free-running RTC. Deviations are taken
    #    about the median of the HEAD blocks, so a corrupt first block shifts
    #    nothing and a mid-file jump shows at full size (centring on all blocks
    #    would split a jump D into +-D/2 and hide jumps of up to 2*tol).
    #    The WR elapsed time is unwrapped like the START drift: in the file
    #    that spans New Year the tail blocks restart at day 1, which would
    #    otherwise read as the WR jumping back a whole year.
    span_dev = [unwrap_year_boundary(s - wr_secs[0], dt.year)
                - (t - rtc[0]) * RTC_TICK_S
                for s, t in zip(wr_secs, rtc)]
    span_ref = median(span_dev[:N_EDGE_BLOCKS])
    span_dev = [d - span_ref for d in span_dev]
    n_span_bad, span_bad = count_bad(span_dev, tol_s, max_bad_frac, min_bad_count)
    worst_span = max(span_dev, key=abs)

    verdict = 'MISMATCH' if (start_bad or span_bad) else 'ok'
    print(f"{meta['station']} file={dt:%Y-%m-%d %H:%M:%S} "
          f"n={len(blocks)} start_drift={start_drift:+.0f}s "
          f"span_dev_max={worst_span:+.1f}s out_of_tol={n_span_bad}/{len(blocks)} "
          + (f"dropped={n_implausible} " if n_implausible else "")
          + f"tol={tol_s}s -> {verdict}"
          + (" [start]" if start_bad else "")
          + (" [span]" if span_bad else ""))
    if start_bad or span_bad:
        # One plain sentence for the alert; the line above stays in the log.
        reasons = []
        if start_bad:
            reasons.append(f"they differ from the file name time by {human_duration(start_drift)}")
        if span_bad:
            reasons.append(f"they stalled or jumped by up to {human_duration(worst_span)} during the file "
                           f"({n_span_bad} of {len(blocks)} sampled timestamps affected)")
        print("Reason: " + "; ".join(reasons))
    return 1 if (start_bad or span_bad) else 0


def main():
    parser = argparse.ArgumentParser(
        description="Check the White Rabbit (0x8000) timestamps in a TAXI .bin "
                    "file against the filename and against the RTC.")
    parser.add_argument("file", nargs="?", default=None,
                        help="path to the .bin file (default: BIN_FILE in the script)")
    parser.add_argument("--full", action="store_true",
                        help="Read every WR block instead of sampling both "
                             "ends (reads the whole file: slow on 18 GiB files)")
    parser.add_argument("--tolerance", type=int, default=None,
                        help=f"max allowed drift in seconds (default {TOLERANCE_S})")
    args = parser.parse_args()

    # The monitors invoke this with a path and branch on the exit code, so a CLI
    # run must still sys.exit(). A run from the settings block is a human at an
    # IDE, where raising SystemExit just stops the debugger on every result --
    # so there we print the code instead.
    from_cli = args.file is not None
    args.file = args.file if args.file is not None else BIN_FILE
    tolerance = args.tolerance if args.tolerance is not None else TOLERANCE_S
    full = FULL or args.full

    def finish(code):
        meaning = {0: "ok", 1: "MISMATCH", 2: "could not evaluate",
                   3: "no WR timestamps in the file",
                   4: "checker crashed"}.get(code, "unexpected")
        if from_cli:
            sys.exit(code)
        print(f"exit code {code}: {meaning}")
        return code

    if not args.file:
        print("No file to check. Set BIN_FILE at the top of this script, "
              "or pass a path as an argument.", file=sys.stderr)
        return finish(2)
    if not os.path.exists(args.file):
        # Neutral, not an alert: the file can rotate away between the caller
        # picking it and this check running.
        print(f"File not found: {args.file}", file=sys.stderr)
        return finish(2)

    # An uncaught exception would exit 1, the MISMATCH code.
    try:
        code = check(args.file, full=full, tol_s=tolerance)
    except Exception as e:
        print(f"WR check crashed: {type(e).__name__}: {e}", file=sys.stderr)
        code = 4
    return finish(code)


if __name__ == "__main__":
    main()
