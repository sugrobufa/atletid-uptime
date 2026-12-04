import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

import monitor


UP = {'ok': True, 'reason': 'http_200_ok', 'attempts': 1, 'verdict': 'up'}
DOWN = {'ok': False, 'reason': 'timeout', 'attempts': 3, 'verdict': 'down', 'external': 'down'}
UNCONFIRMED = {'ok': False, 'reason': 'timeout', 'attempts': 2, 'verdict': 'inconclusive'}


class Response(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body)
        self.status = status

    def geturl(self):
        return monitor.TARGET


def witness(country, asn, status=503, body='{}'):
    return {'probe': {'country': country, 'asn': asn}, 'result': {
        'status': 'finished', 'statusCode': status, 'rawBody': body, 'tls': {'authorized': True}}}


class ProbeTests(unittest.TestCase):
    def test_public_health_requires_true_boolean(self):
        for body, expected in [(b'{"ok":true}', True), (b'{"ok":1}', False),
                               (b'{"ok":"true"}', False), (b'[]', False), (b'<html>up</html>', False)]:
            with self.subTest(body=body):
                self.assertIs(monitor.probe_once(opener=lambda *a, **k: Response(body))['ok'], expected)

    def test_retry_after_a_transient_timeout(self):
        check = Mock(side_effect=[UNCONFIRMED, UP])
        sleep = Mock()
        result = monitor.probe(check=check, sleep=sleep)
        self.assertTrue(result['ok'])
        self.assertEqual(result['attempts'], 2)
        sleep.assert_called_once_with(20)

    def test_primary_healthy_does_not_call_witness(self):
        confirm = Mock()
        self.assertEqual(monitor.check_site(lambda: UP, confirm)['verdict'], 'up')
        confirm.assert_not_called()

    def test_single_route_timeout_and_witness_outage_are_inconclusive(self):
        for verdict in ('up', 'inconclusive'):
            with self.subTest(verdict=verdict):
                recheck = Mock()
                result = monitor.check_site(lambda: UNCONFIRMED, lambda: verdict, recheck)
                self.assertEqual(result['verdict'], 'inconclusive')
                recheck.assert_not_called()

    def test_confirmed_outage_requires_final_primary_failure(self):
        for response, verdict in ((UP, 'up'), (UNCONFIRMED, 'down')):
            with self.subTest(verdict=verdict):
                result = monitor.check_site(lambda: UNCONFIRMED, lambda: 'down', lambda: response)
                self.assertEqual(result['verdict'], verdict)
                self.assertEqual(result['attempts'], 3)

    def test_healthy_witness_vetoes_outage(self):
        measurement = {'status': 'finished', 'results': [
            witness('RU', 1), witness('DE', 2), witness('RU', 3, 200, '{"ok":true}'),
        ]}
        self.assertEqual(monitor.witness_verdict(measurement), 'up')

    def test_outage_requires_different_asns_in_both_regions(self):
        for results, expected in [
            ([witness('RU', 1), witness('DE', 2)], 'down'),
            ([witness('RU', 1), witness('DE', 1)], 'inconclusive'),
            ([witness('RU', 1), witness('RU', 2)], 'inconclusive'),
            ([witness('RU', 1), witness('DE', 2, 200, '{"ok":false}')], 'down'),
        ]:
            with self.subTest(results=results):
                self.assertEqual(monitor.witness_verdict({'status': 'finished', 'results': results}), expected)

    def test_external_timeout_leaves_time_to_collect_two_target_failures(self):
        def target_failure(country, asn):
            return {'probe': {'country': country, 'asn': asn}, 'result': {
                'status': 'failed', 'failureSource': 'target'}}

        measurement = {'status': 'finished', 'results': [
            target_failure('RU', 1), target_failure('DE', 2),
        ]}
        opener = Mock(side_effect=[
            Response(b'{"id":"test-measurement"}'),
            Response(json.dumps(measurement).encode()),
        ])
        self.assertEqual(monitor.confirm_external(opener=opener, sleep=Mock()), 'down')
        request = opener.call_args_list[0].args[0]
        self.assertEqual(json.loads(request.data)['timeout'], 10)

    def test_witness_internal_failure_cannot_create_an_alert(self):
        lost_probe = {'probe': {'country': 'DE', 'asn': 2}, 'result': {
            'status': 'failed', 'failureSource': 'internal'}}
        result = {'status': 'finished', 'results': [witness('RU', 1), lost_probe]}
        self.assertEqual(monitor.witness_verdict(result), 'inconclusive')
        lost_probe['result']['failureSource'] = 'target'
        self.assertEqual(monitor.witness_verdict(result), 'down')
        self.assertEqual(monitor.confirm_external(opener=Mock(side_effect=URLError('timeout'))), 'inconclusive')


class AlertTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'state.json'
        self.send = Mock(return_value=123)

    def run_sample(self, result, now):
        return monitor.run(monitor.FileStore(self.path), self.send, result, now)

    def test_healthy_and_single_route_failure_stay_quiet(self):
        self.assertEqual(self.run_sample(UP, 100)['status'], 'up')
        report = self.run_sample(UNCONFIRMED, 400)
        self.assertEqual(report['status'], 'up')
        self.assertEqual(report['probe']['verdict'], 'inconclusive')
        self.send.assert_not_called()

    def test_one_outage_and_one_recovery_across_restarts(self):
        self.assertEqual(self.run_sample(DOWN, 100)['delivered'], 1)
        self.assertEqual(self.run_sample(DOWN, 400)['delivered'], 0)
        self.assertEqual(self.run_sample(UNCONFIRMED, 700)['status'], 'down')
        self.assertEqual(self.run_sample(UP, 1000)['delivered'], 1)
        self.assertEqual(self.run_sample(UP, 1300)['delivered'], 0)
        self.assertEqual(self.send.call_count, 2)
        self.assertIn('Подтверждена недоступность', self.send.call_args_list[0].args[0])
        self.assertIn('снова доступен', self.send.call_args_list[1].args[0])

    def test_retries_require_current_confirmation_and_obey_retry_after(self):
        self.send.side_effect = [monitor.DeliveryError('telegram_http_429', 400), 123]
        self.assertEqual(self.run_sample(DOWN, 100)['pendingDeliveries'], 1)
        self.assertEqual(self.run_sample(DOWN, 400)['delivered'], 0)
        self.assertEqual(self.run_sample(UNCONFIRMED, 700)['delivered'], 0)
        self.assertEqual(self.run_sample(DOWN, 1000)['delivered'], 1)
        self.assertEqual(self.send.call_count, 2)

    def test_stale_unsent_outage_is_superseded_on_recovery(self):
        self.send.side_effect = [monitor.DeliveryError('telegram_network_or_unknown_result'), 123]
        self.assertEqual(self.run_sample(DOWN, 100)['pendingDeliveries'], 1)
        self.assertEqual(self.run_sample(UP, 400)['pendingDeliveries'], 0)
        self.assertEqual(self.run_sample(UP, 700)['delivered'], 0)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(monitor.FileStore(self.path).load()['events'][0]['status'], 'superseded')

    def test_cannot_send_when_state_save_fails(self):
        with patch.object(monitor.FileStore, 'save', side_effect=OSError('disk error')):
            with self.assertRaises(OSError):
                self.run_sample(DOWN, 100)
        self.send.assert_not_called()

    def test_corrupt_state_cannot_send_a_new_alert(self):
        self.path.write_text('{bad json}', encoding='utf-8')
        with self.assertRaises(monitor.MonitorError):
            self.run_sample(DOWN, 100)
        self.send.assert_not_called()


class TelegramTests(unittest.TestCase):
    def test_accepts_confirmed_message_id_only(self):
        config = {'bot_token': 'SECRET', 'chat_id': '123'}
        with patch.object(monitor, 'telegram_call', return_value={'message_id': 123}):
            self.assertEqual(monitor.telegram_send(config, 'message'), 123)
        with patch.object(monitor, 'telegram_call', return_value={'message_id': True}):
            with self.assertRaisesRegex(monitor.DeliveryError, '^telegram_unconfirmed$'):
                monitor.telegram_send(config, 'message')

    def test_transport_error_cannot_expose_the_token(self):
        config = {'bot_token': 'SECRET', 'chat_id': '123'}
        connect = Mock(side_effect=OSError('https://api.telegram.org/botSECRET/sendMessage'))
        with self.assertRaisesRegex(monitor.DeliveryError, '^telegram_network_or_unknown_result$'):
            monitor.telegram_call(config, 'sendMessage', {}, connect=connect)

    def test_bot_and_private_recipient_check_never_sends(self):
        config = {'bot_token': 'SECRET', 'chat_id': '123'}
        with patch.object(monitor, 'telegram_call', side_effect=[
            {'username': 'AtletIDBot'}, {'id': 123, 'type': 'private'},
        ]) as call:
            self.assertTrue(monitor.check_telegram(config)['ok'])
        self.assertEqual([args.args[1] for args in call.call_args_list], ['getMe', 'getChat'])


if __name__ == '__main__':
    unittest.main()
