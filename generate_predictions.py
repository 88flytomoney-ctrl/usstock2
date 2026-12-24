#!/usr/bin/env python3
"""
generate_predictions.py (US Stock 2 Version)
Appends 5-day future sequence coordinates to 10-day historical US stock datasets.
Saves up to two records per stock day: [Actual] and [AI Predicted].
"""

import os
import sys
import re
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
import yfinance as yf
from curl_cffi import requests as cffi_requests
from openai import OpenAI

# Force line-buffered output for real-time GitHub Actions logs
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

# ── OpenRouter Configuration ──────────────────────────────────────────────────
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
OUTPUT_FILE = Path("public/data/predictions.json")
AI_MODEL_ID = "@preset/free"

# Top 20 High-Turnover US Stocks to track — fetched dynamically from ETNet / AAStocks
# PINNED_TICKERS are always tracked (always at top, live data via existing pipeline)
PINNED_TICKERS = ["QQQ", "VOO"]


def fetch_us_tickers_from_etnet():
    """Fetch top 20 US stocks by turnover from ETNet (primary) or AAStocks (fallback)."""
    # ── Primary: ETNet US Top 20 (via curl_cffi) ───────────────────────────────
    etnet_url = "https://www.etnet.com.hk/www/tc/us-stocks/top20.php?tab=turnover"
    print("📡 Fetching US Top 20 from ETNet (curl_cffi)...", flush=True)
    try:
        resp = cffi_requests.get(
            etnet_url,
            impersonate="chrome",
            headers={
                "Accept-Language": "zh-HK,zh-TW;q=0.9,zh;q=0.8,en;q=0.7",
                "Referer": "https://www.etnet.com.hk/www/tc/us-stocks/",
            },
            timeout=20,
        )
        resp.raise_for_status()
        pattern = r'/www/tc/us-stocks/quote/([A-Z]+)'
        tickers = sorted(set(re.findall(pattern, resp.text)))[:20]
        if tickers:
            print(f"✅ [Etnet] Fetched {len(tickers)} tickers: {tickers}", flush=True)
            return tickers
        print("⚠️ [Etnet] Returned 0 tickers, trying AAStocks fallback...", flush=True)
    except Exception as e:
        print(f"⚠️ [Etnet] Failed to fetch tickers ({e}), trying AAStocks fallback...", flush=True)

    # ── Fallback: AAStocks Active US Stocks (via curl_cffi) ────────────────────
    aastocks_url = "https://www.aastocks.com/tc/usq/quote/activeusstocks.aspx?ex=2&cate=5"
    print("📡 Fetching AAStocks Active US Stocks fallback (curl_cffi)...", flush=True)
    try:
        resp = cffi_requests.get(
            aastocks_url,
            impersonate="chrome",
            headers={
                "Accept-Language": "zh-HK,zh-TW;q=0.9,zh;q=0.8,en;q=0.7",
                "Referer": "https://www.aastocks.com/tc/usq/quote/",
            },
            timeout=20,
        )
        resp.raise_for_status()
        html = resp.text

        # Match AAStocks US ticker formats: ?s=NVDA, symbol=NVDA, /quote/NVDA, or NVDA.US
        raw_tickers = re.findall(
            r'(?:[?&](?:s|symbol)=|/quote/)([A-Z]{1,5})(?:\.US)?(?:[^A-Z0-9]|$)',
            html,
        )
        if not raw_tickers:
            # Secondary match: explicit ".US" suffix anywhere in links/table/script
            raw_tickers = re.findall(r'\b([A-Z]{1,5})\.US\b', html)

        blacklist = {
            "US", "HK", "TC", "EN", "CN", "ASP", "ASPX", "HTML",
            "PHP", "JS", "CSS", "DIV", "SPAN", "NDX", "DJIA", "SPX", "DJI", "IXIC", "GSPC"
        }
        seen, tickers = set(), []
        for t in raw_tickers:
            if t not in seen and t not in blacklist:
                seen.add(t)
                tickers.append(t)
        tickers = tickers[:20]

        if tickers:
            print(f"✅ [AAStocks] Fallback fetched {len(tickers)} tickers: {tickers}", flush=True)
            return tickers

        # Debug: find AJAX/JSON endpoints or stock table links in the page
        print("❌ [AAStocks] Found only header indices; scanning page for stock data source...", flush=True)
        ajax_urls = re.findall(r'(?:/tc/usq/[^\s"\'<>]+|ajax[^\s"\'<>]+|json[^\s"\'<>]+)', html, re.IGNORECASE)
        print(f"   Potential endpoints: {list(dict.fromkeys(ajax_urls))[:15]}", flush=True)
        return []
    except Exception as e:
        print(f"❌ [AAStocks] Fallback failed: {e}", flush=True)
        return []


