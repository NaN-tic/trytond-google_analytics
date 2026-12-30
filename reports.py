import datetime as dt
import json
import re
from urllib.parse import quote

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from requests import RequestException

from trytond import config
from trytond.transaction import Transaction

AI = {
    'ChatGPT': ['chatgpt.com', 'chat.openai.com'],
    'Gemini': ['gemini.google.com'],
    'Perplexity': ['perplexity.ai'],
    'Copilot': ['copilot.microsoft.com'],
    'Claude': ['claude.ai'],
    'Grok': ['grok.com'],
    'Mistral': ['chat.mistral.ai'],
    'DeepSeek': ['chat.deepseek.com'],
    }
ERRORS = (GoogleAuthError, RequestException, OSError, ValueError, KeyError,
    TypeError, IndexError, AttributeError, OverflowError)


def session(prop, search=False):
    if prop.connection:
        if prop.company != prop.connection.company:
            raise ValueError("Invalid analytics company")
        return prop.connection._session(search)
    # No paths, JSON credentials or arbitrary token endpoints from RPC.
    source = 'search' if search else 'analytics'
    key = '.'.join((source, Transaction().database.name,
            str(prop.company.id), prop.property_id))
    path = config.get('google_analytics', key, default=None)
    if not path:
        raise ValueError('Missing Google configuration')
    with open(path, encoding='utf8') as stream:
        info = json.load(stream)
    scopes = ['https://www.googleapis.com/auth/' + (
            'webmasters.readonly' if search else 'analytics.readonly')]
    if info.get('type') == 'service_account':
        if info['token_uri'] != 'https://oauth2.googleapis.com/token':
            raise ValueError('Unexpected token endpoint')
        auth = service_account.Credentials.from_service_account_info(
            info, scopes=scopes)
    elif info.get('type') == 'authorized_user':
        auth = Credentials.from_authorized_user_info(info, scopes=scopes)
    else:
        raise ValueError('Invalid credential type')
    return AuthorizedSession(auth)


def report(client, prop, end, discovery, start=None):
    url = ('https://analyticsdata.googleapis.com/v1beta/properties/'
        + prop.property_id + ':runReport')

    def query(metrics, dimension=None, public=True, **filters):
        if public:
            filters['hostName'] = prop.hostname
        expressions = []
        for field, value in filters.items():
            condition = {'fieldName': field}
            if isinstance(value, list):
                condition['inListFilter'] = {'values': value, 'caseSensitive': True}
            else:
                condition['stringFilter'] = {'value': value, 'matchType': 'EXACT'}
            expressions.append({'filter': condition})
        body = {
            'dateRanges': [{'startDate': str(start or end - dt.timedelta(days=6)),
                    'endDate': str(end)}],
            'metrics': [{'name': name} for name in metrics.split()],
            'dimensions': [{'name': d} for d in dimension.split()]
            if dimension else [],
            'limit': '10000',
            }
        if expressions:
            body['dimensionFilter'] = (expressions[0]
                if len(expressions) == 1
                else {'andGroup': {'expressions': expressions}})
        rows = ga_rows(client, url, body)
        result = {}
        for row in rows:
            key = row['dimensionValues'][0]['value'] if dimension else ''
            if dimension == 'country region':
                key = tuple(x['value'] for x in row['dimensionValues'])
            values = [int(x['value']) for x in row['metricValues']]
            if key in result or len(values) != len(body['metrics']):
                raise ValueError('Invalid row')
            result[key] = values
        return result

    users, sessions, views = query(
        'activeUsers sessions screenPageViews')['']
    values = {'activeUsers': users, 'sessions': sessions,
        'screenPageViews': views}
    hosts = query('screenPageViews', 'hostName', public=False)
    values['testViews'] = sum(v[0] for h, v in hosts.items()
        if discovery.domain(h))
    sources = query('sessions', 'sessionSource')
    assistants = []
    values['aiSessions'] = 0
    for src, (count,) in sources.items():
        name = discovery.source(src)
        if name:
            assistants.append(src)
            key = 'AI / source / ' + name
            values[key] = values.get(key, 0) + count
            values['aiSessions'] += count
    if not sources or values['aiSessions'] > sessions:
        raise ValueError('Inconsistent sources')
    if assistants:
        metrics = 'totalUsers engagedSessions screenPageViews'
        totals = query(metrics, sessionSource=assistants)['']
        for key, count in zip(metrics.split(), totals):
            values['AI / ' + key] = count
        paths = query('sessions', 'landingPage', sessionSource=assistants)
        for path, (count,) in paths.items():
            key = 'AI / landing / ' + path.split('?')[0]
            values[key] = values.get(key, 0) + count
    for country, region in query('sessions', 'country region'):
        discovery.market(country, region)
    for area, market in discovery.entries['market'].items():
        if not market.track:
            continue
        filters = {'country': market.country}
        if market.region:
            filters['region'] = market.region
        metrics = 'sessions engagedSessions screenPageViews'
        totals = query(metrics, **filters).get('', [0] * 3)
        for key, count in zip(metrics.split(), totals):
            values[area + ' / ' + key] = count
        organic = query('sessions totalUsers', 'sessionSource',
            sessionDefaultChannelGroup='Organic Search', **filters)
        values[area + ' / organic'] = sum(v[0] for v in organic.values())
        for src, (count, total) in organic.items():
            values[f'{area} / {src} / sessions'] = count
            values[f'{area} / {src} / totalUsers'] = total
    events = query('eventCount', 'eventName')
    for key in EVENTS:
        values[key] = events.get(key, [0])[0]
    for name, (count,) in events.items():
        event = discovery.event(name)
        values['Event / ' + name] = count
        if event.category:
            key = 'Category / ' + event.category
            values[key] = values.get(key, 0) + count
    leads = query('eventCount', 'sessionSource', eventName='generate_lead')
    for src, (count,) in leads.items():
        key = 'generate_lead / ' + (discovery.source(src) or src)
        values[key] = values.get(key, 0) + count
    return values


