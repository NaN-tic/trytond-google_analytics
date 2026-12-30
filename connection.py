import json
import re
import secrets
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests
from cryptography.fernet import Fernet, InvalidToken
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials

from trytond import config
from trytond.exceptions import UserError
from trytond.i18n import gettext
from trytond.model import ModelSQL, ModelView, fields
from trytond.pool import Pool
from trytond.pyson import Bool, Eval
from trytond.transaction import Transaction, check_access, without_check_access
from trytond.wizard import Button, StateTransition, StateView, Wizard

from . import reports as google

TOKEN = 'https://oauth2.googleapis.com/token'
SCOPES = ['openid', 'https://www.googleapis.com/auth/userinfo.email',
    'https://www.googleapis.com/auth/analytics.readonly']
SEARCH = 'https://www.googleapis.com/auth/webmasters.readonly'


def base_url():
    db = Transaction().database.name
    origin = config.get('google_analytics', 'origin.' + db, default='')
    url = urlsplit(origin)
    if (not url.hostname or url.username or url.password
            or url.path.strip('/') or url.query or url.fragment
            or not (url.scheme == 'https' or (url.scheme == 'http'
                    and url.hostname in {'127.0.0.1', 'localhost'}))):
        raise ValueError('Missing trusted origin')
    return origin.rstrip('/') + '/' + quote(db, safe=':') + '/google-analytics'


def cipher():
    path = config.get('google_analytics', 'key_file', default='')
    if not path or Path(path).stat().st_mode & 0o077:
        raise ValueError('Missing or insecure encryption key')
    return Fernet(Path(path).read_bytes().strip())


def catalog(client):
    url = 'https://analyticsadmin.googleapis.com/v1beta/accountSummaries'
    params = {'pageSize': 200}
    result = {}
    seen = set()
    while True:
        response = client.get(url, params=params, timeout=20,
            allow_redirects=False)
        response.raise_for_status()
        data = response.json()
        for account in data.get('accountSummaries', []):
            for prop in account.get('propertySummaries', []):
                key = prop['property'].removeprefix('properties/')
                if key.isascii() and key.isdigit():
                    result[key] = prop['displayName']
        token = data.get('nextPageToken')
        if not token:
            return result
        if token in seen:
            raise ValueError('Repeated Google page')
        seen.add(token)
        params['pageToken'] = token


class Connection(ModelSQL, ModelView):
    "Google Analytics Connection"
    __name__ = 'google.analytics.connection'

    name = fields.Char("Name", required=True)
    company = fields.Many2One('company.company', "Company", required=True,
        ondelete='RESTRICT')
    use_search = fields.Boolean("Request Search Console Access")
    sealed = fields.Text("Encrypted Authorization", readonly=True)
    client_id = fields.Char("Client ID", readonly=True)
    email = fields.Char("Google Account", readonly=True)
    redirect_uri = fields.Function(fields.Char("Redirect URI"), 'get_redirect')
    status = fields.Selection([
            (None, "Not Connected"), ('pending', "Awaiting Authorization"),
            ('connected', "Connected"), ('catalog', "Check Analytics Admin API"),
            ], "Status", readonly=True)
    properties = fields.Text("Available Properties", readonly=True)

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._buttons.update(
            connect={'readonly': Bool(Eval('email'))},
            refresh={'readonly': ~Bool(Eval('email'))},
            revoke={'readonly': ~Bool(Eval('status'))},
            select_property={'readonly': ~Bool(Eval('properties'))})

    @staticmethod
    def default_company():
        return Transaction().context.get('company')

    def get_redirect(self, name):
        try:
            return base_url() + '/callback'
        except ValueError:
            return None

    @classmethod
    def write(cls, *args):
        pairs = iter(args)
        for records, values in zip(pairs, pairs):
            for record in records:
                if (values.get('company', record.company.id) != record.company.id
                        or (record.sealed and bool(values.get('use_search',
                                    record.use_search)) != bool(record.use_search))):
                    raise UserError(gettext('google_analytics.msg_locked'))
        super().write(*args)

    @classmethod
    def copy(cls, records, default=None):
        raise UserError(gettext('google_analytics.msg_locked'))

    @classmethod
    def delete(cls, records):
        if any(c.sealed for c in records):
            raise UserError(gettext('google_analytics.msg_locked'))
        super().delete(records)

    def _binding(self):
        return [base_url(), self.company.id, self.id]

    def _load(self):
        if not self.sealed:
            return {}
        try:
            data = json.loads(cipher().decrypt(self.sealed.encode()))
        except InvalidToken:
            raise ValueError('Wrong installation key') from None
        if data.pop('binding') != self._binding():
            raise ValueError('Wrong installation')
        return data

    def _store(self, data, **values):
        values['sealed'] = cipher().encrypt(json.dumps(
                dict(data, binding=self._binding())).encode()).decode()
        with without_check_access():
            type(self).write([self], values)

    def _session(self, search=False):
        data = self._load()
        if search and SEARCH not in data.get('scopes', []):
            raise ValueError('Missing Search Console access')
        return AuthorizedSession(Credentials(
                token=None, refresh_token=data['refresh_token'],
                token_uri=TOKEN, client_id=self.client_id,
                client_secret=data['client_secret']))

    @classmethod
    @ModelView.button_action('google_analytics.act_connect')
    def connect(cls, records):
        record, = records
        cls.lock(records)
        if record.email:
            raise UserError(gettext('google_analytics.msg_locked'))
        ticket = secrets.token_urlsafe(32)
        try:
            record._store({'ticket': ticket, 'user': Transaction().user,
                    'expires': time.time() + 900}, status='pending')
            return {'type': 'ir.action.url',
                'url': f'{base_url()}/start/{record.id}/{ticket}'}
        except google.ERRORS:
            raise UserError(gettext('google_analytics.msg_key')) from None

    def _refresh(self):
        with self._session() as client:
            items = catalog(client)
        data = self._load()
        data['catalog'] = items
        self._store(data, status='connected', properties='\n'.join(
                f'{name} · {key}' for key, name in items.items()))

    @classmethod
    @ModelView.button
    def refresh(cls, records):
        cls.lock(records)
        for record in records:
            try:
                record._refresh()
            except google.ERRORS:
                raise UserError(gettext('google_analytics.msg_check')) from None

    @classmethod
    @ModelView.button
    def revoke(cls, records):
        record, = records
        cls.lock(records)
        if record.email:
            try:
                result = requests.post('https://oauth2.googleapis.com/revoke',
                    data={'token': record._load()['refresh_token']},
                    timeout=20, allow_redirects=False)
                if result.status_code != 200 and not (
                        result.status_code == 400
                        and result.json().get('error') == 'invalid_token'):
                    raise ValueError('Revocation failed')
            except google.ERRORS:
                raise UserError(gettext('google_analytics.msg_revoke')) from None
        cls.write(records, dict(sealed=None, status=None,
                email=None, client_id=None, properties=None))

    @classmethod
    @ModelView.button_action('google_analytics.act_select')
    def select_property(cls, records):
        record, = records
        if not record.properties:
            raise UserError(gettext('google_analytics.msg_check'))


