from trytond.pool import Pool

from . import analytics, catalog, connection, daily, history, reporting, routes

__all__ = ['register', 'routes']


def register():
    Pool.register(
        connection.Connection,
        connection.SelectStart,
        analytics.Property,
        daily.Property,
        daily.Day,
        catalog.Event,
        catalog.EventCount,
        catalog.Source,
        catalog.Domain,
        catalog.Market,
        daily.Traffic,
        daily.Search,
        daily.Comparison,
        history.Start,
        history.History,
        reporting.Landing,
        reporting.Conversion,
        reporting.Assistant,
        reporting.Page,
        reporting.Ranking,
        reporting.Month,
        analytics.Week,
        analytics.Metric,
        analytics.Cron,
        module='google_analytics', type_='model')
    Pool.register(
        connection.SelectProperty,
        history.ImportHistory,
        module='google_analytics', type_='wizard')