def build_ticker_list():
    """Combine PINNED_TICKERS (always first) + dynamic list (no hardcode fallback)."""
    etnet_tickers = fetch_us_tickers_from_etnet()
    if not etnet_tickers:
        print("❌ Failed to fetch US tickers from both ETNet and AAStocks.", flush=True)
        sys.exit(1)

    pinned_set = set(PINNED_TICKERS)
    deduped_etnet = [t for t in etnet_tickers if t not in pinned_set]
    combined = PINNED_TICKERS + deduped_etnet
    print(f"[Tickers] Pinned: {PINNED_TICKERS} | Total: {len(combined)} → {combined}", flush=True)
    return combined


def get_openrouter_client():
    return OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=OPENROUTER_API_KEY,
    )


def load_existing_database():
    """Loads existing predictions.json to preserve historical predictions."""
    if not OUTPUT_FILE.exists():
        return {}
    try:
        with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data.get("stocks", {})
    except Exception as e:
        print(f"⚠️ Failed to load existing database: {e}", flush=True)
        return {}


def fetch_global_indices():
    """Fetches real-time index data using yfinance (Accurate & Rate-Limit Free)"""
    import pandas as pd

    indices = {
        "^GSPC": {"name": "S&P 500", "key": "spx"},
        "^IXIC": {"name": "Nasdaq", "key": "ixic"},
        "^DJI": {"name": "Dow Jones", "key": "dji"},
    }
    results = {}
    for ticker, info in indices.items():
        try:
            time.sleep(0.5)
            obj = yf.Ticker(ticker)
            hist = obj.history(period="5d")
            if hist.empty:
                print(f"⚠️ No history for index {ticker}", flush=True)
                continue

            hist = hist.dropna(subset=["Close"])
            if len(hist) < 2:
                print(f"⚠️ Less than 2 valid days for index {ticker}", flush=True)
                continue

            close_today = round(float(hist["Close"].iloc[-1]), 2)
            close_yesterday = round(float(hist["Close"].iloc[-2]), 2)

            if pd.isna(close_today) or pd.isna(close_yesterday):
                print(f"⚠️ NaN in index {ticker} close values, skipping", flush=True)
                continue

            change = round(close_today - close_yesterday, 2)
            pct = round((change / close_yesterday) * 100, 2)
            results[info["key"]] = {
                "name": info["name"],
                "value": close_today,
                "change": change,
                "pct": pct,
                "isPositive": change >= 0,
            }
            print(f"📈 {info['name']}: {close_today} ({change:+.2f} / {pct:+.2f}%)", flush=True)
        except Exception as e:
            print(f"⚠️ Failed to fetch index {ticker}: {e}", flush=True)

    if not results:
        print("⚠️ No indices fetched — all failed, using empty defaults", flush=True)
    return results


def fetch_us_prices(tickers):
    import pandas as pd

    results = []
    for ticker_symbol in tickers:
        try:
            print(f"📊 Fetching Yahoo Finance data for {ticker_symbol}...", flush=True)
            ticker = yf.Ticker(ticker_symbol)
            info = ticker.info
            name = info.get("longName", ticker_symbol)

            hist = ticker.history(period="15d")
            if hist.empty:
                continue

            hist = hist.dropna(subset=["Open", "High", "Low", "Close"])
            hist = hist.tail(10)
            rows = []
            for timestamp, row in hist.iterrows():
                close_val = round(float(row["Close"]), 2)
                open_val = round(float(row["Open"]), 2)
                high_val = round(float(row["High"]), 2)
                low_val = round(float(row["Low"]), 2)

                if any(pd.isna(v) for v in [close_val, open_val, high_val, low_val]):
                    continue

                vol = int(row["Volume"]) if pd.notna(row["Volume"]) else 0
                rows.append({
                    "date": timestamp.strftime("%Y-%m-%d"),
                    "dateShort": timestamp.strftime("%m/%d"),
                    "close": close_val,
                    "open": open_val,
                    "high": high_val,
                    "low": low_val,
                    "volume": vol,
                    "volumeM": f"{round(vol / 1e6, 2)}M",
                    "is_predicted": False,
                })
            results.append({
                "code": ticker_symbol,
                "name": name,
                "symbol": ticker_symbol,
                "prices": rows,
            })
        except Exception as e:
            print(f"❌ Yahoo Finance fetch failed for {ticker_symbol}: {e}", flush=True)
    return results


