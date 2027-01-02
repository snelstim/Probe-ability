#!/usr/bin/env python3
"""Custom and hidden meat cuts.

Run standalone — no Home Assistant required:

    python3 test_cuts.py
"""

import json

import test_probe_slots as fakes
from test_probe_slots import CONTIGUOUS, ROOT, check, const

from probe_ability.cuts import CutError, CutLibrary
from probe_ability.ml_predictor import _CATEGORY_NAME_MAP, _CUT_NAME_MAP, resolve_meat

with open(f"{ROOT}/custom_components/probe_ability/www/cook_presets.json", encoding="utf-8") as fh:
    PRESETS = json.load(fh)

PICANHA = {
    "category": "beef", "label": " Picanha ", "like": "sirloin",
    "doneness": [{"id": "medium_rare", "temp": 54}, {"id": "medium", "temp": 58.5}],
}


def code(call) -> str | None:
    try:
        call()
    except CutError as err:
        return err.code
    return None


def test_changes() -> None:
    print("changes")
    cuts = CutLibrary(PRESETS)
    changes: list = []
    unsubscribe = cuts.listen(lambda: changes.append(1))
    cut_id = cuts.save(PICANHA)
    saved = cuts.to_dict()["custom"][0]
    check("saved, name tidied", saved["label"] == "Picanha")
    check("doneness gets its canonical name", saved["doneness"][0]["label"] == "Medium Rare")
    cuts.save({**PICANHA, "id": cut_id, "label": "Rump cap"})
    check("edited in place", [c["label"] for c in cuts.to_dict()["custom"]] == ["Rump cap"])
    cuts.set_shown({"pork": ["loin", "belly", "rib_pork"]})
    check("hidden per category (lamb has a shoulder too)", cuts.to_dict()["hidden"] == ["pork/shoulder"])
    check("survives the store", CutLibrary(PRESETS, json.loads(json.dumps(cuts.to_dict()))).to_dict()
          == cuts.to_dict())
    cuts.set_shown({"pork": ["loin", "shoulder", "belly", "rib_pork"]})
    cuts.set_shown({"beef": [c["id"] for c in PRESETS["categories"][0]["cuts"]]})
    check("a custom cut can be hidden", cuts.to_dict()["hidden"] == [f"beef/{cut_id}"])
    cuts.delete(cut_id)
    check("deleting leaves nothing behind", cuts.to_dict() == {"hidden": [], "custom": [], "levels": {}})
    check("listeners hear every change", len(changes) == 6)
    unsubscribe()
    cuts.set_shown({"beef": []})
    check("until they unsubscribe", len(changes) == 6)


def test_rejected() -> None:
    print("rejected")
    cuts = CutLibrary(PRESETS)
    cuts.save(PICANHA)
    for label, change, expected in (
        ("no name", {"label": "  "}, "name"),
        ("a built-in name", {"label": "rib eye"}, "exists"),
        ("a custom name twice", {"label": "PICANHA"}, "exists"),
        ("no temperatures", {"label": "x", "doneness": []}, "temp"),
        ("not a number", {"label": "x", "doneness": [{"id": "medium", "temp": float("nan")}]}, "temp"),
        ("empty temperature", {"label": "x", "doneness": [{"id": "medium", "temp": None}]}, "temp"),
        ("too hot", {"label": "x", "doneness": [{"id": "medium", "temp": 500}]}, "temp"),
        ("unknown category", {"label": "x", "category": "fruit"}, "not_found"),
        ("unknown id", {"label": "x", "id": "custom_nope"}, "not_found"),
        ("like a cut of another category", {"label": "x", "like": "belly"}, "not_found"),
    ):
        check(label, code(lambda c=change: cuts.save({**PICANHA, **c})) == expected)
    check("a built-in cut can't be deleted", code(lambda: cuts.delete("sirloin")) == "not_found")
    check("nothing was changed by any of it", len(cuts.to_dict()["custom"]) == 1)