def search_report(client, prop, end, start=None, daily=False):
    site = quote(prop.search_site, safe='')
    url = ('https://www.googleapis.com/webmasters/v3/sites/'
        + site + '/searchAnalytics/query')
    body = {
        'startDate': str(start or end - dt.timedelta(days=27)),
        'endDate': str(end),
        'type': 'web', 'dataState': 'final', 'aggregationType': 'byPage',
        'dimensionFilterGroups': [{'filters': [
                    {'dimension': 'page', 'operator': 'contains',
                        'expression': 'https://' + prop.hostname + '/'},
                    ]}],
        }
    if prop.search_country:
        body['dimensionFilterGroups'][0]['filters'].append({
                'dimension': 'country', 'expression': prop.search_country.lower()})
    if daily:
        return search_days(client, url, body)
    response = client.post(url, json=body, timeout=30, allow_redirects=False)
    response.raise_for_status()
    row, = response.json()['rows']
    result = {'Search Console / ' + k: round(row[k], 6)
        for k in ('clicks', 'impressions', 'position', 'ctr')}

    if prop.brand:
        body.update(dimensions=['query'], rowLimit=25000)
        response = client.post(url, json=body, timeout=30, allow_redirects=False)
        response.raise_for_status()
        groups = {'brand': 0, 'generic': 0}
        brand = re.sub(r'[\W_]', '', prop.brand.casefold())
        for item in response.json().get('rows', []):
            term = item['keys'][0].casefold()
            if brand and brand in re.sub(r'[\W_]', '', term):
                group = 'brand'
            else:
                group = 'generic'
            groups[group] += int(item['clicks'])
        result.update({'Search Console / visible / ' + k: v
                for k, v in groups.items()})
    return result


def ga_rows(client, url, body):
    offset = 0
    count = None
    while True:
        response = client.post(url, json=dict(body, offset=str(offset)),
            timeout=40, allow_redirects=False)
        response.raise_for_status()
        data = response.json()
        rows = data.get('rows', [])
        metadata = data.get('metadata', {})
        if count is None:
            count = data.get('rowCount', 0)
        if (count != data.get('rowCount', 0)
                or offset + len(rows) > count
                or (not rows and offset < count)
                or metadata.get('dataLossFromOtherRow')
                or metadata.get('samplingMetadatas')
                or metadata.get('subjectToThresholding')):
            raise ValueError('Incomplete report')
        yield from rows
        offset += len(rows)
        if offset == count:
            break


