"""ML-based cook time predictor using pre-trained gradient-boosted tree ensembles.

Two GradientBoostingRegressor ensembles (raw minutes / log-minutes) are compiled
into ml_model_code.py and blended there on degrees-to-go, so score() returns
plain minutes.  The shipped model was trained on 312 real cooks (Meater exports,
Probe-ability exports and community-shared cooks); the README's "Prediction
model" section carries the current numbers, and retrain.py in the
probe-ability-training repository builds it.

The model predicts *minutes remaining* from 17 features:
  - 12 numeric: temperatures, rates, elapsed time, deceleration, stall flag
  - 5 categorical: meat category, animal, cut type, cut, doneness preset

The 5 categorical fields are an artefact of Meater's data model. Category and
animal are largely redundant, and cut_type is derivable from cut. Internally
all five are still passed to the model (it was trained that way), but the
user-facing API is simplified to just (cut, doneness) — see _COOK_NAME_MAP.

ml_model_code.py contains the compiled pure-Python GBT; no scikit-learn needed.
"""

from __future__ import annotations

import logging

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Internal encodings (LabelEncoder alphabetical order, from training data)
# These are implementation details — users never need to touch them.
# ---------------------------------------------------------------------------

_CATEGORY_ENC: dict[str, int] = {
    "beef": 0, "fish": 1, "lamb": 2, "other": 3, "pork": 4, "poultry": 5,
    "bread": 6,   # appended: existing codes unchanged
}
_ANIMAL_ENC: dict[str, int] = {
    "beef": 0, "chicken": 1, "cod": 2, "duck": 3, "lamb": 4,
    "other": 5, "pork": 6, "salmon": 7, "venison": 8, "wild_salmon": 9,
}
_CUT_TYPE_ENC: dict[str, int] = {
    "chicken": 0, "chop": 1, "cod": 2, "duck": 3, "other": 4,
    "roast": 5, "salmon": 6, "steak": 7, "venison": 8, "wild_salmon": 9,
    "bread": 10,  # appended
}
_CUT_ENC: dict[str, int] = {
    "belly": 0, "breast": 1, "brisket": 2, "burger": 3, "butt": 4,
    "chuck": 5, "fillet": 6, "flank": 7, "ground": 8, "leg_lamb": 9,
    "loin": 10, "meatloaf": 11, "other": 12, "picanha": 13, "rib": 14,
    "rib_eye": 15, "rib_pork": 16, "rib_rack": 17, "roast": 18, "rump": 19,
    "shoulder": 20, "sirloin": 21, "steak": 22, "t_bone": 23,
    "tenderloin": 24, "thigh": 25, "tomahawk": 26, "topside": 27, "whole": 28,
    "bread": 29,  # appended: one shared code for all bread cuts (see _CUT_LOOKUP)
}
_DONENESS_ENC: dict[str, int] = {
    "rare": 6, "medium_rare": 3, "medium": 2, "medium_well": 4,
    "well_done": 7, "fall_apart": 0, "pulled": 5,
    "baked": 8,   # appended: bread
}

# ---------------------------------------------------------------------------
# Cut lookup: cut name → (category_enc, animal_enc, cut_type_enc, cut_enc)
# This derives the three redundant fields automatically from the cut alone.
# Add a new row here when adding cuts not listed below.
# ---------------------------------------------------------------------------

