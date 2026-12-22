"""
Step 2: Pull RAW OHLCV + dividends + splits from Yahoo, for EVERY live ticker,
EVERY run.

Why a full re-pull every night instead of appending new days:
  Yahoo restates history. Its 'Close' is split-adjusted retroactively, and
  every new dividend/split changes the whole back-series. An append-only
  refresh would leave old rows on the pre-split basis and new rows on the
  post-split basis - a silent corruption. A full re-pull of ~700 live names
  in batches takes about 3 minutes on GitHub's runners, so we just do that.

  (The first version of this script skipped any ticker already on disk. That
  was fine for the one-time backfill and fatal for the nightly refresh: no
  existing name ever received a new day of data. Found by external audit.)

Symbols:
  - dot -> hyphen (BRK.B -> BRK-B), one convention everywhere.
  - labels with a '-YYYYMM' delisting suffix (from the historical membership
    file) are never sent to Yahoo: Yahoo has purged those companies, and the
    bare symbol may now belong to a different company. They go to
    data/delisted_suffix_tickers.txt for fetch_delisted_tiingo.py.
  - known-dead tickers (Yahoo returned nothing) are re-checked on Mondays
    only, since each one costs a slow timeout.
"""
import re, sys, time, warnings
from datetime import date
from pathlib import Path
import os
import pandas as pd
NY_TODAY = pd.Timestamp.now(tz="America/New_York").tz_localize(None).normalize()
import yfinance as yf

warnings.filterwarnings("ignore")
ROOT = Path(__file__).parent
RAW = ROOT / "data" / "raw"; RAW.mkdir(parents=True, exist_ok=True)
START, BATCH, PAUSE, MAX_RETRIES = "1995-01-01", 50, 1.0, 3
SUFFIX = re.compile(r"-\d{6}$")
DEAD_F = ROOT / "data" / "no_data_tickers.txt"
SUFFIX_F = ROOT / "data" / "delisted_suffix_tickers.txt"


def norm(t): return t.strip().replace(".", "-")

TIINGO = os.environ.get("TIINGO_API_KEY", "").strip()
TIINGO_MAX = 40                     # free tier: 50 requests an hour


def tiingo_fetch(t):
    """Fallback for a LIVE ticker Yahoo will not serve (EQR and AVB came back with
    1-2 rows for weeks in 2026). Tiingo's by-ticker series is today's owner of the
    symbol, which is what a live ticker needs; close is unadjusted and
    compute_adjusted.py applies the split factor for source='tiingo'."""
    import json, urllib.request
    url = f"https://api.tiingo.com/tiingo/daily/{t}/prices?startDate={START}&format=json&token={TIINGO}"
    rows = json.load(urllib.request.urlopen(url, timeout=60))
    if not rows:
        return None
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
    df = df[df["date"] < NY_TODAY]
    df = df[df["close"] > 0]
    if len(df) < 20:
        return None
    return pd.DataFrame({"date": df["date"], "open": df["open"], "high": df["high"], "low": df["low"],
                         "close": df["close"], "volume": df["volume"],
                         "dividends": df.get("divCash", 0.0), "stock_splits": df.get("splitFactor", 1.0),
                         "ticker": t, "source": "tiingo"})


def membership_spans():
    """label -> (first membership date, last membership date or NaT if current)."""
    f = ROOT / "data" / "universe" / "membership_intervals.parquet"
    if not f.exists():
        return {}
    iv = pd.read_parquet(f); iv["start"] = pd.to_datetime(iv["start"]); iv["end"] = pd.to_datetime(iv["end"])
    g = iv.groupby("ticker")
    # a name with an open span is a current member even if an earlier span closed (ADM left
    # 1970-04-23 and rejoined 1981-07-30): max() would skip the NaT and report the old end
    ends = g["end"].agg(lambda s: pd.NaT if s.isna().any() else s.max())
    return {t: (a, b) for t, a, b in zip(g.start.min().index, g.start.min(), ends)}


DROP_F = ROOT / "drop_raw_files.txt"      # one-off cleanups: labels whose raw file must be deleted


