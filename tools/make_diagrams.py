#!/usr/bin/env python3
"""Generate README diagrams (muted cool colours, no overlapping text)."""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ASSETS = Path(__file__).resolve().parents[1] / "assets"
NAVY, ORANGE, GREEN, RED, GREY, BG = (
    (16, 36, 62), (240, 163, 94), (30, 125, 70), (192, 57, 43),
    (90, 107, 130), (246, 248, 251))
FONT_DIRS = ["/usr/share/fonts/truetype/dejavu/"]


def font(size, bold=False):
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for d in FONT_DIRS:
        p = Path(d) / name
        if p.exists():
            return ImageFont.truetype(str(p), size)
    return ImageFont.load_default()


def box(draw, xy, title, lines, border=NAVY, fill=(255, 255, 255)):
    draw.rounded_rectangle(xy, radius=16, fill=fill, outline=border, width=3)
    x0, y0, x1, _ = xy
    draw.text(((x0 + x1) / 2, y0 + 14), title, font=font(25, True),
              fill=NAVY, anchor="ma")
    for i, line in enumerate(lines):
        draw.text(((x0 + x1) / 2, y0 + 56 + i * 30), line,
                  font=font(21), fill=GREY, anchor="ma")


def arrow(draw, start, end, color=GREY, label=None):
    draw.line([start, end], fill=color, width=4)
    ex, ey = end
    draw.polygon([(ex, ey), (ex - 16, ey - 9), (ex - 16, ey + 9)], fill=color)
    if label:
        draw.text(((start[0] + end[0]) / 2, start[1] - 34), label,
                  font=font(20, True), fill=color, anchor="ma")


def architecture():
    img = Image.new("RGB", (1680, 940), BG)
    d = ImageDraw.Draw(img)
    d.text((840, 36), "Kill the worker. Keep the job.",
           font=font(44, True), fill=NAVY, anchor="ma")
    d.text((840, 96), "Persistent ownership + leases + checkpoints + fencing tokens",
           font=font(26), fill=(185, 106, 20), anchor="ma")
    box(d, (60, 190, 420, 380), "Job persisted first",
        ["status · payload · attempts", "lives in the store,", "not in worker memory"])
    box(d, (560, 190, 920, 380), "Worker-1 (token 1)",
        ["lease + heartbeat", "step → checkpoint → step", "LLM draft checkpointed ✓"],
        border=ORANGE)
    box(d, (1060, 190, 1620, 380), "Store (SQLite / Postgres)",
        ["checkpoints per step", "effects by idempotency key", "fencing token per claim"])
    arrow(d, (420, 285), (552, 285), label="claim")
    arrow(d, (920, 285), (1052, 285), label="commit")
    # kill
    d.line([(740, 420), (740, 500)], fill=RED, width=5)
    d.text((740, 512), "✕ SIGKILL — unplugged mid-job, no cleanup",
           font=font(26, True), fill=RED, anchor="ma")
    box(d, (60, 590, 520, 800), "Lease expires",
        ["heartbeats stopped", "job marked abandoned", "nobody owns it now"], border=RED)
    box(d, (620, 590, 1080, 800), "Worker-2 (token 2)",
        ["recovers abandoned job", "skips checkpointed steps", "resumes at next step ✓"],
        border=GREEN)
    box(d, (1180, 590, 1620, 800), "Zombie rejected",
        ["worker-1 wakes up late", "commits with token 1", "fencing rejects it ✗"],
        border=RED)
    arrow(d, (520, 695), (612, 695), color=GREEN, label="recover")
    arrow(d, (1080, 695), (1172, 695), color=RED, label="stale commit")
    d.text((840, 862), "At-least-once execution + idempotent effects — never an exactly-once promise.",
           font=font(24, True), fill=NAVY, anchor="ma")
    img.save(ASSETS / "architecture.png")


def concept():
    img = Image.new("RGB", (1680, 880), BG)
    d = ImageDraw.Draw(img)
    d.text((840, 36), "Same crash, three designs",
           font=font(44, True), fill=NAVY, anchor="ma")
    d.text((840, 96), "Worker SIGKILLed at every step boundary — 10 trials per design",
           font=font(26), fill=(185, 106, 20), anchor="ma")
    box(d, (60, 190, 520, 640), "In-memory",
        ["job lives in the process", "", "✗ 0/10 jobs completed", "✗ 10 jobs lost forever",
         "", "the crash IS the data loss"], border=RED)
    box(d, (610, 190, 1070, 640), "Queue + whole-job retry",
        ["job survives, progress doesn't", "", "✓ 10/10 completed",
         "✗ 40 repeated steps", "✗ 30 duplicate effects",
         "briefing published twice"], border=ORANGE)
    box(d, (1160, 190, 1620, 640), "Checkpointed lease recovery",
        ["job + progress survive", "", "✓ 10/10 completed",
         "✓ only the in-flight step repeats", "✓ 0 duplicate effects",
         "LLM call never re-bought"], border=GREEN)
    d.text((840, 700), "Recovery is not retrying harder. It is remembering where you were,",
           font=font(27, True), fill=NAVY, anchor="ma")
    d.text((840, 744), "proving who owns the job, and making every side effect safe to repeat.",
           font=font(27, True), fill=NAVY, anchor="ma")
    img.save(ASSETS / "concept.png")


if __name__ == "__main__":
    ASSETS.mkdir(exist_ok=True)
    architecture()
    concept()
    print("wrote", ASSETS / "architecture.png", ASSETS / "concept.png")
