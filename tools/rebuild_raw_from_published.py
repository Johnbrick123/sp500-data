# tools/rebuild_raw_from_published.py PRICES.parquet RAWDIR REPO
#
# Emergency reconstruction of data/raw from a published prices.parquet. Written 2026-12-31 after
# the "Publish dataset" step's `gh release upload --clobber` hit a GitHub HTTP 500 mid-way and left
# the `data` release without prices.parquet AND raw.tar.zst (the raw store, which holds the Tiingo /
# CRSP / Kaggle-recovered histories of the delisted members that Yahoo no longer serves; a cold
# fetch cannot rebuild those). Round-trip test on the 2026-12-28 copy: compute_adjusted.py on the
# rebuilt store reproduces the published file row for row with 0 price / dividend / split /
# adjusted-return differences (3 rows' `source` read 'crsp-splice' instead of 'carried-patch').
# Usage: python tools/rebuild_raw_from_published.py prices.parquet data/raw .   then tar the result
# as raw.tar.zst. Live (Yahoo-served) names are re-pulled in full by fetch_prices.py on the next run
# anyway; the point is the dead names and the splice prefixes.
# Reconstruct data/raw from a published prices.parquet so that compute_adjusted.py reproduces it:
#  - one file per published label with the raw columns (ticker,date,o,h,l,c,v,dividends,stock_splits,source)
#  - dividends put back on the vendor basis (undo dividend_rescale.csv; '-splice' rows excluded as the code does)
#  - one prefix file per series_splices.csv row, holding that prefix's '-splice' rows (source de-suffixed)
#    plus 80 copies of the label's own rows from `before` on, so the overlap ratio measures exactly 1
#    (or the declared ratio): values pre-divided by a declared ratio and pre-multiplied by the
#    later-splits factor when _splice_one will divide a 'crsp' prefix in front of a Yahoo-basis series.
import sys, numpy as np, pandas as pd, pyarrow.parquet as pq
from pathlib import Path
src, raw, repo = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
raw.mkdir(parents=True, exist_ok=True)
rs = pd.read_csv(repo / "dividend_rescale.csv", parse_dates=["before"])
sp = pd.read_csv(repo / "series_splices.csv", parse_dates=["before"])
ov = pd.read_csv(repo / "corporate_action_overrides.csv", dtype={"ticker": str}); ov["date"] = pd.to_datetime(ov["date"])
cols = ["ticker","date","open","high","low","close","volume","dividends","stock_splits","source"]
df = pq.read_table(src, columns=cols).to_pandas()
df["date"] = pd.to_datetime(df["date"])
n = npre = 0; notes = []
for t, g in df.groupby("ticker", sort=True):
    g = g[cols].sort_values("date").reset_index(drop=True)
    srcs = g["source"].astype(str)
    base = srcs[~srcs.str.endswith(("-patch", "-splice"))]
    tgt = base.mode().iloc[0] if len(base) else "yahoo"
    # prefix files for this label's splices
    rows = sp[sp.label == t].sort_values("before", ascending=False)
    befores = sorted(rows.before.tolist())
    for _, r in rows.iterrows():
        # the '-splice' rows that belong to this prefix: dated before r.before and not before an earlier splice's date
        lo = max([b for b in befores if b < r.before], default=pd.Timestamp("1900-01-01"))
        dob = str(r.get("drop_own_before", "")).strip().lower() in ("1", "yes", "true")
        # the prefix's rows: the '-splice' rows in its date range; for a drop_own_before label also the
        # '-patch' rows there (prefix rows that price_patches.csv later replaced - the label file loses them)
        m = (srcs.str.endswith("-splice") | (dob & srcs.str.endswith("-patch"))) & (g.date < r.before) & (g.date >= lo)
        part = g[m].copy()
        if part.empty:
            notes.append(f"{t} <- {r.prefix}: no splice rows in the published file (splice contributed nothing); no prefix written"); continue
        psrc = part.loc[part["source"].astype(str).str.endswith("-splice"), "source"].astype(str).iloc[0][:-len("-splice")]
        # overlap copies of the label's own rows: 80 rows, extended to cover any override dated on the prefix
        pov = ov[ov.ticker == r.prefix]
        n_ov = 80
        if not pov.empty:
            n_ov = max(80, int((g.date[g.date >= r.before] <= pov.date.max()).sum()) + 5)
        overlap = g[g.date >= r.before].head(n_ov).copy()
        pre = pd.concat([part, overlap], ignore_index=True).sort_values("date").reset_index(drop=True)
        pre["ticker"] = r.prefix; pre["source"] = psrc
        for _, o in pov.iterrows():          # as apply_overrides(pre) will, so `later` below matches the code's
            mm = pre.date == o.date
            if mm.any() and pd.notna(o.get("split_factor")): pre.loc[mm, "stock_splits"] = float(o.split_factor)
            if mm.any() and pd.notna(o.get("dividend")): pre.loc[mm, "dividends"] = float(o.dividend)
        k = pd.to_numeric(r.get("ratio", np.nan), errors="coerce")
        if pd.notna(k):
            for c in ("open","high","low","close","dividends"): pre[c] = pre[c] / float(k)
        if tgt not in ("tiingo","wiki","crsp") and psrc == "crsp":
            s = pd.to_numeric(pre["stock_splits"], errors="coerce").fillna(1.0).replace(0, 1.0)
            later = s[::-1].cumprod()[::-1].shift(-1).fillna(1.0)
            for c in ("open","high","low","close","dividends"): pre[c] = pre[c] * later
        pre.to_parquet(raw / f"{r.prefix}.parquet", index=False); npre += 1
    for _, r in rs[rs.ticker == t].iterrows():
        m = (g["date"] < r["before"]) & (g["dividends"].fillna(0) != 0) & ~srcs.str.endswith("-splice")
        g.loc[m, "dividends"] = g.loc[m, "dividends"] * float(r["divide_by"])
        notes.append(f"{t}: {int(m.sum())} dividends before {r['before'].date()} multiplied back by {r['divide_by']}")
    g.to_parquet(raw / f"{t}.parquet", index=False); n += 1
print("\n".join(notes)); print("label files:", n, " prefix files:", npre)
