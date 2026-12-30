import datetime as dt
import logging
from decimal import Decimal

from trytond.i18n import gettext
from trytond.model import ModelSQL, ModelView, Unique, fields
from trytond.model.exceptions import ValidationError
from trytond.pool import Pool, PoolMeta

from . import reports as google
from .catalog import Discovery

logger = logging.getLogger(__name__)
DAY = dt.timedelta(days=1)


class Property(metaclass=PoolMeta):
    __name__ = 'google.analytics.property'

    date_from = fields.Date("From")
    date_to = fields.Date("To")
    previous_from = fields.Date("Compare From")
    previous_to = fields.Date("Compare To")
    history_from = fields.Date("Recover History From")
    history_next = fields.Date("Next Historical Day",
        states={'editable': False})
    daily_status = fields.Selection([
            (None, "Not Imported"), ('ok', "Imported"),
            ('pending', "Search Console Pending"), ('error', "GA4 Error"),
            ], "Daily Import", states={'editable': False})
    days = fields.One2Many('google.analytics.day', 'property',
        "Daily History", states={'editable': False})
    comparisons = fields.One2Many('google.analytics.comparison', 'property',
        "Last Comparison", states={'editable': False})

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._buttons.update(import_days={}, compare={}, import_history={})

    @classmethod
    @ModelView.button_action('google_analytics.act_import_history')
    def import_history(cls, records):
        if len(records) != 1:
            raise ValidationError(gettext('google_analytics.msg_history_source'))

    @classmethod
    def write(cls, *args):
        pairs = iter(args)
        updates = []
        for records, values in zip(pairs, pairs):
            if 'history_from' in values:
                values = dict(values, history_next=values['history_from'])
            updates.extend((records, values))
        super().write(*updates)

    @classmethod
    def create(cls, vlist):
        return super().create([dict(v, history_next=v.get('history_from'))
                for v in vlist])

    @classmethod
    def _range(cls, start, end, limit):
        end = end or cls._today() - DAY
        start = start or end - 6 * DAY
        if start > end or end >= cls._today() or (end - start).days >= limit:
            raise ValidationError(gettext('google_analytics.msg_range',
                    limit=limit))
        return start, end

    @classmethod
    @ModelView.button
    def import_days(cls, records):
        cls.lock(records)
        for prop in records:
            start, end = cls._range(prop.date_from, prop.date_to, 31)
            cls._daily(prop, start, end)

    @classmethod
    def import_daily(cls):
        yesterday = cls._today() - DAY
        props = cls.search([('active', '=', True)])
        cls.lock(props)
        for prop in props:
            # Refresh recent data irrespective of the selected manual range.
            start = yesterday - 9 * DAY
            if not cls._daily(prop, start, yesterday):
                continue
            cursor = prop.history_next
            if cursor and cursor < start:
                end = min(start - DAY, cursor + 30 * DAY)
                if cls._daily(prop, cursor, end):
                    cls.write([prop], {'history_next':
                            end + DAY if end + DAY < start else None})
            elif cursor and cursor <= yesterday:
                cls.write([prop], {'history_next': None})

    @classmethod
    def _daily(cls, prop, start, end, *, ga=True, seo=True, refresh=True):
        pool = Pool()
        Day = pool.get('google.analytics.day')
        Traffic = pool.get('google.analytics.traffic')
        Search = pool.get('google.analytics.search')
        days = {start + i * DAY: {} for i in range((end - start).days + 1)}
        if ga:
            try:
                with google.session(prop) as client:
                    discovery = Discovery(prop)
                    discovery.load_keys(client)
                    days = google.daily_report(client, prop, start, end,
                        discovery)
            except google.ERRORS as exc:
                logger.warning('Daily GA4 %s failed (%s)', prop.id,
                    type(exc).__name__)
                cls.write([prop], {'daily_status': 'error'})
                return False
            discovery.save()
        counts = []
        search = {}
        status = 'ok'
        if seo and prop.search_site:
            try:
                with google.session(prop, search=True) as client:
                    search = google.search_report(client, prop, end,
                        start=start, daily=True)
            except google.ERRORS as exc:
                logger.warning('Daily Search Console %s failed (%s)',
                    prop.id, type(exc).__name__)
                status = 'pending'
        existing = {d.date: d for d in Day.search([
                    ('property', '=', prop.id), ('date', '>=', start),
                    ('date', '<=', end)])}
        traffic, queries, refreshed, measured = [], [], [], []
        for date, data in days.items():
            day = existing.get(date) or Day(property=prop, date=date,
                ga_status=None, search_status=None)
            if ga and (refresh or day.ga_status != 'ok'):
                day.ga_status = 'missing'
            if ga and day.ga_status != 'ok' and 'sessions' in data:
                measured.append(day)
                day.ga_status = 'ok'
                for name, count in data.pop('events', {}).items():
                    event = discovery.event(name)
                    counts.append((day, dict(event=event.id, count=count)))
                traffic.extend((day, row) for row in data.pop('traffic'))
                for field, value in data.items():
                    setattr(day, field, value)
            if not prop.search_site:
                day.search_status = 'off'
            if seo and prop.search_site and (refresh or day.search_status != 'ok'):
                day.search_status = 'pending'
                if date in search:
                    result = search[date]
                    refreshed.append(day)
                    queries.extend((day, row) for row in result.pop('searches'))
                    for field, value in result.items():
                        setattr(day, field, value)
                    day.search_status = 'ok'
            existing[date] = day
        Day.save(list(existing.values()))
        for Model, records, lines in [(Traffic, measured, traffic),
                (pool.get('google.analytics.event.count'), measured, counts),
                (Search, refreshed, queries)]:
            ids = [r.id for r in records]
            if ids:
                Model.delete(Model.search([('day', 'in', ids)]))
            if lines:
                Model.create([dict(row, day=d.id) for d, row in lines])
        cls.write([prop], {'daily_status': status})
        return status == 'ok'

    @classmethod
    @ModelView.button
    def compare(cls, records):
        Comparison = Pool().get('google.analytics.comparison')
        cls.lock(records)
        for prop in records:
            start, end = cls._range(prop.date_from, prop.date_to, 366)
            previous_end = prop.previous_to or start - DAY
            previous_start = prop.previous_from or previous_end - (end - start)
            cls._range(previous_start, previous_end, 366)
            try:
                with google.session(prop) as client:
                    discovery = Discovery(prop)
                    discovery.load_keys(client)
                    now = google.report(client, prop, end, discovery, start)
                    old = google.report(client, prop, previous_end, discovery,
                        previous_start)
            except google.ERRORS:
                raise ValidationError(gettext(
                        'google_analytics.msg_compare')) from None
            if prop.search_site:
                try:
                    with google.session(prop, search=True) as client:
                        current = google.search_report(client, prop, end, start)
                        prior = google.search_report(client, prop,
                            previous_end, previous_start)
                    now.update(current)
                    old.update(prior)
                except google.ERRORS:
                    raise ValidationError(gettext(
                            'google_analytics.msg_search_compare')) from None
            discovery.save()
            rows = []
            for name in sorted(now.keys() | old.keys()):
                value = Decimal(str(now.get(name, 0)))
                previous = Decimal(str(old.get(name, 0)))
                rows.append(dict(property=prop.id, name=name,
                        date_from=start, date_to=end,
                        previous_from=previous_start, previous_to=previous_end,
                        value=value, previous=previous, change=value - previous))
            Comparison.delete(list(prop.comparisons))
            Comparison.create(rows)


