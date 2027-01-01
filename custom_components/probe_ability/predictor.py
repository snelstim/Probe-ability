"""Cook prediction engine with ML primary model and physics fallback.

Primary: GradientBoostingRegressor (ml_predictor.py / model.pkl).
Fallback: Newton's Law of Heating exponential curve fit.

This module has no Home Assistant dependencies and can be tested independently.
Feed it (timestamp, internal_temp, ambient_temp) readings and it predicts
when a target temperature will be reached.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class PredictionResult:
    """Result of a cook prediction."""

    time_remaining_seconds: float | None = None
    eta_timestamp: float | None = None
    rate_per_minute: float | None = None
    phase: str = "collecting"  # collecting | heating | stall | finishing | done | unreachable
    confidence: str = "low"  # low | medium | high
    message: str = ""
    prediction_model: str = ""  # "ml" | "physics" | "" during collecting


# ── Stall, as an event (CookPredictor.stalled) ───────────────────────────────
STALL_WINDOW_S = 15 * 60
STALL_MAX_CHANGE_C = 1.0
STALL_MIN_C = 55.0
STALL_MIN_CLIMB_C = 15.0          # since the lowest reading of the cook
STALL_TARGET_MARGIN_C = 3.0
STALL_AMBIENT_MARGIN_C = 10.0


# ── Combined mode ────────────────────────────────────────────────────────────
# A probe silent this long no longer holds a combined cook open.
COMBINED_STALE_S = 300


def combined_driver(
    results: dict[int, PredictionResult],
    temps: dict[int, float | None],
    last_reading_ts: list[float],
    now: float,
) -> tuple[int, str]:
    """(slot, phase) that speaks for a combined cook.

    ``results`` / ``temps`` hold the active probes by slot.  The cook is "done"
    only when every active probe is done; an unfinished probe that has stopped
    reporting is ignored, so a dead probe cannot hold the cook open.  Until then
    the unfinished probe with the most time left drives it (the coldest one
    while none has an estimate).
    """
    def stale(i: int) -> bool:
        ts = last_reading_ts[i] if i < len(last_reading_ts) else 0
        return ts > 0 and now - ts > COMBINED_STALE_S

    done = [i for i, r in results.items() if r.phase == "done"]
    unfinished = [i for i, r in results.items() if r.phase != "done" and not stale(i)]
    if not unfinished:
        if done:
            return done[0], "done"
        unfinished = list(results)   # every probe is silent and none finished
    with_eta = [i for i in unfinished if results[i].time_remaining_seconds is not None]
    if with_eta:
        driver = max(with_eta, key=lambda i: results[i].time_remaining_seconds)
    else:
        driver = min(
            unfinished,
            key=lambda i: temps[i] if temps.get(i) is not None else float("inf"),
        )
    return driver, results[driver].phase


# ── Reading plausibility ─────────────────────────────────────────────────────
# BLE / sensor glitches occasionally deliver impossible values (an internal
# temperature of -1838 °C was seen in a real export).  Such readings are dropped
# before they enter the cook: they would poison the heating-rate features and the
# exported data.  The training loaders already skip them.
INTERNAL_MIN_C, INTERNAL_MAX_C = -30.0, 300.0
AMBIENT_MIN_C, AMBIENT_MAX_C = -50.0, 600.0


def reading_plausible(internal_temp: float, ambient_temp: float) -> bool:
    """False for NaN or out-of-range temperatures."""
    if internal_temp != internal_temp or ambient_temp != ambient_temp:   # NaN
        return False
    return (INTERNAL_MIN_C <= internal_temp <= INTERNAL_MAX_C
            and AMBIENT_MIN_C <= ambient_temp <= AMBIENT_MAX_C)


# ── Carryover / pull temperature ─────────────────────────────────────────────
# Carryover (the rise after the meat leaves the heat) is driven by the core-to-
# surface temperature gradient, which tracks the *heating rate* at the pull
# (heat flux × size) — not the oven temperature.  The previous ambient-based
# formula ((ambient − target) × 0.06) badly over-estimated hot-oven cooks: a
# whole chicken at 191 °C was pulled 6.5 °C early, coasted only 1.8 °C and the
# cook never finished.  On every clean rest in the export corpus 2 × rate
# landed within ~1.6 °C of the real carryover (the chicken: 2.0 vs 1.8).
CARRYOVER_RATE_FACTOR = 2.0   # °C of carryover per °C/min of heating rate at the pull
MIN_CARRYOVER_C = 1.0
MAX_CARRYOVER_C = 8.0


def has_carryover(cook_name: str | None) -> bool:
    """False for bread: a loaf is baked to a core temperature and does not coast
    up to it, so the target itself is the removal point — no early-pull advice
    and no rest tracking.  (A sourdough heating at 7 °C/min would otherwise be
    told to leave the oven 8 °C short.)"""
    name = (cook_name or "").strip()
    return not (name == "Bread" or name.startswith("Bread "))


def pull_temp(target_temp: float, rate_per_minute: float | None) -> float | None:
    """Temperature at which meat should leave the heat so carryover lands on target.

    None while there is no positive heating rate (stall / cooling): carryover
    cannot be estimated, so no pull advice is shown.
    """
    if rate_per_minute is None or rate_per_minute <= 0:
        return None
    carryover = min(max(rate_per_minute * CARRYOVER_RATE_FACTOR, MIN_CARRYOVER_C), MAX_CARRYOVER_C)
    return round(target_temp - carryover, 1)


class CookPredictor:
    """Predicts cook completion using exponential curve fitting.

    Uses Newton's Law of Heating: dT/dt = k * (T_ambient - T_internal)
    Linearised as: ln(T_ambient - T_internal) = a - k*t
    Fitted via least-squares regression on a sliding window of readings.
    Falls back to linear extrapolation during stalls or when ambient is
    too close to target.
    """

    def __init__(self, target_temp: float) -> None:
        self._target_temp = target_temp
        self.readings: list[tuple[float, float, float]] = []  # (ts, internal, ambient)
        # [[elapsed_s, target_c], ...] — seeded with the target at the first
        # reading, appended on every mid-cook change (set_target / the card's
        # linked input_number).  Exported and shared so training can label each
        # reading against the target that was actually in force.
        self._target_history: list[list[float]] = []

        # Cook name — used by the ML model to select the meat taxonomy encoding.
        # Set by CookMonitor when a cook starts; defaults to "" (triggers fallback).
        self.cook_name: str = ""

        # Internal temperature at the very first reading — ML feature T_internal_start.
        self._start_temp: float | None = None

        # Smoothed time-remaining (seconds) — updated via EMA on every valid
        # prediction so short-term rate noise doesn't cause large display swings.
        # Also served back during stalls / zero-rate moments.
        self._last_stable_remaining: float | None = None

        # Timestamp of the reading that produced _last_stable_remaining.
        # Used to (a) decay the served value so a stale estimate counts down
        # instead of freezing, and (b) stop serving it entirely once it is
        # older than _stale_max_seconds.
        self._last_stable_ts: float | None = None

        # Recent fresh ETA estimates (ts, eta) — confidence is derived from
        # how much these agree.  Stale-served values are deliberately NOT
        # recorded: serving holds the ETA constant by construction, which
        # would fake perfect stability.
        self._recent_etas: list[tuple[float, float]] = []

        # Once the target is reached the cook stays done: meat doesn't
        # un-cook, and without the latch a 0.1°C probe dip below the
        # tolerance line resurrects a large ETA at the cook's peak.
        self._done_latched: bool = False

        # Data collection ends once the readings carry a real signal (see
        # _collection_ready); latched so an ETA never falls back to collecting.
        self._collect_ready: bool = False

        # Rest tracking.  Once the meat is within carryover range of the target
        # and the cooker ambient collapses for good (meat removed from heat),
        # follow the carryover rise and finish the cook at its peak — even when
        # the peak lands short of the target — so a rested cook never hangs.
        self._rest_candidate_ts: float | None = None
        self._rest_candidate_temp: float | None = None
        self._rest_ambient_base: float | None = None
        self._rest_pull_ts: float | None = None
        self._rest_pulled_at: float | None = None
        self._rest_peak: float | None = None
        self._rest_peak_ts: float | None = None
        self._done_via_rest: bool = False
        self._rest_ambient_drop = 0.20         # ambient < 80 % of its 5-min baseline = off the heat
        self._rest_ambient_recover = 0.90      # ...back above 90 % = it was only the lid / door
        self._rest_confirm_seconds = 90.0      # the drop must hold this long to count as a pull
        self._rest_range_c = MAX_CARRYOVER_C + 2.0  # a collapse only counts as a pull this close to target
        self._rest_probe_out_c = 3.0           # internal falling this much right after = probe came out
        self._rest_peak_drop_c = 0.3           # past the peak once readings sit this far below it...
        self._rest_peak_confirm_seconds = 60.0 # ...for this long (and >= 2 readings)
        self._rest_plateau_seconds = 900.0     # ...or the peak has simply held for 15 min
        self._rest_max_seconds = 1800.0        # stop waiting for a peak after 30 min of resting

        # EMA smoothing factor: lower = more stable, slower to react to real
        # changes.  0.15 → a sudden step is ~50% reflected after 4–5 updates
        # (≈2 min at 30 s/reading).
        # When ambient changes significantly (user cranks smoker/oven), the alpha
        # is boosted automatically by _adaptive_alpha() so predictions catch up
        # faster without making normal stable-ambient cooks jumpy.
        self._ema_alpha: float = 0.15

        # Tuning constants
        self._min_readings = 10
        self._min_data_seconds = 600  # normal wait before the first prediction
        # Dynamic collection window (_collection_ready): a fast cook may start
        # earlier, a probe that has barely moved waits a little longer.
        self._collect_floor_s = 300.0       # never predict on less than this
        self._collect_fast_rise_c = 5.0     # ...but this much rise is enough signal
        self._collect_fast_frac = 0.15      # ...as is this share of start→target
        self._collect_steady_s = 120.0      # rate compared over two windows of this length
        self._collect_steady_ratio = 2.0    # ...and must agree within this factor
        self._collect_slow_rise_c = 1.5     # at _min_data_seconds, wait for this much rise...
        self._collect_max_s = 900.0         # ...but never longer than this
        self._collect_preheat_rate = None   # °C/min ambient rise that keeps waiting (None = off)
        self._window_seconds = 2400  # 40 min sliding window for fit
        self._rate_window_seconds = 300  # 5 min window for instantaneous rate
        self._stall_threshold_c = 0.5  # <0.5°C change over stall window = stall
        self._stall_check_seconds = 600  # 10 min sustained = stall
        self._stale_max_seconds = 300  # serve a stale estimate for max 5 min
        self._done_tolerance_c = 0.5  # probe accuracy; within this of target = done
        self._unreachable_window_seconds = 180  # ambient < target this long = unreachable
        self._unreachable_rise_rate = 0.5  # °C/min ambient rise that still counts as preheating
        self._eta_history_seconds = 600  # confidence looks at ETA agreement over this window
        self._eta_history_min = 4  # need this many fresh ETAs before confidence can rise
        self._eta_std_high = 90.0  # ETA std-dev (s) below which confidence may be high
        self._eta_std_medium = 420.0  # ...below which confidence may be medium
        self._eta_band_min_s = 60.0  # forecast band is at least this far either side of the ETA
        self._linear_max_seconds = 4 * 3600  # linear ETA beyond this = rate is noise
        self._jump_reject_limit = 4  # consecutive implausible jumps before accepting
        self._jump_rejects = 0
        self._last_reject_ts: float | None = None

    @property
    def target_temp(self) -> float:
        return self._target_temp

    @target_temp.setter
    def target_temp(self, value: float) -> None:
        if value == self._target_temp:
            return
        self._target_temp = value
        if self.readings and self._target_history:
            elapsed = round(self.readings[-1][0] - self.readings[0][0], 1)
            if self._target_history[-1][0] == elapsed:
                self._target_history[-1][1] = float(value)   # two changes in one reading
            else:
                self._target_history.append([elapsed, float(value)])
        # Re-evaluate the done latch against the new target: raising the
        # target mid-cook must un-latch, lowering it below the peak latches.
        peak = max((ti for _, ti, _ in self.readings), default=None)
        self._done_latched = (
            peak is not None and peak >= value - self._done_tolerance_c
        )

    @property
    def current_temp(self) -> float | None:
        return self.readings[-1][1] if self.readings else None

    @property
    def current_ambient(self) -> float | None:
        return self.readings[-1][2] if self.readings else None

    @property
    def start_temp(self) -> float | None:
        """Internal temperature at the start of the cook (None before the first reading)."""
        if self._start_temp is not None:
            return self._start_temp
        return self.readings[0][1] if self.readings else None

    @property
    def target_history(self) -> list[list[float]]:
        """[[elapsed_s, target_c], ...] — the target at start plus every mid-cook change."""
        return [list(h) for h in self._target_history]

    @property
    def pulled_at_c(self) -> float | None:
        """Internal temperature when the meat was detected leaving the heat (None if never)."""
        return self._rest_pulled_at

    @property
    def rest_peak_c(self) -> float | None:
        """Highest internal temperature reached while resting (None if no rest was detected)."""
        return self._rest_peak

    @property
    def rest_short_c(self) -> float | None:
        """How far the rest peak fell short of the target (None if no rest, or not short)."""
        if self._rest_peak is None:
            return None
        short = self._target_temp - self._rest_peak
        return round(short, 1) if short > self._done_tolerance_c else None

    def remaining_seconds(self) -> float | None:
        """Seconds to the target as the sensor currently publishes them.

        Pure (unlike predict()): the last stable estimate aged to the newest
        reading.  None while collecting, done, or when the estimate is stale.
        """
        if not self.readings or self._done_latched:
            return None
        return self._serve_stale(self.readings[-1][0])

    def forecast_curve(self, points: int = 40) -> dict | None:
        """Projected temperature trajectory from the latest reading to the target.

        Pure: reads the ETA predict() already published (``_serve_stale`` with
        the newest reading's timestamp) instead of calling predict(), which
        mutates smoothing state.  The graph therefore always agrees with the
        sensor, whichever model (ML or physics) produced the ETA.

        The shape is Newton's law with k solved so the curve reaches the target
        exactly at the ETA — it flattens as the meat nears the ambient.  When
        the ambient is too close to the target (the linear-estimate case) it is
        a straight line.  The band is the same curve solved for the earliest and
        the latest finish time published over the last ``_eta_history_seconds``
        (the ETAs the card actually showed, smoothed), widened to at least ±1 min
        and capped at ±50 % of the time remaining.

        Returns None while there is nothing to forecast (collecting, done,
        resting, no fresh ETA).  Otherwise::

            {"eta_ts", "early_ts", "late_ts",
             "curve": [[ts, c]], "band": [[ts, lo_c, hi_c]]}

        ``band`` runs to ``late_ts``; ``curve`` stops at the ETA.
        """
        if not self.readings or self._done_latched or self._rest_pulled_at is not None:
            return None
        now_ts, current, ambient = self.readings[-1]
        target = self._target_temp
        if current >= target - self._done_tolerance_c:
            return None
        remaining = self._serve_stale(now_ts)
        if remaining is None or remaining <= 0:
            return None

        # Earliest / latest finish time the card has shown recently (always
        # including the current one), as seconds from now.
        etas = [e for t, e in self._recent_etas if t >= now_ts - self._eta_history_seconds]
        etas.append(now_ts + remaining)
        early = max(min(min(etas) - now_ts, remaining - self._eta_band_min_s), 0.5 * remaining)
        late = min(max(max(etas) - now_ts, remaining + self._eta_band_min_s), 1.5 * remaining)

        gap_now = ambient - current
        gap_target = ambient - target
        curved = gap_target > 1.0 and gap_now > gap_target

        def temp_at(t: float, reach_s: float) -> float:
            """Temperature t seconds from now on a curve that hits the target after reach_s."""
            if t >= reach_s:
                return target
            if curved:
                k = -math.log(gap_target / gap_now) / reach_s
                return ambient - gap_now * math.exp(-k * t)
            return current + (target - current) * t / reach_s

        points = max(int(points), 2)
        curve = [
            [round(now_ts + remaining * i / (points - 1), 1),
             round(temp_at(remaining * i / (points - 1), remaining), 2)]
            for i in range(points)
        ]
        band = [
            [round(now_ts + late * i / (points - 1), 1),
             round(temp_at(late * i / (points - 1), late), 2),    # slower arrival = lower edge
             round(temp_at(late * i / (points - 1), early), 2)]   # faster arrival = upper edge
            for i in range(points)
        ]
        return {
            "eta_ts": round(now_ts + remaining, 1),
            "early_ts": round(now_ts + early, 1),
            "late_ts": round(now_ts + late, 1),
            "curve": curve,
            "band": band,
        }

    def add_reading(
        self, timestamp: float, internal_temp: float, ambient_temp: float
    ) -> None:
        """Add a temperature reading (silently ignored when physically implausible)."""
        if not reading_plausible(internal_temp, ambient_temp):
            return
        self.readings.append((timestamp, internal_temp, ambient_temp))
        if self._start_temp is None:
            self._start_temp = internal_temp
        if not self._target_history:
            self._target_history = [[0.0, float(self._target_temp)]]

    def reset(self) -> None:
        """Clear all readings and derived state for a new cook."""
        self.readings.clear()
        self._start_temp = None
        self._last_stable_remaining = None
        self._last_stable_ts = None
        self._recent_etas.clear()
        self._done_latched = False
        self._collect_ready = False
        self._reset_rest()
        self._target_history = []

    def to_dict(self) -> dict:
        """Serialise state for persistence."""
        return {
            "target_temp": self._target_temp,
            "readings": self.readings,
            "last_stable_remaining": self._last_stable_remaining,
            "last_stable_ts": self._last_stable_ts,
            "cook_name": self.cook_name,
            "start_temp": self._start_temp,
            "done_latched": self._done_latched,
            "collect_ready": self._collect_ready,
            "target_history": [list(h) for h in self._target_history],
            "rest": {
                "pull_ts": self._rest_pull_ts,
                "pulled_at": self._rest_pulled_at,
                "peak": self._rest_peak,
                "peak_ts": self._rest_peak_ts,
                "ambient_base": self._rest_ambient_base,
                "done_via_rest": self._done_via_rest,
            },
        }

    @classmethod
    def from_dict(cls, data: dict) -> CookPredictor:
        """Restore from serialised state."""
        predictor = cls(target_temp=data["target_temp"])
        predictor.readings = [tuple(r) for r in data.get("readings", [])]
        predictor._last_stable_remaining = data.get("last_stable_remaining")
        predictor._last_stable_ts = data.get("last_stable_ts")
        predictor.cook_name = data.get("cook_name", "")
        predictor._start_temp = data.get("start_temp")
        predictor._done_latched = data.get("done_latched", False)
        if "collect_ready" in data:
            predictor._collect_ready = bool(data["collect_ready"])
        elif len(predictor.readings) >= predictor._min_readings:
            # Saved before the dynamic window existed: keep a cook that was
            # already predicting from dropping back to collecting.
            span = predictor.readings[-1][0] - predictor.readings[0][0]
            predictor._collect_ready = span >= predictor._min_data_seconds
        hist = data.get("target_history")
        predictor._target_history = (
            [[float(e), float(v)] for e, v in hist] if hist
            else ([[0.0, float(data["target_temp"])]] if predictor.readings else [])
        )
        rest = data.get("rest") or {}
        predictor._rest_pull_ts = rest.get("pull_ts")
        predictor._rest_pulled_at = rest.get("pulled_at")
        predictor._rest_peak = rest.get("peak")
        predictor._rest_peak_ts = rest.get("peak_ts")
        predictor._rest_ambient_base = rest.get("ambient_base")
        predictor._done_via_rest = bool(rest.get("done_via_rest", False))
        return predictor

    def predict(self) -> PredictionResult:
        """Run prediction based on collected readings."""
        # Done?  Within probe accuracy of target counts — holding out for the
        # exact reading keeps the countdown alive on a cook that is finished
        # for every practical purpose.  Latched: once reached, the cook stays
        # done even if the reading dips afterwards (meat doesn't un-cook).
        if self.readings:
            now_ts, current_temp, _ = self.readings[-1]
            if (self._done_via_rest and self._rest_peak is not None
                    and current_temp > self._rest_peak + 1.0):
                # "Done" after a rest, but the meat is climbing again — it went
                # back on the heat.  Un-latch and carry on as a normal cook.
                self._done_latched = False
                self._reset_rest()
            if self._done_latched or current_temp >= self._target_temp - self._done_tolerance_c:
                self._done_latched = True
                return PredictionResult(
                    time_remaining_seconds=0,
                    eta_timestamp=now_ts,
                    phase="done",
                    confidence="high",
                    message=self._done_message(),
                )

        if len(self.readings) < self._min_readings:
            return PredictionResult(
                phase="collecting",
                message=(
                    f"Collecting data ({len(self.readings)}/{self._min_readings} readings)"
                ),
            )

        now_ts, current_temp, _ = self.readings[-1]

        # Removed from heat?  Follow the rest and finish the cook at its peak.
        rest = self._track_rest() if has_carryover(self.cook_name) else None
        if rest is not None:
            return rest

        if not self._collection_ready():
            span = now_ts - self.readings[0][0]
            if span >= self._min_data_seconds:
                message = "Waiting for the temperature to rise"
            else:
                message = (
                    f"Need more data ({span / 60:.0f}/{self._min_data_seconds / 60:.0f} min)"
                )
            return PredictionResult(phase="collecting", message=message)

        # Build sliding window
        windowed = self._windowed_readings()
        data_span = windowed[-1][0] - windowed[0][0]

        rate = self._calculate_rate(windowed)
        phase = self._detect_phase(windowed, rate)
        avg_ambient = sum(ta for _, _, ta in windowed) / len(windowed)
        confidence = self._assess_confidence(windowed, data_span)

        # Target thermodynamically unreachable: ambient has been below the
        # target for a sustained period and isn't rising, so the meat cannot
        # get there.  An honest "won't finish at this heat" beats fabricating
        # an ETA (fire died, lid open, cooker turned off...).
        if self._target_unreachable():
            return PredictionResult(
                phase="unreachable",
                confidence="high",
                message=(
                    "Ambient temperature is below the target — the target "
                    "cannot be reached unless the heat is increased"
                ),
            )

        # Target above ambient — exponential model won't work, linear only
        if self._target_temp >= avg_ambient - 1.0:
            return self._linear_estimate(
                now_ts, current_temp, rate, phase,
                message="Ambient temp near/below target; linear estimate only",
                confidence=confidence,
            )

        # Stall — exponential breaks down; serve the last stable estimate so
        # the display never falls back to 0 or unknown.
        if phase == "stall":
            result = self._linear_estimate(
                now_ts, current_temp, rate, "stall",
                message="Stall detected; estimate may be inaccurate",
                confidence=confidence,
            )
            if result.time_remaining_seconds is not None:
                result.time_remaining_seconds = self._gate_fresh(
                    result.time_remaining_seconds, now_ts
                )
            if result.time_remaining_seconds is not None and result.time_remaining_seconds > 0:
                smoothed = self._smooth(result.time_remaining_seconds)
                self._last_stable_remaining = smoothed
                self._last_stable_ts = now_ts
                self._record_eta(now_ts, smoothed)
                result.time_remaining_seconds = smoothed
                result.eta_timestamp = now_ts + smoothed
            elif result.time_remaining_seconds is None:
                stale = self._serve_stale(now_ts)
                if stale is not None:
                    result.time_remaining_seconds = stale
                    result.eta_timestamp = now_ts + stale
                    result.confidence = "low"  # served, not computed
            return result

        # Primary: ML model (falls back to physics if model unavailable)
        ml_remaining = self._ml_estimate()
        if ml_remaining is not None:
            remaining = ml_remaining
            used_model = "ml"
        else:
            remaining = self._exponential_estimate(windowed, avg_ambient, current_temp)
            used_model = "physics"

        if remaining is not None:
            remaining = self._gate_fresh(remaining, now_ts)
        if remaining is not None and remaining > 0:
            remaining = self._smooth(remaining)
            self._last_stable_remaining = remaining
            self._last_stable_ts = now_ts
            self._record_eta(now_ts, remaining)
            return PredictionResult(
                time_remaining_seconds=remaining,
                eta_timestamp=now_ts + remaining,
                rate_per_minute=rate,
                phase=phase,
                confidence=confidence,
                prediction_model=used_model,
            )

        # Fallback: linear
        result = self._linear_estimate(
            now_ts, current_temp, rate, phase,
            message="Exponential fit failed; using linear estimate",
            confidence=confidence,
        )
        if result.time_remaining_seconds is not None:
            result.time_remaining_seconds = self._gate_fresh(
                result.time_remaining_seconds, now_ts
            )
        if result.time_remaining_seconds is not None and result.time_remaining_seconds > 0:
            smoothed = self._smooth(result.time_remaining_seconds)
            self._last_stable_remaining = smoothed
            self._last_stable_ts = now_ts
            self._record_eta(now_ts, smoothed)
            result.time_remaining_seconds = smoothed
            result.eta_timestamp = now_ts + smoothed
        elif result.time_remaining_seconds is None:
            # Rate is too low / direction reversed to compute a fresh estimate.
            # Serve a decayed version of the last known-good value so the
            # display doesn't blank out during a momentary flat spot — but
            # only briefly (see _serve_stale); a long gap means the estimate
            # is genuinely unknown and pretending otherwise misleads.
            stale = self._serve_stale(now_ts)
            if stale is not None:
                result.time_remaining_seconds = stale
                result.eta_timestamp = now_ts + stale
                result.confidence = "low"  # served, not computed
        return result

    def _ml_estimate(self) -> float | None:
        """Return ML-predicted seconds remaining, or None if unavailable.

        Imports ml_predictor lazily so the module works without scikit-learn
        installed (HA will log a warning and fall back to the physics model).
        """
        try:
            from .ml_predictor import ml_predictor  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            return None
        if len(self.readings) < self._min_readings:
            return None
        result = ml_predictor.predict(
            readings=self.readings,
            target_temp=self._target_temp,
            cook_name=self.cook_name,
            start_temp=self._start_temp if self._start_temp is not None else self.readings[0][1],
        )
        return result * 60.0 if result is not None else None

    def _adaptive_alpha(self) -> float:
        """EMA weight for the current update.

        Normally returns the base alpha (0.15) for stable, noise-free smoothing.
        When the ambient temperature has recently jumped (user cranked the smoker
        or oven mid-cook), we boost alpha so predictions respond within 2–3
        readings rather than 20+, then let it decay back once things stabilise.

        Formula: compare the mean of the last 5 ambient readings against the
        mean of all earlier readings.  Each extra 10 °C of step adds 0.1 to
        alpha, capped at 0.7.
        """
        n = len(self.readings)
        if n < 10:
            return self._ema_alpha
        recent = [r[2] for r in self.readings[-5:]]
        prior  = [r[2] for r in self.readings[:-5]]
        recent_mean = sum(recent) / len(recent)
        prior_mean  = sum(prior)  / len(prior)
        delta = abs(recent_mean - prior_mean)
        boost = delta / 10.0 * 0.1          # +0.1 per 10 °C step
        return min(0.7, self._ema_alpha + boost)

    def _smooth(self, new_value: float) -> float:
        """Blend a new estimate with the previous one via EMA.

        First call (no previous value) returns the raw value so we don't
        start with a biased estimate.  Uses _adaptive_alpha() so the smoothing
        automatically reacts faster when the ambient temperature has changed.
        """
        if self._last_stable_remaining is None:
            return new_value
        # Don't blend against an estimate that has gone stale (e.g. after a
        # long stall) — it would drag fresh estimates toward outdated history.
        if (
            self._last_stable_ts is not None
            and self.readings
            and self.readings[-1][0] - self._last_stable_ts > self._stale_max_seconds
        ):
            return new_value
        # Age the previous estimate by the time that has passed since it was
        # made.  Without this the EMA blends a fresh remaining-time against a
        # value that is already stale by one reading interval, and settles at
        # a steady lag of (1 - alpha) / alpha readings behind the truth
        # (~2.8 min at alpha 0.15 / 30 s readings) — invisible on an 8 h
        # brisket, the whole endgame error on a 25 min lamb.
        prev = self._last_stable_remaining
        if self._last_stable_ts is not None and self.readings:
            prev -= self.readings[-1][0] - self._last_stable_ts
        if prev <= 0:
            return new_value
        alpha = self._adaptive_alpha()
        return alpha * new_value + (1 - alpha) * prev

    def _done_message(self) -> str:
        if self._done_via_rest and self._rest_peak is not None:
            short = self._target_temp - self._rest_peak
            if short > self._done_tolerance_c:
                return f"Rested — peaked at {self._rest_peak:.1f}°C, {short:.1f}°C below target"
            return f"Rested — peaked at {self._rest_peak:.1f}°C, target reached"
        return "Target temperature reached"

    def _reset_rest(self) -> None:
        self._rest_candidate_ts = None
        self._rest_candidate_temp = None
        self._rest_ambient_base = None
        self._rest_pull_ts = None
        self._rest_pulled_at = None
        self._rest_peak = None
        self._rest_peak_ts = None
        self._done_via_rest = False

    def _ambient_baseline(self, before_ts: float) -> float | None:
        """Mean ambient over the five minutes ending just before ``before_ts``."""
        window = [ta for ts, _, ta in self.readings if before_ts - 300.0 <= ts < before_ts]
        return sum(window) / len(window) if len(window) >= 2 else None

    def _track_rest(self) -> PredictionResult | None:
        """Detect the meat leaving the heat and follow the carryover rest.

        A pull is a *terminal* ambient collapse (> 20 % below the 5-min baseline,
        sustained 90 s) while the meat is within carryover range of the target.
        A dip that recovers (lid / door) is discarded, and a reading that plunges
        right after the drop means the probe left the meat, not a rest.  Once a
        pull is confirmed the running peak is tracked — unless the ambient
        recovers (fire back, meat back in), which cancels the rest; when readings
        sit clearly below the peak (or it has held 15 min, or 30 min pass) the cook is
        finished at that peak, with the shortfall reported when the rest did
        not make the target.  Returns None while nothing rest-related applies.
        """
        now_ts, cur, amb = self.readings[-1]

        if self._rest_pull_ts is None:
            if self._rest_candidate_ts is None:
                if cur < self._target_temp - self._rest_range_c:
                    return None
                base = self._ambient_baseline(now_ts)
                if base is None or base <= 0 or amb >= base * (1.0 - self._rest_ambient_drop):
                    return None
                self._rest_candidate_ts, self._rest_candidate_temp, self._rest_ambient_base = now_ts, cur, base
                return None
            # Candidate pull: has the drop held, and is the probe still in the meat?
            if (amb >= self._rest_ambient_base * self._rest_ambient_recover
                    or cur < self._rest_candidate_temp - self._rest_probe_out_c):
                self._rest_candidate_ts = self._rest_candidate_temp = self._rest_ambient_base = None
                return None
            if now_ts - self._rest_candidate_ts < self._rest_confirm_seconds:
                return None
            self._rest_pull_ts, self._rest_pulled_at = self._rest_candidate_ts, self._rest_candidate_temp
            since = [(ts, ti) for ts, ti, _ in self.readings if ts >= self._rest_candidate_ts]
            self._rest_peak_ts, self._rest_peak = max(since, key=lambda r: r[1])

        # Back on the heat?  (fire recovered, or the meat went back in.)  Then
        # this was never a rest: forget it and resume normal prediction.
        if (self._rest_ambient_base is not None
                and amb >= self._rest_ambient_base * self._rest_ambient_recover):
            self._reset_rest()
            return None

        # Resting: follow the peak.
        if cur > self._rest_peak:
            self._rest_peak, self._rest_peak_ts = cur, now_ts
        below = [ts for ts, ti, _ in self.readings
                 if ts > self._rest_peak_ts and ti <= self._rest_peak - self._rest_peak_drop_c]
        past_peak = (len(below) >= 2 and now_ts - below[0] >= self._rest_peak_confirm_seconds
                     and cur <= self._rest_peak - self._rest_peak_drop_c)
        plateau = now_ts - self._rest_peak_ts >= self._rest_plateau_seconds
        if past_peak or plateau or now_ts - self._rest_pull_ts >= self._rest_max_seconds:
            self._done_latched = True
            self._done_via_rest = True
            return PredictionResult(
                time_remaining_seconds=0, eta_timestamp=now_ts, phase="done",
                confidence="high", message=self._done_message(),
            )
        rise = cur - self._rest_pulled_at
        return PredictionResult(
            phase="finishing", confidence="high",
            message=(f"Resting — {rise:+.1f}°C carryover so far "
                     f"(peak {self._rest_peak:.1f}°C, target {self._target_temp:.1f}°C)"),
        )

    def stalled(self) -> bool:
        """Whether the meat has stalled, strictly enough to act on.

        The "stall" phase only labels the card: it flickers, and also shows
        while a probe settles, in a low oven near the end, or off the heat.
        Here the meat must have climbed to 55 °C or more, still be well short of
        its target, and hold for 15 minutes in a cooker that is clearly hotter.
        Replayed on 144 real cooks this found 23 of 28 plateaus, typically
        within minutes, and 7 shorter ones.
        """
        if not self.readings or self._done_latched or self._rest_pulled_at is not None:
            return False
        now_ts, current, _ = self.readings[-1]
        if current < STALL_MIN_C or current > self._target_temp - STALL_TARGET_MARGIN_C:
            return False
        window = []
        for reading in reversed(self.readings):
            if reading[0] < now_ts - STALL_WINDOW_S:
                break
            window.append(reading)
        return (
            len(window) >= 3
            and now_ts - window[-1][0] >= STALL_WINDOW_S * 0.8
            and abs(current - window[-1][1]) < STALL_MAX_CHANGE_C
            and max(r[1] for r in window) - current < STALL_MAX_CHANGE_C
            and sum(r[2] for r in window) / len(window) >= current + STALL_AMBIENT_MARGIN_C
            and current - min(r[1] for r in self.readings) >= STALL_MIN_CLIMB_C
        )

    def _target_unreachable(self) -> bool:
        """True when ambient has stayed below target long enough that the
        internal temperature physically cannot reach it.

        Two conditions, both over the last _unreachable_window_seconds:
          1. Every ambient reading is below the target temperature.
          2. Ambient is not meaningfully rising (rules out an actively
             preheating cooker, where "below target" is temporary).
        """
        now_ts = self.readings[-1][0]
        cutoff = now_ts - self._unreachable_window_seconds
        window = [r for r in self.readings if r[0] >= cutoff]
        # Sparse data (probe dropouts, long reading gaps) can leave too few
        # readings inside the window — include the newest reading before the
        # cutoff so the window genuinely spans the check period.
        bound_idx = len(self.readings) - len(window) - 1
        if bound_idx >= 0:
            window.insert(0, self.readings[bound_idx])
        if len(window) < 2 or window[-1][0] - window[0][0] < self._unreachable_window_seconds * 0.8:
            return False
        if any(ta >= self._target_temp for _, _, ta in window):
            return False
        dt_min = (window[-1][0] - window[0][0]) / 60.0
        ambient_rise_rate = (window[-1][2] - window[0][2]) / dt_min
        return ambient_rise_rate <= self._unreachable_rise_rate

    def _gate_fresh(self, fresh: float, now_ts: float) -> float | None:
        """Reject a fresh estimate that leaps implausibly above the last one.

        Stall exits produce near-zero heating rates whose extrapolations can
        claim many extra hours in a single step; accepting one such value
        poisons the EMA and the stale-serving baseline for minutes afterwards.
        A genuine slowdown re-asserts itself on every subsequent reading, so
        after _jump_reject_limit consecutive rejected readings the new level
        is accepted as real.
        """
        base = self._last_stable_remaining
        if base is None:
            self._jump_rejects = 0
            return fresh
        cap = max(base * 2.0, base + 1800.0)
        if fresh > cap:
            if self._last_reject_ts != now_ts:  # count once per reading
                self._jump_rejects += 1
                self._last_reject_ts = now_ts
            if self._jump_rejects <= self._jump_reject_limit:
                return None
        self._jump_rejects = 0
        return fresh

    def _serve_stale(self, now_ts: float) -> float | None:
        """Return a decayed version of the last stable estimate, or None.

        Holds the original ETA fixed: if we said N seconds remaining at time
        T0, at time T we serve N - (T - T0) so the countdown keeps moving
        instead of freezing.  Returns None once the estimate is older than
        _stale_max_seconds or its ETA has already passed — at that point an
        honest "no estimate" beats a fabricated number.
        """
        if self._last_stable_remaining is None or self._last_stable_ts is None:
            return None
        age = now_ts - self._last_stable_ts
        if age > self._stale_max_seconds:
            return None
        remaining = self._last_stable_remaining - age
        return remaining if remaining > 0 else None

    # ── Data collection ─────────────────────────────────────────────────

    def _collection_ready(self) -> bool:
        """True once there is enough signal for a first prediction (latched).

        A fixed 10-minute wait is a third of a hot-and-fast cook or a bread,
        so a steady rise of several degrees ends collecting early.  A probe
        that has barely moved by the normal 10 minutes waits a little longer,
        up to _collect_max_s, after which an ETA is shown regardless.
        """
        if self._collect_ready:
            return True
        if len(self.readings) < self._min_readings:
            return False
        span = self.readings[-1][0] - self.readings[0][0]
        if span >= self._collect_max_s:
            ready = True
        elif self._preheating():
            ready = False
        elif span >= self._min_data_seconds and self._collect_rise() >= self._collect_slow_rise_c:
            ready = True
        else:
            ready = span >= self._collect_floor_s and self._fast_signal()
        self._collect_ready = ready
        return ready

    def _collect_rise(self) -> float:
        """Rise from the lowest reading so far — a probe settling after it goes
        in (warm from the air, cooling into cold meat) is not progress."""
        low = min(ti for _, ti, _ in self.readings)
        return self.readings[-1][1] - low

    def _fast_signal(self) -> bool:
        """A large, steady rise: enough to predict before the normal wait."""
        rise = self._collect_rise()
        low = min(ti for _, ti, _ in self.readings)
        span_to_target = self._target_temp - low
        big = rise >= self._collect_fast_rise_c or (
            span_to_target > 0 and rise / span_to_target >= self._collect_fast_frac
        )
        if not big:
            return False
        # Steady: the last two windows both rise at a similar rate, so a probe
        # insertion jump or a single spike can't end collecting.
        now = self.readings[-1][0]
        w = self._collect_steady_s
        recent = self._rate_between(now - w, now)
        before = self._rate_between(now - 2 * w, now - w)
        if recent is None or before is None or recent <= 0 or before <= 0:
            return False
        ratio = recent / before
        return 1 / self._collect_steady_ratio <= ratio <= self._collect_steady_ratio

    def _rate_between(self, t0: float, t1: float) -> float | None:
        """Internal-temperature rate (°C/min) across readings within [t0, t1]."""
        sel = [(t, ti) for t, ti, _ in self.readings if t0 <= t <= t1]
        if len(sel) < 2 or sel[-1][0] - sel[0][0] < 1:
            return None
        return (sel[-1][1] - sel[0][1]) / (sel[-1][0] - sel[0][0]) * 60

    def _preheating(self) -> bool:
        """Ambient still climbing fast (oven / smoker coming up to temperature)."""
        if self._collect_preheat_rate is None:
            return False
        now = self.readings[-1][0]
        sel = [(t, ta) for t, _, ta in self.readings if t >= now - self._rate_window_seconds]
        if len(sel) < 2 or sel[-1][0] - sel[0][0] < 1:
            return False
        rate = (sel[-1][1] - sel[0][1]) / (sel[-1][0] - sel[0][0]) * 60
        return rate > self._collect_preheat_rate

    @property
    def collecting_waiting_for_rise(self) -> bool:
        """Past the normal wait but the probe has barely moved yet."""
        if self._collect_ready or len(self.readings) < self._min_readings:
            return False
        return self.readings[-1][0] - self.readings[0][0] >= self._min_data_seconds

    @property
    def collect_progress(self) -> int:
        """0–100 towards the first prediction: the furthest-along of the ways to get there."""
        if self._collect_ready:
            return 100
        if not self.readings:
            return 0
        n = len(self.readings)
        if n < self._min_readings:
            # Readings come in every ~30 s, so the count tracks time here.
            return min(99, round(n / self._min_readings * self._collect_floor_s / self._min_data_seconds * 100))
        span = self.readings[-1][0] - self.readings[0][0]
        rise = max(0.0, self._collect_rise())
        fast = min(span / self._collect_floor_s, 1) * min(rise / self._collect_fast_rise_c, 1)
        slow_need = self._collect_slow_rise_c
        normal = min(span / self._min_data_seconds, 1) * (
            min(rise / slow_need, 1) if slow_need > 0 else 1
        )
        cap = span / self._collect_max_s
        return min(99, round(max(fast, normal, cap) * 100))

    # ── Internal helpers ────────────────────────────────────────────────

    def _windowed_readings(self) -> list[tuple[float, float, float]]:
        now_ts = self.readings[-1][0]
        window_start = now_ts - self._window_seconds
        windowed = [(t, ti, ta) for t, ti, ta in self.readings if t >= window_start]
        if len(windowed) < self._min_readings:
            windowed = self.readings[-self._min_readings :]
        return windowed

    def _calculate_rate(
        self, readings: list[tuple[float, float, float]]
    ) -> float | None:
        """Rate in °C/minute over recent readings."""
        if len(readings) < 2:
            return None
        cutoff = readings[-1][0] - self._rate_window_seconds
        recent = [r for r in readings if r[0] >= cutoff]
        if len(recent) < 2:
            recent = readings[-2:]
        dt = recent[-1][0] - recent[0][0]
        if dt < 1:
            return None
        return (recent[-1][1] - recent[0][1]) / dt * 60

    def _detect_phase(
        self,
        readings: list[tuple[float, float, float]],
        rate: float | None,
    ) -> str:
        if rate is None:
            return "collecting"

        # Check for stall: minimal temp change over stall window
        stall_cutoff = readings[-1][0] - self._stall_check_seconds
        stall_readings = [r for r in readings if r[0] >= stall_cutoff]
        if len(stall_readings) >= 2:
            temp_change = abs(stall_readings[-1][1] - stall_readings[0][1])
            time_span = stall_readings[-1][0] - stall_readings[0][0]
            if time_span >= self._stall_check_seconds * 0.8 and temp_change < self._stall_threshold_c:
                return "stall"

        # Close to target = finishing
        temp_range = self._target_temp - readings[0][1]
        if temp_range > 0:
            progress = (readings[-1][1] - readings[0][1]) / temp_range
            if progress > 0.85:
                return "finishing"

        return "heating"

    def _record_eta(self, now_ts: float, remaining: float) -> None:
        """Record a freshly computed ETA for confidence assessment."""
        self._recent_etas.append((now_ts, now_ts + remaining))
        cutoff = now_ts - self._eta_history_seconds
        self._recent_etas = [(t, e) for t, e in self._recent_etas if t >= cutoff]

    def _assess_confidence(
        self,
        readings: list[tuple[float, float, float]],
        data_span: float,
    ) -> str:
        """Confidence = data quantity cap ∧ ETA stability.

        Elapsed time alone says nothing about whether the estimate is any
        good — a cook can run for hours while predictions swing wildly.  So
        the old clock-based tiers only *cap* confidence; to actually reach a
        tier, the recent fresh ETAs must agree with each other (low std-dev
        of predicted finish times).
        """
        # Data-quantity cap (the old behaviour, demoted to an upper bound)
        if data_span > 1800 and len(readings) > 30:
            cap = 3
        elif data_span > 900:
            cap = 2
        else:
            cap = 1

        now_ts = self.readings[-1][0]
        cutoff = now_ts - self._eta_history_seconds
        etas = [e for t, e in self._recent_etas if t >= cutoff]
        if len(etas) < self._eta_history_min:
            stability = 1
        else:
            mean = sum(etas) / len(etas)
            std = (sum((e - mean) ** 2 for e in etas) / len(etas)) ** 0.5
            if std < self._eta_std_high:
                stability = 3
            elif std < self._eta_std_medium:
                stability = 2
            else:
                stability = 1

        return ("low", "medium", "high")[min(cap, stability) - 1]

    def _exponential_estimate(
        self,
        readings: list[tuple[float, float, float]],
        avg_ambient: float,  # kept for API compatibility but not used for k fit
        current_temp: float,
    ) -> float | None:
        """Estimate remaining time using Newton's Law of Heating.

        The classic linearised fit (ln(T_amb - T_int) vs time) assumes constant
        ambient, which breaks badly when the user cranks the smoker mid-cook.

        Instead we estimate the heat-transfer coefficient k directly from
        consecutive reading pairs:

            k  =  (dT_internal / dt)  /  (T_ambient(t) - T_internal(t))

        This is valid even when T_ambient changes over time.  We then project
        remaining time using the *current* ambient so an immediate oven-temp
        change is reflected in the very next prediction rather than waiting for
        the window average to catch up.
        """
        k_values: list[float] = []
        for i in range(1, len(readings)):
            t0r, ti0, ta0 = readings[i - 1]
            t1r, ti1, ta1 = readings[i]
            dt = t1r - t0r
            if dt < 5:
                continue
            # Average conditions across the interval
            avg_gap = ((ta0 - ti0) + (ta1 - ti1)) / 2.0
            if avg_gap < 1.0:
                continue
            k = ((ti1 - ti0) / dt) / avg_gap   # in s⁻¹
            if 1e-6 < k < 0.1:                 # sanity bounds
                k_values.append(k)

        if len(k_values) < 3:
            return None

        # Robust mean: drop values more than 2 std-devs from the median to
        # reduce the influence of noisy readings (probe contact, lid opening).
        k_values.sort()
        mid = len(k_values) // 2
        k_med = k_values[mid]
        variance = sum((v - k_med) ** 2 for v in k_values) / len(k_values)
        k_std = variance ** 0.5
        filtered = [v for v in k_values if abs(v - k_med) <= 2 * k_std] if k_std > 0 else k_values
        k = sum(filtered) / len(filtered)

        if k <= 0:
            return None

        # Project using the *current* ambient so a mid-cook temperature change
        # is immediately reflected — not damped by the window history.
        current_amb = readings[-1][2]
        diff_current = current_amb - current_temp
        diff_target  = current_amb - self._target_temp

        if diff_target <= 0 or diff_current <= 0:
            return None

        remaining = -(1.0 / k) * math.log(diff_target / diff_current)
        return remaining if remaining > 0 else None

    def _linear_estimate(
        self,
        now_ts: float,
        current_temp: float,
        rate: float | None,
        phase: str,
        message: str = "",
        confidence: str = "low",
    ) -> PredictionResult:
        """Fallback linear extrapolation.

        A projection beyond _linear_max_seconds means the rate is noise
        relative to the remaining gap (typical at stall entry/exit) — no
        estimate is more honest than a many-hour extrapolation.
        """
        if rate is not None and rate > 0.001:
            remaining = (self._target_temp - current_temp) / rate * 60
            if remaining > self._linear_max_seconds:
                return PredictionResult(
                    phase=phase,
                    rate_per_minute=rate,
                    confidence=confidence,
                    prediction_model="physics",
                    message=message or "Insufficient trend to estimate",
                )
            return PredictionResult(
                time_remaining_seconds=remaining,
                eta_timestamp=now_ts + remaining,
                rate_per_minute=rate,
                phase=phase,
                confidence=confidence,
                message=message,
                prediction_model="physics",
            )
        return PredictionResult(
            phase=phase,
            rate_per_minute=rate,
            confidence=confidence,
            prediction_model="physics",
            message=message or "Insufficient trend to estimate",
        )
