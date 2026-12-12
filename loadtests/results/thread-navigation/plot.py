"""Render thread-navigation medians and observed ranges from runs.csv."""
import csv
from pathlib import Path
from statistics import median

import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter, NullLocator

here = Path(__file__).resolve().parent
with (here / "runs.csv").open() as source:
    rows = list(csv.DictReader(source))

actions = ["load", "12209", "11411", "10867", "tasks"]
labels = ["Initial load", "Thread 12209", "Thread 11411", "Thread 10867", "Tasks source"]
colors = {"main": "#788888", "branch": "#00898B"}

def values(cpu, action, version):
    return [int(r["ms"]) for r in rows if r["cpu"] == str(cpu) and r["action"] == action and r["version"] == version]

def speedup(action):
    return median(values(4, action, "main")) / median(values(4, action, "branch"))

fig, axes = plt.subplots(1, 2, figsize=(9, 4.5), sharey=True, sharex=True)
fig.subplots_adjust(left=.16, right=.97, top=.70, bottom=.13, wspace=.14)
best = max(actions[1:4], key=speedup)
fig.text(.04, .92, f"Thread {best} opens {speedup(best):.1f}× faster at 4× CPU throttle",
         size=17, weight="bold", color="#090C0C")
fig.text(.04, .84, "Time to visible content · Chromium · median of three runs per action · whiskers span all runs",
         size=10, color="#3A4848")
for cpu, ax in zip((1, 4), axes):
    ax.set_title("Native CPU" if cpu == 1 else "4× CPU throttle", loc="left", color="#223838", size=12, weight="bold")
    for i, action in enumerate(actions):
        for version, offset in [("main", .13), ("branch", -.13)]:
            ys = values(cpu, action, version)
            m = median(ys)
            y = len(actions) - i + offset
            ax.hlines(y, min(ys), max(ys), color=colors[version], linewidth=1.6)
            ax.scatter(m, y, color=colors[version], s=38, zorder=3)
            if i == 0:
                ax.annotate("Main" if version == "main" else "PR", (m,y), xytext=(0,6 if version=="main" else -5),
                            textcoords="offset points", va="bottom" if version=="main" else "top",
                            ha="center", size=9, weight="bold", color=colors[version])
    ax.set_yticks(range(5, 0, -1), labels)
    ax.set_ylim(.35, 5.65)
    ax.set_xscale("log")
    all_ms = [int(row["ms"]) for row in rows]
    ax.set_xlim(min(100, .9 * min(all_ms)), max(11000, 1.1 * max(all_ms)))
    ax.set_xticks([100, 250, 500, 1000, 2500, 5000, 10000])
    ax.xaxis.set_minor_locator(NullLocator())
    ax.xaxis.set_major_formatter(FuncFormatter(lambda ms, _: f"{ms / 1000:g}"))
    ax.set_xlabel("Elapsed seconds (log scale)", fontsize=10)
    ax.grid(axis="x", color="#E2EEEE")
    ax.set_axisbelow(True)
    ax.spines[["left", "right", "top"]].set_visible(False)
    ax.spines["bottom"].set_color("#8B9999")
    ax.tick_params(axis="y", length=0, pad=8)
    ax.tick_params(axis="both", colors="#3A4848")
fig.savefig(here / "thread-navigation.png", dpi=200, facecolor="white")
