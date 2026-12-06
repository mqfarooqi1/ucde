"""Render the output of ``ucde demo`` as a terminal image for the README.

Run it from the repository root after changing the demo:

    PYTHONPATH=python python docs/render_demo_svg.py
"""

import os
from pathlib import Path
import subprocess
import sys
from xml.sax.saxutils import escape


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "docs" / "assets" / "ucde-demo.svg"
COMMAND = "$ uvx ucde demo"
FONTS = "ui-monospace, SFMono-Regular, Menlo, Consolas, 'Liberation Mono', monospace"
FONT_SIZE = 14
LINE_HEIGHT = 20
# A little wider than a 14 px monospace glyph, so no line is clipped in any of the fonts above.
CHARACTER_WIDTH = 8.6
PADDING = 24
BACKGROUND = "#0d1117"
TEXT = "#e6edf3"
PROMPT = "#7ee787"


def demo_output() -> list[str]:
    """Run the demo as a user would and return its lines; stop if it fails."""
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "python"), "PYTHONUTF8": "1"}
    result = subprocess.run([sys.executable, "-m", "ucde", "demo"], cwd=ROOT, env=environment,
                            capture_output=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
        raise SystemExit(result.returncode)
    return result.stdout.splitlines()


def render(lines: list[str]) -> str:
    rows = [COMMAND, *lines]
    width = round(max(map(len, rows)) * CHARACTER_WIDTH + 2 * PADDING)
    height = len(rows) * LINE_HEIGHT + 2 * PADDING
    texts = []
    for index, row in enumerate(rows):
        color = PROMPT if index == 0 else TEXT
        baseline = PADDING + FONT_SIZE + index * LINE_HEIGHT
        texts.append(f'    <text x="{PADDING}" y="{baseline}" fill="{color}" xml:space="preserve">{escape(row)}</text>')
    document = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img">',
        "  <title>ucde demo output</title>",
        f'  <rect width="{width}" height="{height}" rx="8" fill="{BACKGROUND}"/>',
        f'  <g font-family="{FONTS}" font-size="{FONT_SIZE}">',
        *texts,
        "  </g>",
        "</svg>",
    ]
    return "\n".join(document) + "\n"


def main() -> None:
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(render(demo_output()), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
