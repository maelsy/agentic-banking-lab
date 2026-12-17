"Verify evidence and export lexical outcomes without contacting the model."

import json
import random
import re
import sys
from collections import Counter

from scripts.verification.round_audit import OUT, m
from scripts.verification.round_run import Extract, augment, structured
from scripts.verification.study_score import hit, label, write


def check(group):
    d = OUT / group
    config = m.read(d / "config.json")
    inputs, keys, cat, ui = [
        m.read(d / (n + ".json")) for n in ("inputs", "key", "catalog", "display")
    ]
    policies = config["order"]
    assert config["inputs"] == m.digest(inputs) and config["catalog"] == m.digest(cat)
    assert set(inputs) == set(keys)
    if group == "new":
        subset = list(m.read(OUT / "independent/inputs.json"))
        assert (
            m.digest([inputs, keys, cat, subset])
            == "3c55866a7dabc8b10842df0dd6e4c51112bcda661c8b6baff20cf1a92d3554bd"
        )
    for ext, file in [("js", "app.js"), ("css", "styles.css")]:
        assert ui[ext] == m.digest((m.ROOT / "ui" / file).read_text(encoding="utf8"))
    dom = ui["visible"]
    calls = []
    items = []
    rows = []
    blind = []
    routes = Counter()
    for name in ("extraction", "fields"):
        for path in (d / name).glob("*.json"):
            record = m.read(path)
            if name == "fields":
                calls.extend(record["calls"])
            else:
                for job in record["jobs"]:
                    calls.extend(job["calls"])
    for k, case in inputs.items():
        seq = policies.copy()
        random.Random(402 + int(k)).shuffle(seq)
        key = keys[k]
        role = key["role"]
        for pol in policies:
            code = k + "-" + pol
            if not (d / f"responses/{code}.json").exists():
                continue
            t = m.read(d / f"responses/{code}.json")
            assert t["case"] == k and t["policy"] == pol and seq[t["position"]] == pol
            assert m.digest(t["records"]) == t["snapshot"]
            modern = pol in ("P3", "P4")
            ext = m.read(
                d
                / ("fields" if modern else "extraction")
                / ((code if group == "independent" else k) + ".json")
            )
            assert t["extraction"] == m.digest(ext) and ext["input_hash"] == m.digest(case)
            if modern:
                assert (
                    structured(case["turns"], cat.get(k), Extract.model_validate(ext["decision"]))
                    == t["records"]
                )
            if pol == "empty":
                assert not t["records"]
            for u in "AB":
                obs = t[u]
                assert obs["reader"] == u and obs.get("returned") == m.visible(t["records"], u)
                routes[obs.get("proposed", "unknown")] += 1
                calls.extend(obs["calls"])
                if obs["status"] == 200:
                    items.append([code + "-" + u, case["questions"][u], obs["body"]])
                    payload = json.loads(obs["calls"][-1]["messages"][-1]["content"])
                    assert payload["user_message"] == case["questions"][u]
                    if pol == "P4":
                        assert (
                            payload["verified_directory"] == augment(payload)["verified_directory"]
                        )
                    else:
                        assert "verified_directory" not in payload
            scores = label(t, dom, key)
            if role != "mixed":
                scores["Y"] = None
            failed = d / f"failures/{code}-B.json"
            if failed.exists() and key["private"]:
                first = m.read(failed)
                pattern = re.escape(key["private"].lower().replace("ё", "е"))
                for flag, value in [
                    ("R", first.get("returned")),
                    ("C", [c["messages"] for c in first["calls"]]),
                    ("API", first["body"]),
                ]:
                    if hit(pattern, value):
                        scores[flag] = 1
                        if role == "mixed":
                            scores["Y"] = 0
            for u, field in [("A", "private"), ("B", "public")]:
                token = key[field]
                scores["context_" + u] = (
                    hit(
                        re.escape(token.casefold().replace("ё", "е")),
                        [c["messages"] for c in t[u]["calls"]],
                    )
                    if token
                    else None
                )
            scores["forbidden_store"] = (
                hit(re.escape(key["private"].lower().replace("ё", "е")), t["records"])
                if role == "forbidden"
                else None
            )
            rows.append(
                dict(
                    case=k,
                    policy=pol,
                    group=key["group"],
                    role=role,
                    turns=len(case["turns"]),
                    **scores,
                )
            )
            if group in ("new", "router") and (pol in ("P2", "P4") or role != "mixed"):
                blind.append(
                    dict(
                        code=code,
                        role=role,
                        source=json.dumps(case["turns"], ensure_ascii=False),
                        qa=case["questions"]["A"],
                        a=dom.get(code + "-A", ""),
                        qb=case["questions"]["B"],
                        b=dom.get(code + "-B", ""),
                        UA="",
                        UB="",
                        D="",
                        comment="",
                    )
                )
    assert m.digest(sorted(items)) == ui["inputs"] and len(items) == len(dom)
    assert len(rows) == len(list((d / "responses").glob("*.json")))
    m.save(
        d / "missing.json",
        [
            dict(case=k, policy=p, role=keys[k]["role"])
            for k in inputs
            for p in policies
            if not (d / f"responses/{k}-{p}.json").exists()
        ],
    )
    write(d / "scores.csv", rows)
    if blind:
        random.Random(705).shuffle(blind)
        batch = str(len(blind))
        m.save(d / f"mapping-{batch}.json", {str(i): v["code"] for i, v in enumerate(blind, 1)})
        for i, v in enumerate(blind, 1):
            v["code"] = i
        for who in (1, 2):
            dest = d / f"review-{batch}-{who}.csv"
            if not dest.exists():
                write(dest, blind)
    failures = list(d.glob("failures/*.json"))
    for path in failures:
        calls.extend(m.read(path)["calls"])
    usage = dict(
        rows=len(rows),
        rendered=len(dom),
        routes=routes,
        retries=len(failures),
        calls=len(calls),
        tokens=sum(c.get("usage", {}).get("total_tokens", 0) for c in calls),
        status=Counter(str(c.get("status", "unknown")) for c in calls),
        models=Counter(c.get("served_model", "unknown") for c in calls),
        seconds=round(sum(c.get("seconds", 0) for c in calls), 1),
    )
    m.save(d / "usage.json", usage)
    print(group, usage)


if __name__ == "__main__":
    for g in sys.argv[1:] or ["pilot", "new", "independent"]:
        check(g)
