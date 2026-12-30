from sql import Null
from sql.aggregate import Count, Min, Sum
from sql.conditionals import Case
from sql.functions import DateTrunc

from trytond.model import ModelSQL, ModelView, fields
from trytond.pool import Pool

from .daily import SearchMetrics


class Report:
    property = fields.Many2One('google.analytics.property', "Property")
    date = fields.Date("Date")

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._order = [('date', 'DESC'), ('property', 'ASC')]

    def get_rec_name(self, name):
        return f'{self.date} · {self.property.rec_name}'


class TrafficReport(Report):
    sessions = fields.Integer("Sessions")

    @classmethod
    def table_query(cls):
        pool = Pool()
        day = pool.get('google.analytics.day').__table__()
        traffic = pool.get('google.analytics.traffic').__table__()
        dimension = getattr(traffic, cls.dimension)
        return day.join(traffic, condition=day.id == traffic.day).select(
            Min(traffic.id).as_('id'), day.property, day.date,
            dimension, Sum(traffic.sessions).as_('sessions'),
            where=(day.ga_status == 'ok') & (dimension != Null),
            group_by=[day.property, day.date, dimension])


class Landing(TrafficReport, ModelSQL, ModelView):
    "Landing Pages"
    __name__ = 'google.analytics.landing'
    dimension = 'landing'
    landing = fields.Char("Landing Page")


class Assistant(TrafficReport, ModelSQL, ModelView):
    "AI Traffic"
    __name__ = 'google.analytics.assistant'
    dimension = 'assistant'
    assistant = fields.Char("AI Assistant")


class Conversion(Report, ModelSQL, ModelView):
    "Conversions"
    __name__ = 'google.analytics.conversion'

    generate_lead = fields.Integer("GA4 Leads")
    request_demo = fields.Integer("Demo Requests")
    request_erp_guide = fields.Integer("Guide Requests")
    download_erp_guide = fields.Integer("Guide Downloads")

    @classmethod
    def table_query(cls):
        day = Pool().get('google.analytics.day').__table__()
        return day.select(day.id, day.property, day.date, day.generate_lead,
            day.request_demo, day.request_erp_guide, day.download_erp_guide,
            where=day.ga_status == 'ok')


def search_metrics(clicks, impressions, position):
    total = Sum(impressions)
    return [
        Sum(clicks).as_('clicks'), total.as_('impressions'),
        Case((total > 0, Sum(clicks) * 100.0 / total)).as_('ctr'),
        Case((total > 0, Sum(position * impressions) / total)).as_('position'),
        ]


class SearchReport(Report, SearchMetrics):
    @classmethod
    def table_query(cls):
        pool = Pool()
        day = pool.get('google.analytics.day').__table__()
        line = pool.get('google.analytics.search').__table__()
        dimension = getattr(line, cls.dimension)
        return day.join(line, condition=day.id == line.day).select(
            Min(line.id).as_('id'), day.property, day.date, dimension,
            *search_metrics(line.clicks, line.impressions, line.position),
            where=day.search_status == 'ok',
            group_by=[day.property, day.date, dimension])


class Page(SearchReport, ModelSQL, ModelView):
    "Pages"
    __name__ = 'google.analytics.page'
    dimension = 'page'
    page = fields.Char("URL")


class Ranking(SearchReport, ModelSQL, ModelView):
    "Rankings"
    __name__ = 'google.analytics.ranking'
    dimension = 'query'
    query = fields.Char("Query")


class Month(Report, SearchMetrics, ModelSQL, ModelView):
    "Monthly Reports"
    __name__ = 'google.analytics.month'

    date = fields.Date("Month")
    ga_days = fields.Integer("GA4 Days")
    seo_days = fields.Integer("Search Console Days")
    sessions = fields.Integer("Sessions")
    views = fields.Integer("Page Views")
    ai = fields.Integer("AI Sessions")
    generate_lead = fields.Integer("GA4 Leads")

    @classmethod
    def table_query(cls):
        day = Pool().get('google.analytics.day').__table__()
        month = cls.date.sql_cast(DateTrunc('month', day.date))
        ga = day.ga_status == 'ok'
        seo = day.search_status == 'ok'
        # Source totals include queries hidden from the detailed search rows.
        return day.select(
            Min(day.id).as_('id'), day.property, Min(month).as_('date'),
            Count(Case((ga, day.id))).as_('ga_days'),
            Count(Case((seo, day.id))).as_('seo_days'),
            Sum(Case((ga, day.sessions))).as_('sessions'),
            Sum(Case((ga, day.views))).as_('views'),
            Sum(Case((ga, day.ai))).as_('ai'),
            Sum(Case((ga, day.generate_lead))).as_('generate_lead'),
            *search_metrics(Case((seo, day.clicks)),
                Case((seo, day.impressions)), Case((seo, day.position))),
            group_by=[day.property, month])
