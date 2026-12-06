# AIF MS2 deconvolution amplitude cutoff

For AIF (All Ions and Waters MSE are represented as AIF), every file of one run
uses `Amplitude cut off = round(0.5 * accepted Minimum peak height)`. Rounding is
nearest integer, with positive halves rounded up. A height of 5900 writes 2950.
DDA and SWATH write 0; an LC-MS zero-threshold diagnostic also writes 0. AIF and
other acquisition types cannot share a run. GC-MS deconvolution is unchanged.

The common method writer applies this to GUI, guided/laboratory and repository
analyses, including campaign handoffs. An explicit answer or workflow override
`aif_ms2_amplitude_factor` can replace the factor; reuse through a workset keeps
that explicit setting. A non-default factor is reported as a deviation. Negative,
nonfinite and boolean factors are rejected, not silently replaced.

The run manifest, workflow settings and repository run attempt retain
`ms2_deconvolution_amplitude_cutoff`: rule `aif_ms2dec_amplitude_cutoff_v1`, accepted
MS1 threshold, factor, rounding, derived value and deviation. `method.rules.json`
binds that derivation to the method SHA-256. The Console owns `method.keys.json`:
Interactive does not modify its audit. Its parsed amplitude key must name the
same value and method hash. A Methods draft generated from the saved settings
describes the rule and any deviation.

This does not change existing pinned backends or campaign methods. New campaign
pins are the campaign owner's decision; no running process is restarted.
