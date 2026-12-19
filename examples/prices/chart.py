"""What got more expensive in Germany since 2020, and what got cheaper?

Compares the mean of the latest 12 published months with the 2020 mean for every
5-digit COICOP item. Only this one hierarchy level is ranked, so no category is
compared with its own parts. Run reproduce.sh first.
"""

import sys
from pathlib import Path

import polars as pl

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from chart_style import clean_axes, frame, hbar, render, signed  # noqa: E402

# Short names for the official labels of the items shown.
NAMES = {
    "CC13-04522": "Liquefied gas (tank refill)", "CC13-04541": "Coal briquettes",
    "CC13-07223": "Autogas & other fuels", "CC13-01164": "Tinned fruit",
    "CC13-04530": "Heating oil", "CC13-04521": "Natural gas", "CC13-07221": "Diesel",
    "CC13-04550": "District heating", "CC13-01183": "Chocolate", "CC13-01213": "Cocoa powder",
    "CC13-01153": "Olive oil", "CC13-01211": "Coffee", "CC13-04510": "Electricity",
    "CC13-01151": "Butter", "CC13-09311": "Games & hobby goods", "CC13-09122": "Zoom lenses",
    "CC13-07350": "Combined transport tickets", "CC13-09131": "Personal computers",
    "CC13-08303": "Internet access", "CC13-08202": "Mobile phones", "CC13-12520": "Home contents insurance",
    "CC13-09113": "MP3 players", "CC13-08302": "Mobile phone services", "CC13-09112": "TV sets",
}
COMPARISON = ["CC13-01153", "CC13-01211", "CC13-04510", "CC13-01151"]

items = pl.read_parquet(HERE / "data/items_index.parquet")
total = pl.read_parquet(HERE / "data/total_index.parquet").drop_nulls("index_value")
months = total["time_start"].unique().sort().tail(12)
assert len(months) == 12
overall = total.filter(pl.col("time_start").is_in(months.implode()))["index_value"].mean() - 100

ranked = (
    items.filter(pl.col("time_start").is_in(months.implode()))
    .group_by("CC13A5", "CC13A5_label")
    .agg(change=pl.col("index_value").mean() - 100, n=pl.col("index_value").count())
    .sort("change", descending=True)
)
assert (ranked["n"] == 12).all(), "every item needs all 12 months"
cheaper = ranked.filter(pl.col("change") < 0)
change = dict(zip(ranked["CC13A5"], ranked["change"]))
label = dict(zip(ranked["CC13A5"], ranked["CC13A5_label"]))
window = f"{months[0]:%b %Y} – {months[-1]:%b %Y}"
print(f"All items {overall:+.1f}%; {cheaper.height} of {ranked.height} items cheaper; {window}")
print(pl.concat([ranked.head(10), cheaper]))


def draw(fig, t):
    groups = [
        ("Biggest increases", t["orange"], ranked.head(10)["CC13A5"].to_list()),
        ("For comparison", t["neutral"], COMPARISON),
        (f"All {cheaper.height} items that got cheaper", t["blue"], cheaper["CC13A5"].to_list()),
    ]
    rows, heads, y = [], [], 0.0
    for caption, color, codes in groups:
        heads.append((y, caption, color))
        for code in codes:
            y += 1
            rows.append((y, code, color))
        y += 1.6

    h = fig.get_figheight()
    ax = fig.add_axes([0.275, 0.4 / h, 0.69, 1 - 1.4 / h])
    clean_axes(ax, t, "x")
    ax.set_xlim(-43, 131)
    ax.set_ylim(y - 0.9, -0.7)
    ax.set_yticks([])
    ax.set_xticks(range(-25, 126, 25), [])
    ax.axvline(0, color=t["muted"], lw=0.8, zorder=4)
    ax.axvline(overall, color=t["text"], lw=1.2, ls=(0, (3, 3)), zorder=5)
    ax.text(overall + 1.5, 0, f"All items {signed(overall, '%')}", fontsize=9.5,
            fontweight="semibold", va="center")
    for y, caption, color in heads:
        ax.text(-44.5, y, caption, ha="right", va="center", fontsize=9, fontweight="semibold",
                color=t["muted"] if color == t["neutral"] else color)
    for y, code, color in rows:
        value = change[code]
        hbar(ax, y, value, 0.7, color)
        ax.text(-44.5, y, NAMES.get(code, label[code]), ha="right", va="center", fontsize=9.5)
        ax.text(value + (1.5 if value > 0 else -1.5), y, signed(value, "%"), va="center",
                ha="left" if value > 0 else "right", fontsize=9, fontweight="semibold", zorder=6,
                bbox=dict(boxstyle="square,pad=0.12", facecolor=t["bg"], edgecolor="none"))
    frame(fig, t, f"Since 2020, TVs got {-change['CC13-09112']:.0f}% cheaper, "
          f"chocolate {change['CC13-01183']:.0f}% more expensive",
          f"Change in German consumer prices by item, {window} vs. 2020 average",
          "tables 61111-0004, 61111-0002")


render(draw, 7.2, HERE)
