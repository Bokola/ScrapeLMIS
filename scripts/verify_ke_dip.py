"""Checks Kenya's freshly pulled DHIS2 data for a dip, and redraws the
dashboard charts from it.

Run from the project folder after a kenya_main run (matplotlib is only
needed for the charts, --with adds it for this run without touching the
project's lock file):
    uv run --with matplotlib python scripts/verify_ke_dip.py
    uv run --with matplotlib python scripts/verify_ke_dip.py --facilities supported_sites.csv

Writes, under run_data_kenya/checks/:
    ke_dip_check_<run date>.txt   the tables (also printed)
    ke_dip_check_<run date>.png   the charts

--facilities limits everything to a list of org unit ids (a .txt with one
id per line, or a .csv with an organisationunitid column), e.g. your
supported sites, so the numbers line up with the dashboard. Without it,
everything is national.
"""
from __future__ import annotations

import argparse
import io
from contextlib import redirect_stdout
from pathlib import Path

import pandas as pd

EXTRACTS = Path("run_data_kenya/extracts")
OUT_DIR = Path("run_data_kenya/checks")
FILES = ["ke_consumption_combined.parquet", "pivot2/ke_consumption_pivot2_combined.parquet"]
NOT_DATA = ("organisationunit", "orgunitlevel", "period", "dataset")
COHORT_MONTHS = [f"2026{m:02d}" for m in range(1, 7)]

# element names as they come from dhis2 (MOH 747A, the fp commodity report)
FORM = "MOH 747A_"
DISPENSED, ENDING, RECEIVED, DAYS_OOS = "Dispensed", "Ending Balance", "Quantity Received From KEMSA", "Days out of Stock"
INJECTABLES = ["DMPA-IM", "DMPA-SC"]


# loading

def newest_run() -> Path:
    days = sorted(p for p in EXTRACTS.glob("*/*/*") if p.is_dir())
    if not days:
        raise SystemExit(f"No runs found under {EXTRACTS}, run kenya_main first")
    return days[-1]


def read_facilities(path: Path) -> set[str]:
    if not path.is_file():
        raise SystemExit(
            f"Facility list not found: {path.resolve()}\n"
            "Give the path to your own list of org unit ids (.txt, one per line, or .csv with an "
            "organisationunitid column), or leave out --facilities for national figures."
        )
    if path.suffix.lower() == ".csv":
        df = pd.read_csv(path, dtype=str)
        if "organisationunitid" not in df.columns:
            raise SystemExit(f"{path} needs an organisationunitid column")
        ids = df["organisationunitid"]
    else:
        ids = pd.Series(path.read_text(encoding="utf-8-sig").splitlines())
    ids = {i.strip() for i in ids.dropna() if i.strip()}
    if not ids:
        raise SystemExit(f"No facility ids in {path}")
    return ids


def load(day: Path, facilities: set[str] | None) -> pd.DataFrame:
    frames = []
    for name in FILES:
        path = day / name
        if not path.exists():
            print(f"(missing {path})")
            continue
        df = pd.read_parquet(path)
        if facilities is not None:
            df = df[df["organisationunitid"].isin(facilities)]
        data_cols = [c for c in df.columns if not c.lower().startswith(NOT_DATA)]
        long = df.melt(id_vars=["organisationunitid", "periodid"], value_vars=data_cols,
                       var_name="element", value_name="value")
        long["value"] = pd.to_numeric(long["value"].replace("", None), errors="coerce")
        frames.append(long.dropna(subset=["value"]))
        print(f"Loaded {path}: {len(df):,} rows, {len(data_cols)} data elements, "
              f"months {df['periodid'].min()} to {df['periodid'].max()}")
    if not frames:
        raise SystemExit("Nothing to check")
    data = pd.concat(frames, ignore_index=True)
    if facilities is not None:
        found = data["organisationunitid"].nunique()
        print(f"Limited to {len(facilities):,} listed facilities ({found:,} found in the data)")
    return data


# tables

def element(data: pd.DataFrame, product: str, measure: str) -> pd.DataFrame:
    return data[data["element"] == f"{FORM}{product} {measure}"]


def per_month(df: pd.DataFrame, months: list[str], how: str) -> pd.Series:
    if how == "sum":
        s = df.groupby("periodid")["value"].sum()
    else:  # facilities with 1+
        s = df[df["value"] > 0].groupby("periodid")["organisationunitid"].nunique()
    return s.reindex(months).fillna(0)


