from trytond.exceptions import UserError
from trytond.i18n import gettext
from trytond.model import ModelSQL, ModelView, fields
from trytond.pool import Pool
from trytond.pyson import Eval
from trytond.transaction import Transaction, check_access
from trytond.wizard import Button, StateAction, StateView, Wizard

from .daily import DAY


class Options:
    date_from = fields.Date("From", required=True)
    date_to = fields.Date("To", required=True)
    ga = fields.Boolean("Google Analytics 4")
    seo = fields.Boolean("Search Console")
    refresh = fields.Boolean("Update Existing Data")
    background = fields.Boolean("Run in Background")


class Start(Options, ModelView):
    "Import History"
    __name__ = 'google.analytics.history.start'

    property = fields.Many2One('google.analytics.property', "Property",
        required=True, domain=[('active', '=', True)])

    @fields.depends('property')
    def on_change_property(self):
        self.seo = bool(self.property and self.property.search_site)


class History(Options, ModelSQL, ModelView):
    "Import Log"
    __name__ = 'google.analytics.history'

    property = fields.Many2One('google.analytics.property', "Property",
        required=True, ondelete='RESTRICT')
    state = fields.Selection([
            ('queued', "Queued"), ('ga_error', "GA4 Error"),
            ('seo_error', "Search Console Error"), ('done', "Completed"),
            ('inactive', "Inactive Property"),
            ], "Status", required=True)
    next_day = fields.Date("Next Day")
    processed = fields.Integer("Days Processed")
    total = fields.Integer("Total Days")
    missing_ga = fields.Integer("Days Without GA4 Data")
    missing_seo = fields.Integer("Days Without Search Console Data")

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._order = [('id', 'DESC')]
        cls._buttons.update(resume={
                'invisible': Eval('state').in_(['queued', 'done'])})

    def get_rec_name(self, name):
        return f'{self.property.rec_name} · {self.date_from} – {self.date_to}'

    @classmethod
    @ModelView.button
    def resume(cls, records):
        cls.lock(records)
        for job in records:
            if job.state in ('ga_error', 'seo_error', 'inactive'):
                cls.write([job], {'state': 'queued'})
                job._dispatch()

    def _dispatch(self):
        if self.background:
            with Transaction().set_context(queue_name='google_analytics'):
                self.__class__.__queue__._process(self)
        else:
            self._process()

    def _process(self):
        pool = Pool()
        Property = pool.get('google.analytics.property')
        Day = pool.get('google.analytics.day')
        self.lock()
        if self.state != 'queued':
            return
        prop = self.property
        prop.lock()
        with check_access():
            pool.get('ir.model.access').check(Property.__name__, 'write')
            Property.read([prop.id], ['id'])
        if not prop.active or (self.seo and not prop.search_site):
            self.state = 'inactive'
            self.save()
            return
        start = self.next_day
        end = min(start + 30 * DAY, self.date_to)
        if not Property._daily(prop, start, end, ga=self.ga,
                seo=self.seo, refresh=self.refresh):
            self.state = ('ga_error' if prop.daily_status == 'error'
                else 'seo_error')
            self.save()
            return
        days = Day.search([('property', '=', prop.id),
                ('date', '>=', start), ('date', '<=', end)])
        if self.ga:
            self.missing_ga += sum(d.ga_status != 'ok' for d in days)
        if self.seo:
            self.missing_seo += sum(d.search_status != 'ok' for d in days)
        self.processed += (end - start).days + 1
        self.next_day = end + DAY if end < self.date_to else None
        if not self.next_day:
            self.state = 'done'
        self.save()
        if self.next_day:
            self._dispatch()


class ImportHistory(Wizard):
    "Import History"
    __name__ = 'google.analytics.import_history'

    start = StateView('google.analytics.history.start',
        'google_analytics.history_start', [
            Button("Cancel", 'end', 'tryton-cancel'),
            Button("Import", 'run', 'tryton-ok', default=True)])
    run = StateAction('google_analytics.act_history')

    def default_start(self, fields):
        Property = Pool().get('google.analytics.property')
        context = Transaction().context
        domain = [('active', '=', True)]
        if context.get('active_model') == Property.__name__:
            domain.append(('id', '=', context.get('active_id')))
        with check_access():
            props = Property.search(domain, limit=2)
        prop = props[0] if len(props) == 1 else None
        end = Property._today() - DAY
        return dict(property=prop.id if prop else None,
            date_from=end - 29 * DAY, date_to=end, ga=True,
            seo=bool(prop and prop.search_site), refresh=False, background=True)

    def do_run(self, action):
        pool = Pool()
        History = pool.get('google.analytics.history')
        Property = pool.get('google.analytics.property')
        form = self.start
        with check_access():
            pool.get('ir.model.access').check(Property.__name__, 'write')
            props = Property.search([('active', '=', True),
                    ('id', '=', form.property.id if form.property else None)])
        if not props:
            raise UserError(gettext('google_analytics.msg_history_source'))
        prop, = props
        if (not (form.ga or form.seo)
                or (form.seo and not prop.search_site)):
            raise UserError(gettext('google_analytics.msg_history_source'))
        if (not form.date_from or not form.date_to
                or form.date_from > form.date_to
                or form.date_to >= prop._today()):
            raise UserError(gettext('google_analytics.msg_history_dates'))
        total = (form.date_to - form.date_from).days + 1
        if total > 31 and not form.background:
            raise UserError(gettext('google_analytics.msg_background'))
        job, = History.create([dict(property=prop.id,
                    date_from=form.date_from, date_to=form.date_to,
                    ga=form.ga, seo=form.seo, refresh=form.refresh,
                    background=form.background, state='queued',
                    next_day=form.date_from, processed=0, total=total,
                    missing_ga=0, missing_seo=0)])
        job._dispatch()
        return action, {'res_id': [job.id]}
