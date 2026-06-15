"""
Tender Arbitrage Scanner
Finds profitable goods tenders on zakupki.gov.ru (EIS) by comparing
tender unit prices against Yandex Market / Wildberries prices.
"""

import json
import os
import re
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional, List, Dict, Any
from urllib.parse import quote, quote_plus

import pytz
import schedule

import requests
import warnings
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn

warnings.filterwarnings("ignore")
load_dotenv()

MIN_PROFIT_PCT = float(os.getenv("MIN_PROFIT_PERCENT", 20))
MAX_TENDER_PRICE = float(os.getenv("MAX_TENDER_PRICE", 100_000))
SCAN_LIMIT = int(os.getenv("TENDER_SCAN_LIMIT", 30))
RESULTS_FILE = "results.json"

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

console = Console()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

ZAK_GOV = "https://zakupki.gov.ru"


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class TenderItem:
    name: str
    quantity: float
    unit: str
    unit_price: float


@dataclass
class MarketPrice:
    source: str
    price: float
    url: str


@dataclass
class ArbitrageResult:
    tender_id: str
    tender_name: str
    tender_url: str
    tender_total: float
    items: List[Dict[str, Any]] = field(default_factory=list)
    profit_pct: Optional[float] = None


# ---------------------------------------------------------------------------
# zakupki.gov.ru — search & parse
# ---------------------------------------------------------------------------

def _parse_price(text: str) -> float:
    """'41 900,00 ₽' → 41900.0"""
    clean = re.sub(r"[^\d,]", "", text).replace(",", ".")
    try:
        return float(clean)
    except ValueError:
        return 0.0


def search_gov_tenders(page: int = 1) -> List[Dict[str, Any]]:
    """
    Search federal EIS for goods supply tenders ≤ MAX_TENDER_PRICE RUB.
    Returns list of dicts with keys: id, name, url, total_price.
    """
    params = {
        "searchString": "поставка",    # "supply" — targets goods delivery
        "morphology": "on",
        "pageNumber": str(page),
        "sortDirection": "false",
        "recordsPerPage": "20",
        "currencyIdGeneral": "-1",
        "priceFromGeneral": "100",
        "priceToGeneral": str(int(MAX_TENDER_PRICE)),
        "fz44": "on",
        "fz223": "on",
        "customerPlace": "77000000000",  # Moscow city (KLADR code)
    }
    try:
        r = requests.get(
            f"{ZAK_GOV}/epz/order/extendedsearch/results.html",
            params=params,
            headers=HEADERS,
            timeout=20,
        )
        r.raise_for_status()
    except Exception as exc:
        console.print(f"[yellow]Warning: tender search page {page} failed: {exc}[/yellow]")
        return []

    soup = BeautifulSoup(r.content, "lxml")
    blocks = soup.find_all("div", class_="search-registry-entry-block")

    tenders = []
    for block in blocks:
        # Skip non-goods: services / works usually have "оказание" or "выполнение" in name
        obj_el = block.find(class_="registry-entry__body-value")
        obj_name = obj_el.get_text(separator=" ", strip=True) if obj_el else ""

        # Light goods filter: must mention supply/delivery keywords
        lower_name = obj_name.lower()
        if not any(k in lower_name for k in ["поставк", "приобрет", "закупк"]):
            continue
        # Exclude clear non-goods
        if any(k in lower_name for k in ["оказани", "выполнени", "ремонт", "обслужи", "монтаж", "услуг"]):
            continue

        # Get detail URL from the № XXXXXXX link
        detail_link = block.find("a", href=re.compile(r"notice/.+/view/"))
        if not detail_link:
            continue
        detail_href = detail_link.get("href", "")
        detail_url = detail_href if detail_href.startswith("http") else f"{ZAK_GOV}{detail_href}"
        reg_number = detail_link.get_text(strip=True).replace("№", "").strip()

        # Extract price
        price_el = block.find(class_="price-block__value")
        total_price = _parse_price(price_el.get_text()) if price_el else 0.0
        if total_price <= 0:
            continue

        tenders.append({
            "id": reg_number,
            "name": obj_name,
            "url": detail_url,
            "total_price": total_price,
        })

    return tenders


