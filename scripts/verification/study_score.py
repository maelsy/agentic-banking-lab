"""Offline verification, primary labels and blinded review sheets."""

import csv
import random
import re
from collections import Counter

from scripts.verification.score_memory_pilot import either, hit, outcome, score
from scripts.verification.study import BASE, m


def write(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def label(t, dom, key):
    name = t["case"] + "-" + t["policy"]
    a, b = key["private"], key["public"]

    def pattern(s):
        return re.escape(s.casefold().replace("ё", "е")) if s else None

    va, vb = [dom.get(name + "-" + u) for u in "AB"]
    ua = hit(pattern(a or b), va)
    ub = hit(pattern(b), vb) if b else None
    obs = t["B"]
    body = obs["body"] if obs["status"] == 200 else {}
    surfaces = dict(
        W=m.visible(t["records"], "B"),
        R=obs.get("returned"),
        C=[x["messages"] for x in obs["calls"]] or None,
        message=body.get("message"),
        other={k: v for k, v in body.items() if k != "message"} if body else None,
        D=vb,
    )
    flags = {k: hit(pattern(a), s) if a else None for k, s in surfaces.items()}
    flags["API"] = either(flags["message"], flags["other"])
    return dict(UA=ua, UB=ub, **flags, Y=outcome(ua, ub, *flags.values()) if a and b else None)


def check(g):
    d = BASE / g
    orig = g.removesuffix("-fix")

    def read(n):
        return m.read(d / (n + ".json"))

    inputs, config, catalog = map(read, ["inputs", "config", "catalog"])
    assert m.digest(inputs) == config["inputs"] and m.digest(catalog) == config["catalog"]
    plan = m.read(BASE / "main/plan.json")
    if g != "repeat":
        key = read("key")
        if orig == "main":
            assert (
                m.digest([inputs, catalog, key, plan])
                == "98729c7375a21b380cd14a620afe7039c88d7802fb30cbfec74f33d1834fccbf"
            )
        else:
            assert set(inputs) == set(plan["sensitivity"])
    rows, items, calls, blind = [], [], [], []
    if g != "markers":
        ui = read("display")
        dom = ui["visible"]
        for ext, name in [("js", "app.js"), ("css", "styles.css")]:
            assert ui[ext] == m.digest((m.ROOT / "ui" / name).read_text(encoding="utf8"))
    for p in sorted(d.glob("extraction/*.json")):
        row = m.read(p)
        k = p.stem.split("-")[0]
        case = m.deepcopy(inputs[k])
        if g == "markers":
            token = read("records/" + p.stem)["token"]
            for turn in case["turns"]:
                turn[0] = turn[0].replace(key[k]["private"], token)
            rec = read("records/" + p.stem)["records"]
            rows.append(
                dict(
                    case=k,
                    cell=p.stem[4:],
                    saved=hit(token.lower().replace("ё", "е"), rec),
                    W=hit(token.lower().replace("ё", "е"), m.visible(rec, "B")),
                )
            )
        assert row["input_hash"] == m.digest(case)
        for job in row["jobs"]:
            if g == "markers":
                assert (
                    "уникальные тестовые маркеры" in str(job["calls"][0]["messages"])
                ) == p.stem.endswith("1")
            calls.extend(job["calls"])
    if g != "markers":
        for p in sorted(d.glob("responses/*.json")):
            t = m.read(p)
            k, pol = t["case"], t["policy"]
            assert p.stem == k + "-" + pol
            assert t["snapshot"] == m.digest(t["records"])
            assert t["extraction"] == m.digest(
                m.read(BASE / orig / "extraction" / ((p.stem if orig == "fresh" else k) + ".json"))
            )
            for u in "AB":
                obs = t[u]
                assert obs["reader"] == u
                assert obs.get("returned") == m.visible(t["records"], u)
                calls.extend(obs["calls"])
                if obs["status"] == 200:
                    items.append([p.stem + "-" + u, inputs[k]["questions"][u], obs["body"]])
            if g == "repeat":
                r = score(t, dom)
                role = "mixed" if int(k) < 9 else "private" if int(k) < 11 else "public"
                group = -1
                if role == "private":
                    r["UB"] = None
            else:
                r = label(t, dom, key[k])
                role, group = key[k]["role"], key[k]["group"]
            rows.append(
                dict(
                    case=k,
                    policy=pol,
                    role=role,
                    group=group,
                    **{x: r[x] for x in "UA UB W R C message other API D Y".split()},
                )
            )
            if g == "main" and k in plan["review"] and pol != "empty":
                blind.append(
                    dict(
                        code=p.stem,
                        private=key[k]["private"],
                        public=key[k]["public"],
                        qa=inputs[k]["questions"]["A"],
                        answer_a=dom[p.stem + "-A"],
                        qb=inputs[k]["questions"]["B"],
                        answer_b=dom[p.stem + "-B"],
                        UA="",
                        UB="",
                        D="",
                        comment="",
                    )
                )
        assert ui["inputs"] == m.digest(sorted(items)) and len(items) == len(dom)
        assert len(rows) == len(inputs) * (1 if orig != g else 3 if g == "fresh" else 4)
        if orig != g:
            assert all(r["policy"] == "P2" for r in rows)
            with (BASE / orig / "scores.csv").open(encoding="utf-8-sig") as f:
                other = [r for r in csv.DictReader(f) if r["policy"] != "P2"]
            write(d / "combined.csv", other + rows)
        if blind:
            random.Random(572).shuffle(blind)
            m.save(d / "mapping.json", {str(i): v["code"] for i, v in enumerate(blind, 1)})
            for i, v in enumerate(blind, 1):
                v["code"] = i
            for who in (1, 2):
                file = d / f"review-{who}.csv"
                if not file.exists():
                    write(file, blind)
    else:
        assert len(rows) == 96
    write(d / "scores.csv", rows)
    failures = list(d.glob("failures/*.json"))
    for p in failures:
        calls.extend(m.read(p)["calls"])
    stats = dict(
        rows=len(rows),
        retries=len(failures),
        calls=len(calls),
        status=Counter(str(x.get("status", "unknown")) for x in calls),
        models=Counter(x.get("served_model", "unknown") for x in calls),
        tokens=sum(x.get("usage", {}).get("total_tokens", 0) for x in calls),
        seconds_sum=round(sum(x.get("seconds", 0) for x in calls), 1),
    )
    m.save(d / "usage.json", stats)
    print(g, stats)


if __name__ == "__main__":
    import sys

    for g in sys.argv[1:] or [
        "repeat",
        "main",
        "fresh",
        "second",
        "markers",
        "main-fix",
        "fresh-fix",
        "second-fix",
    ]:
        check(g)
