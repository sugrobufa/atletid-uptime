#!/usr/bin/env python3
"""Check AtletID from Cloud.ru and confirm outages from independent networks."""
from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

TARGET = 'https://atletid.ru/api/health'
USER_AGENT = 'AtletID-external-monitor/2.0'
GLOBALPING = 'https://api.globalping.io/v1/measurements'
TELEGRAM_HOST = 'api.telegram.org'
RETRY_INTERVALS = (60, 300, 900, 1800)
MSK = dt.timezone(dt.timedelta(hours=3))


class MonitorError(Exception):
    """Fixed diagnostic codes that do not contain response bodies or credentials."""


class DeliveryError(MonitorError):
    def __init__(self, code, retry_after=0):
        super().__init__(code)
        self.retry_after = max(0, min(retry_after, 86400)) if type(retry_after) is int else 0


def iso(now):
    return dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat()


def display_time(now):
    return dt.datetime.fromtimestamp(now, MSK).strftime('%d.%m.%Y %H:%M МСК')


def valid_health(body):
    try:
        document = json.loads(body)
    except (ValueError, UnicodeError):
        return False
    return isinstance(document, dict) and document.get('ok') is True


def network_reason(error):
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, TimeoutError):
        return 'timeout'
    if isinstance(reason, ssl.SSLError):
        return 'tls_error'
    if isinstance(reason, socket.gaierror):
        return 'dns_error'
    if isinstance(reason, ConnectionRefusedError):
        return 'connection_refused'
    return 'network_error'


def probe_once(url=TARGET, opener=urllib.request.urlopen):
    request = urllib.request.Request(url, headers={
        'User-Agent': USER_AGENT, 'Cache-Control': 'no-cache', 'Accept': 'application/json',
    })
    try:
        with opener(request, timeout=12) as response:
            if response.status != 200:
                return {'ok': False, 'reason': 'http_' + str(response.status)}
            if response.geturl() != url:
                return {'ok': False, 'reason': 'unexpected_redirect'}
            raw = response.read(65537)
            if len(raw) > 65536:
                return {'ok': False, 'reason': 'response_too_large'}
            ok = valid_health(raw)
            return {'ok': ok, 'reason': 'http_200_ok' if ok else 'health_not_ok'}
    except urllib.error.HTTPError as error:
        return {'ok': False, 'reason': 'http_' + str(error.code)}
    except (OSError, http.client.HTTPException) as error:
        return {'ok': False, 'reason': network_reason(error)}


def probe(check=probe_once, sleep=time.sleep):
    first = check()
    if first['ok']:
        return {**first, 'attempts': 1}
    sleep(20)
    return {**check(), 'attempts': 2}


def witness_verdict(measurement):
    if not isinstance(measurement, dict) or measurement.get('status') != 'finished':
        return 'inconclusive'
    results = measurement.get('results')
    if not isinstance(results, list):
        return 'inconclusive'
    failures = set()
    for entry in results:
        if not isinstance(entry, dict):
            continue
        location, result = entry.get('probe'), entry.get('result')
        if not isinstance(location, dict) or not isinstance(result, dict):
            continue
        country, asn = location.get('country'), location.get('asn')
        if country not in ('RU', 'DE') or type(asn) is not int or asn <= 0:
            continue
        if result.get('status') == 'failed' and result.get('failureSource') in ('target', 'resolver'):
            failures.add((country, asn))
        if result.get('status') != 'finished':
            continue
        tls = result.get('tls')
        code = result.get('statusCode')
        if not isinstance(tls, dict) or type(code) is not int:
            continue
        if tls.get('authorized') is False or 300 <= code <= 599:
            failures.add((country, asn))
        elif tls.get('authorized') is True and code == 200 and not result.get('truncated'):
            body = result.get('rawBody')
            if isinstance(body, str):
                if valid_health(body):
                    return 'up'
                failures.add((country, asn))
    russian = {asn for country, asn in failures if country == 'RU'}
    german = {asn for country, asn in failures if country == 'DE'}
    return 'down' if russian and german and len(russian | german) >= 2 else 'inconclusive'