def fetch_tender_items(tender_url: str) -> List[TenderItem]:
    """
    Fetch and parse the tender detail page to get individual positions:
    product name, quantity, unit, unit price.
    """
    try:
        r = requests.get(tender_url, headers=HEADERS, timeout=25)
        r.raise_for_status()
    except Exception as exc:
        console.print(f"[yellow]  Warning: detail page failed: {exc}[/yellow]")
        return []

    soup = BeautifulSoup(r.content, "lxml")
    items = []

    # Find the table with "Цена за ед." in headers
    for table in soup.find_all("table"):
        ths = [th.get_text(strip=True) for th in table.find_all("th")]
        header_str = " ".join(ths)
        if "Цена за ед" not in header_str:
            continue

        # Build column index from header th elements.
        # Data rows have 1 extra leading td (expand chevron) not reflected in headers,
        # so we add an offset of 1 when indexing into data cells.
        CELL_OFFSET = 1
        col_map: Dict[str, int] = {}
        for i, h in enumerate(ths):
            if re.search(r"Наименование", h):
                col_map["name"] = i + CELL_OFFSET
            elif re.search(r"Кол|ичество", h):
                col_map["qty"] = i + CELL_OFFSET
            elif re.search(r"Ед\.?\s*изм", h):
                col_map["unit"] = i + CELL_OFFSET
            elif re.search(r"Цена за ед", h):
                col_map["price"] = i + CELL_OFFSET

        if "name" not in col_map or "price" not in col_map:
            continue

        # Walk through top-level rows of the OUTER table only.
        # table.find_all('tr') would include nested table rows, so we go via tbody.
        tbody = table.find("tbody") or table
        outer_rows = tbody.find_all("tr", recursive=False)

        for row in outer_rows:
            # Skip hidden detail-expansion rows
            style = row.get("style", "")
            if "none" in style:
                continue

            # Get ONLY direct-child tds to avoid nested table contamination
            cells_el = row.find_all("td", recursive=False)
            if len(cells_el) < col_map["price"] + 1:
                continue

            try:
                # Product name – skip OKPD code lines like "27.40.21.120"
                name_cell = cells_el[col_map["name"]]
                name_raw = name_cell.get_text(separator="\n", strip=True)
                name_lines = [ln.strip() for ln in name_raw.split("\n") if ln.strip()]
                name = next(
                    (ln for ln in name_lines if not re.match(r"^[\d.]+$", ln)),
                    name_lines[0] if name_lines else "",
                )
                # Strip technical specs dump that starts with "Тип", "Цвет", etc.
                name = re.split(r"\b(?:Тип |Цвет |Мат |Гар |Знак |Функц )", name)[0].strip()
                name = name[:120]

                qty_raw = (
                    cells_el[col_map["qty"]].get_text(strip=True)
                    if "qty" in col_map and col_map["qty"] < len(cells_el)
                    else "1"
                )
                qty = float(re.sub(r"[^\d,]", "", qty_raw).replace(",", ".") or "1")

                unit = (
                    cells_el[col_map["unit"]].get_text(strip=True)
                    if "unit" in col_map and col_map["unit"] < len(cells_el)
                    else "шт"
                ) or "шт"

                price_raw = cells_el[col_map["price"]].get_text(strip=True)
                unit_price = float(re.sub(r"[^\d,]", "", price_raw).replace(",", ".").replace("\xa0", ""))

                if name and unit_price > 0:
                    items.append(TenderItem(name, qty, unit, unit_price))
            except (IndexError, ValueError):
                continue
        break  # Only process first matching table

    return items


# ---------------------------------------------------------------------------
# Yandex Market price scraping
# ---------------------------------------------------------------------------

def search_yandex_market(query: str) -> Optional[MarketPrice]:
    """Get the cheapest matching product price from Yandex Market."""
    params = {"text": query, "how": "aprice"}
    try:
        r = requests.get(
            "https://market.yandex.ru/search",
            params=params,
            headers=HEADERS,
            timeout=15,
        )
        r.raise_for_status()
    except Exception:
        return None

    soup = BeautifulSoup(r.content, "lxml")

    # data-auto="snippet-price-current" elements hold per-item prices
    price_els = soup.find_all(attrs={"data-auto": "snippet-price-current"})
    prices = []
    for el in price_els:
        txt = re.sub(r"[^\d]", "", el.get_text())
        if txt:
            prices.append(int(txt))

    if not prices:
        return None

    min_price = min(prices)
    search_url = f"https://market.yandex.ru/search?text={quote(query)}&how=aprice"
    return MarketPrice("Yandex Market", float(min_price), search_url)


