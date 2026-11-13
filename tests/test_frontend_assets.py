"""ES module serving uses the same local HTTP boundary as the page."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from rag_app.api import create_app


class FrontendAssetsTests(unittest.TestCase):
    def test_page_modules_are_served_without_exposing_parent_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            web = root / 'web'
            assets = web / 'assets'
            assets.mkdir(parents=True)
            (web / 'index.html').write_text('<script type="module" src="/assets/app.js"></script>')
            (assets / 'app.js').write_text('export const synthetic = true;')
            (web / 'private.txt').write_text('synthetic-private-marker')
            with TestClient(create_app(root / 'runtime', frontend=web / 'index.html')) as client:
                page = client.get('/')
                self.assertEqual(page.status_code, 200)
                self.assertIn('type="module"', page.text)
                response = client.get('/assets/app.js')
                self.assertEqual(response.status_code, 200)
                self.assertIn('export const synthetic', response.text)
                self.assertIn(response.headers['content-type'].split(';')[0], ('text/javascript', 'application/javascript'))
                self.assertEqual(response.headers['cache-control'], 'no-store')
                self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
                for path in ('/assets/missing.js', '/assets/%2e%2e/private.txt', '/assets'):
                    rejected = client.get(path)
                    self.assertEqual(rejected.status_code, 404, (path, rejected.text))
                    self.assertNotIn('synthetic-private-marker', rejected.text)
                self.assertEqual(client.get('/assets/app.js', headers={'Origin': 'https://untrusted.invalid'}).status_code, 403)

    def test_absent_custom_frontend_does_not_disable_service(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with TestClient(create_app(root / 'runtime', frontend=root / 'missing.html')) as client:
                self.assertEqual(client.get('/health').status_code, 200)
                self.assertEqual(client.get('/').json()['error']['code'], 'FRONTEND_UNAVAILABLE')
                self.assertEqual(client.get('/assets/app.js').status_code, 404)


if __name__ == '__main__':
    unittest.main()
