import datetime
import json
import tempfile
import unittest
from unittest.mock import patch

from google.auth.transport.requests import AuthorizedSession
from proteus import Model, Wizard
from requests import Response

from trytond import config
from trytond.exceptions import UserError
from trytond.modules.company.tests.tools import create_company, get_company
from trytond.tests.test_tryton import DB_NAME, drop_db
from trytond.tests.tools import activate_modules


class TestHistory(unittest.TestCase):

    def setUp(self):
        drop_db()
        super().setUp()

    def tearDown(self):
        drop_db()
        super().tearDown()

    def test(self):
        activate_modules('google_analytics')
        create_company()
        company = get_company()
        Property = Model.get('google.analytics.property')
        Day = Model.get('google.analytics.day')
        History = Model.get('google.analytics.history')
        prop = Property(name='Public site', company=company,
            property_id='12345', hostname='www.example.org',
            search_site='sc-domain:example.org')
        prop.save()
        start = datetime.date(2024, 1, 1)
        end = datetime.date(2024, 2, 1)
        wizard = prop.click('import_history')
        wizard.form.date_from = end
        wizard.form.date_to = start
        with self.assertRaises(UserError):
            wizard.execute('run')

        blocks = []
        fail = True

        keys_available = True

        def get(url, **kwargs):
            self.assertTrue(url.endswith('/properties/12345/keyEvents'))
            response = Response()
            response.status_code = 200 if keys_available else 403
            data = {'keyEvents': [{'eventName': 'custom_signup'}]}
            if not kwargs['params'].get('pageToken'):
                data = {'keyEvents': [{'eventName': 'purchase'}],
                    'nextPageToken': 'next'}
            response._content = json.dumps(data).encode()
            return response

        self.enterContext(patch.object(AuthorizedSession, 'get', side_effect=get))

        def post(url, **kwargs):
            body = kwargs['json']
            response = Response()
            response.status_code = 200
            if 'webmasters' in url:
                date = body['endDate']
                keys = [date]
                if len(body['dimensions']) > 1:
                    keys.extend(['erp', 'https://www.example.org/', 'MOBILE'])
                else:
                    blocks.append(body['startDate'])
                if fail and date == str(end):
                    response.status_code = 403
                data = {'rows': [{'keys': keys, 'clicks': 5,
                            'impressions': 100, 'position': 7.3, 'ctr': 0.05}]}
            else:
                dims = len(body['dimensions'])
                keys = ['20240201']
                if body['dimensions'][0]['name'] == 'hostName':
                    keys = ['www.example.org']
                if dims == 6:
                    keys.extend(['Spain', 'Catalonia', 'Referral', 'chatgpt.com', '/ca'])
                if dims == 2:
                    keys.append('generate_lead')
                data = {'rowCount': 1, 'rows': [{
                            'dimensionValues': [{'value': k} for k in keys],
                            'metricValues': [{'value': '3'}
                                for m in body['metrics']]}]}
            response._content = json.dumps(data).encode()
            return response

        config.add_section('google_analytics')
        self.addCleanup(config.remove_section, 'google_analytics')
        with tempfile.NamedTemporaryFile('w') as stream, patch.object(
                AuthorizedSession, 'post', side_effect=post):
            json.dump(dict(type='authorized_user', refresh_token='test',
                    client_id='test', client_secret='test'), stream)
            stream.flush()
            key = f'{DB_NAME}.{company.id}.12345'
            config.set('google_analytics', 'search.' + key, stream.name)
            wizard = prop.click('import_history')
            wizard.form.date_from = start
            wizard.form.date_to = end
            wizard.form.ga = False
            wizard.execute('run')
            job, = History.find()
            self.assertEqual((job.state, job.processed, job.next_day),
                ('seo_error', 31, end))
            fail = False
            job.click('resume')
            job.reload()
            self.assertEqual((job.state, job.processed), ('done', 32))
            self.assertEqual(blocks, [str(start), str(end), str(end)])
            self.assertEqual(len(Day.find()), 32)
            config.set('google_analytics', 'analytics.' + key, stream.name)
            wizard = Wizard('google.analytics.import_history')
            wizard.form.date_from = wizard.form.date_to = end
            wizard.form.seo = False
            wizard.form.background = False
            wizard.execute('run')
            day, = Day.find([('date', '=', end)])
            self.assertEqual((day.sessions, day.clicks), (3, 5))
            self.assertEqual(len(day.searches), 1)
            self.assertEqual(len(blocks), 3)
            landing, = Model.get('google.analytics.landing').find()
            assistant, = Model.get('google.analytics.assistant').find()
            conversion, = Model.get('google.analytics.conversion').find()
            self.assertEqual((landing.landing, landing.sessions), ('/ca', 3))
            self.assertEqual(assistant.assistant, 'ChatGPT')
            self.assertEqual(conversion.generate_lead, 3)
            for name in ['page', 'ranking']:
                report, = Model.get('google.analytics.' + name).find([
                        ('date', '=', end)])
                self.assertEqual(report.ctr, 5)
                self.assertAlmostEqual(report.position, 7.3)
            feb, jan = Model.get('google.analytics.month').find()
            self.assertEqual(feb.date, end)
            self.assertEqual((feb.ga_days, feb.seo_days), (1, 1))
            self.assertEqual((feb.sessions, feb.clicks), (3, 5))
            self.assertEqual(jan.ga_days, 0)
            self.assertIsNone(jan.sessions)