# (cut_type, animal, cut_type, cut) codes — MUST be identical to retrain.py's table:
# the compiled model was trained with those codes.  retrain.py refuses to compile
# if they differ.
_CUT_LOOKUP: dict[str, tuple[int, int, int, int]] = {
    "sirloin":    (0, 0, 7, _CUT_ENC["sirloin"]),
    "rib_eye":    (0, 0, 7, _CUT_ENC["rib_eye"]),
    "t_bone":     (0, 0, 7, _CUT_ENC["t_bone"]),
    "rump":       (0, 0, 7, _CUT_ENC["rump"]),
    "tomahawk":   (0, 0, 7, _CUT_ENC["tomahawk"]),
    "picanha":    (0, 0, 7, _CUT_ENC["picanha"]),
    "flank":      (0, 0, 7, _CUT_ENC["flank"]),
    "tenderloin": (0, 0, 7, _CUT_ENC["tenderloin"]),
    "steak":      (0, 0, 7, _CUT_ENC["steak"]),
    "brisket":    (0, 0, 5, _CUT_ENC["brisket"]),
    "chuck":      (0, 0, 5, _CUT_ENC["chuck"]),
    "topside":    (0, 0, 5, _CUT_ENC["topside"]),
    "roast":      (0, 0, 5, _CUT_ENC["roast"]),
    "ground":     (0, 0, 4, _CUT_ENC["ground"]),
    "burger":     (0, 0, 4, _CUT_ENC["burger"]),
    "meatloaf":   (0, 0, 4, _CUT_ENC["meatloaf"]),
    "loin":       (4, 6, 7, _CUT_ENC["loin"]),
    "belly":      (4, 6, 7, _CUT_ENC["belly"]),
    "rib_pork":   (4, 6, 7, _CUT_ENC["rib_pork"]),
    "rib_rack":   (4, 6, 5, _CUT_ENC["rib_rack"]),
    "shoulder":   (4, 6, 5, _CUT_ENC["shoulder"]),
    "butt":       (4, 6, 5, _CUT_ENC["butt"]),
    "breast":     (5, 1, 0, _CUT_ENC["breast"]),
    "duck_breast":(5, 3, 3, _CUT_ENC["breast"]),
    "thigh":      (5, 1, 0, _CUT_ENC["thigh"]),
    "whole":      (5, 1, 0, _CUT_ENC["whole"]),
    "leg_lamb":   (2, 4, 5, _CUT_ENC["leg_lamb"]),
    # Lamb rump: no lamb-rump rows in the training data — lamb codes with the
    # rump/steak cut codes, the same reuse pattern as duck_breast above.
    "rump_lamb":  (2, 4, 7, _CUT_ENC["rump"]),
    "fillet":     (1, 7, 6, _CUT_ENC["fillet"]),
    # Bread: every bread cut shares one cut code.  Only brioche and sourdough have
    # cooks so far (4 + 1 at the 2026-10 retrain), so a per-cut code would hand the
    # trees three never-seen ordinal values to split on; split by cut once there is data.
    "yeasted":    (6, 5, 10, _CUT_ENC["bread"]),
    "sourdough":  (6, 5, 10, _CUT_ENC["bread"]),
    "enriched":   (6, 5, 10, _CUT_ENC["bread"]),
    "rye":        (6, 5, 10, _CUT_ENC["bread"]),
    "inclusions": (6, 5, 10, _CUT_ENC["bread"]),
    "other":      (3, 5, 4, _CUT_ENC["other"]),
}


def _encode(cut: str, doneness: str) -> tuple[int, int, int, int, int]:
    """Encode a (cut, doneness) pair into the 5-tuple the model expects."""
    cat, ani, ctt, cut_e = _CUT_LOOKUP.get(cut, _CUT_LOOKUP["other"])
    prs = _DONENESS_ENC.get(doneness, _DONENESS_ENC["medium"])
    return (cat, ani, ctt, cut_e, prs)


# ---------------------------------------------------------------------------
# Cook-name map — all presets from cook_presets.json expressed inline so that
# no file I/O is needed at import time (avoids the HA blocking-call warning).
# Derived from: Category.label + Cut.label + Doneness.label → _encode(cut_id, don_id)
# Update these maps when cook_presets.json changes — test_predictor.py regenerates
# them from the JSON and fails on any difference.
# ---------------------------------------------------------------------------

