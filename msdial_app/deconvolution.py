"""Derive the run's AIF MS2 deconvolution threshold from its accepted MS1 threshold."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

RULE_ID = "aif_ms2dec_amplitude_cutoff_v1"
FACTOR_KEY = "aif_ms2_amplitude_factor"
DEFAULT_FACTOR = Decimal("0.5")


def amplitude_cutoff_record(state):
    modes = {
        str(row.get("acquisition_type") or "DDA").strip().upper()
        for row in state.get("files") or []
    }
    if not modes:
        modes = {str(state.get("acquisition_type") or "DDA").strip().upper()}
    if "AIF" in modes and len(modes) != 1:
        raise ValueError(
            "AIF and other acquisition types require separate runs; their MS2 amplitude cutoffs differ."
        )
    explicit = FACTOR_KEY in state
    raw_factor = state.get(FACTOR_KEY, DEFAULT_FACTOR)
    try:
        if isinstance(raw_factor, bool):
            raise ValueError(
                "AIF amplitude factor must be a finite nonnegative number."
            )
        factor = Decimal(str(raw_factor))
        height = Decimal(str(state.get("minimum_peak_height", 1000)))
        if not factor.is_finite() or factor < 0 or not height.is_finite() or height < 0:
            raise ValueError(
                "AIF amplitude factor and Minimum peak height must be finite and nonnegative."
            )
        applies = (
            modes == {"AIF"}
            and str(state.get("project_type", "lcms")).lower() != "gcms"
        )
        cutoff = (
            int((height * factor).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if applies
            else 0
        )
    except (InvalidOperation, TypeError, OverflowError) as error:
        raise ValueError(
            "AIF amplitude factor and Minimum peak height must be finite nonnegative numbers."
        ) from error
    return {
        "rule_id": RULE_ID,
        "acquisition_types": sorted(modes),
        "applied": applies,
        "minimum_peak_height": float(height),
        "factor": float(factor),
        "default_factor": 0.5,
        "factor_source": "explicit" if explicit else "default",
        "deviation": bool(explicit and factor != DEFAULT_FACTOR),
        "value": cutoff,
        "method_key": "Amplitude cut off",
        "rounding": "nearest integer; half up",
        "method_keys_note": "Console method.keys.json records the parsed key; method.rules.json binds its derivation to the same method SHA-256.",
    }
