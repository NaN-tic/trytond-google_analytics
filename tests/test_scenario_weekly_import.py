import datetime
import json
import tempfile
import unittest
from unittest.mock import patch

from google.auth.transport.requests import AuthorizedSession
from proteus import Model
from requests import Response

from trytond import config
from trytond.model.exceptions import AccessError
from trytond.modules.company.tests.tools import create_company, get_company
from trytond.tests.test_tryton import DB_NAME, drop_db
from trytond.tests.tools import activate_modules, set_user


class TestWeeklyImport(unittest.TestCase):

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
        Week = Model.get('google.analytics.week')
        prop = Property(name='Public site', company=company,
            property_id='12345', hostname='www.example.org',
            search_site='sc-domain:example.org', brand='Example',
            manual_end=datetime.date(2024, 1, 14))
        prop.save()
        prop.click('import_week')
        self.assertEqual(prop.status, 'error')
        self.assertFalse(Week.find())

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
                if 'date' in body.get('dimensions', []):
                    keys = [body['endDate']]
                    if 'query' in body['dimensions']:
                        keys.extend(['erp', 'https://www.example.org/', 'MOBILE'])
                    data = {'rows': [{'keys': keys, 'clicks': 5,
                            'impressions': 100, 'position': 7.3, 'ctr': 0.05}]}
                elif body.get('dimensions'):
                    data = {'rows': [{'keys': ['example ERP'], 'clicks': 3}]}
                else:
                    data = {'rows': [{'clicks': 5, 'impressions': 100,
                            'position': 7.3, 'ctr': 0.05}]}
            else:
                dims = body['dimensions']
                dimension = dims[0]['name'] if dims else None
                if dimension != 'hostName':
                    self.assertIn('www.example.org', str(body['dimensionFilter']))
                current = body['dateRanges'][0]['endDate'] == '2024-01-14'
                rows = []
                if dimension == 'date':
                    keys = [body['dateRanges'][0]['endDate'].replace('-', '')]
                    if len(dims) == 2:
                        keys.append('request_demo')
                    if len(dims) == 6:
                        keys.extend(['Spain', 'Catalonia', 'Referral', 'chatgpt.com', '/ca'])
                    data = {'rowCount': 1, 'rows': [{
                                'dimensionValues': [{'value': k} for k in keys],
                                'metricValues': [{'value': '3'}
                                    for m in body['metrics']]}]}
                    response._content = json.dumps(data).encode()
                    return response
                for key in {
                        'sessionSource': ['chatgpt.com', 'notchatgpt.com'],
                        'eventName': ['generate_lead', 'custom_signup'],
                        'country': ['Spain'],
                        'hostName': ['localhost'],
                        'landingPage': ['/ca/news'],
                        None: [''],
                        }[dimension]:
                    values = [{'value': str(12 if current else 10)}
                        for metric in body['metrics']]
                    if dimension:
                        values = [{'value': '2'} for metric in body['metrics']]
                    rows.append({'dimensionValues': [{'value': key}],
                            'metricValues': values})
                if dimension == 'country':
                    rows[0]['dimensionValues'].append({'value': 'Catalonia'})
                data = {'rowCount': len(rows), 'rows': rows}
            response._content = json.dumps(data).encode()
            return response

        config.add_section('google_analytics')
        self.addCleanup(config.remove_section, 'google_analytics')
        with tempfile.NamedTemporaryFile('w') as stream, patch.object(
                AuthorizedSession, 'post', side_effect=post) as request:
            json.dump(dict(type='authorized_user', refresh_token='test',
                    client_id='test', client_secret='test'), stream)
            stream.flush()
            key = f'{DB_NAME}.{company.id}.12345'
            config.set('google_analytics', 'analytics.' + key, stream.name)
            prop.click('import_week')
            self.assertEqual(prop.status, 'pending')
            week, = Week.find()
            self.assertEqual((week.sessions, week.change, week.ai, week.leads),
                (12, 2, 2, 2))
            Event = Model.get('google.analytics.event')
            signup, = Event.find([('name', '=', 'custom_signup')])
            self.assertTrue(signup.key_event)
            self.assertFalse(signup.category)
            signup.category = 'Contact'
            signup.save()
            market, = Model.get('google.analytics.market').find([
                    ('region', '=', 'Catalonia')])
            market.track = True
            market.save()
            keys_available = False
            config.set('google_analytics', 'search.' + key, stream.name)
            prop.click('import_week')
            self.assertEqual(prop.status, 'ok')
            updated, = Week.find()
            self.assertEqual(updated.id, week.id)
            metrics = {m.name: m for m in updated.metrics}
            self.assertEqual(metrics['Search Console / clicks'].value, 5)
            self.assertEqual(metrics['testViews'].value, 2)
            self.assertEqual(metrics['Event / custom_signup'].value, 2)
            self.assertEqual(metrics['Category / Contact'].value, 4)
            self.assertEqual(metrics['Spain / Catalonia / sessions'].value, 12)
            self.assertEqual(prop.key_status, 'pending')
            self.assertTrue(Event(signup.id).key_event)
            keys_available = True
            Market = Model.get('google.analytics.market')
            manual = Market(property=prop, country='France', track=False)
            manual.save()
            self.assertEqual(manual.name, 'France')
            domain, = Model.get('google.analytics.domain').find()
            domain.test = False
            domain.save()
            self.assertEqual(
                metrics['Search Console / visible / brand'].value, 3)
            Day = Model.get('google.analytics.day')
            prop.date_from = datetime.date(2024, 1, 13)
            prop.date_to = datetime.date(2024, 1, 14)
            prop.save()
            prop.click('import_days')
            prop.click('import_days')
            day, empty = Day.find()
            self.assertEqual(empty.ga_status, 'missing')
            self.assertIsNone(empty.sessions)
            self.assertEqual((day.sessions, day.ai, day.request_demo), (3, 3, 3))
            traffic, = day.traffic
            self.assertEqual(traffic.assistant, 'ChatGPT')
            self.assertEqual(traffic.region, 'Catalonia')
            detail, = day.events
            self.assertEqual((detail.event.name, detail.count), ('request_demo', 3))
            source, = Model.get('google.analytics.source').find([
                    ('name', '=', 'chatgpt.com')])
            source.assistant = None
            source.save()
            prop.click('import_days')
            self.assertEqual(Day(day.id).ai, 0)
            self.assertEqual(len(Day(day.id).events), 1)
            query, = day.searches
            self.assertEqual((query.device, query.ctr), ('MOBILE', 5))
            prop.click('compare')
            result = {m.name: m for m in prop.comparisons}
            self.assertEqual(result['testViews'].value, 0)
            self.assertEqual(result['activeUsers'].value, 12)
            self.assertEqual(result['sessions'].change, 2)
            self.assertEqual(result['sessions'].previous_from,
                datetime.date(2024, 1, 11))
            config.set('google_analytics', 'search.' + key, '')
            prop.click('import_days')
            self.assertEqual(Day(day.id).search_status, 'pending')
            self.assertEqual(Day(day.id).clicks, 5)
            self.assertEqual(len(Day(day.id).searches), 1)
            daily, = Model.get('ir.cron').find([
                    ('active', '=', False),
                    ('method', '=', 'google.analytics.property|import_daily')])
            daily.active = True
            daily.save()
            daily.click('run_once')
            self.assertEqual(len(Day.find()), 12)
            config.set('google_analytics', 'search.' + key, stream.name)
            prop.reload()
            prop.history_from = datetime.date(2023, 10, 1)
            prop.save()
            daily.click('run_once')
            prop.reload()
            self.assertEqual(prop.history_next, datetime.date(2023, 11, 1))
            self.assertEqual(len(Day.find()), 43)
            config.set('google_analytics', 'search.' + key, '')
            prop.click('import_week')
            retained = Week(week.id)
            self.assertEqual(retained.search_status, 'pending')
            self.assertEqual(retained.search_end, datetime.date(2024, 1, 7))
            self.assertEqual({m.name: m.value for m in retained.metrics}[
                    'Search Console / clicks'], 5)
            Cron = Model.get('ir.cron')
            cron, = Cron.find([('active', '=', False),
                    ('method', '=', 'google.analytics.property|import_scheduled')])
            cron.active = True
            cron.save()
            cron.click('run_once')
            self.assertEqual(len(Week.find()), 2)
            request.side_effect = None
            request.return_value = Response()
            request.return_value.status_code = 403
            prop.click('import_week')
            self.assertEqual(prop.status, 'error')
            preserved, = Week.find([('id', '=', week.id)])
            self.assertEqual(preserved.sessions, 12)

        User = Model.get('res.user')
        Group = Model.get('res.group')
        reader = User(name='Reader', login='reader', company=company)
        reader.companies.append(company)
        marketing, = Group.find([('name', '=', 'Marketing')])
        reader.groups.append(marketing)
        reader.save()
        set_user(reader.id)
        self.assertEqual(len(Week.find()), 2)
        self.assertTrue(Week(week.id).metrics)
        self.assertEqual(len(Day.find()), 43)
        with self.assertRaises(AccessError):
            Property(prop.id).click('import_days')
        with self.assertRaises(AccessError):
            Property(prop.id).click('import_week')
        set_user(1)
