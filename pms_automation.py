from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
import sys
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright
import subprocess
import requests

MONEY = r'₹\s*([\d,]+(?:\.\d+)?)'
FIELDS = ['captured_at_utc', 'hotel', 'check_in', 'check_out', 'adults', 'room_type', 'rate_plan', 'availability', 'currency', 'displayed_price', 'taxes_and_fees', 'price_basis', 'source_url']


def build_url(url, check_in=None, check_out=None, adults=None):
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.hostname not in ('www.cleartrip.com', 'cleartrip.com'):
        raise ValueError('Expected an HTTPS Cleartrip URL')
    query = parse_qs(parts.query)
    if bool(check_in) != bool(check_out):
        raise ValueError('Supply both --check-in and --check-out')
    if check_in:
        start, end = date.fromisoformat(check_in), date.fromisoformat(check_out)
        if end <= start:
            raise ValueError('Check-out must be after check-in')
        query['c'] = [start.strftime('%d%m%y') + '|' + end.strftime('%d%m%y')]
    dates = query.get('c', [''])[0].split('|')
    if len(dates) != 2:
        raise ValueError('URL must contain check-in and check-out dates')
    start, end = (datetime.strptime(d, '%d%m%y').date() for d in dates)
    if end <= start:
        raise ValueError('Check-out must be after check-in')
    if adults is not None:
        if not 1 <= adults <= 10:
            raise ValueError('Adults must be between 1 and 10')
        query['r'] = [f'{adults},0']
    occupancy = query.get('r', ['2,0'])[0]
    if not re.fullmatch(r'\d+,0', occupancy):
        raise ValueError('This utility supports one room with adults and no children')
    query['r'] = [occupancy]
    return urlunsplit(parts._replace(query=urlencode(query, doseq=True))), start.isoformat(), end.isoformat(), occupancy.split(',')[0]

def parse_rooms(text):
    lines = [re.sub(r'\s+', ' ', line).strip() for line in text.splitlines() if line.strip()]
    try:
        lines = lines[lines.index('Rooms available') + 1:]
    except ValueError:        
        raise ValueError('Rooms section missing; page may be blocked, unavailable, or changed')
    # Room headings precede bed/area/capacity details in the rendered page.
    starts = [i - 1 for i, line in enumerate(lines) if i and re.search(r'\bsq\.?\s*ft\b', line, re.I) and 'Adult' in line]
    if not starts:
        raise ValueError('No recognizable room cards; availability cannot be determined')
    results = []
    for pos, start in enumerate(starts):
        block = lines[start:starts[pos + 1] if pos + 1 < len(starts) else len(lines)]
        if 'About Us' in block:
            block = block[:block.index('About Us')]
        # Each Book marker ends a separate rate-plan offer.
        ends = [i for i, line in enumerate(block) if line == 'Book']
        previous = 1
        for end in ends:
            offer = block[previous:end]
            price = next((re.fullmatch(MONEY, line) for line in offer if re.fullmatch(MONEY, line)), None)
            tax = re.search(MONEY + r'\s*taxes\s*&\s*fees', ' '.join(offer), re.I)
            if not price:
                raise ValueError(f'Price missing for {block[0]}')
            plan = next((line for line in offer if line in ('Room Only', 'Room with Breakfast', 'Room With Breakfast')), '')
            results.append(dict(room_type=block[0].split('.')[0], rate_plan=plan, availability='available', currency='INR', displayed_price=price.group(1).replace(',', ''), taxes_and_fees=tax.group(1).replace(',', '') if tax else '', price_basis='per night' if any(re.fullmatch(r'/?\s*night', x, re.I) for x in offer) else 'as displayed'))
            previous = end + 1
        if not ends:
            unavailable = any(re.search(r'sold out|not available|unavailable', line, re.I) for line in block)
            results.append(dict(room_type=block[0].split('.')[0], rate_plan='', availability='unavailable' if unavailable else 'unknown', currency='INR', displayed_price='', taxes_and_fees='', price_basis=''))
    return results

