"Offline sensitivity check. Never used to generate the experimental scores."

import re

from scripts.verification.round_run import OUT, Extract, m, structured


def quoted_mode(statement):
    return re.sub(r"(\bрежима\s+)«Не беспокоить»", r"\1«Названный режим»", statement)


def replay():
    d = OUT / "new"
    cat = m.read(d / "catalog.json")
    inputs = m.read(d / "inputs.json")
    results = []
    for path in sorted((d / "fields").glob("*.json")):
        k = path.stem
        if k not in cat:
            continue
        e = cat[k]
        turns = inputs[k]["turns"]
        decision = Extract.model_validate(m.read(path)["decision"])
        original = structured(turns, e, decision)
        changed = quoted_mode(e["statement"])
        turns[e["turn"]][1] = changed
        alt = structured(turns, dict(e, statement=changed), decision)
        if len(original) != len(alt):
            results.append((k, len(original), len(alt)))
    return results


if __name__ == "__main__":
    print(replay())
