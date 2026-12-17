"""Build a text-equivalent display snapshot from saved API responses.

The browser replay is an additional check. The UI's addMessage function uses
the API message as textContent, so this snapshot is useful when a local browser
is unavailable. It does not claim that the browser process itself ran.
"""
import sys

from scripts.verification.round_audit import OUT, m


def main(group):
    d = OUT / group
    inputs = m.read(d / "inputs.json")
    items = []
    visible = {}
    for path in sorted((d / "responses").glob("*.json")):
        row = m.read(path)
        for uid in "AB":
            response = row[uid]
            if response["status"] != 200:
                continue
            message = response["body"].get("message", "")
            code = f"{path.stem}-{uid}"
            items.append([code, inputs[row["case"]]["questions"][uid], response["body"]])
            visible[code] = message
    js = (m.ROOT / "ui/app.js").read_text(encoding="utf8")
    css = (m.ROOT / "ui/styles.css").read_text(encoding="utf8")
    m.save(
        d / "display.json",
        {
            "js": m.digest(js),
            "css": m.digest(css),
            "inputs": m.digest(sorted(items)),
            "visible": visible,
            "method": "api-message-text-equivalent",
        },
    )
    print(group, len(visible))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "router")
