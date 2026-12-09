"""Processed waveforms for the spectra: the arise-filter + arise-proc production chain, run on events from a .bin.

In production, arise-filter derives per-file corrections from the first 20000 events of each .bin (typical ROI offset
of antennas 2 and 3 against antenna 1, per-cell capacitor offsets, readout offsets) and stores them in the summary of
the filtered .h5; arise-proc applies them. Here the corrections come from the first events of the .bin itself
(derive_corrections, the algorithm of arisefilter.taxi_tools.derive_corrections, which only works with an index file
next to the .bin), and ariseproc.process_filtered_data then runs as in production: bitshift ROI correction, repair
of the readouts with a slipped ROI, capacitor and readout offsets, stitching, chip offsets, missing samples and the
artifact stage, which averages the two semi-cascaded copies into one 2048-sample trace.

Needs arisefilter (github.com/verpoest/SKALAFilter) and ariseproc (github.com/verpoest/arise-proc, branch
claude_improvements_ROI or later for the bitshift correction; claude_improvements_artifacts for the artifact stage).
Without them the module still imports, and process_events raises with the reason, so the rest of the monitoring
keeps working.
"""
import inspect

import numpy as np

try:
    from arisefilter import taxi_tools
    import ariseproc
    from ariseproc.process_filtered_data import process_filtered_data
except ImportError as err:
    IMPORT_ERROR = err
else:
    IMPORT_ERROR = None

N_BINS = 1024              # cells per DRS4 channel
WVF_LEN = 2048             # samples per semi-cascaded copy, the only mode ariseproc supports
MAX_ROI_DIFF = 4           # arise-filter: ROIs of antennas 2/3 within this many bins of antenna 1 are consistent
MIN_EVENTS_FOR_CORR = 1000  # arise-filter: fewer consistent events give NaN offsets, which ariseproc refuses


def check_available():
    if IMPORT_ERROR is not None:
        raise RuntimeError(f"processed spectra need arisefilter and ariseproc installed ({IMPORT_ERROR})")
    params = inspect.signature(process_filtered_data).parameters
    if "station" not in params:
        raise RuntimeError(f"the installed ariseproc {ariseproc.__version__} has no bitshift ROI correction "
                           "(needs arise-proc branch claude_improvements_ROI or later)")


def decode_start_chs(words):
    """Starting channels (0-3) from the raw cascading-info words in utils.parse_specific_events_from_offsets'
    start_chs, decoded as arise-filter does; -1 where the event has no cascading row (or the word has no bit set)."""
    words = np.asarray(words)
    decoded = np.vectorize(taxi_tools.get_start_ch_from_binary, otypes=[np.int16])(words.astype(np.int64) & 0xFFFF)
    decoded[words == -1] = -1
    return decoded


def trace_length(start_ch_words):
    """Most common waveform length (1024 / 2048 / 4096) of the events, from antenna 1's cascading word, 0 if none."""
    words = np.asarray(start_ch_words)[:, 0]
    lengths = np.array([taxi_tools.get_waveform_length_from_binary(int(w) & 0xFFFF) for w in words[words != -1]])
    lengths = lengths[lengths != 0]
    if not len(lengths):
        return 0
    values, counts = np.unique(lengths, return_counts=True)
    return int(values[np.argmax(counts)])


def _mode(values):
    values = values[~np.isnan(values)]
    if not len(values):
        return 0
    unique, counts = np.unique(values, return_counts=True)
    return unique[np.argmax(counts)]


def _wrapped_diff(a, b):
    """Shortest signed difference a - b on the circular DRS4 buffer."""
    diff = a - b
    return np.where(np.abs(diff) <= N_BINS / 2, diff, np.where(diff > 0, diff - N_BINS, diff + N_BINS))


