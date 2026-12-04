"""Сбор выдач по маркам/моделям и полных описаний в общий JSONL."""
import argparse
import asyncio
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout, async_playwright

ROOT = Path(__file__).resolve().parents[1]
BASE = 'https://kolesa.kz'
COUNT_SELECTOR = '[data-test="search-form-submit"] .js__search-form-submit-value'
BACKOFF = (10, 60, 300, 600)


def now():
    return datetime.now(timezone.utc).isoformat()


class RetryableError(Exception):
    """Временная ошибка сети, сервера или доступа."""


class RemovedAdvert(Exception):
    pass


def atomic_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    with temporary.open('w', encoding='utf-8') as output:
        json.dump(value, output, ensure_ascii=False, indent=2)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)


def load_saved_ids(path):
    seen = set()
    if not path.exists():
        return seen
    with path.open('r+b') as source:
        while True:
            start = source.tell()
            line = source.readline()
            if not line:
                break
            try:
                car = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                if not line.endswith(b'\n') and not source.read(1):
                    source.seek(start)
                    source.truncate()
                    break
                raise ValueError(f'Повреждён JSONL: {path}, байт {start}')
            if not isinstance(car, dict) or car.get('id') is None:
                raise ValueError(f'Нет ID в {path}, байт {start}')
            seen.add(str(car['id']))
            if not line.endswith(b'\n'):
                source.seek(0, 2)
                source.write(b'\n')
    return seen


def parse_count(html):
    node = BeautifulSoup(html, 'html.parser').select_one(COUNT_SELECTOR)
    if node is None:
        raise ValueError('Не найден счётчик выдачи: проверь разметку')
    text = node.get_text(' ', strip=True)
    match = re.search(r'([0-9][0-9\s\u00a0\u202f]*)\s*объявлен', text)
    if not match:
        raise ValueError(f'Не удалось прочитать счётчик: {text!r}')
    return int(''.join(c for c in match.group(1) if c.isdecimal()))


def parse_cards(html):
    cards = BeautifulSoup(html, 'html.parser').select('.a-card[data-id]')
    records = []
    for card in cards:
        for script in card.find_all('script'):
            marker = re.search(r'listing\.items\.push\s*\(', script.get_text())
            if not marker:
                continue
            car, _ = json.JSONDecoder().raw_decode(script.get_text()[marker.end():].lstrip())
            if not isinstance(car, dict) or car.get('id') is None or not car.get('url'):
                raise ValueError('Некорректный JS-объект объявления')
            records.append(car)
            break
        else:
            raise ValueError(f"Не найден JS-объект карточки {card.get('data-id')}")
    return records


def extract_details(html):
    soup = BeautifulSoup(html, 'html.parser')
    result = {}
    for selector, key in (('.offer__parameters', 'offer__parameters'), ('.a-description', 'a-description')):
        node = soup.select_one(selector)
        if node is None:
            raise ValueError(f'Не найден блок {selector}')
        result[key] = node.get_text(separator='\n').strip()
    return result


def page_url(url, page):
    return url + ('&' if '?' in url else '?') + urlencode({'page': page})