def print_tables(data: pd.DataFrame, words: list[str]) -> None:
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 50)

    print("\n1. Facilities reporting ANY value, per month")
    print(data.groupby("periodid")["organisationunitid"].nunique().to_string())

    matched = sorted(e for e in data["element"].unique() if any(w in e.lower() for w in words))
    if not matched:
        print(f"\nNo element names contain {words}")
        return
    print(f"\nElements matching {words}:")
    print("\n".join(f"  [{i}] {e}" for i, e in enumerate(matched)))
    sub = data[data["element"].isin(matched)]
    sub = sub.assign(col=sub["element"].map({e: f"[{i:02d}]" for i, e in enumerate(matched)}))

    print("\n2. Totals per month (columns are the [n] elements above)")
    print(sub.pivot_table(index="periodid", columns="col", values="value", aggfunc="sum").round(0).to_string())
    print("\n   Facilities with 1+ per month")
    print(sub[sub["value"] > 0].pivot_table(index="periodid", columns="col", values="organisationunitid",
                                            aggfunc="nunique").to_string())

    reported = data[data["periodid"].isin(COHORT_MONTHS)].groupby("organisationunitid")["periodid"].nunique()
    cohort = set(reported[reported == len(COHORT_MONTHS)].index)
    print(f"\n3. Fixed group: {len(cohort):,} facilities that reported something every month Jan to Jun 2026")
    print("   How many of them reported anything, per month")
    print(data[data["organisationunitid"].isin(cohort)].groupby("periodid")["organisationunitid"].nunique().to_string())
    print("\n   Their totals per month (same columns)")
    print(sub[sub["organisationunitid"].isin(cohort)]
          .pivot_table(index="periodid", columns="col", values="value", aggfunc="sum").round(0).to_string())

    print("\nReading it: if part 3's reporting count drops, facilities have not reported yet")
    print("(or stopped). If the count holds but totals fall, use really dropped.")


# charts

def k(v: float) -> str:
    return f"{v / 1000:.0f}K" if abs(v) >= 1000 else f"{v:.0f}"


def label_bars(ax, bars, fmt=k, inside=True) -> None:
    for b in bars:
        h = b.get_height()
        if h <= 0:
            continue
        if inside:
            ax.text(b.get_x() + b.get_width() / 2, h / 2, fmt(h), ha="center", va="center",
                    rotation=90, color="white", fontsize=7, fontweight="bold")
        else:
            ax.text(b.get_x() + b.get_width() / 2, h, fmt(h), ha="center", va="bottom", fontsize=7)


def label_line(ax, x, y, fmt) -> None:
    for xi, yi in zip(x, y):
        ax.annotate(fmt(yi), (xi, yi), textcoords="offset points", xytext=(0, 5), ha="center", fontsize=7)


def stock_status(data: pd.DataFrame, months: list[str]) -> pd.DataFrame:
    """Per facility and month, among facilities that reported any injectable
    element: in stock = ending balance above 0 for any injectable, active =
    dispensed above 0 for any injectable."""
    inj = data[data["element"].str.startswith(tuple(f"{FORM}{p} " for p in INJECTABLES))]
    keys = inj[["organisationunitid", "periodid"]].drop_duplicates()
    def flag(measure: str) -> pd.Series:
        names = [f"{FORM}{p} {measure}" for p in INJECTABLES]
        hit = inj[inj["element"].isin(names) & (inj["value"] > 0)][["organisationunitid", "periodid"]]
        return keys.merge(hit.drop_duplicates().assign(x=True), how="left")["x"].fillna(False).astype(bool)
    keys = keys.assign(in_stock=flag(ENDING).values, active=flag(DISPENSED).values)
    names = {(False, False): "OOS all, not active", (False, True): "OOS all, active",
             (True, False): "In stock any, not active", (True, True): "In stock any, active"}
    keys["status"] = [names[(s, a)] for s, a in zip(keys["in_stock"], keys["active"])]
    table = keys.groupby(["periodid", "status"]).size().unstack(fill_value=0)
    return table.reindex(index=months, columns=list(names.values()), fill_value=0)


