import datetime as dt
import logging
import re
from decimal import Decimal
from zoneinfo import ZoneInfo

from sql import Null

from trytond.i18n import gettext
from trytond.model import DeactivableMixin, ModelSQL, ModelView, Unique, fields
from trytond.model.exceptions import ValidationError
from trytond.pool import Pool, PoolMeta
from trytond.pyson import Eval
from trytond.transaction import Transaction

from . import reports as google
from .catalog import Discovery

logger = logging.getLogger(__name__)
WEEK = dt.timedelta(weeks=1)


class Property(DeactivableMixin, ModelSQL, ModelView):
    "Google Analytics Property"
    __name__ = 'google.analytics.property'

    name = fields.Char("Name", required=True)
    company = fields.Many2One('company.company', "Company", required=True,
        ondelete='RESTRICT')
    connection = fields.Many2One('google.analytics.connection',
        "Google Connection", ondelete='RESTRICT',
        domain=[('company', '=', Eval('company', -1))], depends=['company'])
    property_id = fields.Char("GA4 Property ID", required=True)
    hostname = fields.Char("Public Host", required=True)
    search_site = fields.Char("Search Console Site")
    brand = fields.Char("Search Brand")
    search_country = fields.Char("Search Country (ISO alpha-3)", size=3)
    key_status = fields.Selection([
            (None, "Not Imported"), ('ok', "Imported"),
            ('pending', "Pending")], "GA4 Key Events", readonly=True)
    manual_end = fields.Date("Sunday for Manual Import")
    status = fields.Selection([
            (None, "Not Imported"), ('ok', "Imported"),
            ('pending', "Search Console Pending"), ('error', "GA4 Error"),
            ], "Last Attempt", states={'editable': False})
    weeks = fields.One2Many('google.analytics.week', 'property', "History",
        states={'editable': False})

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._buttons.update(import_week={})
        t = cls.__table__()
        cls._sql_constraints.append(('property_unique',
                Unique(t, t.company, t.property_id, t.hostname),
                'google_analytics.msg_unique'))

    @classmethod
    def __register__(cls, module_name):
        table = cls.__table_handler__(module_name)
        migrate = not table.column_exist('search_country')
        super().__register__(module_name)
        if migrate:
            # Search Console was previously restricted to Spain.
            t = cls.__table__()
            Transaction().connection.cursor().execute(*t.update(
                    [t.search_country], ['esp'], where=t.search_site != Null))

    @staticmethod
    def default_company():
        return Transaction().context.get('company')

    @classmethod
    def validate(cls, records):
        super().validate(records)
        for record in records:
            host = record.hostname
            site = record.search_site
            if (not re.fullmatch('[0-9]+', record.property_id)
                    or not re.fullmatch(r'[a-z0-9-]+(\.[a-z0-9-]+)+', host)
                    or (site and site != f'https://{host}/'
                        and not (site.startswith('sc-domain:')
                            and ('.' + host).endswith('.' + site[10:])))
                    or (record.search_country and not re.fullmatch(
                            '[a-zA-Z]{3}', record.search_country))
                    or (record.manual_end and (
                            record.manual_end.weekday() != 6
                            or record.manual_end >= cls._today()))):
                raise ValidationError(gettext('google_analytics.msg_invalid'))

    @classmethod
    def write(cls, *args):
        pairs = iter(args)
        for records, values in zip(pairs, pairs):
            sources = {'company', 'property_id', 'hostname', 'search_site',
                'brand', 'search_country'}
            for key in sources.intersection(values):
                for record in records:
                    current = getattr(record, key)
                    if key == 'company':
                        current = current.id
                    if (current != values[key] and (record.weeks
                            or record.days or record.comparisons)):
                        raise ValidationError(gettext(
                                'google_analytics.msg_history'))
        super().write(*args)

    @staticmethod
    def _today():
        return dt.datetime.now(ZoneInfo('Europe/Madrid')).date()

    @classmethod
    @ModelView.button
    def import_week(cls, records):
        cls._import(records, manual=True)

    @classmethod
    def import_scheduled(cls):
        cls._import(cls.search([('active', '=', True)]), manual=False)

    @classmethod
    def _import(cls, records, manual):
        today = cls._today()
        last = today - dt.timedelta(days=today.weekday() + 1)
        cls.lock(records)
        for prop in records:
            end = (prop.manual_end if manual else None) or last
            try:
                with google.session(prop) as client:
                    discovery = Discovery(prop)
                    discovery.load_keys(client)
                    now = google.report(client, prop, end, discovery)
                    before = google.report(client, prop, end - WEEK, discovery)
            except google.ERRORS as exc:
                logger.warning('GA4 property %s failed (%s)', prop.id,
                    type(exc).__name__)
                cls.write([prop], {'status': 'error'})
                continue
            discovery.save()
            status = 'ok'
            if prop.search_site:
                try:
                    with google.session(prop, search=True) as client:
                        current = google.search_report(client, prop, end - WEEK)
                        prior = google.search_report(client, prop, end - 5 * WEEK)
                    now.update(current)
                    before.update(prior)
                except google.ERRORS as exc:
                    logger.warning('Search Console property %s pending (%s)',
                        prop.id, type(exc).__name__)
                    status = 'pending'
            cls._save_week(prop, end, now, before, status)

    @classmethod
    def _save_week(cls, prop, end, now, before, status):
        Week = Pool().get('google.analytics.week')
        Metric = Pool().get('google.analytics.metric')
        matches = Week.search([
                ('property', '=', prop.id), ('end_date', '=', end)])
        week = matches[0] if matches else Week(property=prop, end_date=end)
        week.start_date = end - dt.timedelta(days=6)
        week.users = now['activeUsers']
        week.sessions = now['sessions']
        week.change = now['sessions'] - before['sessions']
        week.views = now['screenPageViews']
        week.ai = now['aiSessions']
        week.leads = now['generate_lead']
        week.search_status = status if prop.search_site else 'off'
        if prop.search_site and status == 'ok':
            week.search_end = end - WEEK
        week.save()
        existing = {m.name: m for m in week.metrics}
        metrics = []
        for name in sorted(now.keys() | before.keys()):
            metric = existing.pop(name, None) or Metric(week=week, name=name)
            metric.value = Decimal(str(now.get(name, 0)))
            metric.previous = Decimal(str(before.get(name, 0)))
            metric.change = metric.value - metric.previous
            metrics.append(metric)
        Metric.save(metrics)
        Metric.delete([m for m in existing.values()
                if not (status == 'pending'
                    and m.name.startswith('Search Console / '))])
        cls.write([prop], {'status': status})