def selected_connection():
    tx = Transaction()
    Connection = Pool().get('google.analytics.connection')
    with check_access():
        result = Connection.search([
                ('id', '=', tx.context.get('active_id')),
                ('status', '=', 'connected')])
        if (tx.context.get('active_model') != Connection.__name__
                or not result):
            raise UserError(gettext('google_analytics.msg_check'))
        return result[0]


class SelectStart(ModelView):
    "Choose Google Analytics Property"
    __name__ = 'google.analytics.select.start'

    property_id = fields.Selection('get_properties', "Property", required=True)
    hostname = fields.Char("Public Host", required=True)
    search_site = fields.Char("Search Console Site")
    brand = fields.Char("Search Brand")

    @classmethod
    def get_properties(cls):
        if Transaction().context.get('active_model') != 'google.analytics.connection':
            return []
        try:
            items = selected_connection()._load()['catalog']
        except google.ERRORS:
            raise UserError(gettext('google_analytics.msg_check')) from None
        return [(key, f'{name} · {key}') for key, name in items.items()]


class SelectProperty(Wizard):
    "Link Google Analytics Property"
    __name__ = 'google.analytics.select'

    start = StateView('google.analytics.select.start',
        'google_analytics.select_form', [
            Button("Cancel", 'end', 'tryton-cancel'),
            Button("Link Property", 'link', 'tryton-ok', default=True)])
    link = StateTransition()

    def transition_link(self):
        Property = Pool().get('google.analytics.property')
        conn = selected_connection()
        property_id = self.start.property_id
        host = self.start.hostname.strip().lower()
        if not re.fullmatch('[0-9]+', property_id):
            raise UserError(gettext('google_analytics.msg_invalid'))
        try:
            name = conn._load()['catalog'][property_id]
        except google.ERRORS:
            raise UserError(gettext('google_analytics.msg_check')) from None
        with check_access(), Transaction().set_context(active_test=False):
            matches = Property.search([('company', '=', conn.company.id),
                    ('property_id', '=', property_id), ('hostname', '=', host)])
            if matches:
                prop, = matches
                if prop.connection and prop.connection != conn:
                    raise UserError(gettext('google_analytics.msg_locked'))
            else:
                prop = Property(name=name, company=conn.company,
                    property_id=property_id, hostname=host,
                    search_site=self.start.search_site, brand=self.start.brand)
            if prop.search_site and not conn.use_search:
                raise UserError(gettext('google_analytics.msg_search'))
            prop.connection = conn
            prop.save()
        return 'end'