_COOK_NAME_MAP: dict[str, tuple[int, int, int, int, int]] = {
    # Beef — Sirloin
    "Beef Sirloin Rare":                _encode("sirloin",     "rare"),
    "Beef Sirloin Medium Rare":         _encode("sirloin",     "medium_rare"),
    "Beef Sirloin Medium":              _encode("sirloin",     "medium"),
    "Beef Sirloin Medium Well":         _encode("sirloin",     "medium_well"),
    "Beef Sirloin Well Done":           _encode("sirloin",     "well_done"),
    # Beef — Rib Eye
    "Beef Rib Eye Rare":                _encode("rib_eye",     "rare"),
    "Beef Rib Eye Medium Rare":         _encode("rib_eye",     "medium_rare"),
    "Beef Rib Eye Medium":              _encode("rib_eye",     "medium"),
    "Beef Rib Eye Medium Well":         _encode("rib_eye",     "medium_well"),
    "Beef Rib Eye Well Done":           _encode("rib_eye",     "well_done"),
    # Beef — Flank
    "Beef Flank Rare":                  _encode("flank",       "rare"),
    "Beef Flank Medium Rare":           _encode("flank",       "medium_rare"),
    "Beef Flank Medium":                _encode("flank",       "medium"),
    "Beef Flank Medium Well":           _encode("flank",       "medium_well"),
    "Beef Flank Well Done":             _encode("flank",       "well_done"),
    # Beef — Brisket
    "Beef Brisket Fall Apart":          _encode("brisket",     "fall_apart"),
    # Beef — Burger
    "Beef Burger Medium Rare":          _encode("burger",      "medium_rare"),
    "Beef Burger Medium":               _encode("burger",      "medium"),
    "Beef Burger Medium Well":          _encode("burger",      "medium_well"),
    "Beef Burger Well Done":            _encode("burger",      "well_done"),
    # Beef — Roast
    "Beef Roast Medium Rare":           _encode("roast",       "medium_rare"),
    "Beef Roast Medium":                _encode("roast",       "medium"),
    "Beef Roast Well Done":             _encode("roast",       "well_done"),
    # Pork — Loin / Chop
    "Pork Loin / Chop Medium":          _encode("loin",        "medium"),
    "Pork Loin / Chop Well Done":       _encode("loin",        "well_done"),
    # Pork — Shoulder
    "Pork Shoulder Pulled":             _encode("shoulder",    "pulled"),
    # Pork — Belly
    "Pork Belly Well Done":             _encode("belly",       "well_done"),
    # Pork — Ribs
    "Pork Ribs Fall Apart":             _encode("rib_pork",    "fall_apart"),
    # Poultry — Chicken Breast
    "Poultry Chicken Breast Medium":    _encode("breast",      "medium"),
    # Poultry — Duck Breast
    "Poultry Duck Breast Medium":       _encode("duck_breast", "medium"),
    # Poultry — Thigh / Leg
    "Poultry Thigh / Leg Well Done":    _encode("thigh",       "well_done"),
    # Poultry — Whole Bird
    "Poultry Whole Bird Well Done":     _encode("whole",       "well_done"),
    # Lamb — Leg
    "Lamb Leg Rare":                    _encode("leg_lamb",    "rare"),
    "Lamb Leg Medium Rare":             _encode("leg_lamb",    "medium_rare"),
    "Lamb Leg Medium":                  _encode("leg_lamb",    "medium"),
    "Lamb Leg Well Done":               _encode("leg_lamb",    "well_done"),
    # Lamb — Rump
    "Lamb Rump Rare":                   _encode("rump_lamb",   "rare"),
    "Lamb Rump Medium Rare":            _encode("rump_lamb",   "medium_rare"),
    "Lamb Rump Medium":                 _encode("rump_lamb",   "medium"),
    "Lamb Rump Well Done":              _encode("rump_lamb",   "well_done"),
    # Lamb — Rack / Ribs
    "Lamb Rack / Ribs Rare":            _encode("rib_rack",    "rare"),
    "Lamb Rack / Ribs Medium Rare":     _encode("rib_rack",    "medium_rare"),
    "Lamb Rack / Ribs Medium":          _encode("rib_rack",    "medium"),
    # Lamb — Shoulder
    "Lamb Shoulder Fall Apart":         _encode("shoulder",    "fall_apart"),
    # Bread — real codes (category 6, cut_type 10, doneness 'baked' 8, one shared bread
    # cut code) since the 2026-10 retrain; retrain.py resolves names through resolve_meat,
    # so training sees the same encoding.
    "Bread Yeasted Baked":              _encode("yeasted",     "baked"),
    "Bread Sourdough Baked":            _encode("sourdough",   "baked"),
    "Bread Enriched (Brioche / Cozonac) Baked": _encode("enriched", "baked"),
    "Bread Rye Baked":                  _encode("rye",         "baked"),
    "Bread With Inclusions Baked":      _encode("inclusions",  "baked"),
    # Other — Fish / Salmon
    "Other Fish / Salmon Medium Rare":  _encode("fillet",      "medium_rare"),
    "Other Fish / Salmon Medium":       _encode("fillet",      "medium"),
    # Other — Other
    "Other Other Medium":               _encode("other",       "medium"),
    "Other Other Well Done":            _encode("other",       "well_done"),
}

