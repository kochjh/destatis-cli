"""Shared look of the example charts: one light and one dark version per chart.

The backgrounds match GitHub's light and dark theme, so the README can switch
between both files with a <picture> element.
"""

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib import font_manager
from matplotlib.patches import PathPatch
from matplotlib.path import Path as MPath

for _font in (Path(__file__).parent / "fonts").glob("*.ttf"):
    font_manager.fontManager.addfont(str(_font))

THEMES = {
    "light": dict(bg="#ffffff", text="#0f1115", muted="#62666d", grid="#eceef1",
                  green="#12a36f", orange="#f0642e", blue="#2a78d6", neutral="#c9ccd1"),
    "dark": dict(bg="#0d1117", text="#f3f4f6", muted="#969ca5", grid="#21262d",
                 green="#2fd59b", orange="#ff7a45", blue="#5aa2ff", neutral="#4d545e"),
}
WIDTH, DPI = 9, 200  # inches; 1800 px wide, sized to stay readable in a README
LEFT = 0.035


def render(draw, height, out_dir):
    """Call draw(fig, theme) once per theme and save chart-light.png / chart-dark.png."""
    for name, theme in THEMES.items():
        plt.rcParams.update({
            "font.family": "Inter", "font.size": 10, "text.color": theme["text"],
            "xtick.color": theme["muted"], "ytick.color": theme["muted"],
        })
        fig = plt.figure(figsize=(WIDTH, height), dpi=DPI, facecolor=theme["bg"])
        draw(fig, theme)
        path = Path(out_dir) / f"chart-{name}.png"
        fig.savefig(path, facecolor=theme["bg"])
        plt.close(fig)
        print("saved", path)


def frame(fig, theme, title, subtitle, tables):
    """Title, subtitle and source line at fixed distances (inches) from the edges."""
    h = fig.get_figheight()
    fig.text(LEFT, 1 - 0.36 / h, title, fontsize=17, family="Inter Display",
             fontweight="bold", va="center")
    fig.text(LEFT, 1 - 0.72 / h, subtitle, fontsize=10, color=theme["muted"], va="center")
    fig.text(LEFT, 0.2 / h, f"Source: © Statistisches Bundesamt (Destatis), {tables}, dl-de/by-2-0 · "
             "own calculation", fontsize=7.5, color=theme["muted"], va="center")


def clean_axes(ax, theme, grid_axis):
    ax.set_facecolor("none")
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.tick_params(length=0, labelsize=9.5, pad=6)
    ax.grid(axis=grid_axis, color=theme["grid"], lw=0.9)
    ax.set_axisbelow(True)


def hbar(ax, y, value, height, color, radius_px=6):
    """Horizontal bar, rounded at the data end only. Set the axis limits first."""
    (x0, y0), (x1, y1) = ax.transData.inverted().transform([(0, 0), (1, 1)])
    rx = min(radius_px * abs(x1 - x0), abs(value))
    ry = min(radius_px * abs(y1 - y0), height / 2)
    sign = 1 if value > 0 else -1
    low, high, cx = y - height / 2, y + height / 2, value - sign * rx
    angles = np.linspace(0, np.pi / 2, 12)
    upper = [(cx + sign * rx * np.sin(a), high - ry + ry * np.cos(a)) for a in angles]
    lower = [(cx + sign * rx * np.cos(a), low + ry - ry * np.sin(a)) for a in angles]
    ax.add_patch(PathPatch(MPath([(0, high), *upper, *lower, (0, low), (0, high)]),
                           facecolor=color, edgecolor="none", zorder=3))


def signed(value, suffix=""):
    """+12 / −12 with a real minus sign; zero without a sign."""
    text = f"{value:+.0f}".replace("-", "\u2212")
    return ("0" if text[1:] == "0" else text) + suffix