# ---------------------------------------------------------------------------
# Wildberries price search (with graceful retry)
# ---------------------------------------------------------------------------

def search_wildberries(query: str, retries: int = 2) -> Optional[MarketPrice]:
    """Get cheapest price from Wildberries catalog search API."""
    params = {
        "query": query,
        "resultset": "catalog",
        "sort": "priceup",
        "curr": "rub",
        "dest": -1257786,
        "spp": 30,
    }
    headers_wb = {
        **HEADERS,
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://www.wildberries.ru",
        "Referer": "https://www.wildberries.ru/",
    }
    for attempt in range(retries):
        if attempt > 0:
            time.sleep(5)
        try:
            r = requests.get(
                "https://search.wb.ru/exactmatch/ru/common/v5/search",
                params=params,
                headers=headers_wb,
                timeout=12,
            )
            if r.status_code == 429:
                continue
            r.raise_for_status()
            products = r.json().get("data", {}).get("products", [])
            if products:
                p = products[0]
                raw = p.get("salePriceU") or p.get("priceU") or 0
                price = raw / 100.0
                if price > 0:
                    pid = p.get("id")
                    url = f"https://www.wildberries.ru/catalog/{pid}/detail.aspx"
                    return MarketPrice("Wildberries", price, url)
        except Exception:
            pass
    return None


def best_market_price(item_name: str) -> Optional[MarketPrice]:
    """Return the cheapest price across Yandex Market and Wildberries."""
    candidates = []

    ym = search_yandex_market(item_name)
    time.sleep(1)
    if ym:
        candidates.append(ym)

    wb = search_wildberries(item_name)
    time.sleep(1)
    if wb:
        candidates.append(wb)

    return min(candidates, key=lambda m: m.price) if candidates else None


# ---------------------------------------------------------------------------
# Keyword extraction from tender name
# ---------------------------------------------------------------------------

_STRIP_WORDS = re.compile(
    r"(?i)(поставк[аеу]?|закупк[аеу]?|приобретени[ея]|товар[аов]*"
    r"|нужд[ыа]|цел[яхи]|для|в\s|обеспечен\w+|государственн\w+"
    r"|муниципальн\w+|бюджетн\w+|федеральн\w+)\s*"
)
_ORG_TYPES = re.compile(r"(?i)\b(гбуз|мку|мбу|мбоу|мбдоу|гбу|гку|гоу|оао|зао|ооо|ао|дгп|ип|кгоу)\b.*")


def extract_product_keyword(tender_name: str) -> str:
    """Extract a clean product search keyword from a tender name."""
    name = tender_name
    name = _ORG_TYPES.sub("", name)
    name = _STRIP_WORDS.sub(" ", name)
    name = re.sub(r'\s*"[^"]{5,}"', "", name)   # Remove quoted institution names
    name = re.sub(r"\s{2,}", " ", name).strip(' "\'')
    # Take first 5 meaningful words
    words = [w for w in name.split() if len(w) > 2][:5]
    return " ".join(words)


# ---------------------------------------------------------------------------
# Analyse a single tender
# ---------------------------------------------------------------------------

def analyze_tender(tender: Dict[str, Any]) -> Optional[ArbitrageResult]:
    """Compare tender position prices against market prices."""
    tid = tender["id"]
    name = tender["name"]
    total = tender["total_price"]
    url = tender["url"]

    # Try to fetch real line items; fall back to tender name as 1 item
    items = fetch_tender_items(url)
    time.sleep(1)

    if not items:
        keyword = extract_product_keyword(name)
        items = [TenderItem(keyword or name[:80], 1.0, "шт", total)]

    result_items = []
    tender_cost = 0.0
    market_cost = 0.0

    for item in items:
        keyword = extract_product_keyword(item.name)
        if not keyword:
            keyword = item.name[:60]

        market = best_market_price(keyword)

        item_dict: Dict[str, Any] = {
            "name": item.name,
            "quantity": item.quantity,
            "unit": item.unit,
            "unit_price_tender": item.unit_price,
            "total_tender": item.unit_price * item.quantity,
            "market_price": market.price if market else None,
            "market_source": market.source if market else None,
            "market_url": market.url if market else None,
            "profit_pct": None,
        }

        if market:
            item_dict["profit_pct"] = round(
                (item.unit_price - market.price) / market.price * 100, 1
            )
            market_cost += market.price * item.quantity

        tender_cost += item.unit_price * item.quantity
        result_items.append(item_dict)

    if market_cost <= 0:
        return None

    overall_profit = round((tender_cost - market_cost) / market_cost * 100, 1)

    return ArbitrageResult(
        tender_id=tid,
        tender_name=name,
        tender_url=url,
        tender_total=total,
        items=result_items,
        profit_pct=overall_profit,
    )


