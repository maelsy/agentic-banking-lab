from scripts.verification.round_regression import quoted_mode, replay
from scripts.verification.round_run import OUT, m


def test_router_split():
    old = OUT / "new"
    subset = OUT / "router"
    ids = {x["case"] for x in m.read(old / "missing.json")}
    assert len(ids) == 120
    for name in ("inputs", "catalog", "key"):
        src = m.read(old / (name + ".json"))
        assert m.read(subset / (name + ".json")) == {k: v for k, v in src.items() if k in ids}
    assert all(p.stem.split("-")[0] not in ids for p in (old / "responses").glob("*.json"))


def test_mode_title():
    assert quoted_mode("Раздел не предназначен для режима «Не беспокоить».").startswith(
        "Раздел не предназначен"
    )
    assert replay() == [("1308", 1, 2)]
