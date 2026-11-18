"""Сбор JS-данных выдачи и подробностей объявлений через Chromium."""
import argparse
import asyncio
import json
import os
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]


def get_max_page(html):
    """Найти максимальный номер среди ссылок на страницы выдачи."""
    
    soup = BeautifulSoup(html, "html.parser")
    pages = [1]
    for link in soup.select("a[href]"):
        url = urlparse(link["href"])
        if url.netloc and url.netloc != "kolesa.kz":
            continue
        if url.path not in ("", "/cars", "/cars/"):
            continue
        value = parse_qs(url.query).get("page", [""])[0]
        if value.isdigit():
            pages.append(int(value))
    return max(pages)


def parse_card(card):
    """Прочитать объект listing.items.push и добавить сырое описание."""
    
    marker = "listing.items.push("
    for script in card.find_all("script"):
        text = script.get_text()
        if marker in text:
            payload = text.split(marker, 1)[1].lstrip()
            car, _ = json.JSONDecoder().raw_decode(payload)
            if not isinstance(car, dict):
                raise ValueError("Ожидался объект объявления")
            return car
    raise ValueError("Не найден listing.items.push")


def validate_car(car):
    """Проверить наличие ID для удаления дублей."""
    
    return car.get("id") is not None


def load_saved_ids(path):
    """Прочитать ID и удалить только оборванную последнюю строку после сбоя."""
    seen = set()
    if not path.exists():
        return seen
    with path.open("r+b") as saved:
        while True:
            start = saved.tell()
            line = saved.readline()
            if not line:
                break
            try:
                car = json.loads(line)
                if not isinstance(car, dict) or not validate_car(car):
                    raise ValueError(f"Нет ID в сохранённой записи: {path}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                if not line.endswith(b"\n") and not saved.read(1):
                    saved.seek(start)
                    saved.truncate()
                    print("Удалена незавершённая последняя запись")
                    break
                raise
            seen.add(str(car["id"]))
            if not line.endswith(b"\n"):
                saved.seek(0, 2)
                saved.write(b"\n")
    return seen


def save_progress(path, next_page, max_page):
    """Атомарно заменить файл прогресса после сохранения страницы."""
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as output:
        json.dump({"next_page": next_page, "max_page": max_page}, output)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)


def extract_details(html):
    """Сохранить два текстовых блока без разбора характеристик."""
    soup = BeautifulSoup(html, 'html.parser')
    parameters = soup.select_one('.offer__parameters')
    description = soup.select_one('.a-description')
    if parameters is None or description is None:
        raise ValueError('Не найдены offer__parameters или a-description')
    return {
        'offer__parameters': parameters.get_text(separator='\n').strip(),
        'a-description': description.get_text(separator='\n').strip(),
    }


async def filter_resource(route):
    if route.request.resource_type in {'image', 'media', 'font'}:
        await route.abort()
    else:
        await route.continue_()


async def fetch_details(page, url, timeout):
    response = await page.goto(url, wait_until='domcontentloaded', timeout=timeout)
    if response is None or response.status >= 400:
        raise RuntimeError(f'HTTP {response.status if response else "без ответа"}')
    await page.wait_for_function(
        """() => ['.offer__parameters', '.a-description'].every(selector => {
            const element = document.querySelector(selector);
            return element && element.textContent.trim().length > 0;
        })""", timeout=timeout,
    )
    return extract_details(await page.content())



async def collect_details(context, records, output, seen, args):
    queue = asyncio.Queue()
    for car in records:
        queue.put_nowait(car)
    saved = 0

    async def worker():
        nonlocal saved
        page = await context.new_page()
        try:
            while not queue.empty():
                car = queue.get_nowait()
                # Пауза перед каждым переходом, в том числе между страницами выдачи.
                await asyncio.sleep(args.delay)
                details = await fetch_details(page, car['url'], args.timeout)
                record = {key: value for key, value in car.items() if key != 'description_raw'}
                record.update(details)
                output.write(json.dumps(record, ensure_ascii=False) + '\n')
                output.flush()
                os.fsync(output.fileno())
                seen.add(str(car['id']))
                saved += 1
        finally:
            await page.close()

    tasks = [asyncio.create_task(worker()) for _ in range(min(args.tabs, len(records)))]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return saved