def call_openrouter_vector_engine(history_rows, ticker_symbol):
    if not OPENROUTER_API_KEY:
        print("⚠️ OPENROUTER_API_KEY is not defined.", flush=True)
        return None, "持有"

    segments = []
    for i, row in enumerate(history_rows[-10:]):
        idx = i + 1
        vol_clean = str(row["volumeM"]).replace("M", "")
        segments.append(
            f"t{idx}: [{row['open']:.2f}, {row['high']:.2f}, {row['low']:.2f}, {row['close']:.2f}, {vol_clean}]"
        )
    historical_context = " | ".join(segments)

    sample_input = "t1: [75.30, 76.10, 71.50, 71.50, 98.4] | t2: [73.90, 76.65, 70.75, 71.15, 156.8]"
    sample_output = (
        '{\n'
        '  "extrapolated_steps": [\n'
        '    {"step": "t3_ext", "values": [74.50, 76.00, 72.10, 75.30, 180.5]},\n'
        '    {"step": "t4_ext", "values": [75.30, 77.20, 74.80, 76.80, 195.2]}\n'
        '  ],\n'
        '  "trend_direction_index": 1\n'
        '}'
    )

    node_token = f"node_us_alpha_{ticker_symbol.lower()}"

    prompt = (
        f"You are a mathematical sequence extrapolation compiler specializing in multi-dimensional coordinate vector progression.\n"
        f"Generate exactly 5 continuous vector steps (t11_ext to t15_ext) following the mathematical progression pattern for the sequence node: {node_token}.\n"
        f"Also determine the overall extrapolated trend vector index 'trend_direction_index' as an integer: 1 for upward continuation, 0 for range-bound, or -1 for downward continuation.\n"
        f"Do not return conversational explanations or markdown blocks. Return ONLY a valid JSON object matching the sample structure shown above.\n\n"
        f"[SAMPLE]\nInput Matrix:\n{sample_input}\nOutput JSON:\n{sample_output}\n\n"
        f"[REAL-TIME TASK]\nInput Matrix:\n{historical_context}\n\n"
        f"Output JSON:"
    )

    try:
        client = get_openrouter_client()
        response = client.chat.completions.create(
            model=AI_MODEL_ID,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=8000,
            timeout=60,
            extra_body={"reasoning": {"effort": "low"}},
        )
        msg = response.choices[0].message
        raw = msg.content
        if not raw:
            raw = getattr(msg, "reasoning_content", None) or getattr(msg, "reasoning", None)
        if not raw:
            print(f"⚠️ Model returned empty content for {ticker_symbol}", flush=True)
            return None, "持有"
        raw = raw.strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1]
            if raw.endswith("```"):
                raw = raw.rsplit("\n", 1)[0]
            if raw.startswith("json"):
                raw = raw[4:]
        raw = raw.strip()

        start_idx = raw.find("{")
        end_idx = raw.rfind("}")
        if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
            raw = raw[start_idx:end_idx + 1]

        parsed_response = json.loads(raw)
        predicted_rows = parsed_response.get("extrapolated_steps", [])
        trend_idx = int(parsed_response.get("trend_direction_index", 0))
        indicator_map = {1: "買入", 0: "持有", -1: "賣出"}
        recommendation = indicator_map.get(trend_idx, "持有")

        last_history_date_str = history_rows[-1]["date"]
        last_date = datetime.strptime(last_history_date_str, "%Y-%m-%d")

        next_trading_days = []
        curr_date = last_date
        while len(next_trading_days) < 5:
            curr_date += timedelta(days=1)
            if curr_date.weekday() < 5:
                next_trading_days.append(curr_date)

        normalised = []
        for idx, item in enumerate(predicted_rows[:5]):
            vals = item.get("values", [])
            if len(vals) < 5:
                continue
            target_date = next_trading_days[idx]
            raw_vol_m = float(vals[4])
            normalised.append({
                "date": target_date.strftime("%Y-%m-%d"),
                "dateShort": f"🔮 {target_date.strftime('%m/%d')}",
                "open": float(vals[0]),
                "high": float(vals[1]),
                "low": float(vals[2]),
                "close": float(vals[3]),
                "volume": int(raw_vol_m * 1e6),
                "volumeM": f"{raw_vol_m:.1f}M",
                "is_predicted": True,
            })
        return normalised, recommendation
    except Exception as e:
        print(f"❌ OpenRouter failed for {ticker_symbol}: {e}", flush=True)
        return None, "持有"


