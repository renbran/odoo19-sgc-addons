# Copyright 2026 Park Group
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from unittest.mock import MagicMock, patch

from odoo import api

from odoo.addons.social_media_base.tests.test_social_common import (
    TestSocialMediaBaseCommon,
)

PATCH_BUFFER_REQUEST = (
    "odoo.addons.social_media_buffer.models.buffer_account.requests.post"
)


class BufferCommon(TestSocialMediaBaseCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.BufferAccount = cls.env["buffer.account"]
        cls.buffer_account = cls.BufferAccount.create(
            {
                "name": "Buffer test connection",
                "api_key": "test-api-key",
                "organization_id": "org-1",
            }
        )
        cls.buffer_media = cls.env.ref("social_media_buffer.social_media_buffer")
        cls.buffer_social_account = cls.SocialAccount.create(
            {
                "name": "Buffer test channel",
                "media_id": cls.buffer_media.id,
                "remote_ref": "channel-1",
                "buffer_account_id": cls.buffer_account.id,
                "buffer_channel_id": "channel-1",
                "buffer_service": "linkedin",
                "buffer_channel_type": "page",
            }
        )

    def _clear_attempts(self):
        """Remove attempt markers committed on their own cursor."""
        with self.env.registry.cursor() as cr:
            env = api.Environment(cr, self.env.uid, {})
            env["buffer.publish.attempt"].sudo().search([]).unlink()
            cr.commit()

    def committed_attempt_count(self, domain):
        """Count attempt markers visible to a fresh cursor.

        The publishing code commits its attempt marker on its own cursor
        before calling Buffer. The test transaction is isolated from that
        commit, exactly like a later cron run would be, so the count has to
        be read on another cursor.
        """
        with self.env.registry.cursor() as cr:
            env = api.Environment(cr, self.env.uid, {})
            return env["buffer.publish.attempt"].sudo().search_count(domain)

    def setUp(self):
        super().setUp()
        self._clear_attempts()
        self.addCleanup(self._clear_attempts)
        request_patcher = patch(PATCH_BUFFER_REQUEST)
        self.mock_buffer_request = request_patcher.start()
        self.mock_buffer_request.side_effect = AssertionError(
            "A test attempted a live Buffer API call"
        )
        self.addCleanup(request_patcher.stop)

    @staticmethod
    def buffer_response(payload, status_code=200, headers=None):
        response = MagicMock()
        response.status_code = status_code
        response.headers = headers or {}
        response.json.return_value = payload
        return response

    def answer_buffer(self, payload, status_code=200, headers=None):
        self.mock_buffer_request.side_effect = None
        self.mock_buffer_request.return_value = self.buffer_response(
            payload, status_code=status_code, headers=headers
        )