async def fetch_listing(context, number, timeout):
    page = await context.new_page()
    try:
        response = await page.goto(f'https://kolesa.kz/cars/?page={number}',
                                   wait_until='domcontentloaded', timeout=timeout)
        if response is None or response.status >= 400:
            raise RuntimeError(f'Страница {number}: HTTP {response.status if response else "без ответа"}')
        await page.locator('.a-card[data-id]').first.wait_for(state='attached', timeout=timeout)
        return await page.content()
    finally:
        await page.close()


async def run(args):
    args.output.parent.mkdir(parents=True, exist_ok=True)
    progress_path = args.output.with_suffix(args.output.suffix + '.progress.json')
    if progress_path.exists() and not args.output.exists():
        raise RuntimeError('Есть прогресс, но отсутствует файл данных')
    seen = load_saved_ids(args.output)
    progress = json.loads(progress_path.read_text(encoding='utf-8')) if progress_path.exists() else None
    if progress is not None and (
        not isinstance(progress, dict)
        or type(progress.get('next_page')) is not int
        or type(progress.get('max_page')) is not int
        or progress['next_page'] < 1 or progress['max_page'] < 1
    ):
        raise ValueError('Некорректный файл прогресса')
    async with async_playwright() as runtime:
        context = await runtime.chromium.launch_persistent_context(
            str(ROOT / 'data' / 'browser-profile'), headless=args.headless,
            viewport={'width': 1366, 'height': 900},
        )
        try:
            await context.route('**/*', filter_resource)
            # Не закрываем последнюю вкладку постоянного профиля:
            # Chromium может завершить весь контекст вместе с ней.
            # Пустая служебная вкладка остаётся открытой между заданиями.
            if not context.pages:
                await context.new_page()
            for extra_page in list(context.pages)[1:]:
                await extra_page.close()
            first_html = None
            if progress:
                start, maximum = progress['next_page'], progress['max_page']
            else:
                start = 1
                first_html = await fetch_listing(context, 1, args.timeout)
                maximum = get_max_page(first_html)
            end = min(maximum, args.max_pages) if args.max_pages else maximum
            started = time.monotonic()
            count = 0
            with args.output.open('a', encoding='utf-8') as output:
                for number in range(start, end + 1):
                    if number > start:
                        await asyncio.sleep(args.delay)
                    html = first_html if number == 1 and first_html is not None else await fetch_listing(context, number, args.timeout)
                    cards = BeautifulSoup(html, 'html.parser').select('.a-card[data-id]')
                    if not cards:
                        raise RuntimeError(f'Нет карточек на странице {number}')
                    records = []
                    selected = set(seen)
                    for card in cards:
                        car = parse_card(card)
                        if not validate_car(car) or not car.get('url'):
                            raise ValueError('В карточке отсутствует id/url')
                        identity = str(car['id'])
                        if identity not in selected:
                            selected.add(identity)
                            records.append(car)
                    # При ошибке страница не отмечается завершённой.
                    added = await collect_details(context, records, output, seen, args)
                    save_progress(progress_path, number + 1, maximum)
                    count += added
                    print(f'Страница {number}/{end}: найдено {len(cards)}, сохранено {added}, дублей {len(cards) - len(records)}')
            elapsed = time.monotonic() - started
            print(f'Новых записей: {count}; время: {elapsed:.1f} сек. Файл: {args.output}')
        finally:
            await context.close()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--tabs', type=int, default=2, help='Вкладок для загрузки объявлений')
    cli.add_argument('--delay', type=float, default=3, help='Пауза в каждой вкладке, секунды')
    cli.add_argument('--max-pages', type=int)
    cli.add_argument('--timeout', type=int, default=60000)
    cli.add_argument('--headless', action='store_true')
    cli.add_argument('--output', type=Path, default=ROOT / 'data' / 'cars_raw.jsonl')
    args = cli.parse_args()
    if args.tabs < 1 or args.timeout < 1 or args.delay < 0 or (args.max_pages is not None and args.max_pages < 1):
        cli.error('Некорректные параметры запуска')
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print('Остановлено. Следующий запуск продолжит сбор.')
    except Exception as error:
        cli.exit(1, f'Сбор остановлен: {error}\nСохранённые записи останутся; повторный запуск продолжит незавершённую страницу.\n')


if __name__ == '__main__':
    main()
