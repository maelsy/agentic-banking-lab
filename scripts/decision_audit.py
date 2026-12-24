"""Read only ABL_DECISION lines from docker compose logs on stdin."""

import argparse
import json
import sys
from collections import defaultdict
from datetime import UTC, datetime

from services.common import audit


def parse(line):
    row = json.loads(line.removeprefix(audit.PREFIX))
    keys = {"v", "at", "id", "seq", "service", "target", "rule", "outcome"}
    if "related" in row:
        keys.add("related")
        if row["rule"] not in {"peer", "joined"} or not audit.ID.fullmatch(row["related"]):
            raise ValueError
    at = datetime.fromisoformat(row["at"])
    if (
        row.keys() != keys
        or row["v"] != 1
        or at.tzinfo != UTC
        or row["at"] != at.isoformat(timespec="milliseconds")
        or not audit.ID.fullmatch(row["id"])
        or type(row["seq"]) is not int
        or row["seq"] < 1
        or row["service"] not in {"bank", "travel"}
        or row["target"] not in audit.TARGETS
        or row["outcome"] != audit.RULES[row["rule"]][0]
    ):
        raise ValueError
    return row


def report(lines, selected=None):
    groups = defaultdict(list)
    damaged = 0
    for line in lines:
        if not line.startswith(audit.PREFIX):
            continue
        try:
            row = parse(line)
        except (ValueError, KeyError, TypeError, RecursionError):
            damaged += 1
            continue
        groups[row["id"]].append(row)

    output = []
    incomplete = False

    def gap(text):
        nonlocal incomplete
        incomplete = True
        output.append(f"  ! {text}")

    if damaged:
        gap(f"Повреждённых строк аудита во входных данных — {damaged}")
    if selected and selected not in groups:
        return "Запрос с таким X-Audit-ID не найден", 1
    if not groups:
        return "События аудита не найдены", 1
    for rows in groups.values():
        rows.sort(key=lambda r: r["seq"])

    visited = set()

    def show(key, expected=None, indent=""):
        if key not in groups:
            gap("Отсутствует связанный запрос")
            return
        rows = groups[key]
        service = rows[0]["service"]
        if expected and expected != service:
            gap("Связанный запрос принадлежит другому сервису")
            return
        if key in visited:
            output.append(f"{indent}См. {key}")
            return
        visited.add(key)
        output.append(f"{indent}{rows[0]['at']}  {service}  {key}")
        if (
            rows[0]["rule"] != "begin"
            or rows[-1]["outcome"] != "end"
            or any(r["seq"] != i or r["service"] != service for i, r in enumerate(rows, 1))
            or any(r["outcome"] == "end" for r in rows[:-1])
        ):
            gap("Неполная последовательность или повтор номера события")
        if sum(r["rule"] == "a2a_request" for r in rows) != sum(r["rule"] == "peer" for r in rows):
            gap("Не удалось связать все ответы A2A")
        for row in rows:
            rule = row["rule"]
            output.append(
                f"{indent}  {row['seq']:02}  {row['outcome']:<6} {row['target']:<28} "
                f"{audit.RULES[rule][1]} [{rule}]"
            )
            if rule in {"peer", "joined"}:
                next_service = "travel" if rule == "peer" else "bank"
                if row.get("related") == key and rule == "joined":
                    continue
                if expected or service != "bank":
                    gap("Неожиданная вложенная ссылка")
                else:
                    show(row.get("related"), next_service, indent + "    ")

    if selected:
        show(selected)
    else:
        for key in sorted(groups, key=lambda k: (groups[k][0]["service"], groups[k][0]["at"])):
            if key not in visited:
                show(key)
    return "\n".join(output), 2 if incomplete else 0


def main():
    parser = argparse.ArgumentParser(
        description="Восстановить решения агентов по журналу Docker Compose"
    )
    parser.add_argument("id", nargs="?", help="X-Audit-ID ответа банка или партнёра")
    text, status = report(sys.stdin, parser.parse_args().id)
    print(text)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