def model_tasks(brand, task, items):
    tasks = {}
    for model in items:
        alias = model.get('urlAlias')
        if not isinstance(alias, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', alias):
            raise ValueError('Некорректный алиас модели в справочнике')
        key = f'brand:{brand}/model:{alias}'
        tasks[key] = new_task(brand, task['brand_id'], f'{BASE}/cars/{brand}/{alias}/',
                              model=alias, model_id=model['id'])
    if not tasks:
        raise ValueError(f'Список моделей {brand} пуст: разбиение не выполнено')
    return tasks


def new_task(brand, brand_id, url, **extra):
    return dict(brand=brand, brand_id=brand_id, url=url, next_page=1,
                status='pending', reported_count=None, **extra)


class Progress:
    def __init__(self, path, output, brands, refresh=False):
        self.path = path
        if path.exists():
            self.data = json.loads(path.read_text(encoding='utf-8'))
            if self.data.get('version') != 2:
                raise ValueError('Старый формат прогресса. Используй новый --progress; JSONL можно сохранить')
            if not output.exists():
                raise ValueError('Есть прогресс, но отсутствует JSONL с данными')
            if self.data.get('output_name') != output.name:
                raise ValueError('Прогресс принадлежит другому файлу результата')
        else:
            self.data = {'version': 2, 'output_name': output.name, 'tasks': {}, 'unavailable': {}}
        self.tasks = self.data['tasks']
        for alias, brand in brands.items():
            self.tasks.setdefault(f'brand:{alias}', new_task(alias, brand['id'], f'{BASE}/cars/{alias}/'))
        for task in self.tasks.values():
            if (type(task.get('next_page')) is not int or task['next_page'] < 1
                    or task.get('status') not in {'pending', 'in_progress', 'completed', 'split', 'needs_split', 'error'}):
                raise ValueError('Некорректное задание в прогрессе')
        if refresh:
            # Сначала перепроверяем марки; дочерние задания остаются для истории.
            for key, task in self.tasks.items():
                if task['brand'] in brands:
                    task.update(next_page=1, status='pending', reported_count=None)
                    task.pop('last_error', None)
            self.data['unavailable'] = {}
        self.save()

    def save(self):
        self.data['updated_at'] = now()
        atomic_json(self.path, self.data)


async def filter_resource(route):
    if route.request.resource_type in {'image', 'media', 'font'}:
        await route.abort()
    else:
        await route.continue_()


class Session:
    def __init__(self, runtime, args):
        self.runtime, self.args, self.context = runtime, args, None

    async def ensure(self):
        if self.context is None:
            context = await self.runtime.chromium.launch_persistent_context(
                str(self.args.profile), headless=self.args.headless,
                viewport={'width': 1366, 'height': 900})
            self.context = context
            context.on('close', lambda: self.closed(context))
            await context.route('**/*', filter_resource)
            # Оставляем служебную вкладку: закрытие последней завершает Chromium.
            if not context.pages:
                await context.new_page()
            for page in list(context.pages)[1:]:
                await page.close()
        return self.context

    def closed(self, context):
        if self.context is context:
            self.context = None

    async def close(self):
        if self.context is not None:
            await self.context.close()

    async def navigate(self, page, url, advert=False):
        response = await page.goto(url, wait_until='domcontentloaded', timeout=self.args.timeout)
        if response is None:
            raise RetryableError('Сервер не вернул HTTP-ответ')
        status = response.status
        if advert and status in (404, 410):
            raise RemovedAdvert(f'HTTP {status}')
        if status in (403, 408, 418, 425, 429) or status >= 500:
            raise RetryableError(f'HTTP {status}')
        if status >= 400:
            raise ValueError(f'HTTP {status}: {url}')

    async def listing(self, task, number):
        context = await self.ensure()
        page = await context.new_page()
        try:
            await self.navigate(page, page_url(task['url'], number))
            await page.locator(COUNT_SELECTOR).first.wait_for(state='attached', timeout=self.args.timeout)
            html = await page.content()
            count = parse_count(html)
            if count:
                await page.locator('.a-card[data-id]').first.wait_for(state='attached', timeout=self.args.timeout)
            return await page.content()
        finally:
            if not page.is_closed():
                await page.close()

    async def models(self, task):
        context = await self.ensure()
        response = await context.request.get(
            'https://app.kolesa.kz/v2/filter/models', params={'markId': task['brand_id']},
            headers={'app-platform': 'frontend', 'app-language': 'ru', 'Origin': BASE, 'Referer': task['url']},
            timeout=self.args.timeout)
        try:
            if response.status in (403, 408, 418, 429) or response.status >= 500:
                raise RetryableError(f'Справочник моделей: HTTP {response.status}')
            if response.status != 200:
                raise ValueError(f'Справочник моделей: HTTP {response.status}')
            data = await response.json()
            if not isinstance(data.get('items'), list):
                raise ValueError('Неизвестная структура справочника моделей')
            return data['items']
        finally:
            await response.dispose()


async def recover(operation, label, args):
    attempt = 0
    while True:
        try:
            return await operation()
        except (BrowserError, RetryableError) as error:
            if isinstance(error, BrowserError) and not isinstance(error, BrowserTimeout):
                message = str(error).lower()
                transient = ('net::', 'has been closed', 'browser closed', 'econnreset',
                             'econnrefused', 'etimedout', 'getaddrinfo', 'socket hang up')
                if not any(token in message for token in transient):
                    # Отсутствующий Chromium, неверная конфигурация и ошибки JS
                    # не исправятся бесконечным ожиданием.
                    raise
            if args.mode == 'day':
                raise
            delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
            attempt += 1
            next_time = datetime.fromtimestamp(datetime.now().timestamp() + delay).astimezone().isoformat(timespec='seconds')
            print(f'{label}: {str(error).splitlines()[0]}\nНочной режим: попытка {attempt}, ожидание {delay} сек., следующая проверка {next_time}', flush=True)
            await asyncio.sleep(delay)


async def collect_details(session, records, output, seen, progress, args):
    # Вся группа отменяется при временной ошибке. В ночном режиме recover
    # повторит только оставшиеся ID, когда общая пауза закончится.
    context = await session.ensure()
    queue = asyncio.Queue()
    for car in records:
        if str(car['id']) not in seen and str(car['id']) not in progress.data['unavailable']:
            queue.put_nowait(car)
    stats = {'saved': 0, 'unavailable': 0}

    async def worker():
        page = await context.new_page()
        try:
            while not queue.empty():
                car = queue.get_nowait()
                identity = str(car['id'])
                await asyncio.sleep(args.delay)
                try:
                    await session.navigate(page, car['url'], advert=True)
                except RemovedAdvert as error:
                    progress.data['unavailable'][identity] = {'url': car['url'], 'reason': str(error), 'checked_at': now()}
                    progress.save()
                    stats['unavailable'] += 1
                    continue
                await page.wait_for_function(
                    """() => !document.querySelector('.offer__description-seller.is-loading') &&
                    ['.offer__parameters', '.a-description'].every(selector => {
                        const el = document.querySelector(selector);
                        return el && !el.classList.contains('is-loading');
                    })""", timeout=args.timeout)
                record = {k: v for k, v in car.items() if k != 'description_raw'}
                record.update(extract_details(await page.content()))
                record['details_scraped_at'] = now()
                output.write(json.dumps(record, ensure_ascii=False) + '\n')
                output.flush()
                os.fsync(output.fileno())
                seen.add(identity)
                stats['saved'] += 1
        finally:
            if not page.is_closed():
                await page.close()

    tasks = [asyncio.create_task(worker()) for _ in range(min(args.tabs, queue.qsize()))]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return stats


async def run(args):
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.progress.parent.mkdir(parents=True, exist_ok=True)
    brands = json.loads(args.brands_file.read_text(encoding='utf-8'))
    if args.brands:
        unknown = set(args.brands) - brands.keys()
        if unknown:
            raise ValueError(f'Неизвестные марки: {sorted(unknown)}')
        brands = {alias: brands[alias] for alias in args.brands}
    if args.progress.exists() and not args.output.exists():
        raise ValueError('Есть прогресс, но отсутствует JSONL с данными')
    seen = load_saved_ids(args.output)
    # Создаём файл до первого checkpoint: сбой планирования не ломает возобновление.
    args.output.touch(exist_ok=True)
    progress = Progress(args.progress, args.output, brands, args.scan == 'refresh')
    capped = set()
    async with async_playwright() as runtime:
        session = Session(runtime, args)
        try:
            with args.output.open('a', encoding='utf-8') as output:
                while True:
                    candidate = next(((key, task) for key, task in progress.tasks.items()
                                      if key not in capped and task['brand'] in brands and task['status'] in {'pending', 'in_progress', 'error'}
                                      and (not task.get('model') or progress.tasks[f"brand:{task['brand']}"]['status'] == 'split')), None)
                    if candidate is None:
                        break
                    key, task = candidate
                    task['status'] = 'in_progress'
                    task.pop('last_error', None)
                    progress.save()
                    try:
                        await asyncio.sleep(args.delay)
                        html = await recover(lambda: session.listing(task, task['next_page']), key, args)
                        count = parse_count(html)
                        task['reported_count'] = count
                        task['count_checked_at'] = now()
                        if count > 20000:
                            if task.get('model'):
                                task['status'] = 'needs_split'
                                progress.save()
                                print(f'{key}: {count} объявлений, модель требует дальнейшего разбиения', flush=True)
                                continue
                            items = await recover(lambda: session.models(task), f'{key}: модели', args)
                            children = model_tasks(task['brand'], task, items)
                            for child_key, child in children.items():
                                progress.tasks.setdefault(child_key, child)
                            task.update(status='split', children=list(children))
                            progress.save()
                            print(f'{key}: {count} объявлений, создано заданий моделей: {len(children)}', flush=True)
                            continue
                        maximum = min(1000, math.ceil(count / 20))
                        task['max_page'] = maximum
                        progress.save()
                        end = min(maximum, args.max_pages) if args.max_pages else maximum
                        number = task['next_page']
                        while number <= end:
                            if number != task['next_page'] or html is None:
                                await asyncio.sleep(args.delay)
                                html = await recover(lambda: session.listing(task, number), key, args)
                            raw = parse_cards(html)
                            if not raw:
                                raise ValueError(f'{key}: пустая выдача на странице {number}, требуется проверка')
                            selected, records = set(), []
                            stamp = now()
                            for car in raw:
                                identity = str(car['id'])
                                if identity in selected or identity in seen or identity in progress.data['unavailable']:
                                    continue
                                selected.add(identity)
                                car['listing_scraped_at'] = stamp
                                records.append(car)
                            before = len(seen)
                            removed_before = len(progress.data['unavailable'])
                            await recover(lambda: collect_details(session, records, output, seen, progress, args), f'{key}, страница {number}', args)
                            task['next_page'] = number + 1
                            progress.save()
                            print(f'{key} {number}/{maximum}: найдено {len(raw)}, новых {len(seen)-before}, ранее известных/повторов {len(raw)-len(records)}, недоступных {len(progress.data["unavailable"])-removed_before}', flush=True)
                            number += 1
                            html = None
                        task['status'] = 'completed' if task['next_page'] > maximum else 'in_progress'
                        progress.save()
                        # Ограничение запуска не означает завершение выдачи.
                        if args.max_pages and task['status'] == 'in_progress':
                            capped.add(key)
                    except BaseException as error:
                        task['status'] = 'error'
                        task['last_error'] = str(error)
                        progress.save()
                        raise
            unresolved = [k for k,t in progress.tasks.items() if t['status'] == 'needs_split' and t['brand'] in brands]
            print(f'Уникальных записей в файле: {len(seen)}. Выдач, требующих разбиения: {len(unresolved)}', flush=True)
        finally:
            await session.close()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--mode', choices=('day','night'), default='day')
    cli.add_argument('--scan', choices=('resume','refresh'), default='resume')
    cli.add_argument('--tabs', type=int, default=2)
    cli.add_argument('--delay', type=float, default=3)
    cli.add_argument('--timeout', type=int, default=60000)
    cli.add_argument('--max-pages', type=int)
    cli.add_argument('--brands', nargs='+', help='Алиасы марок, например toyota bmw')
    cli.add_argument('--brands-file', type=Path, default=ROOT/'src'/'brands.json')
    cli.add_argument('--headless', action='store_true')
    cli.add_argument('--output', type=Path, default=ROOT/'data'/'dirty-folder'/'cars_raw.jsonl')
    cli.add_argument('--progress', type=Path)
    cli.add_argument('--profile', type=Path, default=ROOT/'data'/'dirty-folder'/'browser-profile')
    args = cli.parse_args()
    if args.tabs < 1 or args.delay < 0 or args.timeout < 1 or (args.max_pages is not None and args.max_pages < 1):
        cli.error('Некорректные параметры')
    if args.progress is None:
        args.progress = args.output.with_suffix('.progress.json')
    if args.progress.resolve() == args.output.resolve():
        cli.error('Файлы данных и прогресса должны отличаться')
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print('Остановлено. Данные и прогресс сохранены.')
    except Exception as error:
        cli.exit(1, f'Сбор остановлен: {error}\nПрогресс сохранён. Повтори запуск для продолжения.\n')


if __name__ == '__main__':
    main()