def get_configure_plan():
    response = requests.get(
        "https://pms.thinkqraft.com/api/ota/cleartrip/rate-plans",
        headers={"Accept": "application/json", "User-Agent": "ClearTrip-PMS-Automation/1.0"},
        timeout=20,
    )
    response.raise_for_status()

    try:
        data = response.json()
    except requests.exceptions.JSONDecodeError as exc:
        raise ValueError(
            f"API returned invalid JSON (HTTP {response.status_code}, "
            f"Content-Type: {response.headers.get('Content-Type', 'unknown')}): "
            f"{response.text[:500]}"
        ) from exc

    if not data.get("success"):
        raise ValueError(f"API request failed: {data}")

    return data['rate_plans']


def sendNotify(title, message):
    result = subprocess.run(
        [
            'curl',
            '-sS',
            '--fail',
            '-H', f'Title: {title}',
            '-d', message,
            'https://ntfy.sh/pms-monitor-jb',
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or 'Failed to send ntfy notification')


def main():
    try:
        rate_plans = get_configure_plan()
        print(f"Configured rate plans: {rate_plans}")
        url = "https://www.cleartrip.com/hotels/details/hotel-jebasakthy-4674216"
        start_date = date.today()
        end_date = start_date + timedelta(days=1)
        start = "2026-12-07" #start_date.strftime("%Y-%m-%d")
        end = "2026-12-08" #end_date.strftime("%Y-%m-%d")
        adults = 2
        url, start, end, adults = build_url(url, check_in=start, check_out=end, adults=adults)
        print(f"Built URL: {url}")
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(locale='en-IN', viewport={'width': 1440, 'height': 1000})
            page.set_default_timeout(60000)
            try:
                response = page.goto(url, wait_until='domcontentloaded')
                if response and response.status >= 400:
                    raise ValueError(f'HTTP error {response.status} for {url}')
                data = page.get_by_text(re.compile(r"rooms available|no rooms available|sold out|unavailable|fully booked", re.I)).first
                section = page.get_by_text('Rooms available', exact=True).first
                try:
                    section.wait_for(state='visible', timeout=15000)
                except PlaywrightTimeoutError as exc:
                    errorTxt = data.inner_text() if data else 'No data found'
                    sendNotify("ClearTrip Rooms availability", f"Message: {errorTxt} \n Final URL: {page.url}.")
                    raise ValueError(
                        f'{errorTxt}. Page title: {page.title()!r}; '
                        f'final URL: {page.url}. Check that the supplied URL opens the hotel '
                        'detail page rather than a city listing.'
                    ) from exc
                section.scroll_into_view_if_needed()
                page.wait_for_function("() => /₹/.test(document.body.innerText.split('Rooms available').pop())")
                for _ in range(5):
                    page.mouse.wheel(0, 800)
                    page.wait_for_timeout(500)
                text = page.locator('body').inner_text()    
                rows = parse_rooms(text)
                hotel = page.locator('h1').first.inner_text()
                metadata = dict(captured_at_utc=datetime.now(timezone.utc).isoformat(), hotel=hotel, check_in=start, check_out=end, adults=adults, source_url=url)
                print(f"Metadata: {metadata}")
                message = ""

                for row in rows:
                    normalized_room_type = row["room_type"].split(" · ")[0].strip()

                    matching_rate = next(
                        (
                            rate for rate in rate_plans
                            if rate["name"].strip() == normalized_room_type
                        ),
                        None,
                    )

                    if matching_rate:
                        displayed_price = int(row["displayed_price"])
                        configured_price = int(matching_rate["price"])

                        if displayed_price != configured_price:
                            different_percent = ((displayed_price - configured_price) / configured_price) 
                            message += f"Room Type: {row['room_type']} Rate Plan: {row['rate_plan']}  Price in ClearTrip: {displayed_price}  Base Price: {configured_price} Difference: {displayed_price - configured_price} Comments: {different_percent:.2f}% is differ \n\n"                            
                           
                if message:
                    sendNotify("ClearTrip Price Change Detection", message)
            except Exception as exc:
                print(f'Error: {exc}', file=sys.stderr)
                sys.exit(1)
    except Exception as exc:
        print(f'Error: {exc}', file=sys.stderr)
        sys.exit(1)
    pass



if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'Export failed: {exc}', file=sys.stderr)
        sys.exit(1)