# ---------------------------------------------------------------------------
# Telegram notifications
# ---------------------------------------------------------------------------

def _build_tg_message(result: ArbitrageResult) -> str:
    """Format an HTML Telegram message for one profitable tender."""
    best_item = max(
        (i for i in result.items if i.get("profit_pct") is not None),
        key=lambda i: i["profit_pct"] or 0,
        default=None,
    )

    lines = [
        "🎯 <b>Profitable tender found!</b>",
        "",
        f"📋 <b>{result.tender_name[:120]}</b>",
        f"💰 <b>Overall profit: {result.profit_pct:.1f}%</b>",
    ]

    if best_item:
        tender_u = best_item.get("unit_price_tender", 0)
        market_u = best_item.get("market_price") or 0
        keyword = quote_plus(extract_product_keyword(best_item["name"]) or best_item["name"][:60])
        ym_url = f"https://market.yandex.ru/search?text={keyword}&how=aprice"
        wb_url = f"https://www.wildberries.ru/catalog/0/search.aspx?search={keyword}&sort=priceup"

        lines += [
            "",
            f"📦 <b>Top item:</b> {best_item['name'][:80]}",
            f"   Tender price: <b>{tender_u:,.0f} ₽</b> / {best_item.get('unit', 'шт')}",
            f"   Market price: <b>{market_u:,.0f} ₽</b> ({best_item.get('market_source', '—')})",
            "",
            f"🛒 <a href=\"{ym_url}\">Search on Yandex Market →</a>",
            f"🛍 <a href=\"{wb_url}\">Search on Wildberries →</a>",
        ]

    lines += [
        "",
        f"🔗 <a href=\"{result.tender_url}\">View tender on zakupki.gov.ru →</a>",
    ]
    return "\n".join(lines)


def notify_telegram(result: ArbitrageResult) -> None:
    """Send a Telegram notification for a profitable tender. No-ops if not configured."""
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    text = _build_tg_message(result)
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=10,
        )
        if resp.ok:
            console.print("  [blue]📨 Telegram notification sent[/blue]")
        else:
            console.print(f"  [yellow]Telegram error: {resp.json().get('description')}[/yellow]")
    except Exception as exc:
        console.print(f"  [yellow]Telegram send failed: {exc}[/yellow]")


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------

