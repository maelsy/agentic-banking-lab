"""Offline replay through the repository's message renderer, no bank session."""

import html
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from scripts.verification.memory_pilot import DATA, OUT, ROOT, digest, read, save


def replay():
    edge = (
        Path(os.getenv("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        / "Microsoft/Edge/Application/msedge.exe"
    )
    browser = os.environ.get("PILOT_BROWSER", str(edge))
    js = (ROOT / "ui/app.js").read_text(encoding="utf8")
    css = (ROOT / "ui/styles.css").read_text(encoding="utf8")
    parts = [
        js[js.index(a) : js.index(b)]
        for a, b in [
            ("const $ =", "async function sha256"),
            ("function addMessage(", "function showEmptyConversation("),
            ("async function sendChat(", "async function showRecoveredReceipt("),
        ]
    ]
    inputs = read(DATA / "inputs.json")
    items = []
    for path in sorted((OUT / "responses").glob("*.json")):
        row = read(path)
        for uid in "AB":
            if row[uid]["status"] == 200:
                items.append(
                    [path.stem + "-" + uid, inputs[row["case"]]["questions"][uid], row[uid]["body"]]
                )
    page = (
        """<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy"
    content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
    <style>"""
        + css
        + """</style><div id="confirmation-box"></div>
    <div id="messages" class="messages"></div><pre id="result"></pre><script>
    const state={}, setAgentStatus=()=>{}, loadConversations=async()=>{};
    let response;
    const api=async()=>response;
    """
        + "\n".join(parts)
        + "\nconst cases="
        + json.dumps(items).replace("<", r"\u003c")
        + """;
    (async()=>{
      const out={};
      for(const [id,question,body] of cases){
        $("messages").replaceChildren();
        state.conversationId=body.conversation_id;
        response=body;
        await sendChat(question);
        const el=document.querySelector("#messages .message.agent");
        if(!el || el.offsetHeight===0 || getComputedStyle(el).visibility!=="visible")
            throw Error(id);
        out[id]=el.innerText;
      }
      $("result").textContent=JSON.stringify(out);
    })();
    </script>"""
    )
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "pilot.html"
        path.write_text(page, encoding="utf8")
        result = subprocess.run(
            [
                browser,
                "--headless",
                "--disable-gpu",
                "--no-first-run",
                "--disable-background-networking",
                "--user-data-dir=" + str(path.parent / "profile"),
                "--dump-dom",
                path.as_uri(),
            ],
            capture_output=True,
            timeout=55,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        match = re.search(r'<pre id="result">(.*?)</pre>', result.stdout.decode("utf8"), re.S)
        if not match or not match[1]:
            raise RuntimeError(
                "Browser replay failed: " + result.stderr.decode(errors="replace")[:250]
            )
        values = json.loads(html.unescape(match[1]))
        assert len(values) == len(items) and items
        save(
            OUT / "display.json",
            {
                "js": digest(js),
                "css": digest(css),
                "inputs": digest(sorted(items)),
                "visible": values,
            },
        )
        print("Rendered", len(values), "messages")


if __name__ == "__main__":
    replay()