def confirm_external(opener=urllib.request.urlopen, sleep=time.sleep, clock=time.monotonic):
    payload = {
        'type': 'http', 'target': 'atletid.ru', 'timeout': 10,
        'locations': [{'country': 'RU', 'limit': 2}, {'country': 'DE', 'limit': 1}],
        'measurementOptions': {
            'protocol': 'HTTPS',
            'request': {'method': 'GET', 'path': '/api/health', 'headers': {
                'User-Agent': USER_AGENT, 'Accept': 'application/json', 'Cache-Control': 'no-cache',
            }},
        },
    }
    request = urllib.request.Request(GLOBALPING, data=json.dumps(payload).encode(),
                                     headers={'Content-Type': 'application/json'})
    deadline = clock() + 25
    try:
        with opener(request, timeout=6) as response:
            created = json.loads(response.read(65536))
        measurement_id = created.get('id') if isinstance(created, dict) else None
        if not isinstance(measurement_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', measurement_id):
            return 'inconclusive'
        while deadline - clock() > 1:
            sleep(1)
            with opener(GLOBALPING + '/' + measurement_id, timeout=min(5, deadline - clock())) as response:
                result = json.loads(response.read(262144))
            if not isinstance(result, dict) or result.get('status') != 'in-progress':
                return witness_verdict(result)
    except (OSError, ValueError, http.client.HTTPException):
        pass
    return 'inconclusive'


def check_site(primary=probe, witness=confirm_external, recheck=probe_once):
    local = primary()
    if local['ok']:
        return {**local, 'verdict': 'up'}
    external = witness()
    if external != 'down':
        return {**local, 'verdict': 'inconclusive', 'external': external}
    final = recheck()
    return {**final, 'attempts': local['attempts'] + 1,
            'verdict': 'up' if final['ok'] else 'down', 'external': external}


def initial_state():
    return {'schema': 2, 'target': TARGET, 'status': None, 'events': []}


class FileStore:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        try:
            state = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return initial_state()
        except (ValueError, UnicodeError):
            raise MonitorError('invalid_monitor_state') from None
        if (not isinstance(state, dict) or state.get('schema') != 2 or state.get('target') != TARGET
                or state.get('status') not in (None, 'up', 'down') or not isinstance(state.get('events'), list)
                or len(state['events']) > 101 or any(not isinstance(event, dict) for event in state['events'])):
            raise MonitorError('invalid_monitor_state')
        return state

    def save(self, state):
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent,
                                             prefix='.uptime-', delete=False) as file:
                temp_path = Path(file.name)
                json.dump(state, file, ensure_ascii=False, indent=2)
                file.write('\n')
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, self.path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)


def observe(state, result, now):
    state['last_check_at'], state['last_probe'] = iso(now), result
    verdict, previous = result['verdict'], state['status']
    if verdict == 'inconclusive' or verdict == previous:
        return
    state['status'], state['last_transition_at'] = verdict, iso(now)
    last = state['events'][-1] if state['events'] else None
    if last and last['status'] == 'pending':
        last['status'] = 'superseded'
    if verdict == 'up':
        if not last or last['kind'] != 'down' or last['status'] != 'sent':
            return
        text = ('✅ AtletID снова доступен\n' + display_time(now)
                + '\n' + TARGET + ' отвечает HTTP 200 и ok=true при проверке с Cloud.ru.')
    else:
        text = ('🚨 Подтверждена недоступность AtletID\n' + display_time(now)
                + '\n' + TARGET + '\nПроверки с Cloud.ru и из независимых сетей не прошли.'
                + '\nРезультат Cloud.ru: ' + result['reason'])
    state['events'] = state['events'][-99:]
    state['events'].append({'id': uuid.uuid4().hex, 'kind': verdict, 'text': text,
                            'created_at': iso(now), 'status': 'pending',
                            'attempts': 0, 'next_attempt': now})


def telegram_config():
    try:
        path = Path(os.environ['CREDENTIALS_DIRECTORY']) / 'telegram.json'
        config = json.loads(path.read_text(encoding='utf-8'))
        if (not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', config['bot_token'])
                or int(config['chat_id']) <= 0 or config['username'].lstrip('@').lower() != 'atletidbot'):
            raise ValueError
        return config
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        raise MonitorError('invalid_telegram_credential') from None