EVENTS = ('generate_lead', 'request_demo', 'request_erp_guide',
    'download_erp_guide')


CATEGORIES = {'generate_lead': 'Contact', 'purchase': 'Sale',
    'page_view': 'Navigation', 'file_download': 'Download'}


def daily_report(client, prop, start, end, discovery):
    url = ('https://analyticsdata.googleapis.com/v1beta/properties/'
        + prop.property_id + ':runReport')
    days = {start + dt.timedelta(days=i): dict(traffic=[])
        for i in range((end - start).days + 1)}
    for dimensions, metrics in [
            ('date', 'activeUsers sessions screenPageViews'),
            ('date eventName', 'eventCount'),
            ('hostName', 'screenPageViews'),
            ('date country region sessionDefaultChannelGroup sessionSource landingPage',
                'sessions')]:
        body = {
            'dateRanges': [{'startDate': str(start), 'endDate': str(end)}],
            'metrics': [{'name': m} for m in metrics.split()],
            'dimensions': [{'name': d} for d in dimensions.split()],
            'orderBys': [{'dimension': {'dimensionName': d}}
                for d in dimensions.split()],
            'dimensionFilter': {'filter': {'fieldName': 'hostName',
                    'stringFilter': {'matchType': 'EXACT',
                        'value': prop.hostname}}},
            'limit': '10000',
            }
        if dimensions == 'hostName':
            del body['dimensionFilter']
        seen = set()
        for row in ga_rows(client, url, body):
            keys = tuple(v['value'] for v in row['dimensionValues'])
            if keys in seen:
                raise ValueError('Duplicate dimensions')
            seen.add(keys)
            if dimensions == 'hostName':
                discovery.domain(keys[0])
                continue
            day = days[dt.datetime.strptime(keys[0], '%Y%m%d').date()]
            values = [int(v['value']) for v in row['metricValues']]
            if dimensions == 'date':
                day['users'], day['sessions'], day['views'] = values
                day.update(ai=0, **dict.fromkeys(EVENTS, 0))
            elif dimensions == 'date eventName':
                discovery.event(keys[1])
                day.setdefault('events', {})[keys[1]] = values[0]
                if keys[1] in EVENTS:
                    day[keys[1]], = values
            else:
                _, country, region, group, source, path = keys
                discovery.market(country, region)
                sessions, = values
                assistant = discovery.source(source)
                if assistant:
                    day['ai'] += sessions
                day['traffic'].append(dict(country=country, region=region,
                        channel=group,
                        source=source, landing=path.split('?')[0],
                        assistant=assistant,
                        sessions=sessions))
    for day in days.values():
        if 'sessions' not in day:
            if day['traffic'] or len(day) > 1:
                raise ValueError('Missing daily totals')
            continue
        if day['ai'] > day['sessions'] or (
                day['sessions'] and not day['traffic']):
            raise ValueError('Incomplete traffic')
    return days


def search_days(client, url, body):
    # Totals include anonymous queries omitted from detailed rows.
    days = {}
    for dims in [['date'], ['date', 'query', 'page', 'device']]:
        offset = 0
        seen = set()
        while True:
            response = client.post(url, json=dict(body, dimensions=dims,
                    rowLimit=25000, startRow=offset), timeout=40,
                allow_redirects=False)
            response.raise_for_status()
            rows = response.json().get('rows', [])
            for row in rows:
                keys = tuple(row['keys'])
                if keys in seen:
                    raise ValueError('Duplicate search row')
                seen.add(keys)
                date = dt.date.fromisoformat(keys[0])
                values = dict(clicks=int(row['clicks']),
                    impressions=int(row['impressions']),
                    ctr=round(row['ctr'] * 100, 4),
                    position=round(row['position'], 4))
                if len(dims) == 1:
                    days[date] = dict(values, searches=[])
                else:
                    _, query, page, device = keys
                    days[date]['searches'].append(dict(values,
                            query=query, page=page, device=device))
            if len(rows) < 25000:
                break
            offset += len(rows)
    return days