# 'Category Cut' → (cut id, ((doneness id, °C), ...)).  A cook started with a typed
# temperature (no doneness picked) keeps its cut; the doneness nearest the target
# is used.  Derived from cook_presets.json like _COOK_NAME_MAP.
_CUT_NAME_MAP: dict[str, tuple[str, tuple[tuple[str, float], ...]]] = {
    "Beef Sirloin":             ("sirloin", (('rare', 50.0), ('medium_rare', 54.0), ('medium', 60.0), ('medium_well', 65.0), ('well_done', 71.0))),
    "Beef Rib Eye":             ("rib_eye", (('rare', 50.0), ('medium_rare', 54.0), ('medium', 60.0), ('medium_well', 65.0), ('well_done', 71.0))),
    "Beef Flank":               ("flank", (('rare', 50.0), ('medium_rare', 54.0), ('medium', 60.0), ('medium_well', 65.0), ('well_done', 71.0))),
    "Beef Brisket":             ("brisket", (('fall_apart', 96.0),)),
    "Beef Burger":              ("burger", (('medium_rare', 55.0), ('medium', 60.0), ('medium_well', 65.0), ('well_done', 71.0))),
    "Beef Roast":               ("roast", (('medium_rare', 57.0), ('medium', 60.0), ('well_done', 71.0))),
    "Pork Loin / Chop":         ("loin", (('medium', 63.0), ('well_done', 71.0))),
    "Pork Shoulder":            ("shoulder", (('pulled', 96.0),)),
    "Pork Belly":               ("belly", (('well_done', 75.0),)),
    "Pork Ribs":                ("rib_pork", (('fall_apart', 93.0),)),
    "Poultry Chicken Breast":   ("breast", (('medium', 74.0),)),
    "Poultry Duck Breast":      ("duck_breast", (('medium', 63.0),)),
    "Poultry Thigh / Leg":      ("thigh", (('well_done', 82.0),)),
    "Poultry Whole Bird":       ("whole", (('well_done', 82.0),)),
    "Lamb Leg":                 ("leg_lamb", (('rare', 52.0), ('medium_rare', 57.0), ('medium', 63.0), ('well_done', 71.0))),
    "Lamb Rump":                ("rump_lamb", (('rare', 52.0), ('medium_rare', 57.0), ('medium', 63.0), ('well_done', 71.0))),
    "Lamb Rack / Ribs":         ("rib_rack", (('rare', 52.0), ('medium_rare', 57.0), ('medium', 63.0))),
    "Lamb Shoulder":            ("shoulder", (('fall_apart', 85.0),)),
    "Bread Yeasted":            ("yeasted", (('baked', 95.0),)),
    "Bread Sourdough":          ("sourdough", (('baked', 93.0),)),
    "Bread Enriched (Brioche / Cozonac)": ("enriched", (('baked', 88.0),)),
    "Bread Rye":                ("rye", (('baked', 96.0),)),
    "Bread With Inclusions":    ("inclusions", (('baked', 98.0),)),
    "Other Fish / Salmon":      ("fillet", (('medium_rare', 52.0), ('medium', 60.0))),
    "Other Other":              ("other", (('medium', 70.0), ('well_done', 75.0))),
}

# 'Category' → a representative cut id, whose category/animal codes are used with
# a generic cut — for a cook started with only a category picked.
_CATEGORY_NAME_MAP: dict[str, str] = {"Beef": "sirloin", "Pork": "loin", "Poultry": "breast", "Lamb": "leg_lamb", "Bread": "yeasted", "Other": "fillet"}


