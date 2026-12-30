import logging

from trytond.model import ModelSQL, ModelView, Unique, fields
from trytond.pool import Pool
from trytond.pyson import Eval

from . import reports

logger = logging.getLogger(__name__)
IDENTITY = {'readonly': Eval('id', -1) >= 0}


class Entry:
    property = fields.Many2One('google.analytics.property', "Property",
        required=True, ondelete='CASCADE', states=IDENTITY)
    name = fields.Char("Name", required=True, states=IDENTITY)

    @classmethod
    def __setup__(cls):
        super().__setup__()
        t = cls.__table__()
        cls._order = [('name', 'ASC')]
        cls._sql_constraints.append(('entry_unique',
                Unique(t, t.property, t.name), 'google_analytics.msg_unique'))


class Event(Entry, ModelSQL, ModelView):
    "Event"
    __name__ = 'google.analytics.event'
    category = fields.Char("Category")
    key_event = fields.Boolean("GA4 Key Event", readonly=True)


class Source(Entry, ModelSQL, ModelView):
    "Traffic Source"
    __name__ = 'google.analytics.source'
    assistant = fields.Char("AI Assistant")


class Domain(Entry, ModelSQL, ModelView):
    "Domain"
    __name__ = 'google.analytics.domain'
    test = fields.Boolean("Test Domain")


class Market(Entry, ModelSQL, ModelView):
    "Market"
    __name__ = 'google.analytics.market'
    country = fields.Char("Country", required=True, states=IDENTITY)
    region = fields.Char("Region", states=IDENTITY)
    track = fields.Boolean("Include in Reports")

    @classmethod
    def create(cls, vlist):
        return super().create([dict(values, name=' / '.join(filter(None,
                        (values['country'], values.get('region')))))
                for values in vlist])


class EventCount(ModelSQL, ModelView):
    "Daily Event"
    __name__ = 'google.analytics.event.count'
    day = fields.Many2One('google.analytics.day', "Day", required=True,
        ondelete='CASCADE')
    event = fields.Many2One('google.analytics.event', "Event", required=True,
        ondelete='RESTRICT')
    count = fields.Integer("Event Count", required=True)

    @classmethod
    def __setup__(cls):
        super().__setup__()
        t = cls.__table__()
        cls._order = [('day', 'DESC'), ('count', 'DESC')]
        cls._sql_constraints.append(('count_unique',
                Unique(t, t.day, t.event), 'google_analytics.msg_unique'))


class Discovery:
    """Collect both periods before merging, without replacing user choices."""

    def __init__(self, prop):
        self.prop = prop
        self.entries = {}
        for kind in ('event', 'source', 'domain', 'market'):
            Model = Pool().get('google.analytics.' + kind)
            self.entries[kind] = {r.name: r for r in Model.search([
                        ('property', '=', prop.id)])}
        self.keys = None

    def load_keys(self, client):
        url = ('https://analyticsadmin.googleapis.com/v1beta/properties/'
            + self.prop.property_id + '/keyEvents')
        params = {'pageSize': 200}
        seen = set()
        keys = set()
        try:
            while True:
                response = client.get(url, params=params.copy(), timeout=20,
                    allow_redirects=False)
                response.raise_for_status()
                if response.status_code != 200:
                    raise ValueError('Invalid key event response')
                data = response.json()
                keys.update(item['eventName'] for item in data.get('keyEvents', []))
                token = data.get('nextPageToken')
                if not token:
                    break
                if token in seen:
                    raise ValueError('Repeated page')
                seen.add(token)
                params['pageToken'] = token
        except reports.ERRORS as exc:
            logger.warning('GA4 key events unavailable for property %s (%s)',
                self.prop.id, type(exc).__name__)
            return
        self.keys = keys
        for key in keys:
            self.event(key)

    def event(self, name):
        events = self.entries['event']
        if name not in events:
            events[name] = Pool().get('google.analytics.event')(
                property=self.prop, name=name,
                category=reports.CATEGORIES.get(name))
        return events[name]

    def source(self, name):
        sources = self.entries['source']
        if name not in sources:
            host = name.lower().strip().rstrip('.')
            assistant = next((label for label, domains in reports.AI.items()
                    if any(host == d or host.endswith('.' + d)
                        for d in domains)), None)
            sources[name] = Pool().get('google.analytics.source')(
                property=self.prop, name=name,
                assistant=assistant)
        return sources[name].assistant

    def domain(self, name):
        domains = self.entries['domain']
        if name not in domains:
            domains[name] = Pool().get('google.analytics.domain')(
                property=self.prop, name=name,
                test=name in ('localhost', '127.0.0.1') or name.endswith('.test'))
        return domains[name].test

    def market(self, country, region):
        markets = self.entries['market']
        for part in (None, region):
            name = ' / '.join(filter(None, (country, part)))
            if name not in markets:
                markets[name] = Pool().get('google.analytics.market')(
                    property=self.prop, name=name, country=country,
                    region=part, track=False)

    def save(self):
        for kind, entries in self.entries.items():
            Model = Pool().get('google.analytics.' + kind)
            pending = []
            for name, record in entries.items():
                if kind == 'event' and self.keys is not None:
                    key = name in self.keys
                    if record.id is None or record.key_event != key:
                        record.key_event = key
                        pending.append(record)
                        continue
                if record.id is None:
                    pending.append(record)
            if pending:
                Model.save(pending)
        status = 'ok' if self.keys is not None else 'pending'
        self.prop.__class__.write([self.prop], {'key_status': status})