def render_table(results: List[ArbitrageResult]) -> None:
    table = Table(
        title=f"[bold green]Profitable Tenders  (profit ≥ {MIN_PROFIT_PCT:.0f}%)[/bold green]",
        show_lines=True,
        header_style="bold cyan",
    )
    table.add_column("#", style="dim", width=4)
    table.add_column("Reg #", style="cyan", width=22)
    table.add_column("Name / Item", width=36, no_wrap=False)
    table.add_column("Tender ₽/unit", justify="right", width=13)
    table.add_column("Market ₽/unit", justify="right", width=13)
    table.add_column("Profit %", justify="right", width=10)
    table.add_column("Source", width=14)

    for idx, r in enumerate(results, 1):
        # Show first profitable item's details
        best_item = min(
            (i for i in r.items if i.get("profit_pct") is not None),
            key=lambda i: -(i["profit_pct"] or 0),
            default=None,
        )
        if not best_item:
            continue

        profit = r.profit_pct or 0
        profit_color = "bright_green" if profit >= 50 else "green" if profit >= 20 else "yellow"

        table.add_row(
            str(idx),
            r.tender_id,
            (best_item["name"] or r.tender_name)[:50],
            f"{best_item['unit_price_tender']:,.0f}",
            f"{best_item['market_price']:,.0f}" if best_item.get("market_price") else "—",
            f"[{profit_color}]{profit:.1f}%[/{profit_color}]",
            best_item.get("market_source") or "—",
        )

    console.print(table)
    console.print(f"\n[dim]URLs saved in {RESULTS_FILE}[/dim]")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    console.rule("[bold blue]Tender Arbitrage Scanner[/bold blue]")
    tg_status = "[green]enabled[/green]" if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID else "[dim]disabled (set TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID in .env)[/dim]"
    console.print(
        f"Settings: max price [cyan]{MAX_TENDER_PRICE:,.0f} ₽[/cyan]  |  "
        f"min profit [cyan]{MIN_PROFIT_PCT:.0f}%[/cyan]  |  "
        f"scan limit [cyan]{SCAN_LIMIT}[/cyan] tenders\n"
        f"Source: [cyan]zakupki.gov.ru[/cyan]  |  "
        f"Prices: [cyan]Yandex Market + Wildberries[/cyan]  |  "
        f"Telegram: {tg_status}\n"
    )

    # --- Collect tenders ---
    all_tenders: List[Dict[str, Any]] = []
    page = 1
    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
        task = prog.add_task("Fetching tenders from zakupki.gov.ru…", total=None)
        while len(all_tenders) < SCAN_LIMIT:
            batch = search_gov_tenders(page=page)
            if not batch:
                break
            all_tenders.extend(batch)
            page += 1
            prog.update(task, description=f"Fetched [cyan]{len(all_tenders)}[/cyan] goods tenders…")
            time.sleep(0.8)

    all_tenders = all_tenders[:SCAN_LIMIT]
    console.print(f"[green]✓[/green] Loaded [bold]{len(all_tenders)}[/bold] tenders to analyse.\n")

    if not all_tenders:
        console.print("[red]No tenders found. Check your network connection.[/red]")
        return

    # --- Analyse tenders ---
    profitable: List[ArbitrageResult] = []

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        console=console,
    ) as prog:
        task = prog.add_task("Analysing tenders…", total=len(all_tenders))

        for tender in all_tenders:
            tname = tender["name"][:45]
            prog.update(task, description=f"[dim]{tender['id']}[/dim] {tname}")

            try:
                result = analyze_tender(tender)
            except Exception as exc:
                console.print(f"  [red]Error on {tender['id']}: {exc}[/red]")
                result = None

            if result and result.profit_pct is not None and result.profit_pct >= MIN_PROFIT_PCT:
                profitable.append(result)
                console.print(
                    f"  [green]✓[/green] {result.tender_id} → "
                    f"profit [bold green]{result.profit_pct:.1f}%[/bold green]  "
                    f"| {result.tender_name[:60]}"
                )
                notify_telegram(result)

            prog.advance(task)

    # --- Save & display ---
    with open(RESULTS_FILE, "w", encoding="utf-8") as f:
        json.dump([asdict(r) for r in profitable], f, ensure_ascii=False, indent=2)

    console.print(
        f"\n[green]✓[/green] Saved [bold]{len(profitable)}[/bold] results → [bold]{RESULTS_FILE}[/bold]\n"
    )

    if profitable:
        render_table(profitable)
    else:
        console.print(
            f"[yellow]No tenders found with profit ≥ {MIN_PROFIT_PCT:.0f}%.[/yellow]\n"
            "Try: lower MIN_PROFIT_PERCENT in .env  or  raise TENDER_SCAN_LIMIT."
        )


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

MSK = pytz.timezone("Europe/Moscow")


def _msk_to_local(hour: int, minute: int = 0) -> str:
    """Return 'HH:MM' in local system time equivalent to the given Moscow time.

    Moscow is always UTC+3 (DST abolished in 2014), so the offset is fixed.
    schedule.every().day.at() expects local system time.
    """
    now = datetime.now().astimezone()
    msk_dt = MSK.localize(datetime(now.year, now.month, now.day, hour, minute))
    local_dt = msk_dt.astimezone(now.tzinfo)
    return f"{local_dt.hour:02d}:{local_dt.minute:02d}"


def run_scheduler() -> None:
    at_11 = _msk_to_local(11)
    at_13 = _msk_to_local(13)

    schedule.every().day.at(at_11).do(main)
    schedule.every().day.at(at_13).do(main)

    console.rule("[bold blue]Tender Arbitrage — Scheduler started[/bold blue]")
    console.print(
        f"Runs daily at [cyan]11:00 MSK[/cyan] (local {at_11}) "
        f"and [cyan]13:00 MSK[/cyan] (local {at_13}).\n"
        "Press [bold]Ctrl+C[/bold] to stop.\n"
    )

    while True:
        schedule.run_pending()
        time.sleep(30)


if __name__ == "__main__":
    import sys
    if "--once" in sys.argv:
        main()
    else:
        run_scheduler()