# Fallback encoding for "Custom" or any unrecognised cook name.
# Fallback for a cook name the maps do not know ("Custom", "Cook", legacy exports).
# MUST equal retrain.py's _MEAT_FALLBACK: the model is trained with unknown names
# encoded as a generic "other" cook, so serving them as anything else (this used to
# be a beef steak) applies behaviour the model never learned for them.  retrain.py
# refuses to compile a model if the two differ.
_DEFAULT_MEAT: tuple[int, int, int, int, int] = _encode("other", "medium")


def resolve_meat(cook_name: str, target_temp: float | None = None) -> tuple[int, int, int, int, int]:
    """Meat encoding for a cook name, degrading gracefully:

    - full preset name ("Beef Burger Medium")        → that preset;
    - category + cut ("Beef Burger", typed target)    → that cut, doneness nearest the target;
    - category only ("Beef")                          → that category with a generic cut;
    - anything else ("Custom", "")                    → _DEFAULT_MEAT, exactly as at training time.
    """
    name = (cook_name or "").strip()
    if name in _COOK_NAME_MAP:
        return _COOK_NAME_MAP[name]
    if name in _CUT_NAME_MAP:
        cut_id, doneness = _CUT_NAME_MAP[name]
        don_id = "medium"
        if doneness and target_temp is not None:
            don_id = min(doneness, key=lambda d: abs(d[1] - float(target_temp)))[0]
        return _encode(cut_id, don_id)
    if name in _CATEGORY_NAME_MAP:
        cat_e, ani_e, _, _ = _CUT_LOOKUP.get(_CATEGORY_NAME_MAP[name], _CUT_LOOKUP["other"])
        return (cat_e, ani_e, _CUT_TYPE_ENC["other"], _CUT_ENC["other"], _DONENESS_ENC["medium"])
    return _DEFAULT_MEAT

# Feature order must match the column order used during training exactly.
_FEATURE_ORDER: list[str] = [
    "T_internal_current", "T_ambient_current", "rate_initial", "rate_recent",
    "deceleration", "T_internal_start", "T_remaining", "elapsed_min",
    "T_ambient_mean_so_far", "T_ambient_std_so_far", "in_stall", "T_gap",
    "category_enc", "animal_enc", "cut_type_enc", "cut_enc", "preset_enc",
]


# ---------------------------------------------------------------------------
# Feature engineering
# ---------------------------------------------------------------------------

def _compute_rate(times_s: list[float], temps: list[float], window_s: float) -> float:
    """Rate of temperature change in °C/min over the most recent ``window_s`` seconds."""
    if len(times_s) < 2:
        return 0.0
    cutoff = times_s[-1] - window_s
    # Keep readings in the window; fall back to all readings if fewer than 2 qualify.
    idx = [i for i, t in enumerate(times_s) if t >= cutoff]
    if len(idx) < 2:
        idx = list(range(len(times_s)))
    t0, t1 = times_s[idx[0]], times_s[idx[-1]]
    T0, T1 = temps[idx[0]], temps[idx[-1]]
    dt = t1 - t0
    return 0.0 if dt <= 0 else (T1 - T0) / (dt / 60.0)