class SearchMetrics:
    clicks = fields.Integer("Clicks")
    impressions = fields.Integer("Impressions")
    ctr = fields.Float("CTR (%)", digits=(16, 4))
    position = fields.Float("Position", digits=(16, 4))


class Day(SearchMetrics, ModelSQL, ModelView):
    "Daily History"
    __name__ = 'google.analytics.day'

    property = fields.Many2One('google.analytics.property', "Property",
        required=True, ondelete='RESTRICT')
    date = fields.Date("Date", required=True)
    ga_status = fields.Selection([
            (None, "Not Imported"),
            ('ok', "Imported"), ('missing', "No GA4 row (previous data retained)"),
            ], "GA4")
    users = fields.Integer("Active Users")
    sessions = fields.Integer("Sessions")
    views = fields.Integer("Page Views")
    ai = fields.Integer("AI Sessions")
    generate_lead = fields.Integer("GA4 Leads")
    request_demo = fields.Integer("Demo Requests")
    request_erp_guide = fields.Integer("Guide Requests")
    download_erp_guide = fields.Integer("Guide Downloads")
    search_status = fields.Selection([
            (None, "Not Imported"),
            ('off', "Not Configured"), ('ok', "Imported"),
            ('pending', "No Final Data or Pending (previous data retained)"),
            ], "Search Console")
    events = fields.One2Many('google.analytics.event.count', 'day', "Events",
        readonly=True)
    traffic = fields.One2Many('google.analytics.traffic', 'day', "Traffic")
    searches = fields.One2Many('google.analytics.search', 'day',
        "Search Queries")

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._order = [('date', 'DESC'), ('property', 'ASC')]
        t = cls.__table__()
        cls._sql_constraints.append(('day_unique',
                Unique(t, t.property, t.date), 'google_analytics.msg_unique'))

    def get_rec_name(self, name):
        return f'{self.date} · {self.property.rec_name}'


class Traffic(ModelSQL, ModelView):
    "Traffic"
    __name__ = 'google.analytics.traffic'

    day = fields.Many2One('google.analytics.day', "Day", required=True,
        ondelete='CASCADE')
    country = fields.Char("Country")
    region = fields.Char("Region")
    channel = fields.Char("Channel")
    source = fields.Char("Source")
    landing = fields.Char("Landing Page")
    assistant = fields.Char("AI Assistant")
    sessions = fields.Integer("Sessions")


class Search(SearchMetrics, ModelSQL, ModelView):
    "Search Queries"
    __name__ = 'google.analytics.search'

    day = fields.Many2One('google.analytics.day', "Day", required=True,
        ondelete='CASCADE')
    query = fields.Char("Query")
    page = fields.Char("URL")
    device = fields.Char("Device")


class Comparison(ModelSQL, ModelView):
    "Last Comparison"
    __name__ = 'google.analytics.comparison'

    property = fields.Many2One('google.analytics.property', "Property",
        required=True, ondelete='RESTRICT')
    date_from = fields.Date("From")
    date_to = fields.Date("To")
    previous_from = fields.Date("Compare From")
    previous_to = fields.Date("Compare To")
    name = fields.Char("Indicator")
    previous = fields.Numeric("Previous")
    value = fields.Numeric("Current")
    change = fields.Numeric("Change")
