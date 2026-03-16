#!/usr/bin/env python3
"""
Standalone Weekly Stock & Sales Report from MoySklad.

Generates a CSV with weekly stock levels and sales quantities per product.
Uses "backwards reconstruction" algorithm:
  1. Fetch current stock from report/stock/all
  2. Iterate weeks backwards from today to start date
  3. For each week: start_stock = end_stock - income + outcome
  4. Sales from report/profit/byproduct

Output CSV columns: week, article, product_name, stock_start, sales, code

Usage:
    python weekly_report.py --brand "Lang Yarns" --months 24
    python weekly_report.py --brand "Rellana" --start-date 2025-01-01
    python weekly_report.py --brands "Lang Yarns,Rellana,Schoppel" --months 12
    python weekly_report.py --all --months 6

Requires: MOYSKLAD_TOKEN in .env file or environment variable.
"""

import argparse
import collections
import concurrent.futures
import csv
import os
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

try:
    import requests
    from dotenv import load_dotenv
except ImportError:
    print("Missing dependencies. Install with:")
    print("  pip install requests python-dotenv")
    sys.exit(1)


# ---------------------------------------------------------------------------
# MoySklad API Client (self-contained, no external packages needed)
# ---------------------------------------------------------------------------

class MoySkladClient:
    """Minimal MoySklad JSON API v1.2 client with rate limiting."""

    def __init__(self, token: str, base_url: str = "https://api.moysklad.ru/api/remap/1.2"):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": "WeeklyReport/1.0",
        })
        self.timeout = 30

        # Rate limiting: MoySklad allows 45 req / 3s.
        # We target 5 req/s for safety.
        self._rate_lock = threading.Lock()
        self._request_history: collections.deque = collections.deque()
        self._max_reqs = 5
        self._period = 1.1  # seconds

    def _apply_rate_limit(self):
        with self._rate_lock:
            now = time.time()
            while self._request_history and self._request_history[0] < now - self._period:
                self._request_history.popleft()
            if len(self._request_history) >= self._max_reqs:
                wait = self._request_history[0] + self._period - now
                if wait > 0:
                    time.sleep(wait)
                now = time.time()
                while self._request_history and self._request_history[0] < now - self._period:
                    self._request_history.popleft()
            self._request_history.append(time.time())

    def get(self, endpoint: str, params: dict | None = None) -> dict:
        self._apply_rate_limit()
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        resp = self.session.get(url, params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()


# ---------------------------------------------------------------------------
# Brand / Product Discovery via MoySklad folder structure
# ---------------------------------------------------------------------------

def find_folder_by_name(ms: MoySkladClient, folder_name: str) -> list[dict]:
    """Find productFolder(s) whose name contains folder_name (case-insensitive)."""
    params = {"filter": f"name~={folder_name}", "limit": 100}
    data = ms.get("entity/productfolder", params=params)
    return data.get("rows", [])


def get_products_in_folder(ms: MoySkladClient, folder_id: str) -> list[dict]:
    """Get all products belonging to a folder (recursively via pathName)."""
    products = []
    offset = 0
    folder_url = f"https://api.moysklad.ru/api/remap/1.2/entity/productfolder/{folder_id}"

    while True:
        params = {
            "filter": f"productFolder={folder_url}",
            "limit": 1000,
            "offset": offset,
        }
        data = ms.get("entity/product", params=params)
        rows = data.get("rows", [])
        products.extend(rows)
        if len(rows) < 1000:
            break
        offset += 1000

    return products


def get_all_subfolders(ms: MoySkladClient, parent_folder_id: str) -> list[str]:
    """Recursively get all subfolder IDs under a parent folder."""
    parent_href = f"https://api.moysklad.ru/api/remap/1.2/entity/productfolder/{parent_folder_id}"
    subfolder_ids = []
    offset = 0

    while True:
        params = {
            "filter": f"productFolder={parent_href}",
            "limit": 100,
            "offset": offset,
        }
        data = ms.get("entity/productfolder", params=params)
        rows = data.get("rows", [])
        if not rows:
            break
        for row in rows:
            fid = row["id"]
            subfolder_ids.append(fid)
            # Recurse into subfolders
            subfolder_ids.extend(get_all_subfolders(ms, fid))
        if len(rows) < 100:
            break
        offset += 100

    return subfolder_ids


def discover_brand_products(ms: MoySkladClient, brand_name: str) -> list[dict]:
    """
    Find all products for a brand by searching MoySklad folder structure.
    Searches for folders matching brand_name, then collects products
    from matched folder and all its subfolders.
    """
    print(f"  Searching folders for '{brand_name}'...")
    folders = find_folder_by_name(ms, brand_name)

    if not folders:
        print(f"  No folders found matching '{brand_name}'")
        return []

    # Find exact or best match
    exact = [f for f in folders if f["name"].lower() == brand_name.lower()]
    target_folders = exact if exact else folders

    all_products = []
    seen_ids = set()

    for folder in target_folders:
        folder_id = folder["id"]
        folder_name = folder["name"]
        print(f"  Found folder: '{folder_name}' (id: {folder_id[:8]}...)")

        # Get products in this folder
        products = get_products_in_folder(ms, folder_id)

        # Get products in all subfolders
        subfolder_ids = get_all_subfolders(ms, folder_id)
        if subfolder_ids:
            print(f"    + {len(subfolder_ids)} subfolders")
        for sf_id in subfolder_ids:
            products.extend(get_products_in_folder(ms, sf_id))

        for p in products:
            if p["id"] not in seen_ids:
                seen_ids.add(p["id"])
                all_products.append(p)

    print(f"  Total products found: {len(all_products)}")
    return all_products


# ---------------------------------------------------------------------------
# Stock & Turnover & Profit fetchers
# ---------------------------------------------------------------------------

def fetch_current_stock(ms: MoySkladClient, target_ids: set[str] | None = None) -> tuple[dict, dict]:
    """
    Fetch current stock for products.
    Returns (stock_map {pid: qty}, product_info {pid: {name, article, code}}).
    """
    print("  Fetching current stock...")
    stock_map = defaultdict(float)
    product_info = {}

    offset = 0
    while True:
        params = {"limit": 1000, "offset": offset, "quantityMode": "all"}
        try:
            data = ms.get("report/stock/all", params=params)
        except Exception as e:
            print(f"  Error fetching stock: {e}")
            break

        rows = data.get("rows", [])
        if not rows:
            break

        for row in rows:
            meta = row.get("meta", {})
            href = meta.get("href", "")
            pid = href.split("/")[-1].split("?")[0]

            if target_ids and pid not in target_ids:
                continue

            stock_map[pid] = row.get("stock", 0.0)

            if pid not in product_info:
                product_info[pid] = {
                    "name": row.get("name", ""),
                    "article": row.get("article", ""),
                    "code": row.get("code", ""),
                }

        if len(rows) < 1000:
            break
        offset += 1000

    print(f"  Stock loaded: {len(stock_map)} items")
    return stock_map, product_info


def fetch_turnover(ms: MoySkladClient, start: datetime, end: datetime) -> dict:
    """Fetch turnover data for a week. Returns {pid: {income, outcome}}."""
    params = {
        "momentFrom": start.strftime("%Y-%m-%d 00:00:00"),
        "momentTo": end.strftime("%Y-%m-%d 23:59:59"),
        "limit": 1000,
    }

    turnover = defaultdict(lambda: {"income": 0.0, "outcome": 0.0})
    offset = 0

    while True:
        params["offset"] = offset
        try:
            data = ms.get("report/turnover/all", params=params)
        except Exception as e:
            print(f"  Error fetching turnover: {e}")
            time.sleep(2)
            break

        rows = data.get("rows", [])
        if not rows:
            break

        for row in rows:
            assortment = row.get("assortment", {})
            meta = assortment.get("meta", {})
            pid = meta.get("href", "").split("/")[-1].split("?")[0]
            if not pid:
                continue

            inc = row.get("income", 0.0)
            if isinstance(inc, dict):
                inc = inc.get("quantity", 0.0)

            out = row.get("outcome", 0.0)
            if isinstance(out, dict):
                out = out.get("quantity", 0.0)

            turnover[pid]["income"] += inc
            turnover[pid]["outcome"] += out

        if len(rows) < 1000:
            break
        offset += 1000

    return turnover


def fetch_profit(ms: MoySkladClient, start: datetime, end: datetime) -> dict:
    """Fetch sales quantities for a week. Returns {pid: sell_quantity}."""
    params = {
        "momentFrom": start.strftime("%Y-%m-%d 00:00:00"),
        "momentTo": end.strftime("%Y-%m-%d 23:59:59"),
        "limit": 1000,
    }

    sales = defaultdict(float)
    offset = 0

    while True:
        params["offset"] = offset
        try:
            data = ms.get("report/profit/byproduct", params=params)
        except Exception as e:
            error_str = str(e)
            if "1061" in error_str or "forbidden" in error_str.lower():
                print("\n  API ACCESS DISABLED (Error 1061).")
                print("  Enable 'API Access' for this user in MoySklad settings.")
                sys.exit(1)
            print(f"  Error fetching profit: {e}")
            time.sleep(2)
            break

        rows = data.get("rows", [])
        if not rows:
            break

        for row in rows:
            assortment = row.get("assortment", {})
            meta = assortment.get("meta", {})
            pid = meta.get("href", "").split("/")[-1].split("?")[0]
            if not pid:
                continue
            sales[pid] += row.get("sellQuantity", 0.0)

        if len(rows) < 1000:
            break
        offset += 1000

    return sales


# ---------------------------------------------------------------------------
# Backwards Reconstruction Engine
# ---------------------------------------------------------------------------

class StockReconstructor:
    """Reconstruct historical stock levels by walking backwards from known current stock."""

    def __init__(self, current_stock: dict):
        self.stock_map = dict(current_stock)

    def process_week_backwards(self, turnover_data: dict, profit_data: dict) -> dict:
        """
        Process one week backwards. Updates internal state.
        Returns {pid: {stock_start, sales}} for this week.
        """
        all_pids = set(self.stock_map) | set(turnover_data) | set(profit_data)
        results = {}

        for pid in all_pids:
            end_stock = self.stock_map.get(pid, 0.0)

            t = turnover_data.get(pid, {"income": 0.0, "outcome": 0.0})
            income = t["income"]
            outcome = t["outcome"]

            # Reconstruct: start = end - income + outcome
            start_stock = end_stock - income + outcome
            sales = profit_data.get(pid, 0.0)

            results[pid] = {"stock_start": start_stock, "sales": sales}

            # For next iteration (previous week), this week's start = previous week's end
            self.stock_map[pid] = start_stock

        return results


# ---------------------------------------------------------------------------
# Week generation
# ---------------------------------------------------------------------------

def get_iso_week(dt: datetime) -> str:
    return dt.strftime("%G-W%V")


def generate_weeks_backwards(start_limit: datetime, end_anchor: datetime | None = None) -> list:
    """
    Generate weeks BACKWARDS from end_anchor (default: now) until start_limit.
    Returns list of (week_str, monday, sunday) tuples, newest first.
    """
    if end_anchor is None:
        end_anchor = datetime.now()

    weeks = []
    current_monday = end_anchor - timedelta(days=end_anchor.weekday())
    start_monday = start_limit - timedelta(days=start_limit.weekday())

    current = current_monday
    while current >= start_monday:
        week_str = get_iso_week(current)
        sunday = current + timedelta(days=6)
        weeks.append((week_str, current, sunday))
        current -= timedelta(days=7)

    return weeks


# ---------------------------------------------------------------------------
# Main report generation
# ---------------------------------------------------------------------------

def generate_report(
    ms: MoySkladClient,
    brand_products: list[dict] | None,
    start_date: datetime,
    end_date: datetime,
    output_path: Path,
    max_workers: int = 5,
) -> None:
    """Generate the weekly stock & sales report."""

    # 1. Build target product IDs and info
    target_ids = None
    product_info_init = {}

    if brand_products:
        target_ids = set()
        for p in brand_products:
            pid = p["id"]
            target_ids.add(pid)
            product_info_init[pid] = {
                "name": p.get("name", ""),
                "article": p.get("article", ""),
                "code": p.get("code", ""),
            }

    # 2. Fetch current stock
    stock_map, product_info_from_stock = fetch_current_stock(ms, target_ids)

    # Merge product info: prefer init (from folder), fill gaps from stock report
    product_info = {}
    all_pids = set(product_info_init) | set(product_info_from_stock)
    for pid in all_pids:
        if target_ids and pid not in target_ids:
            continue
        info = product_info_init.get(pid, product_info_from_stock.get(pid, {}))
        product_info[pid] = info

    # Ensure all known products have stock entry (0 if not in report)
    if target_ids:
        for pid in target_ids:
            if pid not in stock_map:
                stock_map[pid] = 0.0

    # 3. Generate weeks
    now = datetime.now()
    weeks = generate_weeks_backwards(start_date, now)
    print(f"\n  Weeks to process: {len(weeks)}")
    print(f"  Period: {start_date.date()} -> {end_date.date()}")

    # 4. Parallel-fetch API data for all weeks, then reconstruct sequentially
    print(f"  Fetching turnover + profit data ({max_workers} threads)...\n")

    def fetch_week_data(start, end):
        t = fetch_turnover(ms, start, end)
        p = fetch_profit(ms, start, end)
        return t, p

    # Submit all fetches in parallel
    week_data = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {}
        for week_str, monday, sunday in weeks:
            fut = executor.submit(fetch_week_data, monday, sunday)
            futures[fut] = week_str

        done = 0
        total = len(futures)
        for future in concurrent.futures.as_completed(futures):
            week_str = futures[future]
            try:
                t_data, p_data = future.result()
                week_data[week_str] = (t_data, p_data)
            except Exception as e:
                print(f"  Error for {week_str}: {e}")
                week_data[week_str] = ({}, {})
            done += 1
            if done % 10 == 0 or done == total:
                print(f"  Fetched {done}/{total} weeks...", flush=True)

    # 5. Reconstruct backwards (must be sequential)
    print("\n  Reconstructing stock history...")
    reconstructor = StockReconstructor(stock_map)
    all_results = []

    for week_str, monday, sunday in weeks:
        t_data, p_data = week_data.get(week_str, ({}, {}))
        week_results = reconstructor.process_week_backwards(t_data, p_data)

        for pid, data in week_results.items():
            info = product_info.get(pid)
            if not info:
                continue

            all_results.append({
                "week": week_str,
                "article": info.get("article", ""),
                "product_name": info.get("name", "Unknown"),
                "stock_start": data["stock_start"],
                "sales": data["sales"],
                "code": info.get("code", ""),
            })

    # 6. Sort chronologically and save
    all_results.sort(key=lambda x: (x["week"], x["product_name"]))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["week", "article", "product_name", "stock_start", "sales", "code"]

    with open(output_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(all_results)

    # Stats
    unique_products = len(set(r["article"] for r in all_results if r["article"]))
    weeks_covered = sorted(set(r["week"] for r in all_results))
    rows_with_sales = sum(1 for r in all_results if r["sales"] > 0)

    print(f"\n  Saved: {output_path}")
    print(f"  Total rows: {len(all_results)}")
    print(f"  Unique products: {unique_products}")
    print(f"  Weeks: {len(weeks_covered)}")
    if weeks_covered:
        print(f"  Range: {weeks_covered[0]} -> {weeks_covered[-1]}")
    print(f"  Rows with sales > 0: {rows_with_sales}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Weekly Stock & Sales Report from MoySklad",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Single brand, last 24 months (default)
  python weekly_report.py --brand "Lang Yarns"

  # Multiple brands
  python weekly_report.py --brands "Lang Yarns,Rellana,Schoppel"

  # Custom date range
  python weekly_report.py --brand "Lang Yarns" --start-date 2025-01-01 --end-date 2025-12-31

  # Last 6 months
  python weekly_report.py --brand "Lang Yarns" --months 6

  # All products (no brand filter) - WARNING: slow for large catalogs
  python weekly_report.py --all --months 3

  # Custom output path
  python weekly_report.py --brand "Lang Yarns" -o ~/Downloads/lang_yarns_report.csv
        """,
    )

    # Scope
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--brand", "-b", help="Single brand name (matches folder in MoySklad)")
    scope.add_argument("--brands", help="Comma-separated brand names (e.g. 'Lang Yarns,Rellana')")
    scope.add_argument("--all", action="store_true", help="All products (no brand filter)")

    # Date range
    parser.add_argument("--months", "-m", type=int, default=24, help="Months to look back (default: 24)")
    parser.add_argument("--start-date", help="Start date YYYY-MM-DD (overrides --months)")
    parser.add_argument("--end-date", help="End date YYYY-MM-DD (default: today)")

    # Output
    parser.add_argument("--output", "-o", help="Output CSV path (default: ./output/<brand>_YYYY-MM-DD.csv)")
    parser.add_argument("--output-dir", help="Output directory (default: ./output)")

    # Performance
    parser.add_argument("--workers", "-w", type=int, default=5, help="Parallel API workers (default: 5)")

    # Auth
    parser.add_argument("--token", help="MoySklad API token (overrides MOYSKLAD_TOKEN env var)")

    args = parser.parse_args()

    # --- Load token ---
    load_dotenv()
    token = args.token or os.getenv("MOYSKLAD_TOKEN")
    if not token:
        print("Error: MOYSKLAD_TOKEN not found.")
        print("Set it via --token flag, .env file, or environment variable.")
        print("See README.md for details.")
        sys.exit(1)

    ms = MoySkladClient(token=token)

    # --- Resolve dates ---
    now = datetime.now()
    end_date = datetime.strptime(args.end_date, "%Y-%m-%d") if args.end_date else now
    if args.start_date:
        start_date = datetime.strptime(args.start_date, "%Y-%m-%d")
    else:
        start_date = end_date - timedelta(days=args.months * 30)

    # --- Resolve scope ---
    if args.all:
        brand_list = [None]  # None = no brand filter
    elif args.brands:
        brand_list = [b.strip() for b in args.brands.split(",") if b.strip()]
    else:
        brand_list = [args.brand]

    # --- Output directory ---
    output_dir = Path(args.output_dir) if args.output_dir else Path(__file__).parent / "output"
    output_dir.mkdir(parents=True, exist_ok=True)

    # --- Run for each brand ---
    for brand_name in brand_list:
        print("=" * 60)
        if brand_name:
            print(f"  Brand: {brand_name}")
        else:
            print("  Scope: ALL products")
        print(f"  Period: {start_date.date()} -> {end_date.date()}")
        print(f"  Workers: {args.workers}")
        print("=" * 60)

        # Discover products
        brand_products = None
        if brand_name:
            brand_products = discover_brand_products(ms, brand_name)
            if not brand_products:
                print(f"  Skipping '{brand_name}' - no products found.\n")
                continue

        # Resolve output path
        if args.output and len(brand_list) == 1:
            out_path = Path(args.output)
        else:
            safe_name = (brand_name or "all").replace(" ", "_")
            filename = f"weekly_report_{safe_name}_{now.strftime('%Y-%m-%d')}.csv"
            out_path = output_dir / filename

        t0 = time.time()
        generate_report(ms, brand_products, start_date, end_date, out_path, args.workers)
        elapsed = time.time() - t0

        print(f"\n  Completed in {elapsed:.1f}s")
        print("=" * 60)
        print()

    print("Done!")


if __name__ == "__main__":
    main()