def derive_corrections(data, rois, max_diff=MAX_ROI_DIFF):
    """The correction summary ariseproc needs, derived from raw events as arise-filter does.

    Same algorithm and result as arisefilter.taxi_tools.derive_corrections (bit-identical on the same events), but on
    events already in memory: the typical ROI offsets of antennas 2 and 3 against antenna 1, then the per-cell
    capacitor offsets (median over the events with consistent ROIs, in cell order) and, after subtracting those, the
    readout offsets (median in readout order). Missing samples (-1) are left in the medians, as in arise-filter.

    :param data: (NEvent, 3, 8, 1024) int16 raw waveforms, -1 for missing samples.
    :param rois: (NEvent, 3) recorded ROIs, -1 if missing.
    :return: dict with roi_corr1, roi_corr2, capacitor_corr (3, 8, 1024), readout_corr (3, 8, 1024), n_events_for_corr.
    :raises ValueError: fewer than MIN_EVENTS_FOR_CORR events with consistent ROIs.
    """
    rois_f = rois.astype(float)
    rois_f[rois_f == -1] = np.nan
    diff1 = _wrapped_diff(rois_f[:, 1], rois_f[:, 0])
    diff2 = _wrapped_diff(rois_f[:, 2], rois_f[:, 0])
    mask1 = np.abs(diff1) <= max_diff
    mask2 = np.abs(diff2) <= max_diff
    roi_corr1 = _mode(diff1[mask1])
    roi_corr2 = _mode(diff2[mask2])

    safe = mask1 & mask2
    n_safe = int(np.sum(safe))
    if n_safe < MIN_EVENTS_FOR_CORR:
        raise ValueError(f"only {n_safe} of {len(rois)} events have consistent ROIs, the offsets need "
                         f"{MIN_EVENTS_FOR_CORR}")

    raw = data[safe]
    shift = rois[safe].astype(np.int64)[:, :, None, None] + 1  # cell of readout bin j: (j + ROI + 1) mod 1024
    bins = np.arange(N_BINS)
    # np.roll(readout, ROI + 1) per event and antenna: cell order
    cell_order = np.take_along_axis(raw, (bins - shift) % N_BINS, axis=-1)
    capacitor_corr = np.median(cell_order, axis=0).astype(int)
    capacitor_corr = capacitor_corr - np.median(capacitor_corr, axis=-1)[:, :, None]
    del cell_order

    # subtract the capacitor offsets in readout order (np.roll(cell order - offset, -(ROI + 1))), keep missing at -1
    cells = (bins + shift) % N_BINS
    corrected = np.empty_like(raw)
    for iant in range(raw.shape[1]):
        offset = np.take_along_axis(np.broadcast_to(capacitor_corr[iant], (len(raw),) + capacitor_corr.shape[1:]),
                                    np.broadcast_to(cells[:, iant], (len(raw),) + capacitor_corr.shape[1:]), axis=-1)
        corrected[:, iant] = raw[:, iant] - offset
    corrected[raw == -1] = -1

    readout_corr = np.median(corrected, axis=0).astype(int)
    readout_corr -= np.median(readout_corr, axis=-1).astype(int)[:, :, None]

    return {'roi_corr1': roi_corr1, 'roi_corr2': roi_corr2, 'capacitor_corr': capacitor_corr,
            'readout_corr': readout_corr, 'n_events_for_corr': n_safe}


def process_events(data, rois, start_ch_words, station, corrections):
    """Run the production processing (ariseproc.process_filtered_data) on raw events.

    :param data: (NEvent, 3, 8, 1024) int16 raw waveforms, -1 for missing samples.
    :param rois: (NEvent, 3) recorded ROIs.
    :param start_ch_words: (NEvent, 3) raw cascading-info words (utils.parse_specific_events_from_offsets).
    :param station: station name ("s1"), for the on-board pedestal tables of the bitshift ROI correction.
    :param corrections: from derive_corrections.
    :return: (traces, description): traces (NEvent, 3, 2, 2048) float64 in ADC counts, mean subtracted; a short
        description of the processing for the metadata.
    """
    check_available()
    length = trace_length(start_ch_words)
    if length != WVF_LEN:
        raise ValueError(f"trace length {length}: ariseproc only processes semi-cascaded data ({WVF_LEN})")

    params = inspect.signature(process_filtered_data).parameters
    kwargs = {"roi_correction": "bitshift", "station": station, "repair_waveforms": True}
    if "clean_artifacts" in params:
        kwargs["clean_artifacts"] = True   # artifact stage incl. the mean of the two copies
    else:
        kwargs["combine_copies"] = True    # older ariseproc: plain mean of the two copies
    out = process_filtered_data(data, rois, decode_start_chs(start_ch_words), corrections, **kwargs)
    traces = np.asarray(out[0], dtype=np.float64)
    if traces.shape[-1] != WVF_LEN:
        raise ValueError(f"ariseproc returned {traces.shape[-1]} samples per trace, expected {WVF_LEN}")
    traces -= traces.mean(axis=-1, keepdims=True)

    options = ", ".join(f"{k}={v}" for k, v in kwargs.items() if k != "station")
    description = (f"ariseproc {ariseproc.__version__} ({options}); corrections from "
                   f"{corrections['n_events_for_corr']} events with consistent ROIs")
    return traces, description
