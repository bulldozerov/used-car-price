import asyncio
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('car_parser', ROOT / 'src/parser.py')
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


def listing(count, identity=1):
    return ('<button data-test="search-form-submit"><span class="js__search-form-submit-value">'
            f'Показать {count:,} объявлений</span></button>'.replace(',', '\u00a0')
            + (f'<div class="a-card" data-id="{identity}"><script>listing.items.push('
               + json.dumps({'id': identity, 'url': f'https://kolesa.kz/a/show/{identity}'})
               + ');</script></div>' if count else ''))


class StorageTests(unittest.TestCase):
    def test_count_and_raw_json(self):
        self.assertEqual(p.parse_count(listing(20000)), 20000)
        self.assertEqual(p.parse_cards(listing(1))[0]['id'], 1)
        with self.assertRaises(ValueError):
            p.parse_count('<html>challenge</html>')

    def test_partial_line_and_unique_ids(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / 'cars.jsonl'
            file.write_bytes(b'{"id":1}\n{"id":2')
            self.assertEqual(p.load_saved_ids(file), {'1'})
            self.assertEqual(file.read_bytes(), b'{"id":1}\n')

    def test_progress_refresh_and_model_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            output = folder / 'cars.jsonl'
            output.touch()
            path = folder / 'progress.json'
            state = p.Progress(path, output, {'toyota': {'id': 176}})
            state.tasks['brand:toyota'].update(next_page=12, status='in_progress')
            state.save()
            self.assertEqual(p.Progress(path, output, {'toyota': {'id': 176}}).tasks['brand:toyota']['next_page'], 12)
            self.assertEqual(p.Progress(path, output, {'toyota': {'id': 176}}, refresh=True).tasks['brand:toyota']['next_page'], 1)
            with self.assertRaises(ValueError):
                p.model_tasks('toyota', state.tasks['brand:toyota'], [])


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_challenge_and_removed_advert(self):
        session = p.Session(None, SimpleNamespace(timeout=100))
        response = SimpleNamespace(status=418)
        page = SimpleNamespace(goto=AsyncMock(return_value=response))
        with self.assertRaises(p.RetryableError):
            await session.navigate(page, 'https://kolesa.kz/cars/')
        response.status = 404
        with self.assertRaises(p.RemovedAdvert):
            await session.navigate(page, 'https://kolesa.kz/a/show/1', advert=True)

    async def test_parallel_failure_cancels_and_retries_only_unsaved(self):
        calls = {}
        closed = []
        class Page:
            identity = None
            async def wait_for_function(self, *a, **kw): pass
            async def content(self):
                return '<div class="offer__parameters">p</div><div class="a-description">d</div>'
            def is_closed(self): return False
            async def close(self): closed.append(self)
        class Context:
            async def new_page(self): return Page()
        class Session:
            async def ensure(self): return Context()
            async def navigate(self, page, url, **kw):
                calls[url] = calls.get(url, 0) + 1
                if url == '2' and calls[url] == 1:
                    await asyncio.sleep(0)
                    raise p.RetryableError('temporary failure')
                if url == '4': raise p.RemovedAdvert('HTTP 404')
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            output = folder/'cars.jsonl'
            output.touch()
            state = p.Progress(folder/'progress.json', output, {})
            seen = set()
            args = SimpleNamespace(tabs=2, delay=0, timeout=1)
            records = [{'id':i, 'url':str(i)} for i in range(1,5)]
            with output.open('a',encoding='utf-8') as stream:
                with self.assertRaises(p.RetryableError):
                    await p.collect_details(Session(), records, stream, seen, state, args)
                first_saved = set(seen)
                before = dict(calls)
                await p.collect_details(Session(), records, stream, seen, state, args)
            rows = [json.loads(line) for line in output.read_text().splitlines()]
            self.assertEqual({str(r['id']) for r in rows}, {'1','2','3'})
            self.assertEqual(len(rows), 3)
            for identity in first_saved:
                self.assertEqual(calls[identity], before[identity])
            self.assertIn('4', state.data['unavailable'])
            self.assertGreaterEqual(len(closed), 3)

    async def test_night_backoff_and_day_fail(self):
        operation = AsyncMock(side_effect=[p.RetryableError('offline')] * 5 + ['ok'])
        with patch.object(p.asyncio, 'sleep', new_callable=AsyncMock) as sleep:
            self.assertEqual(await p.recover(operation, 'test', SimpleNamespace(mode='night')), 'ok')
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [10, 60, 300, 600, 600])
        with self.assertRaises(p.RetryableError):
            await p.recover(AsyncMock(side_effect=p.RetryableError('offline')), 'test', SimpleNamespace(mode='day'))
        with self.assertRaises(ValueError):
            await p.recover(AsyncMock(side_effect=ValueError('bad markup')), 'test', SimpleNamespace(mode='night'))
        with self.assertRaises(p.BrowserError):
            await p.recover(AsyncMock(side_effect=p.BrowserError("Executable doesn't exist")), 'test', SimpleNamespace(mode='night'))

    async def execute(self, folder, counts, brands=None, fail_details=False, refresh=False):
        folder = Path(folder)
        brand_config = brands or {'toyota': {'id':176}}
        (folder / 'brands.json').write_text(json.dumps(brand_config), encoding='utf-8')
        args = SimpleNamespace(output=folder/'cars.jsonl', progress=folder/'progress.json',
                               brands_file=folder/'brands.json', brands=None, scan='refresh' if refresh else 'resume',
                               mode='day', delay=0, max_pages=1, tabs=2, timeout=100,
                               profile=folder/'profile', headless=True)
        class Context:
            async def new_page(self):
                return Page()
        class Page:
            async def wait_for_function(self, *a, **kw): pass
            async def content(self):
                return '<div class="offer__parameters">params</div><div class="a-description">description</div>'
            def is_closed(self): return False
            async def close(self): pass
        class Session:
            def __init__(self, *a): pass
            async def ensure(self): return Context()
            async def listing(self, task, number):
                return listing(counts['model' if task.get('model') else 'brand'])
            async def models(self, task):
                return [{'id':1810,'urlAlias':'camry'}]
            async def navigate(self, *a, **kw):
                if fail_details: raise p.RetryableError('disconnected')
            async def close(self): pass
        class Runtime:
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
        with patch.object(p, 'Session', Session), patch.object(p, 'async_playwright', return_value=Runtime()):
            await p.run(args)
        return json.loads(args.progress.read_text()), [json.loads(line) for line in args.output.read_text().splitlines()]

    async def test_split_only_above_threshold_and_one_file(self):
        with tempfile.TemporaryDirectory() as folder:
            state, rows = await self.execute(folder, {'brand':20001,'model':20})
            self.assertEqual(state['tasks']['brand:toyota']['status'], 'split')
            self.assertEqual(state['tasks']['brand:toyota/model:camry']['status'], 'completed')
            self.assertEqual(len(rows), 1)
            self.assertIn('listing_scraped_at', rows[0])
            self.assertIn('details_scraped_at', rows[0])
            self.assertNotIn('description_raw', rows[0])
        with tempfile.TemporaryDirectory() as folder:
            state, rows = await self.execute(folder, {'brand':20000})
            self.assertEqual(len(state['tasks']), 1)
            self.assertEqual(state['tasks']['brand:toyota']['next_page'], 2)
            self.assertEqual(state['tasks']['brand:toyota']['status'], 'in_progress')

    async def test_oversized_model_not_silently_completed(self):
        with tempfile.TemporaryDirectory() as folder:
            state, rows = await self.execute(folder, {'brand':20001,'model':20001})
            self.assertEqual(state['tasks']['brand:toyota/model:camry']['status'], 'needs_split')
            self.assertEqual(rows, [])

    async def test_global_deduplication_and_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            brands = {'toyota': {'id':176}, 'bmw':{'id':18}}
            state, rows = await self.execute(folder, {'brand':20}, brands)
            self.assertEqual(len(rows), 1)
            state, rows = await self.execute(folder, {'brand':20}, brands)
            self.assertEqual(len(rows), 1)
            state, rows = await self.execute(folder, {'brand':20}, brands, refresh=True)
            self.assertEqual(len(rows), 1)

    async def test_failure_keeps_page_unfinished(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(p.RetryableError):
                await self.execute(folder, {'brand':20}, fail_details=True)
            state = json.loads((Path(folder)/'progress.json').read_text())
            self.assertEqual(state['tasks']['brand:toyota']['next_page'], 1)
            self.assertEqual(state['tasks']['brand:toyota']['status'], 'error')
            state, rows = await self.execute(folder, {'brand':20})
            self.assertEqual(len(rows), 1)


if __name__ == '__main__':
    unittest.main()
