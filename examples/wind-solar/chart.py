"""Wind and solar vs. fossil fuels in Germany's electricity supply.

Wind, solar and most fossil sources are monthly grid feed-in (43312-0001). Lignite
is withheld there, so reproduce.sh joins its net generation from 43311-0002.
"""

import datetime as dt
import sys
from pathlib import Path

import matplotlib.dates as mdates
import polars as pl

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from chart_style import clean_axes, frame, render  # noqa: E402

TWH = 1e6  # MWh per TWh

wind_solar = (
    pl.read_parquet(HERE / "data/feedin.parquet")
    .filter(pl.col("measure_code") == "SPE001", pl.col("ENRG07").is_in(["WIND-01", "PHOTO-01"]))
    .group_by("time_start")
    .agg(wind_solar=pl.col("value").sum() / TWH, n=pl.col("value").count())
    .filter(pl.col("n") == 2)
)
monthly = (
    pl.read_parquet(HERE / "data/fossil.parquet")
    .select("time_start", "year", fossil=(pl.col("fossil_ex_lignite") + pl.col("lignite")) / TWH)
    .drop_nulls()
    .join(wind_solar, on="time_start")
    .sort("time_start")
    .with_columns(ws12=pl.col("wind_solar").rolling_mean(12), fo12=pl.col("fossil").rolling_mean(12))
)
annual = (
    monthly.group_by("year")
    .agg(pl.len().alias("months"), pl.col("wind_solar", "fossil").sum())
    .filter(pl.col("months") == 12)
    .sort("year")
)
ahead = annual.filter(pl.col("wind_solar") > pl.col("fossil"))
first_year = ahead["year"].min()
assert ahead["year"].to_list() == list(range(first_year, annual["year"].max() + 1)), "not every year since"
first = ahead.row(0, named=True)
first_month = monthly.filter(pl.col("wind_solar") > pl.col("fossil")).row(0, named=True)
print(annual)
print("First month ahead:", first_month["time_start"])


def draw(fig, t):
    h = fig.get_figheight()
    ax = fig.add_axes([0.085, 0.75 / h, 0.735, 1 - 1.9 / h])
    clean_axes(ax, t, "y")
    x = monthly["time_start"].to_list()
    smooth = monthly.drop_nulls("ws12")
    xs, ws, fo = smooth["time_start"].to_list(), smooth["ws12"].to_numpy(), smooth["fo12"].to_numpy()
    ax.fill_between(xs, ws, fo, where=ws > fo, interpolate=True, color=t["green"], alpha=0.13, lw=0)
    for raw, line, color in (("fossil", fo, t["orange"]), ("wind_solar", ws, t["green"])):
        ax.plot(x, monthly[raw].to_numpy(), color=color, lw=0.9, alpha=0.35, zorder=2)
        ax.plot(xs, line, color=color, lw=2.6, solid_capstyle="round", zorder=4)
        ax.scatter(xs[-1:], line[-1:], s=60, color=color, edgecolor=t["bg"], linewidth=2, zorder=6)

    after = dict(textcoords="offset points", va="center")
    ax.annotate("Wind + solar", (xs[-1], ws[-1]), xytext=(11, 0), fontsize=11, fontweight="semibold", **after)
    ax.annotate("Fossil", (xs[-1], fo[-1]), xytext=(11, 0), fontsize=11, fontweight="semibold", **after)
    ax.annotate("coal, gas, oil", (xs[-1], fo[-1]), xytext=(11, -14), fontsize=9, color=t["muted"], **after)

    note = dict(ha="center", fontsize=9.5,
                arrowprops=dict(arrowstyle="-", color=t["muted"], lw=0.8, shrinkA=3, shrinkB=4))
    ax.annotate(f"First month ahead:\n{first_month['time_start']:%B %Y}",
                (first_month["time_start"], first_month["wind_solar"]),
                xytext=(dt.date(2019, 11, 1), 26.5), **note)
    crossing = smooth.filter(pl.col("ws12") > pl.col("fo12")).row(0, named=True)
    ax.annotate(f"{first_year}: first full year ahead,\n{first['wind_solar']:.0f} vs. {first['fossil']:.0f} TWh",
                (crossing["time_start"], crossing["ws12"]), xytext=(dt.date(first_year + 1, 4, 1), 26.5), **note)

    ax.set_xlim(dt.date(2017, 12, 1), x[-1] + dt.timedelta(days=20))
    ax.set_ylim(0, 30)
    ax.set_yticks([0, 10, 20, 30])
    ax.set_xticks([dt.date(y, 1, 1) for y in range(2018, x[-1].year + 1)])
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    frame(fig, t, f"Wind and solar have beaten fossil power every year since {first_year}",
          "Electricity supplied in Germany, TWh per month. Thin: single months, bold: 12-month average",
          "tables 43312-0001, 43311-0002")


render(draw, 5.1, HERE)
