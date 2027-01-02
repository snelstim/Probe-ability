"""The user's own meat cuts, changed temperatures, and which cuts are hidden.

One list for the whole Home Assistant, shared by every instance, user and
browser.  The built-in cuts stay in www/cook_presets.json; the card merges the
two.  HA-free (the store is passed in) so it can be tested alone.

The prediction model only knows the built-in cuts, so a custom cut may say
which of them it cooks like.  model_name() translates a cook name accordingly;
that name — never the one the user typed — is what the model, the data export
and the shared dataset see.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

MAX_CUSTOM_CUTS = 100
MAX_LABEL = 40
MIN_TEMP_C = 30.0
MAX_TEMP_C = 200.0


class CutError(ValueError):
    """A rejected change; ``code`` is the key of the options flow's error text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class CutLibrary:
    """Custom and hidden cuts on top of the built-in presets."""

    def __init__(self, presets: dict, saved: dict | None = None) -> None:
        self._categories = {c["id"]: c for c in presets["categories"]}
        self._doneness: dict[str, str] = {   # id → English name, mildest first
            d["id"]: d["label"]
            for category in presets["categories"]
            for cut in category["cuts"]
            for d in cut["doneness"]
        }
        saved = saved or {}
        self._hidden: set[str] = set(saved.get("hidden", []))
        self._custom: list[dict] = [
            c for c in saved.get("custom", []) if c.get("category") in self._categories
        ]
        # Doneness levels replacing those of a built-in cut, by "category/cut"
        self._levels: dict[str, list[dict]] = {}
        for key, levels in (saved.get("levels") or {}).items():
            category, _, cut_id = key.partition("/")
            if category in self._categories and self._built_in(category, cut_id):
                self._levels[key] = levels
        self._listeners: list[Callable[[], None]] = []

    def to_dict(self) -> dict:
        """For the store and the card."""
        return {
            "hidden": sorted(self._hidden),
            "custom": [dict(c) for c in self._custom],
            "levels": dict(self._levels),
        }

    def listen(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` after every change; returns the unsubscribe function."""
        self._listeners.append(listener)
        return lambda: listener in self._listeners and self._listeners.remove(listener)

    def _changed(self) -> None:
        for listener in list(self._listeners):
            listener()

    def _built_in(self, category: str, cut_id: str) -> dict | None:
        cuts = self._categories[category]["cuts"]
        return next((c for c in cuts if c["id"] == cut_id), None)

    # ── Views ────────────────────────────────────────────────────────────

    @property
    def categories(self) -> dict[str, str]:
        """Category id → English name."""
        return {c["id"]: c["label"] for c in self._categories.values()}

    def cuts(self, category: str) -> list[dict]:
        """A category's cuts as the card shows them, hidden ones included."""
        return [
            {
                **cut,
                "doneness": self._levels.get(f"{category}/{cut['id']}", cut["doneness"]),
                "custom": custom,
                "changed": f"{category}/{cut['id']}" in self._levels,
                "hidden": f"{category}/{cut['id']}" in self._hidden,
            }
            for custom, cuts in (
                (False, self._categories[category]["cuts"]),
                (True, [c for c in self._custom if c["category"] == category]),
            )
            for cut in cuts
        ]

    def levels(self, category: str) -> dict[str, str]:
        """The doneness levels that make sense there, id → English name.

        Bread is only ever "baked", meat never is.
        """
        offered = {
            d["id"]
            for c in self._categories.values()
            if (c["id"] == "bread") == (category == "bread")
            for cut in c["cuts"]
            for d in cut["doneness"]
        }
        return {id_: label for id_, label in self._doneness.items() if id_ in offered}

    def suggested_temp(self, category: str, level: str, cut_id: str | None = None) -> float:
        """A level's usual temperature: of that built-in cut, else of the category,
        else of any cut that has it."""
        cut = self._built_in(category, cut_id) if cut_id else None
        everything = [c for cat in self._categories.values() for c in cat["cuts"]]
        for c in [*([cut] if cut else []), *self._categories[category]["cuts"], *everything]:
            for d in c["doneness"]:
                if d["id"] == level:
                    return float(d["temp"])
        raise CutError("not_found")

    # ── Changes ──────────────────────────────────────────────────────────

    def set_shown(self, shown: dict[str, list[str]]) -> None:
        """Show exactly these cuts in the given categories and hide their others.

        Keyed with the category: "shoulder" is in two.
        """
        for category, ids in shown.items():
            for cut in self.cuts(category):
                key = f"{category}/{cut['id']}"
                if cut["id"] in ids:
                    self._hidden.discard(key)
                else:
                    self._hidden.add(key)
        self._changed()

    def _check_levels(self, levels: list | None) -> list[dict]:
        """Validate doneness levels ({id, temp °C}) and add their names."""
        doneness = []
        for d in levels or []:
            if not isinstance(d, dict) or d.get("id") not in self._doneness:
                raise CutError("not_found")
            try:
                temp = round(float(d.get("temp")), 2)
            except (TypeError, ValueError):
                raise CutError("temp") from None
            if not MIN_TEMP_C <= temp <= MAX_TEMP_C:
                raise CutError("temp")
            doneness.append({"id": d["id"], "label": self._doneness[d["id"]], "temp": temp})
        if not doneness:
            raise CutError("temp")
        return doneness

    def set_levels(self, category: str, cut_id: str, levels: list | None) -> None:
        """Change the doneness levels of a built-in cut; None restores its own."""
        cut = self._built_in(category, cut_id) if category in self._categories else None
        if cut is None:
            raise CutError("not_found")
        key = f"{category}/{cut_id}"
        doneness = None if levels is None else self._check_levels(levels)
        standard = {d["id"]: float(d["temp"]) for d in cut["doneness"]}
        if doneness is None or {d["id"]: d["temp"] for d in doneness} == standard:
            self._levels.pop(key, None)
        else:
            self._levels[key] = doneness
        self._changed()

    def check_label(self, category: str, label: str | None, cut_id: str | None = None) -> str:
        """Tidy and validate the name of a custom cut (``cut_id``: the one renamed)."""
        label = " ".join(str(label or "").split())[:MAX_LABEL].strip()
        if not label:
            raise CutError("name")
        taken = [c["label"] for c in self._categories[category]["cuts"]] + [
            c["label"] for c in self._custom if c["category"] == category and c["id"] != cut_id
        ]
        if label.casefold() in (name.casefold() for name in taken):
            raise CutError("exists")
        return label

    def save(self, cut: dict) -> str:
        """Add a cut, or replace the custom one with the same ``id``."""
        category = cut.get("category")
        if category not in self._categories:
            raise CutError("not_found")
        cut_id = cut.get("id")
        index = next((i for i, c in enumerate(self._custom) if c["id"] == cut_id), None)
        if cut_id and index is None:
            raise CutError("not_found")
        if index is None and len(self._custom) >= MAX_CUSTOM_CUTS:
            raise CutError("too_many")

        label = self.check_label(category, cut.get("label"), cut_id)
        like = cut.get("like") or None
        if like and not self._built_in(category, like):
            raise CutError("not_found")

        doneness = self._check_levels(cut.get("doneness"))

        saved = {
            "id": cut_id or f"custom_{uuid.uuid4().hex[:8]}",
            "category": category,
            "label": label,
            "like": like,
            "doneness": doneness,
        }
        if index is None:
            self._custom.append(saved)
        else:
            # A cut that moved to another category leaves its hidden flag behind
            self._hidden.discard(f"{self._custom[index]['category']}/{cut_id}")
            self._custom[index] = saved
        self._changed()
        return saved["id"]

    def delete(self, cut_id: str) -> None:
        """Remove a custom cut (built-in ones can only be hidden)."""
        cut = next((c for c in self._custom if c["id"] == cut_id), None)
        if cut is None:
            raise CutError("not_found")
        self._custom.remove(cut)
        self._hidden.discard(f"{cut['category']}/{cut_id}")
        self._changed()

    # ── Prediction model ─────────────────────────────────────────────────

    def model_name(self, cook_name: str) -> str:
        """The built-in name the model should use for ``cook_name``.

        "Beef Picanha Medium" becomes "Beef Sirloin" when Picanha cooks like
        sirloin (the model then takes the doneness nearest the target), else
        just "Beef".  A level of a built-in cut that the user added or gave
        another temperature also becomes the bare cut: the model has not learned
        that combination.  Any other name is returned unchanged.
        """
        for key, levels in self._levels.items():
            category_id, _, cut_id = key.partition("/")
            cut = self._built_in(category_id, cut_id)
            base = f"{self._categories[category_id]['label']} {cut['label']}"
            standard = {d["id"]: d["temp"] for d in cut["doneness"]}
            for d in levels:
                if cook_name == f"{base} {d['label']}" and standard.get(d["id"]) != d["temp"]:
                    return base
        for cut in self._custom:
            category = self._categories[cut["category"]]
            base = f"{category['label']} {cut['label']}"
            if cook_name != base and cook_name not in (
                f"{base} {d['label']}" for d in cut["doneness"]
            ):
                continue
            like = self._built_in(cut["category"], cut["like"]) if cut.get("like") else None
            return f"{category['label']} {like['label']}" if like else category["label"]
        return cook_name