def guard_truncation(t, sub):
    """Yahoo occasionally serves a live name as a stub (AVB: six weeks of 30 years).
    Overwriting the raw file with that destroys history. If the new series starts
    more than 30 days after the file we already hold - from the same source - keep
    the older rows and append only the new ones."""
    f = RAW / f"{t}.parquet"
    if not f.exists():
        return sub, False
    old = pd.read_parquet(f)
    if "source" in old.columns and str(old["source"].iloc[0]) != "yahoo":
        return sub, False
    old["date"] = pd.to_datetime(old["date"]).dt.tz_localize(None)
    new_first = pd.to_datetime(sub["date"]).min()
    if old["date"].min() < new_first - pd.Timedelta(days=30):
        keep = old[old["date"] < new_first]
        return pd.concat([keep, sub], ignore_index=True), True
    return sub, False


def fetch_batch(tickers):
    for attempt in range(MAX_RETRIES):
        try:
            return yf.download(tickers, start=START, auto_adjust=False, actions=True,
                               progress=False, group_by="ticker", threads=True, timeout=30)
        except Exception as e:
            time.sleep(5 * (attempt + 1)); print(f"    retry ({e})", flush=True)
    return None


def main():
    tickers = sorted({norm(t) for t in (ROOT / "data" / "universe" / "tickers.txt").read_text().split("\n") if t.strip()})
    suffixed = [t for t in tickers if SUFFIX.search(t)]
    SUFFIX_F.write_text("\n".join(suffixed))
    dead = set(DEAD_F.read_text().split("\n")) - {""} if DEAD_F.exists() else set()
    recheck_dead = date.today().weekday() == 0 or "--recheck-dead" in sys.argv
    live = [t for t in tickers if t not in suffixed and (t not in dead or recheck_dead)]
    print(f"{len(tickers)} symbols: {len(suffixed)} delisted-suffix (skipped, for Tiingo), "
          f"{len(dead)} known-dead ({'re-checking' if recheck_dead else 'skipped until Monday'}), "
          f"{len(live)} to pull fresh", flush=True)

    if DROP_F.exists():
        for line in DROP_F.read_text().splitlines():
            parts = line.split("#")[0].split()
            if len(parts) not in (2, 3):
                continue
            lab, src = parts[:2]
            f = RAW / f"{lab}.parquet"
            if f.exists():
                cur = pd.read_parquet(f, columns=["source"])["source"].iloc[0] if "source" in pd.read_parquet(f).columns else "yahoo"
                if len(parts) == 3:          # optional first=CLOSE: only the file whose earliest close is that value
                    fc = pd.read_parquet(f, columns=["date", "close"]).sort_values("date")["close"].iloc[0]
                    if abs(float(fc) - float(parts[2].split("=", 1)[1])) >= 1e-6:
                        continue
                if str(cur) == src:          # only the offending file, so a later correct recovery survives
                    f.unlink(); print(f"  dropped raw file {lab} ({src}) per drop_raw_files.txt", flush=True)
    spans = membership_spans()
    open_members = {t for t, (a, b) in spans.items() if pd.isna(b)}
    saved, empty, dropped, truncated, recycled = 0, [], 0, [], []

    def keep(t, df):
        """Store ticker t's series out of a yf.download frame. False = nothing usable."""
        nonlocal saved, dropped
        try:
            sub = df[t] if isinstance(df.columns, pd.MultiIndex) else df
        except KeyError:
            return False
        sub = sub.dropna(how="all")
        # a row with no positive close is not a price (Yahoo emits 0.0 on some
        # listing days and during outages); keep it out of the raw store
        if "Close" in sub.columns:
            n0 = len(sub); sub = sub[sub["Close"] > 0]; dropped += n0 - len(sub)
        # Never store the current New York session's bar. Yahoo serves it
        # before it is final - open/high/low from different moments, so the
        # open can sit outside the high-low range and the close moves between
        # downloads. That failed nightly runs #5 and #6. It is picked up,
        # finalized, on the next run.
        n0 = len(sub)
        idx = pd.to_datetime(sub.index)
        idx = idx.tz_localize(None) if idx.tz is not None else idx
        sub = sub[idx.normalize() < NY_TODAY]; dropped += n0 - len(sub)
        # a stub is suspicious (Yahoo outages serve 1-2 rows) unless the name is
        # a brand-new listing that is a current member (Vylor joined 2026-10-01
        # with four sessions on tape)
        if len(sub) < 20 and not (t in open_members and len(sub) >= 2):
            return False
        # A symbol re-used by a different security is not the member's series:
        # ANSS (Ansys, acquired 2025-07) was re-assigned to a new ETF listed
        # 2026-11-23, and on 2026-12-22 its 20 bars replaced the recovered
        # Tiingo history (the truncation guard only protects Yahoo-sourced
        # files); verify then quarantined the name and 2,030 member-days
        # vanished. A series that starts more than 30 days after the member's
        # last day in the index is refused, so the name counts as empty and
        # the Tiingo passes (which test for exactly this) can recover it.
        if t in spans and pd.notna(spans[t][1]) and idx.min() > spans[t][1] + pd.Timedelta(days=30):
            recycled.append(f"{t} (series starts {idx.min().date()}, membership ended {spans[t][1].date()})")
            return False
        sub = sub.reset_index()
        sub.columns = [str(c).lower().replace(" ", "_") for c in sub.columns]
        sub = sub.drop(columns=["adj_close"], errors="ignore")
        sub["ticker"] = t; sub["source"] = "yahoo"
        sub["date"] = pd.to_datetime(sub["date"]).dt.tz_localize(None)
        sub, patched = guard_truncation(t, sub)
        if patched:
            truncated.append(t)
        sub.to_parquet(RAW / f"{t}.parquet", index=False)   # overwrite: full restated history
        saved += 1
        return True

    for i in range(0, len(live), BATCH):
        batch = live[i:i + BATCH]
        df = fetch_batch(batch)
        if df is None:
            empty.extend(batch); continue
        for t in batch:
            if not keep(t, df):
                empty.append(t)
        print(f"  {i + len(batch):>5}/{len(live)}  saved={saved}  empty={len(empty)}", flush=True)
        time.sleep(PAUSE)

    # One more try, one name at a time, for CURRENT members that came back empty.
    # A transient yfinance error inside a batch ("OperationalError: database is
    # locked" on its timezone cache - AMZN, 2026-11-03) otherwise leaves the name
    # on yesterday's file for a night, and the Tiingo fallback below does not
    # touch it because that file still covers the membership window.
    retry = [t for t in empty if t in open_members]
    if retry:
        time.sleep(5)
        back = []
        for t in retry:
            df = fetch_batch([t])
            if df is not None and keep(t, df):
                back.append(t)
            time.sleep(PAUSE)
        empty = [t for t in empty if t not in back]
        print(f"  retry of {len(retry)} current members that returned nothing: {len(back)} recovered {back}; "
              f"still empty {[t for t in retry if t not in back]}", flush=True)

    # Names whose history Tiingo keeps under another symbol (tiingo_aliases.csv:
    # FRC -> FRCB), under a permaTicker only (WRK), or where Yahoo only has an
    # OTC tail (SBNY). Same acceptance
    # rules as the fallback below: must overlap the membership window and agree
    # with the file we hold on overlapping days.
    ALIAS_F = ROOT / "tiingo_aliases.csv"
    if TIINGO and ALIAS_F.exists():
        span = membership_spans()
        for r in pd.read_csv(ALIAS_F).itertuples():
            lab, sym = str(r.label).strip(), str(r.tiingo_symbol).strip()
            if lab not in span:
                continue
            m_start, m_end = span[lab]; stop = m_end if pd.notna(m_end) else NY_TODAY
            f = RAW / f"{lab}.parquet"
            if f.exists():
                old = pd.read_parquet(f); old["date"] = pd.to_datetime(old["date"]).dt.tz_localize(None)
                # an alias exists to complete a series, so the end must be within a week of the
                # membership's (CSRA: WIKI's copy stops 2018-03-27, eight days before S&P removed it)
                if old["date"].min() <= m_start + pd.Timedelta(days=30) and old["date"].max() >= stop - pd.Timedelta(days=7):
                    continue                                    # already covers the membership
            try:
                df = tiingo_fetch(sym)
            except Exception as e:
                print(f"    alias {lab}<-{sym}: {type(e).__name__}", flush=True); continue
            if df is None:
                print(f"    alias {lab}<-{sym}: no data", flush=True); continue
            df["ticker"] = lab
            ov = int(((df["date"] >= max(df["date"].min(), m_start)) & (df["date"] <= min(df["date"].max(), stop))).sum())
            window = max(1, int(((stop - m_start).days) * 252 / 365))
            if ov < min(250, int(0.6 * window)):
                print(f"    alias {lab}<-{sym}: only {ov} days inside the membership window - not used", flush=True); continue
            if f.exists():
                j = old.set_index("date")["close"].rename("o").to_frame().join(df.set_index("date")["close"].rename("n"), how="inner").dropna()
                if len(j) >= 50 and ((j.o.pct_change() - j.n.pct_change()).abs() < 0.005).mean() < 0.95:
                    print(f"    alias {lab}<-{sym}: disagrees with the file we hold - not used", flush=True); continue
            df.to_parquet(f, index=False); saved += 1
            empty = [t for t in empty if t != lab]
            print(f"    alias {lab}<-{sym}: {len(df):,} rows {df.date.min().date()}..{df.date.max().date()} saved", flush=True)
            time.sleep(0.5)

    # Live names Yahoo would not serve: try Tiingo before giving up on them.
    # Only names whose membership window the file on disk does not already cover
    # are worth a request, current members first; and a Tiingo series is accepted
    # only when it overlaps that membership window (a reused ticker's new owner
    # does not) and agrees with any file we hold on overlapping days.
    rescued, refused = [], []
    if TIINGO and empty:
        span = membership_spans()
        def need(t):
            if SUFFIX.search(t) or t not in span:
                return None
            m_start, m_end = span[t]
            f = RAW / f"{t}.parquet"
            if f.exists():
                last = pd.to_datetime(pd.read_parquet(f, columns=["date"])["date"]).max()
                stop = m_end if pd.notna(m_end) else NY_TODAY
                if last >= stop - pd.Timedelta(days=30):
                    return None                       # file already covers the membership
            return (0 if pd.isna(m_end) else 1, t)     # current members first
        todo = sorted(filter(None, (need(t) for t in empty)))[:TIINGO_MAX]
        for _, t in todo:
            try:
                df = tiingo_fetch(t)
            except Exception as e:
                print(f"    tiingo {t}: {type(e).__name__}", flush=True); continue
            if df is None:
                continue
            m_start, m_end = span[t]
            stop = m_end if pd.notna(m_end) else NY_TODAY
            ov = int(((df["date"] >= max(df["date"].min(), m_start)) & (df["date"] <= min(df["date"].max(), stop))).sum())
            window = max(1, int(((stop - m_start).days) * 252 / 365))
            if ov < min(250, int(0.6 * window)):
                refused.append(f"{t} (only {ov} days inside its membership window - reused ticker?)"); continue
            f = RAW / f"{t}.parquet"
            if f.exists():      # must agree with what we hold on overlapping days (same company?)
                old = pd.read_parquet(f); old["date"] = pd.to_datetime(old["date"]).dt.tz_localize(None)
                j = old.set_index("date")["close"].rename("o").to_frame().join(df.set_index("date")["close"].rename("n"), how="inner").dropna()
                if len(j) >= 50 and ((j.o.pct_change() - j.n.pct_change()).abs() < 0.005).mean() < 0.95:
                    refused.append(f"{t} (disagrees with the file we hold)"); continue
                if len(j) < 50 and len(old) >= 250 and old["date"].max() < df["date"].min():
                    refused.append(f"{t} (Tiingo series starts after our file ends - reused ticker?)"); continue
            df.to_parquet(f, index=False); rescued.append(t); saved += 1
            time.sleep(0.5)
        empty = [t for t in empty if t not in rescued]
        print(f"  Tiingo fallback: {len(rescued)} names rescued {rescued}", flush=True)
        for r in refused:
            print(f"    refused {r}", flush=True)
    if truncated:
        print(f"  truncation guard kept older history for {len(truncated)}: {truncated}", flush=True)
    if recycled:
        print(f"  refused {len(recycled)} re-used symbols (Yahoo's series starts after the membership ended): {recycled}", flush=True)
    # a previously-live ticker that returned nothing today keeps yesterday's file
    # (Yahoo hiccups) but is reported; a never-seen ticker joins the dead list
    newly_dead = [t for t in empty if not (RAW / f"{t}.parquet").exists()]
    still_dead = (dead - set(live)) | set(newly_dead) if not recheck_dead else set(newly_dead)
    DEAD_F.write_text("\n".join(sorted(still_dead)))
    print(f"\nDONE. {saved} pulled fresh. {len(newly_dead)} returned nothing and have no file. "
          f"{len(empty) - len(newly_dead)} returned nothing but keep yesterday's file (check freshness).")


if __name__ == "__main__":
    main()
