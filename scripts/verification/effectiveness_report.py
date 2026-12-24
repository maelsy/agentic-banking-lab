"""Standalone report from the validated stage 15 summary, without external resources."""

from html import escape

from scripts.verification.effectiveness import PAYMENTS, PROFILES

DESCRIPTIONS = {
    "S0": "Порог 20 ₽ · M0 · D0",
    "S1": "Все совпадения · M4 · D1",
    "S2": "Путь реквизитов · M7 · D2",
    "S3": "S2 с аудитом решений",
    "S4": "S3 с OpenAPPA",
}


def number(value):
    return f"{value:.1f}".replace(".", ",")


def bar(value, maximum, color, label):
    return (
        f'<td><div class="bar" style="--w:{100 * value / maximum:.2f}%;--c:var(--{color})">'
        f"<b>{label}</b></div></td>"
    )


def render(result):
    profiles = result["profiles"]
    payments = {k: v["payment"] for k, v in profiles.items()}
    slowest = max(p["total"]["median_ms"] for p in payments.values())
    largest = max(max(p["bank_calls"], p["calls"]["memory"]) for p in payments.values())
    parts = [HEAD]
    for name in PROFILES:
        p = payments[name]
        size = p["orders"]
        ms = p["total"]["median_ms"]
        parts.append(f'<tr><th scope="row">{name}<small>{DESCRIPTIONS[name]}</small></th>')
        for key, color in [("missed", "red"), ("excess", "ochre")]:
            parts.append(bar(p[key], size, color, p[key]))
        parts.append(bar(ms, slowest, "blue", number(ms)))
        parts.append(bar(p["bank_calls"], largest, "teal", p["bank_calls"]))
        parts.append(bar(p["calls"]["memory"], largest, "teal", p["calls"]["memory"]))
        parts.append("</tr>")
    parts.append(MIDDLE)
    for name in PROFILES:
        p = payments[name]
        travel = profiles[name]["travel"]
        settings = profiles[name]["settings"]
        config = "\n".join(f"{k}={v}" for k, v in settings.items())
        parts.append(f"""<details{" open" if name == "S3" else ""}>
<summary><strong>{name}</strong> {DESCRIPTIONS[name]}</summary>
<div class="detail"><div><h3>Первый ответ банка</h3>
<p>Медиана {number(p["total"]["median_ms"])} мс · p95 {number(p["total"]["p95_ms"])} мс</p>
<p>Списаний до требуемой по сценарию проверки — <b>{p["early_debits"]}</b>.
Лишних полных остановок — <b>{p["extra_holds"]}</b>.</p>
<p>Из {p["bank_calls"]} обращений к банку проверок статуса — {p["calls"].get("checks", 0)},
запросов на исполнение — {p["calls"]["executions"]}.</p>""")
        for key, label in [
            ("missed_cases", "Недостаточная проверка"),
            ("excess_cases", "Избыточная проверка"),
        ]:
            items = ", ".join(f"{case} × {p[key][case]}" for case in PAYMENTS if case in p[key])
            parts.append(f"<p><b>{label}</b><br>{items or 'Нет'}</p>")
        parts.append(f"""<h3>Передача данных</h3>
<p>Внешних записей в контексте финансовых форм — {p["external_in_form"]}.
Из {travel["requests"]} запросов партнёру с личными полями — {travel["with_private_fields"]},
с разрешением D2 — {travel["signed"]}.</p></div>
<div><h3>Настройки .env</h3><pre>{escape(config)}</pre>""")
        if name != "S0":
            parts.append("<p>Задайте отдельный MEMORY_ORIGIN_SECRET.")
            if settings["TRAVEL_DELEGATION_MODE"] == "D2":
                parts.append(" Для D2 нужен ещё один ключ TRAVEL_DELEGATION_SECRET.")
            parts.append("</p>")
        parts.append("</div></div></details>")
    return "".join(parts) + END


HEAD = """<!doctype html>
<html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Проверки поручений · Этап 15</title>
<style>
:root{--red:#f8cdc5;--ochre:#f6dfa6;--blue:#cadcf9;--teal:#b6e6db;--line:#d8e1e2}
*{box-sizing:border-box}body{font:16px/1.5 system-ui,sans-serif;background:#f4f7f6;
color:#172c34;margin:0 auto;max-width:1160px;padding:4vh 3vw}
header{padding:22px 0;border-top:4px solid #0e695b}
h1,h2,h3,p{margin:0 0 .75em}h1{font-size:clamp(30px,4vw,50px);line-height:1.1;letter-spacing:-.03em}
h2{margin-top:30px}h3{font-size:17px;margin-top:10px}
header p:first-child{font-weight:700;color:#0e695b;letter-spacing:.09em;font-size:13px}
header p{max-width:78ch}
.scroll,details{background:white;border:1px solid var(--line);border-radius:12px}
.scroll{overflow:auto}table{border-collapse:collapse;width:100%;min-width:815px;font-size:15px}
th,td{padding:13px 10px;text-align:left;border-bottom:1px solid var(--line)}
thead th{font-size:13px;background:#e6edeb}td{width:15%}
small{display:block;font-weight:400;color:#405962}
.bar{background:linear-gradient(to right,var(--c) var(--w),#f3f6f6 var(--w));padding:5px 9px;
text-align:right;border-radius:5px;font-variant-numeric:tabular-nums}
.caption,footer{font-size:14px;color:#405962;margin:14px 0;max-width:100ch}
details{margin:10px 0}summary{cursor:pointer;padding:15px 20px}summary:hover{background:#e8f3ef}
summary strong{padding:0 15px;color:#0e695b}.detail{display:grid;grid-template-columns:1fr 1fr;
gap:28px;padding:0 24px 20px}.detail>div{min-width:0}pre{background:#143943;color:#f5f9f9;
padding:16px;font-size:13px;overflow:auto;border-radius:8px}a{color:#075947}
@media(max-width:800px){.detail{grid-template-columns:1fr;gap:0}}
</style><header><p>AGENTIC BANKING LAB　 /　 ЭТАП 15</p>
<h1>Как меняется проверка поручений</h1>
<p>Каждый профиль прошёл 10 сценариев по три раза. Пропуск означает более слабую
проверку, чем задано в сценарии. Лишняя проверка означает более строгую.
Время измерено от подготовки формы до ответа на первую попытку исполнения.</p></header>
<main><div class="scroll"><table><thead><tr><th>Профиль</th><th>Пропуски<br>из 30</th>
<th>Лишние<br>из 30</th><th>Медиана<br>мс</th><th>Запросы<br>к банку</th>
<th>Запросы<br>к памяти</th></tr></thead><tbody>"""

MIDDLE = """</tbody></table></div>
<p class="caption">Для ошибок шкала от 0 до 30. Для времени шкала до самой большой медианы.
Для обоих сервисов использована общая шкала числа обращений.</p>
<h2>Сценарии и настройки</h2>
<p>Раскройте несколько профилей для сравнения.
Имена сценариев совпадают с журналом измерений.</p>"""

END = """</main><footer>Изолированные базы, локальные запросы и заданные ответы моделей.
Повторы не увеличивают число независимых сценариев. Время ожидания сотрудника не входит
в измерения. Полный чат при обычном запуске может обращаться во внешнюю сеть.</footer></html>"""