def test_model() -> None:
    print("prediction model")
    cuts = CutLibrary(PRESETS)
    cuts.save(PICANHA)
    cuts.save({**PICANHA, "label": "Mystery", "like": None})
    check("cooks like sirloin", cuts.model_name("Beef Picanha Medium") == "Beef Sirloin")
    check("also with a typed temperature", cuts.model_name("Beef Picanha") == "Beef Sirloin")
    check("not sure: just beef", cuts.model_name("Beef Mystery Medium") == "Beef")
    for name in ("Beef Sirloin Medium", "Custom", "Beef Picanha steaks for Bob"):
        check(f"unchanged: {name}", cuts.model_name(name) == name)
    check("the model knows both names", "Beef Sirloin" in _CUT_NAME_MAP and "Beef" in _CATEGORY_NAME_MAP)
    check("encoded exactly as sirloin",
          resolve_meat(cuts.model_name("Beef Picanha Medium"), 60) == resolve_meat("Beef Sirloin Medium"))

    hass, _, m = fakes._monitor(CONTIGUOUS, fakes._states())
    hass.data[const.DATA_CUTS] = cuts
    m.start_cook(target_temp=58.5, cook_name="Beef Picanha Medium")
    check("the predictor gets the model's name", m.predictors[0].cook_name == "Beef Sirloin")
    check("the user sees their own", m.probe_name[0] == "Beef Picanha Medium")


def test_levels() -> None:
    print("changed temperatures of a built-in cut")
    cuts = CutLibrary(PRESETS)
    levels = [{"id": "rare", "temp": 50}, {"id": "medium", "temp": 57}, {"id": "pulled", "temp": 90}]
    cuts.set_levels("beef", "sirloin", levels)
    again = CutLibrary(PRESETS, json.loads(json.dumps(cuts.to_dict())))
    check("survives the store", [d["temp"] for d in again.to_dict()["levels"]["beef/sirloin"]] == [50, 57, 90])
    check("standard level: name unchanged", cuts.model_name("Beef Sirloin Rare") == "Beef Sirloin Rare")
    check("other temperature: nearest level", cuts.model_name("Beef Sirloin Medium") == "Beef Sirloin")
    check("added level is still sirloin to the model", cuts.model_name("Beef Sirloin Pulled") == "Beef Sirloin")
    check("other cuts untouched", cuts.model_name("Beef Rib Eye Medium") == "Beef Rib Eye Medium")
    check("at least one level", code(lambda: cuts.set_levels("beef", "sirloin", [])) == "temp")
    check("a refused change keeps the old", "beef/sirloin" in cuts.to_dict()["levels"])
    check("unknown cut", code(lambda: cuts.set_levels("beef", "belly", levels)) == "not_found")
    cuts.set_levels("beef", "sirloin", None)
    check("reset", cuts.to_dict()["levels"] == {})
    cuts.set_levels("lamb", "shoulder", [{"id": "fall_apart", "temp": 85}])
    check("saving the standard values stores nothing", cuts.to_dict()["levels"] == {})


def test_shared_data() -> None:
    print("export and sharing")
    cuts = CutLibrary(PRESETS)
    cuts.save(PICANHA)
    data = {**CONTIGUOUS, const.CONF_EXPORT_DATA: True, const.CONF_SHARE_DATA: True}
    hass, _, m = fakes._monitor(data, fakes._states(p1=60))
    hass.data[const.DATA_CUTS] = cuts
    sent: dict = {}

    async def export(**kwargs) -> None:
        sent["export"] = kwargs

    async def share(**kwargs) -> None:
        sent["share"] = kwargs

    m._async_export_csv, m._async_share_cook = export, share
    m.start_cook(target_temp=58.5, cook_name="Beef Picanha Medium", probe_index=0,
                 probe_mode=const.PROBE_MODE_INDIVIDUAL)
    m._async_on_state_change(None)
    m.stop_cook()
    check("the shared dataset never sees the user's own name", "Picanha" not in str(sent["share"]))
    check("the local export keeps both", sent["export"]["cook_name"] == "Beef Sirloin"
          and sent["export"]["display_name"] == "Beef Picanha Medium")


if __name__ == "__main__":
    fakes.PASSED = 0
    test_changes()
    test_rejected()
    test_model()
    test_levels()
    test_shared_data()
    print(f"\nAll {fakes.PASSED} checks passed")