def _build_features(
    readings: list[tuple[float, float, float]],
    target_temp: float,
    cook_name: str,
    start_temp: float,
) -> dict[str, float]:
    """Build the 17-feature dict expected by the model."""
    times_abs = [r[0] for r in readings]
    intern    = [r[1] for r in readings]
    ambien    = [r[2] for r in readings]

    t0 = times_abs[0]
    times_rel = [t - t0 for t in times_abs]

    rate_initial = _compute_rate(times_rel, intern, 600.0)   # trailing 10-min window (feature name is historical)
    rate_recent  = _compute_rate(times_rel, intern, 300.0)   # last 5 min
    decel = rate_recent / rate_initial if abs(rate_initial) > 0.01 else 1.0

    T_current  = intern[-1]
    amb_recent = sum(ambien[-3:]) / min(len(ambien), 3)

    # in_stall: rate < 0.2°C/min AND in the 40-80°C zone.
    # Originally 60-80°C (matching Meater training data), but real-world cooks
    # show pronounced stalls at 51-57°C (duck, beef, low-and-slow), so the
    # lower bound is widened to 40°C to catch those.
    in_stall = 1.0 if (abs(rate_recent) < 0.2 and 40 <= T_current <= 80) else 0.0

    # Ambient statistics.
    # T_ambient_mean_so_far was trained as the whole-cook mean, but a whole-cook
    # mean lags badly when the user changes the oven/smoker temperature mid-cook.
    # We substitute the mean of the most recent 10 readings so the feature
    # reflects the *current* cooking environment while retaining enough history
    # to smooth out single-reading noise.  The model was trained with the
    # whole-cook mean, so this is a pragmatic approximation rather than a true
    # retraining fix — but since the recent mean converges to the whole-cook
    # mean during stable cooks, it degrades gracefully.
    window_amb = ambien[-10:] if len(ambien) >= 10 else ambien
    amb_mean   = sum(window_amb) / len(window_amb)
    # Std is computed over the same recent window for consistency.
    amb_std    = (sum((a - amb_mean) ** 2 for a in window_amb) / len(window_amb)) ** 0.5 if len(window_amb) > 1 else 0.0

    cat, ani, ctt, cut, prs = resolve_meat(cook_name, target_temp)

    return {
        "T_internal_current":    T_current,
        "T_ambient_current":     amb_recent,
        "rate_initial":          rate_initial,
        "rate_recent":           rate_recent,
        "deceleration":          decel,
        "T_internal_start":      float(start_temp),
        "T_remaining":           target_temp - T_current,
        "elapsed_min":           float(times_rel[-1]) / 60.0,
        "T_ambient_mean_so_far": amb_mean,
        "T_ambient_std_so_far":  amb_std,
        "in_stall":              in_stall,
        "T_gap":                 amb_recent - T_current,
        "category_enc":          float(cat),
        "animal_enc":            float(ani),
        "cut_type_enc":          float(ctt),
        "cut_enc":               float(cut),
        "preset_enc":            float(prs),
    }


# ---------------------------------------------------------------------------
# MLPredictor — pure-Python inference, no scikit-learn required
# ---------------------------------------------------------------------------

class MLPredictor:
    """Runs cook-time predictions using a pure-Python GBT implementation.

    The model is compiled into ml_model_code.py (base64-encoded struct data +
    a tiny traversal function) so no scikit-learn or other ML library is needed.
    """

    def __init__(self) -> None:
        self._score_fn = None
        self._load_attempted = False

    def load(self) -> bool:
        """Import the compiled model once; True when it is available.

        Blocks while reading the file: async_setup_entry calls this in the
        import executor, after which it only returns the outcome.
        """
        if self._score_fn is not None:
            return True
        if self._load_attempted:
            return False
        try:
            from .ml_model_code import score  # noqa: PLC0415
            self._score_fn = score
            _LOGGER.info("Probe-ability: ML model loaded (pure-Python, no scikit-learn required)")
            return True
        except Exception as exc:  # noqa: BLE001
            # Only set on failure: two entries setting up at once both wait for
            # the import instead of one of them concluding there is no model.
            self._load_attempted = True
            _LOGGER.warning("Probe-ability: ML model unavailable (%s) — using physics model", exc)
            return False

    def predict(
        self,
        readings: list[tuple[float, float, float]],
        target_temp: float,
        cook_name: str,
        start_temp: float,
    ) -> float | None:
        """Return predicted minutes remaining, or None if unavailable.

        ``readings`` is the full list of (timestamp, internal_temp, ambient_temp)
        tuples collected so far for this cook.
        """
        if not self.load():
            return None
        try:
            feats = _build_features(readings, target_temp, cook_name, start_temp)
            row = [feats[k] for k in _FEATURE_ORDER]
            return max(0.0, float(self._score_fn(row)))
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Probe-ability: ML predict error (%s)", exc)
            return None


# Module-level singleton shared across all CookPredictor instances.
ml_predictor = MLPredictor()