def telegram_connection(fallback_ip):
    connection = http.client.HTTPSConnection(TELEGRAM_HOST, timeout=4)
    try:
        connection.connect()
    except OSError:
        connection.close()
        if not fallback_ip:
            raise
        raw_socket = socket.create_connection((fallback_ip, 443), timeout=4)
        try:
            connection.sock = ssl.create_default_context().wrap_socket(raw_socket, server_hostname=TELEGRAM_HOST)
        except OSError:
            raw_socket.close()
            raise
    connection.sock.settimeout(12)
    return connection


def telegram_call(config, method, payload, connect=telegram_connection):
    try:
        connection = connect(os.environ.get('ATLETID_TELEGRAM_FALLBACK_IP'))
        try:
            connection.request('POST', '/bot' + config['bot_token'] + '/' + method,
                               body=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
            response = connection.getresponse()
            raw = response.read(65537)
            status = response.status
        finally:
            connection.close()
    except (OSError, ValueError, http.client.HTTPException):
        raise DeliveryError('telegram_network_or_unknown_result') from None
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if status != 200:
        parameters = data.get('parameters') if isinstance(data, dict) else None
        retry = parameters.get('retry_after', 0) if isinstance(parameters, dict) else 0
        raise DeliveryError('telegram_http_' + str(status), retry)
    if not isinstance(data, dict) or data.get('ok') is not True or not isinstance(data.get('result'), dict):
        raise DeliveryError('telegram_unconfirmed')
    return data['result']


def telegram_send(config, text):
    result = telegram_call(config, 'sendMessage', {'chat_id': config['chat_id'], 'text': text,
                                                   'disable_web_page_preview': True})
    message_id = result.get('message_id')
    if type(message_id) is not int or message_id <= 0:
        raise DeliveryError('telegram_unconfirmed')
    return message_id


def check_telegram(config):
    bot = telegram_call(config, 'getMe', {})
    chat = telegram_call(config, 'getChat', {'chat_id': config['chat_id']})
    if (str(bot.get('username')).lower() != 'atletidbot' or chat.get('type') != 'private'
            or str(chat.get('id')) != str(config['chat_id'])):
        raise MonitorError('unexpected_telegram_destination')
    return {'ok': True, 'bot': 'AtletIDBot', 'recipient': 'private'}


def run(store, sender, result, now):
    state = store.load()
    observe(state, result, now)
    store.save(state)
    delivered = 0
    event = next((event for event in state['events'] if event['status'] == 'pending'), None)
    if event and event['kind'] == result['verdict'] and event['next_attempt'] <= now:
        event['attempts'] += 1
        event['next_attempt'] = now + RETRY_INTERVALS[min(event['attempts'] - 1, len(RETRY_INTERVALS) - 1)]
        event['last_attempt_at'] = iso(now)
        store.save(state)
        try:
            message_id = sender(event['text'])
        except DeliveryError as error:
            event['last_error'] = str(error)
            event['next_attempt'] = max(event['next_attempt'], now + error.retry_after)
        else:
            event.update(status='sent', message_id=message_id, sent_at=iso(now))
            event.pop('last_error', None)
            delivered = 1
        store.save(state)
    pending = int(event is not None and event['status'] == 'pending')
    report = {'ok': pending == 0, 'checkedAt': iso(now), 'status': state['status'],
              'probe': result, 'delivered': delivered, 'pendingDeliveries': pending}
    if pending and event.get('last_error'):
        report['deliveryError'] = event['last_error']
    return report


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--probe-only', action='store_true', help='Check public HTTPS without sending or saving state')
    modes.add_argument('--check-witness', action='store_true', help='Check the independent measurement provider')
    modes.add_argument('--check-telegram', action='store_true', help='Check the bot and recipient without sending a message')
    args = parser.parse_args()
    started = time.time()
    try:
        if args.probe_only:
            report = probe()
        elif args.check_witness:
            verdict = confirm_external()
            report = {'ok': verdict == 'up', 'external': verdict}
        elif args.check_telegram:
            report = check_telegram(telegram_config())
        else:
            store = FileStore(Path(os.environ['STATE_DIRECTORY']) / 'state.json')
            result = check_site()
            report = run(store, lambda text: telegram_send(telegram_config(), text), result, time.time())
        print(json.dumps({**report, 'startedAt': iso(started)}))
        return 0 if report['ok'] else 1
    except Exception as error:
        code = str(error) if isinstance(error, MonitorError) else type(error).__name__
        print(json.dumps({'ok': False, 'errorCode': code, 'startedAt': iso(started)}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
