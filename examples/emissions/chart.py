"""Who cut Germany's greenhouse gas emissions since 2000?

The industry dimension WZ08U1 is a hierarchy without a total row. Only its 18
top-level sections are used; they are checked against the published totals.
"""

import sys
from pathlib import Path

import polars as pl

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from chart_style import clean_axes, frame, hbar, render, signed  # noqa: E402

NAMES = {
    "WZ08-D": "Energy supply", "WZ08-C": "Manufacturing", "HH": "Private households",
    "WZ08-B": "Mining & quarrying", "WZ08-E": "Water supply & waste", "WZ08-G": "Trade & vehicle repair",
    "WZ08-F": "Construction", "WZ08-A": "Agriculture & forestry", "WZ08-H": "Transport & storage",
}

ghg = pl.read_parquet(HERE / "data/ghg.parquet").filter(pl.col("UMWEM3") == "_TOTAL")
first, last = ghg["year"].min(), ghg["year"].max()
ghg = ghg.filter(pl.col("year").is_in([first, last]))
assert ghg["value"].null_count() == 0

sections = ghg.filter(
    pl.col("measure_code") == "EMS002", pl.col("WZ08U1").str.contains(r"^WZ08-[A-Z]")
).select("year", "value", code="WZ08U1")
assert sections["code"].n_unique() == 18
# Published totals: EMS021 households, EMS022 industries plus households.
households = ghg.filter(pl.col("measure_code") == "EMS021").select("year", "value", code=pl.lit("HH"))
published = dict(ghg.filter(pl.col("measure_code") == "EMS022").select("year", "value").iter_rows())
everything = pl.concat([sections, households])
for year, value in everything.group_by("year").agg(pl.col("value").sum()).iter_rows():
    assert abs(value - published[year]) < 1, "parts do not add up to the published total"

change = (
    everything.with_columns(name=pl.col("code").replace_strict(NAMES, default="Other services"))
    .group_by("name")
    .agg(
        before=pl.col("value").filter(pl.col("year") == first).sum() / 1e6,
        after=pl.col("value").filter(pl.col("year") == last).sum() / 1e6,
    )
    .with_columns(mt=pl.col("after") - pl.col("before"), pct=(pl.col("after") / pl.col("before") - 1) * 100)
    .sort("mt")
)
before, after = published[first] / 1e6, published[last] / 1e6
energy = change.filter(pl.col("name") == "Energy supply")["mt"].item() / (after - before)
assert change.filter(pl.col("mt") > 0)["name"].to_list() == ["Transport & storage"]
print(change)
print(f"Total {before:.0f} -> {after:.0f} Mt; energy supply {energy:.1%} of the cut")


def draw(fig, t):
    h = fig.get_figheight()
    ax = fig.add_axes([0.25, 0.45 / h, 0.715, 1 - 1.5 / h])
    clean_axes(ax, t, "x")
    ax.set_xlim(-158, 24)
    ax.set_ylim(change.height - 0.4, -0.6)
    ax.set_yticks([])
    ax.set_xticks(range(-150, 1, 50), [])
    ax.axvline(0, color=t["muted"], lw=0.8, zorder=4)
    for y, row in enumerate(change.iter_rows(named=True)):
        value = row["mt"]
        color = t["orange"] if value > 0 else t["green"] if row["name"] == "Energy supply" else t["neutral"]
        hbar(ax, y, value, 0.66, color)
        ax.text(-160, y, row["name"], ha="right", va="center", fontsize=10.5)
        ax.text(value + (2 if value > 0 else -2), y, signed(value), va="center",
                ha="left" if value > 0 else "right", fontsize=10.5, fontweight="semibold", zorder=6,
                bbox=dict(boxstyle="square,pad=0.12", facecolor=t["bg"], edgecolor="none"))
    frame(fig, t, f"Energy supply delivered {energy:.0%} of Germany’s emissions cut",
          f"Change in greenhouse gas emissions {first}–{last}, million t CO₂e. "
          f"Total: {before:,.0f} to {after:,.0f} ({signed((after / before - 1) * 100, '%')})",
          "table 85111-0004")


render(draw, 5.1, HERE)
