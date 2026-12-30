import io
import json
import shutil
from importlib.util import find_spec
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography.fernet import Fernet
from google.auth.transport.requests import AuthorizedSession
from proteus import Model
from requests import Response
from werkzeug.test import Client

from trytond import config
from trytond.modules.company.tests.tools import create_company, get_company
from trytond.tests.test_tryton import DB_NAME, drop_db
from trytond.tests.tools import activate_modules
from trytond.wsgi import app


class TestGoogleConnection(unittest.TestCase):

    def setUp(self):
        drop_db()
        super().setUp()

    def tearDown(self):
        drop_db()
        super().tearDown()

    def test(self):
        activate_modules('google_analytics')
        create_company()
        Connection = Model.get('google.analytics.connection')
        Property = Model.get('google.analytics.property')
        conn = Connection(name='Demo', company=get_company(), use_search=True)
        conn.save()
        config.add_section('google_analytics')
        self.addCleanup(config.remove_section, 'google_analytics')
        key = tempfile.NamedTemporaryFile()
        self.addCleanup(key.close)
        key.write(Fernet.generate_key())
        key.flush()
        config.set('google_analytics', 'key_file', key.name)
        origin = 'https://erp.example.org'
        config.set('google_analytics', 'origin.' + DB_NAME, origin)
        start = conn.click('connect')
        browser = Client(app)
        first = browser.get(start, base_url=origin)
        self.assertEqual(first.status_code, 303)
        self.assertEqual(browser.get(start, base_url=origin).status_code, 403)
        setup = first.location
        form = browser.get(setup, base_url=origin)
        self.assertEqual(form.status_code, 200)
        self.assertEqual(form.headers['Referrer-Policy'], 'same-origin')
        self.assertEqual(browser.post(setup, base_url=origin,
                data={'credentials': 'missing origin'}).status_code, 403)
        uri = conn.redirect_uri
        client = {'client_id': 'example.apps.googleusercontent.com',
            'client_secret': 'private-example-key', 'redirect_uris': [uri]}
        for invalid, message in [
                ({'installed': {}}, 'escriptori'),
                ({'type': 'authorized_user'}, 'Aplicació web'),
                ({'web': dict(client, redirect_uris=['http://localhost'])},
                    'URL de retorn'),
                ({'web': dict(client, client_secret='')}, 'secret del client')]:
            rejected = browser.post(setup, base_url=origin,
                headers={'Origin': origin}, data={'credentials': (
                        io.BytesIO(json.dumps(invalid).encode()), 'oauth.json')})
            self.assertEqual(rejected.status_code, 400)
            self.assertIn(message, rejected.text)
            self.assertIn(uri, rejected.text)
            self.assertIn('type="file"', rejected.text)
            self.assertNotIn(client['client_secret'], rejected.text)
        payload = json.dumps({'web': client}).encode()
        chrome = shutil.which('google-chrome')
        if chrome and find_spec('playwright'):
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                chrome_browser = pw.chromium.launch(executable_path=chrome)
                page = chrome_browser.new_page()

                def serve(route):
                    if route.request.method == 'GET':
                        route.fulfill(headers=dict(form.headers), body=form.data)
                    else:
                        route.fulfill(status=204)

                page.route('**/*', serve)
                page.goto(setup)
                page.locator('input[type=file]').set_input_files({
                        'name': 'web.json', 'mimeType': 'application/json',
                        'buffer': payload})
                with page.expect_request(lambda r: r.method == 'POST') as post:
                    page.locator('button').click()
                headers = post.value.headers
                self.assertEqual(headers['origin'], origin)
                upload = browser.post(setup, base_url=origin,
                    headers={'Origin': headers['origin']},
                    content_type=headers['content-type'],
                    data=post.value.post_data_buffer)
                chrome_browser.close()
        else:
            upload = browser.post(setup, base_url=origin,
                headers={'Origin': origin}, data={'credentials': (
                        io.BytesIO(payload), 'web.json')})
        self.assertEqual(upload.status_code, 303)
        params = parse_qs(urlsplit(upload.location).query)
        self.assertEqual(params['code_challenge_method'], ['S256'])
        self.assertNotIn(client['client_secret'], upload.location)
        callback = uri + '?code=demo&state=' + params['state'][0]
        self.assertEqual(browser.get(callback + 'x', base_url=origin).status_code, 403)
        self.assertEqual(Client(app).get(callback, base_url=origin).status_code, 403)

        def reply(data):
            response = Response()
            response.status_code = 200
            response._content = json.dumps(data).encode()
            return response

        tokens = reply({'access_token': 'access123', 'refresh_token': 'refresh123',
                'scope': params['scope'][0]})
        identity = reply({'email_verified': True, 'email': 'demo@example.org'})
        accounts = reply({'accountSummaries': [{'propertySummaries': [{
                            'property': 'properties/123', 'displayName': 'Shop'}]}]})
        with patch('requests.post', return_value=tokens) as exchange, patch(
                'requests.get', return_value=identity), patch.object(
                AuthorizedSession, 'get', return_value=accounts):
            self.assertEqual(browser.get(callback, base_url=origin).status_code, 200)
            self.assertEqual(browser.get(callback, base_url=origin).status_code, 403)
            exchange.assert_called_once()
            conn.reload()
            self.assertEqual(conn.email, 'demo@example.org')
            self.assertEqual(conn.status, 'connected')
            self.assertNotIn('refresh123', conn.sealed)
            self.assertNotIn(client['client_secret'], conn.sealed)
            conn.click('refresh')
            wizard = conn.click('select_property')
            wizard.form.property_id = '123'
            wizard.form.hostname = 'www.example.org'
            wizard.execute('link')
            prop, = Property.find()
            self.assertEqual(prop.connection.id, conn.id)
        with patch('requests.post', return_value=reply({})) as revoke:
            conn.click('revoke')
            self.assertEqual(revoke.call_args.kwargs['data']['token'], 'refresh123')
            self.assertFalse(conn.sealed)
            self.assertFalse(conn.email)