def draw(data: pd.DataFrame, product: str, scope: str, n_listed: int | None, out: Path) -> list[str]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    notes: list[str] = []
    months = sorted(data["periodid"].unique())
    labels = [pd.Timestamp(f"{m[:4]}-{m[4:]}-01").strftime("%b\n%Y") for m in months]
    x = list(range(len(months)))
    navy, teal, pink, grey = "#1f5c8b", "#0b6e64", "#e83e8c", "#666666"

    dispensed = element(data, product, DISPENSED)
    active = per_month(dispensed, months, "count")
    consumed = per_month(dispensed, months, "sum")
    product_rows = data[data["element"].str.startswith(f"{FORM}{product} ")]
    if n_listed:
        denominator = pd.Series(n_listed, index=months)
        denom_label = "listed facilities"
    else:
        denominator = product_rows.groupby("periodid")["organisationunitid"].nunique().reindex(months).fillna(0)
        denom_label = f"facilities reporting {product}"

    fig, axes = plt.subplots(3, 2, figsize=(15, 15))
    fig.suptitle(f"Kenya {product}: checks from the DHIS2 pull ({scope})", fontsize=14, fontweight="bold")

    # 1 sites active and percent active
    ax = axes[0, 0]
    label_bars(ax, ax.bar(x, active.values, color=navy))
    ax.set_title(f"# Sites active in {product}  (active = 1+ dispensed)", loc="left", fontweight="bold")
    ax2 = ax.twinx()
    pct = (active / denominator.where(denominator > 0) * 100).fillna(0)
    ax2.plot(x, pct.values, color=pink, marker="o")
    label_line(ax2, x, pct.values, lambda v: f"{v:.0f}%")
    ax2.set_ylim(0, 110)
    ax2.set_ylabel(f"% of {denom_label}", color=pink)

    # 2 units consumed vs active sdps
    ax = axes[0, 1]
    label_bars(ax, ax.bar(x, consumed.values, color=teal))
    ax.set_title(f"{product} units consumed (bars) vs # active SDPs (line)", loc="left", fontweight="bold")
    ax2 = ax.twinx()
    ax2.plot(x, active.values, color=grey, marker="o")
    label_line(ax2, x, active.values, lambda v: f"{v:.0f}")
    ax2.set_ylim(0, max(active.max() * 1.25, 1))

    # 3 visits, if the pivots have visit elements for this product
    ax = axes[1, 0]
    visit_names = sorted(e for e in data["element"].unique()
                         if "visit" in e.lower() and product.lower() in e.lower())
    if visit_names:
        bottom = pd.Series(0.0, index=months)
        for name, colour in zip(visit_names, [navy, pink, teal, grey]):
            s = per_month(data[data["element"] == name], months, "sum")
            ax.bar(x, s.values, bottom=bottom.values, color=colour, label=name)
            bottom += s
        for xi, total in zip(x, bottom.values):
            ax.text(xi, total, k(total), ha="center", va="bottom", fontsize=7)
        ax.legend(fontsize=7, loc="upper left")
        ax.set_title(f"{product} visits", loc="left", fontweight="bold")
    else:
        ax.axis("off")
        ax.text(0.5, 0.5, f"No {product} visit data elements in the two pivots,\n"
                "so the visits table can't be redrawn from this pull", ha="center", va="center")
        notes.append(f"No data element names contain both 'visit' and '{product}', so the visits chart was skipped")

    # 4 injectables stock status
    ax = axes[1, 1]
    status = stock_status(data, months)
    colours = {"OOS all, not active": "#e8291c", "OOS all, active": "#e8792b",
               "In stock any, not active": "#e3b81b", "In stock any, active": "#47a832"}
    bottom = pd.Series(0, index=months)
    for col in status.columns:
        bars = ax.bar(x, status[col].values, bottom=bottom.values, color=colours[col], label=col)
        if col == "In stock any, active":
            for b, base in zip(bars, bottom.values):
                h = b.get_height()
                if h > 0:
                    ax.text(b.get_x() + b.get_width() / 2, base + h / 2, f"{h:.0f}", ha="center",
                            va="center", rotation=90, color="white", fontsize=7, fontweight="bold")
        bottom += status[col]
    for xi, total in zip(x, bottom.values):
        ax.text(xi, total, k(total), ha="center", va="bottom", fontsize=7, fontweight="bold")
    ax.set_ylim(0, max(bottom.max() * 1.25, 1))
    ax.legend(fontsize=7, loc="upper center", ncol=2)
    ax.set_title("Injectables stock status: # facilities reporting", loc="left", fontweight="bold")

    # 5 stock: ending balance, received, stockout facilities
    ax = axes[2, 0]
    ending = per_month(element(data, product, ENDING), months, "sum")
    received = per_month(element(data, product, RECEIVED), months, "sum")
    label_bars(ax, ax.bar(x, ending.values, color=navy, label="Ending balance"))
    ax.plot(x, received.values, color=pink, marker="o", label="Received from KEMSA")
    label_line(ax, x, received.values, k)
    ax.legend(fontsize=7, loc="upper right")
    ax.set_title(f"{product} stock: ending balance (bars), received from KEMSA (line)",
                 loc="left", fontweight="bold")
    ax2 = ax.twinx()
    oos = per_month(element(data, product, DAYS_OOS), months, "count")
    ax2.plot(x, oos.values, color="#e8792b", marker="s", linestyle="--")
    label_line(ax2, x, oos.values, lambda v: f"{v:.0f}")
    ax2.set_ylim(0, max(oos.max() * 1.3, 1))
    ax2.set_ylabel("facilities with 1+ days out of stock (dashed)", color="#e8792b")

    # 6 reporting: everyone vs the fixed jan to jun group
    ax = axes[2, 1]
    all_rep = data.groupby("periodid")["organisationunitid"].nunique().reindex(months).fillna(0)
    reported = data[data["periodid"].isin(COHORT_MONTHS)].groupby("organisationunitid")["periodid"].nunique()
    cohort = set(reported[reported == len(COHORT_MONTHS)].index)
    cohort_rep = (data[data["organisationunitid"].isin(cohort)]
                  .groupby("periodid")["organisationunitid"].nunique().reindex(months).fillna(0))
    ax.plot(x, all_rep.values, color=navy, marker="o", label="all facilities reporting anything")
    ax.plot(x, cohort_rep.values, color=teal, marker="o", label=f"fixed group: reported every month Jan-Jun ({len(cohort):,})")
    label_line(ax, x, all_rep.values, lambda v: f"{v:,.0f}")
    ax.set_ylim(0, max(all_rep.max() * 1.15, 1))
    ax.legend(fontsize=7, loc="lower center")
    ax.set_title("Reporting: facilities reporting anything", loc="left", fontweight="bold")

    for ax in axes.flat:
        if ax.axison:
            ax.set_xticks(x)
            ax.set_xticklabels(labels, fontsize=7)
            ax.tick_params(axis="y", labelsize=7)
            ax.spines[["top"]].set_visible(False)
    fig.text(0.01, 0.005,
             "Recent months are still filling in as late reports arrive. Stock status: in stock = any injectable "
             "ending balance above 0, active = any injectable dispensed above 0 (approximates the dashboard's rules).",
             fontsize=8, color=grey)
    fig.tight_layout(rect=(0, 0.015, 1, 0.97))
    fig.savefig(out, dpi=130)
    plt.close(fig)
    return notes


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--match", default="dmpa",
                        help="comma separated words; elements whose name contains any go in the tables")
    parser.add_argument("--product", default="DMPA-SC", help="product for the charts, as named in MOH 747A")
    parser.add_argument("--facilities", type=Path, help="limit to these org unit ids (.txt or .csv)")
    parser.add_argument("--run", type=Path, help="a specific extracts day folder, default the newest")
    parser.add_argument("--no-charts", action="store_true", help="tables only, no matplotlib needed")
    args = parser.parse_args()

    day = args.run or newest_run()
    facilities = read_facilities(args.facilities) if args.facilities else None
    scope = f"{args.facilities.name}" if facilities else "national"
    stem = f"ke_dip_check_{'_'.join(day.parts[-3:])}" + (f"_{args.facilities.stem}" if facilities else "")
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    buffer = io.StringIO()
    with redirect_stdout(buffer):
        print(f"Run folder: {day}\nScope: {scope}\n")
        data = load(day, facilities)
        print_tables(data, [w.strip().lower() for w in args.match.split(",") if w.strip()])
    text = buffer.getvalue()
    print(text)
    txt_path = OUT_DIR / f"{stem}.txt"
    txt_path.write_text(text, encoding="utf-8")
    print(f"Tables saved to {txt_path}")

    if args.no_charts:
        return
    try:
        import matplotlib  # noqa: F401
    except ImportError:
        print("Charts skipped: matplotlib is not installed. Run with:  uv run --with matplotlib python scripts/verify_ke_dip.py")
        return
    png_path = OUT_DIR / f"{stem}.png"
    for note in draw(data, args.product, scope, len(facilities) if facilities else None, png_path):
        print(note)
    print(f"Charts saved to {png_path}")


if __name__ == "__main__":
    main()
