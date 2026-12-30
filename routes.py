import html
import json
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

import requests
from oauthlib.oauth2 import WebApplicationClient
from werkzeug.utils import redirect

from trytond.protocols.wrappers import Response, with_pool, with_transaction
from trytond.transaction import Transaction, check_access
from trytond.wsgi import app

from . import reports as google
from .connection import SCOPES, SEARCH, TOKEN, base_url

PATH = '/<database_name>/google-analytics'
COOKIE = 'ga_setup'
EXPIRED = 'Enllaç caducat o no vàlid. Torna a iniciar la connexió des de Tryton.'


def page(body, status=200):
    response = Response(f"""<!doctype html><html lang="ca"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Google Analytics · Tryton</title>
<style>body{{font:17px/1.55 system-ui;color:#12364b;max-width:42rem;
margin:6vh auto;padding:1.5rem}}a{{color:#006e78}}code{{display:block;
padding:1rem;background:#edf6f6;overflow-wrap:anywhere;user-select:all}}
button{{background:#006c76;color:white;border:0;border-radius:6px;
padding:.7rem 1rem;font:inherit}}li{{margin:.7rem 0}}input{{font:inherit;
max-width:100%}}</style><main><h1>Google Analytics · Tryton</h1>
{body}</main></html>""", status=status, content_type='text/html; charset=utf-8')
    response.headers['Content-Security-Policy'] = (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self' https://accounts.google.com")
    response.headers['Cache-Control'] = 'no-store'
    # A no-referrer document also sends Origin: null on a form POST.
    # Preserve the origin for this form only, never on Google redirects.
    response.headers['Referrer-Policy'] = 'same-origin'
    return response


def pending(request, pool, ident, field, token):
    origin = urlsplit(base_url())
    if (not token or not token.isascii()
            or request.host_url.rstrip('/') != f'{origin.scheme}://{origin.netloc}'):
        raise ValueError
    Connection = pool.get('google.analytics.connection')
    records = Connection.search([('id', '=', ident), ('status', '=', 'pending')])
    if not records:
        raise ValueError
    Connection.lock(records)
    record, = records
    data = record._load()
    if (data['expires'] < time.time()
            or not secrets.compare_digest(data[field], token)):
        raise ValueError
    with Transaction().set_user(data['user']), check_access():
        User = pool.get('res.user')
        if not User(data['user']).active or not Connection.search([
                    ('id', '=', record.id)]):
            raise ValueError
    return record, data


@app.route(PATH + '/start/<int:ident>/<string:ticket>', methods={'GET'})
@with_pool
@with_transaction(readonly=False)
def start(request, pool, ident, ticket):
    try:
        record, data = pending(request, pool, ident, 'ticket', ticket)
        del data['ticket']
        data['browser'] = secrets.token_urlsafe(32)
        record._store(data)
        response = redirect(base_url() + '/setup', code=303)
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Cache-Control'] = 'no-store'
        response.set_cookie(COOKIE, f"{ident}.{data['browser']}", max_age=900,
            httponly=True, secure=request.is_secure, samesite='Lax',
            path=urlsplit(base_url()).path)
        return response
    except google.ERRORS:
        return page(EXPIRED, 403)


def browser(request, pool):
    ident, token = request.cookies.get(COOKIE, '').split('.', 1)
    return pending(request, pool, int(ident), 'browser', token)


@app.route(PATH + '/setup', methods={'GET', 'POST'})
@with_pool
@with_transaction(readonly=False)
def setup(request, pool):
    try:
        record, data = browser(request, pool)
        if 'state' in data:
            return page(EXPIRED, 403)
    except google.ERRORS:
        return page(EXPIRED, 403)
    uri = base_url() + '/callback'

    def form(error=None):
        notice = (f'<p role="alert"><strong>{error}</strong></p>'
            if error else '')
        return page(f"""<h2>{html.escape(record.name)}</h2>
<p>Empresa · {html.escape(record.company.rec_name)}</p>{notice}
<ol><li>Obre <a href="https://console.cloud.google.com/apis/library"
target="_blank" rel="noopener noreferrer">Google Cloud</a> i activa Google
Analytics Data API i Google Analytics Admin API.
{'Activa també Google Search Console API.' if record.use_search else ''}</li>
<li>Configura el consentiment i crea un
<a href="https://console.cloud.google.com/auth/clients" target="_blank"
rel="noopener noreferrer">client OAuth</a> de tipus <strong>Aplicació web</strong>.
A «URI de redirecció autoritzats», desa aquesta URL exacta.<code>{html.escape(uri)}</code></li>
<li>Descarrega el JSON del client web. Tryton en desarà l’identificador
i xifrarà el secret. El fitxer original es descartarà.</li></ol>
<form method="post" enctype="multipart/form-data">
<label>Credencials JSON<br><input type="file" name="credentials"
accept=".json,application/json" required></label>
<p>Autoritzaràs la consulta del teu correu i la lectura de Google Analytics
{'i Search Console' if record.use_search else ''} per a aquesta empresa.</p>
<button>Importa el JSON i continua amb Google</button></form>""", 400 if error else 200)

    if request.method == 'GET':
        return form()
    if request.headers.get('Origin') != request.host_url.rstrip('/'):
        return page(EXPIRED, 403)
    if not 0 < (request.content_length or 0) <= 65536:
        return form('Selecciona el JSON de credencials de Google (màxim 64 KiB).')
    try:
        payload = json.load(request.files['credentials'].stream)
    except (ValueError, KeyError, RecursionError):
        return form('El fitxer no conté JSON vàlid. Descarrega’l de Google Cloud.')
    if isinstance(payload, dict) and 'installed' in payload:
        return form('Aquest JSON és d’una aplicació d’escriptori. Crea un '
            'client OAuth nou de tipus Aplicació web i descarrega’n el JSON.')
    info = payload.get('web') if isinstance(payload, dict) else None
    if not isinstance(info, dict):
        return form('El fitxer no conté credencials OAuth de tipus Aplicació web.')
    client_id = info.get('client_id')
    secret = info.get('client_secret')
    if not isinstance(client_id, str) or not re.fullmatch(
            r'[\w-]+\.apps\.googleusercontent\.com', client_id):
        return form('Falta un identificador de client de Google vàlid.')
    if not isinstance(secret, str) or not secret.strip():
        return form('Falta el secret del client web. Descarrega el JSON complet.')
    redirects = info.get('redirect_uris')
    if not isinstance(redirects, list) or uri not in redirects:
        return form('El JSON no inclou la URL de retorn de Tryton. Desa la URL '
            'del pas 2 a Google Cloud i torna a descarregar el JSON.')
    client = WebApplicationClient(client_id)
    verifier = client.create_code_verifier(64)
    state = secrets.token_urlsafe(32)
    scopes = SCOPES + ([SEARCH] if record.use_search else [])
    data.update(state=state, verifier=verifier, client_secret=secret,
        client_id=client_id, scopes=scopes)
    record._store(data)
    params = dict(client_id=client_id, redirect_uri=uri, response_type='code',
        access_type='offline', prompt='consent', state=state,
        scope=' '.join(scopes), code_challenge_method='S256',
        code_challenge=client.create_code_challenge(verifier, 'S256'))
    response = redirect('https://accounts.google.com/o/oauth2/v2/auth?'
        + urlencode(params), code=303)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@app.route(PATH + '/callback', methods={'GET'})
@with_pool
@with_transaction(readonly=False)
def callback(request, pool):
    try:
        record, data = browser(request, pool)
        state = request.args.get('state', '')
        if not state or not secrets.compare_digest(data['state'], state):
            return page(EXPIRED, 403)
    except google.ERRORS:
        return page(EXPIRED, 403)
    type(record).write([record], {'sealed': None, 'status': None})
    if request.args.get('error') or not request.args.get('code'):
        return page('Autorització cancel·lada. Pots tornar a Tryton.', 400)
    try:
        response = requests.post(TOKEN, timeout=20, allow_redirects=False,
            data=dict(client_id=data['client_id'],
                client_secret=data['client_secret'], code=request.args['code'],
                grant_type='authorization_code', code_verifier=data['verifier'],
                redirect_uri=base_url() + '/callback'))
        response.raise_for_status()
        result = response.json()
        if (not result.get('refresh_token')
                or not set(data['scopes']).issubset(result['scope'].split())):
            raise ValueError
        info = requests.get('https://openidconnect.googleapis.com/v1/userinfo',
            headers={'Authorization': 'Bearer ' + result['access_token']},
            timeout=20, allow_redirects=False)
        info.raise_for_status()
        user = info.json()
        if user.get('email_verified') is not True:
            raise ValueError
        record._store(dict(client_secret=data['client_secret'],
                refresh_token=result['refresh_token'], scopes=data['scopes']),
            client_id=data['client_id'], email=user['email'], status='catalog')
    except google.ERRORS:
        return page('No s’ha pogut validar el compte. Comprova els permisos '
            'i torna a iniciar la connexió des de Tryton.', 400)
    try:
        record._refresh()
    except google.ERRORS:
        return page('Compte autoritzat. Revisa Google Analytics Admin API '
            'i prem «Actualitza les propietats» a Tryton.')
    return page('Compte connectat. Torna a Tryton, recarrega la fitxa '
        'i prem «Vincula una propietat».')