class Week(ModelSQL, ModelView):
    "Google Analytics Week"
    __name__ = 'google.analytics.week'

    property = fields.Many2One('google.analytics.property', "Property",
        required=True, ondelete='RESTRICT')
    start_date = fields.Date("From", required=True)
    end_date = fields.Date("To", required=True)
    users = fields.Integer("Active Users")
    sessions = fields.Integer("Sessions")
    change = fields.Integer("Session Change")
    views = fields.Integer("Page Views")
    ai = fields.Integer("AI Sessions")
    leads = fields.Integer("GA4 Leads")
    search_status = fields.Selection([
            ('off', "Not Configured"), ('ok', "Imported"),
            ('pending', "Pending (previous data retained)"),
            ], "Search Console")
    search_end = fields.Date("Search Console Through")
    metrics = fields.One2Many('google.analytics.metric', 'week', "Comparison")

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._order = [('end_date', 'DESC'), ('property', 'ASC')]
        t = cls.__table__()
        cls._sql_constraints.append(('week_unique',
                Unique(t, t.property, t.end_date),
                'google_analytics.msg_unique'))

    def get_rec_name(self, name):
        return f'{self.property.rec_name} · {self.end_date}'


class Metric(ModelSQL, ModelView):
    "Google Analytics Metric"
    __name__ = 'google.analytics.metric'

    week = fields.Many2One('google.analytics.week', "Week",
        required=True, ondelete='CASCADE')
    name = fields.Char("Indicator", required=True)
    previous = fields.Numeric("Previous", required=True)
    value = fields.Numeric("Current", required=True)
    change = fields.Numeric("Change", required=True)

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._order = [('name', 'ASC')]
        t = cls.__table__()
        cls._sql_constraints.append(('metric_unique', Unique(t, t.week, t.name),
                'google_analytics.msg_unique'))


class Cron(metaclass=PoolMeta):
    __name__ = 'ir.cron'

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls.method.selection.append((
                'google.analytics.property|import_scheduled',
                "Import Google Analytics Weeks"))
        cls.method.selection.append((
                'google.analytics.property|import_daily',
                "Import Daily Google Analytics"))
