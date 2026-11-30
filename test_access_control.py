"""Offline tests for owner-only webhook access control and signature verification."""
import hashlib
import hmac
import json
import sys
import unittest
from unittest.mock import MagicMock, patch

# Mock third-party dependencies while keeping Flask route decorators transparent.
flask_mock = MagicMock()
flask_mock.Flask.return_value.route.side_effect = lambda *a, **kw: (lambda fn: fn)
sys.modules['flask'] = flask_mock
for module in ('requests', 'gspread', 'gspread.exceptions',
               'oauth2client', 'oauth2client.service_account', 'dotenv'):
    sys.modules.setdefault(module, MagicMock())

import main


def _make_webhook_payload(events):
    return {"object": "page", "entry": [{"messaging": events}]}


class TestAccessControl(unittest.TestCase):
    def setUp(self):
        main._processed_messages.clear()
        self.parse_patch = patch.object(main, 'parse_and_handle')
        self.postback_patch = patch.object(main, 'handle_postback')
        self.send_patch = patch.object(main, 'send_message', return_value=200)
        self.mock_parse = self.parse_patch.start()
        self.mock_postback = self.postback_patch.start()
        self.mock_send = self.send_patch.start()
        self.addCleanup(self.parse_patch.stop)
        self.addCleanup(self.postback_patch.stop)
        self.addCleanup(self.send_patch.stop)

    def _post(self, payload, headers=None):
        raw = json.dumps(payload).encode('utf-8')
        mock_req = MagicMock()
        mock_req.get_data.return_value = raw
        mock_req.get_json.return_value = payload
        mock_req.headers = headers or {}
        with patch.object(main, 'request', mock_req):
            return main.handle_messages()

    def test_blocks_everyone_when_no_sender_configured(self):
        with patch.object(main, 'ALLOWED_SENDER_ID', None), \
             patch.object(main, 'REMINDER_RECIPIENT_ID', None), \
             patch.object(main, 'APP_SECRET', None):
            resp = self._post(_make_webhook_payload([
                {"sender": {"id": "12345"}, "message": {"mid": "m1", "text": "total"}}
            ]))
        self.assertEqual(resp, ('EVENT_RECEIVED', 200))
        self.mock_parse.assert_not_called()
        self.mock_send.assert_not_called()
        self.assertNotIn("m1", main._processed_messages)

    def test_falls_back_to_reminder_recipient_id(self):
        with patch.object(main, 'ALLOWED_SENDER_ID', None), \
             patch.object(main, 'REMINDER_RECIPIENT_ID', 'owner_123'), \
             patch.object(main, 'APP_SECRET', None):
            resp = self._post(_make_webhook_payload([
                {"sender": {"id": "stranger_999"}, "message": {"mid": "m1", "text": "link"}},
                {"sender": {"id": "owner_123"}, "message": {"mid": "m2", "text": "total"}},
            ]))
        self.assertEqual(resp, ('EVENT_RECEIVED', 200))
        self.mock_parse.assert_called_once_with("total", "owner_123")
        self.mock_send.assert_not_called()

    def test_allowed_sender_id_overrides_reminder_recipient_id(self):
        with patch.object(main, 'ALLOWED_SENDER_ID', 'primary_1'), \
             patch.object(main, 'REMINDER_RECIPIENT_ID', 'other_2'), \
             patch.object(main, 'APP_SECRET', None):
            self._post(_make_webhook_payload([
                {"sender": {"id": "other_2"}, "message": {"mid": "m1", "text": "total"}},
                {"sender": {"id": "primary_1"}, "message": {"mid": "m2", "text": "task"}},
            ]))
        self.mock_parse.assert_called_once_with("task", "primary_1")

    def test_comma_separated_allowed_sender_ids(self):
        with patch.object(main, 'ALLOWED_SENDER_ID', 'owner_1, owner_2'), \
             patch.object(main, 'REMINDER_RECIPIENT_ID', None), \
             patch.object(main, 'APP_SECRET', None):
            self._post(_make_webhook_payload([
                {"sender": {"id": "owner_2"}, "message": {"mid": "m1", "text": "s 10 coffee"}},
                {"sender": {"id": "stranger"}, "message": {"mid": "m2", "text": "rm"}},
            ]))
        self.mock_parse.assert_called_once_with("s 10 coffee", "owner_2")

    def test_blocks_unauthorized_postback_and_quick_reply(self):
        with patch.object(main, 'ALLOWED_SENDER_ID', 'owner_123'), \
             patch.object(main, 'APP_SECRET', None):
            self._post(_make_webhook_payload([
                {"sender": {"id": "stranger"}, "postback": {"payload": "HEALTH_SLEEP"}},
                {"sender": {"id": "stranger"}, "message": {
                    "mid": "m1", "quick_reply": {"payload": "HEALTH_WAKEUP"}}},
                {"sender": {"id": "owner_123"}, "postback": {"payload": "HEALTH_SLEEP"}},
                {"sender": {"id": "owner_123"}, "message": {
                    "mid": "m2", "quick_reply": {"payload": "HEALTH_WAKEUP"}}},
            ]))
        self.assertEqual(self.mock_postback.call_args_list, [
            (("HEALTH_SLEEP", "owner_123"), {}),
            (("HEALTH_WAKEUP", "owner_123"), {}),
        ])

    def test_echo_messages_are_skipped_silently(self):
        with patch.object(main, 'ALLOWED_SENDER_ID', 'owner_123'), \
             patch.object(main, 'APP_SECRET', None), \
             patch('builtins.print') as mock_print:
            self._post(_make_webhook_payload([
                {"sender": {"id": "page_id"}, "message": {"mid": "m1", "is_echo": True, "text": "hi"}}
            ]))
        mock_print.assert_not_called()
        self.mock_parse.assert_not_called()

    def test_webhook_signature_verified_when_app_secret_set(self):
        payload = _make_webhook_payload([
            {"sender": {"id": "owner_123"}, "message": {"mid": "m1", "text": "total"}}
        ])
        raw = json.dumps(payload).encode('utf-8')
        secret = "super_secret_key"
        valid_sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()

        with patch.object(main, 'ALLOWED_SENDER_ID', 'owner_123'), \
             patch.object(main, 'APP_SECRET', secret):
            # Missing signature -> 403
            self.assertEqual(self._post(payload), ('Forbidden', 403))
            # Bad signature -> 403
            self.assertEqual(self._post(payload, {"X-Hub-Signature-256": "sha256=deadbeef"}),
                             ('Forbidden', 403))
            self.mock_parse.assert_not_called()
            # Valid signature -> 200 and processed
            self.assertEqual(self._post(payload, {"X-Hub-Signature-256": valid_sig}),
                             ('EVENT_RECEIVED', 200))
            self.mock_parse.assert_called_once_with("total", "owner_123")


if __name__ == '__main__':
    unittest.main()