def main():
    start_ts = time.time()
    print(f"🚀 Pipeline started at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    existing_stocks = load_existing_database()

    us_tickers = build_ticker_list()
    stocks_data = fetch_us_prices(us_tickers)
    indices = fetch_global_indices()

    if not stocks_data:
        print("❌ Scraper failed to fetch US pricing rows.", flush=True)
        sys.exit(1)

    final_predictions_db = {}
    for stock in stocks_data:
        code = stock["code"]
        name = stock["name"]
        history = stock["prices"]

        for row in history:
            row["is_predicted"] = False

        ai_rows, recommendation = call_openrouter_vector_engine(history, code)

        past_predicted_saved = []
        if code in existing_stocks:
            old_combined = existing_stocks[code].get("combined_data", [])
            actual_date_set = set(r["date"] for r in history)
            first_actual_date = history[0]["date"] if history else None
            last_actual_date = history[-1]["date"] if history else None
            for old_row in old_combined:
                if old_row.get("is_predicted", False):
                    if first_actual_date and old_row["date"] < first_actual_date:
                        continue
                    if old_row["date"] in actual_date_set:
                        continue
                    if last_actual_date and old_row["date"] <= last_actual_date:
                        continue
                    past_predicted_saved.append(old_row)

        combined = history + past_predicted_saved + (ai_rows if ai_rows else [])

        actual_dates = set(r["date"] for r in combined if not r.get("is_predicted", False))

        unique_combined = []
        seen_keys = set()
        for row in combined:
            if row.get("is_predicted", False) and row["date"] in actual_dates:
                continue
            key = f"{row['date']}_{row.get('is_predicted', False)}"
            if key not in seen_keys:
                seen_keys.add(key)
                unique_combined.append(row)

        unique_combined.sort(key=lambda x: (x["date"], x.get("is_predicted", False)))

        final_predictions_db[code] = {
            "name": name,
            "symbol": stock["symbol"],
            "combined_data": unique_combined,
            "has_ai": ai_rows is not None,
            "recommendation": recommendation,
        }
        time.sleep(0.2)

    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"stocks": final_predictions_db, "indices": indices}

    raw_json = json.dumps(payload, ensure_ascii=False, indent=2)
    if "NaN" in raw_json or "Infinity" in raw_json:
        print("❌ CRITICAL: NaN/Infinity detected in JSON output! Attempting to clean...", flush=True)
        raw_json = raw_json.replace(": NaN", ": null").replace(": Infinity", ": null")

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(raw_json)
    print(f"✅ Telemetry database merged cleanly with past projections → {OUTPUT_FILE}", flush=True)

    HISTORY_DIR = Path("public/data/history")
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)

    date_str = datetime.now().strftime("%Y-%m-%d")
    time_str = datetime.now().strftime("%H")
    history_file = HISTORY_DIR / f"{date_str}.json"

    history_data = {
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "generatedDate": date_str,
        "generatedTime": f"{time_str}:00",
        "stockCount": len(final_predictions_db),
        "stocks": [
            {
                "code": code,
                "symbol": details["symbol"],
                "name": details["name"],
                "prices": [
                    row for row in details.get("combined_data", []) if not row.get("is_predicted", False)
                ],
            }
            for code, details in final_predictions_db.items()
        ],
    }

    with open(history_file, "w", encoding="utf-8") as f:
        hist_json = json.dumps(history_data, ensure_ascii=False, indent=2)
        if "NaN" in hist_json or "Infinity" in hist_json:
            print("⚠️ NaN in history JSON, cleaning...", flush=True)
            hist_json = hist_json.replace(": NaN", ": null").replace(": Infinity", ": null")
        f.write(hist_json)
    print(f"   ✅ History snapshot: {history_file}", flush=True)

    manifest_file = HISTORY_DIR / "manifest.json"
    existing_manifest = []
    if manifest_file.exists():
        with open(manifest_file, "r", encoding="utf-8") as f:
            try:
                raw_data = json.load(f)
                if raw_data and isinstance(raw_data[0], str):
                    existing_manifest = [
                        {
                            "date": d,
                            "time": "00:00",
                            "file": f"{d}.json",
                            "display": d,
                        }
                        for d in raw_data
                    ]
                else:
                    existing_manifest = raw_data
            except Exception:
                existing_manifest = []

    if history_file.exists():
        new_entry = {
            "date": date_str,
            "time": f"{time_str}:00",
            "file": f"{date_str}.json",
            "display": date_str,
        }
        existing_manifest = [e for e in existing_manifest if not (e["date"] == date_str)]
        existing_manifest.append(new_entry)
        existing_manifest.sort(key=lambda x: x["date"], reverse=True)
    else:
        print("   ⚠️ History file not found, skipping manifest update", flush=True)
        existing_manifest = [e for e in existing_manifest if (HISTORY_DIR / e["file"]).exists()]

    with open(manifest_file, "w", encoding="utf-8") as f:
        json.dump(existing_manifest, f, ensure_ascii=False)
    print(f"   ✅ Manifest updated (total runtime: {time.time() - start_ts:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
