# Copyright 2026 Park Group
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from datetime import timedelta, timezone
from unittest.mock import patch

import psycopg2
import requests

from odoo import api, fields
from odoo.exceptions import UserError
from odoo.fields import Command
from odoo.tests.common import tagged
from odoo.tools import mute_logger

from .test_common import BufferCommon

BASE_PUBLISH_LOGGER = "odoo.addons.social_media_base.models.social_post_account"


@tagged("post_install", "-at_install")
class TestBufferPost(BufferCommon):
    def create_buffer_post(self, **values):
        return self.SocialPost.create(
            dict(
                {
                    "message": "Hello from Odoo",
                    "account_ids": [Command.set(self.buffer_social_account.ids)],
                },
                **values,
            )
        )

    def test_successful_publish_stores_remote_reference(self):
        post = self.create_buffer_post()
        self.answer_buffer(
            {
                "data": {
                    "createPost": {
                        "post": {
                            "id": "post-1",
                            "externalLink": "https://social.example/post-1",
                        }
                    }
                }
            }
        )
        post._action_create_post_account()
        line = post.post_account_ids
        self.assertEqual(line.state, "posted")
        self.assertEqual(line.remote_ref, "post-1")
        self.assertEqual(line.post_account_url, "https://social.example/post-1")
        self.assertEqual(post.state, "published")
        post_input = self.mock_buffer_request.call_args.kwargs["json"]["variables"][
            "input"
        ]
        self.assertEqual(
            post_input,
            {
                "text": "Hello from Odoo",
                "channelId": "channel-1",
                "schedulingType": "automatic",
                "mode": "shareNow",
            },
        )

    def test_scheduled_publish_uses_custom_scheduled_mode(self):
        post = self.create_buffer_post(
            send_post="schedule",
            send_post_date=fields.Datetime.now() + timedelta(hours=2),
        )
        self.answer_buffer({"data": {"createPost": {"post": {"id": "post-scheduled"}}}})
        post._action_create_post_account()
        post_input = self.mock_buffer_request.call_args.kwargs["json"]["variables"][
            "input"
        ]
        expected_due_at = post.send_post_date.replace(tzinfo=timezone.utc).isoformat(
            timespec="milliseconds"
        )
        self.assertEqual(post_input["mode"], "customScheduled")
        self.assertEqual(post_input["schedulingType"], "automatic")
        self.assertEqual(post_input["dueAt"], expected_due_at.replace("+00:00", "Z"))
        self.assertEqual(post.post_account_ids.state, "posted")

    def test_mutation_error_marks_line_failed(self):
        post = self.create_buffer_post()
        self.answer_buffer({"data": {"createPost": {"message": "Text is too long"}}})
        post._action_create_post_account()
        line = post.post_account_ids
        self.assertEqual(line.state, "failed")
        self.assertFalse(line.remote_ref)
        self.assertIn("Text is too long", line.failed_description)
        self.assertEqual(post.state, "draft")

    def test_missing_post_id_is_ambiguous(self):
        post = self.create_buffer_post()
        self.answer_buffer({"data": {"createPost": {"post": {}}}})
        post._action_create_post_account()
        line = post.post_account_ids
        self.assertEqual(line.state, "failed")
        self.assertTrue(line.buffer_outcome_unknown)
        self.assertIn("may have been created", line.failed_description)
        self.assertEqual(
            self.committed_attempt_count(
                [
                    ("post_id", "=", post.id),
                    ("account_id", "=", line.account_id.id),
                    ("state", "=", "pending"),
                ]
            ),
            1,
        )

    @mute_logger(BASE_PUBLISH_LOGGER)
    def test_attachments_are_rejected_without_an_api_call(self):
        attachment = self.env["ir.attachment"].create(
            {
                "name": "image.jpg",
                "type": "binary",
                "datas": self.image_base64,
                "mimetype": "image/jpeg",
            }
        )
        post = self.create_buffer_post(image_ids=[Command.set(attachment.ids)])
        post._action_create_post_account()
        self.assertEqual(post.post_account_ids.state, "failed")
        self.assertIn(
            "Buffer media requires a public image URL",
            post.post_account_ids.failed_description,
        )
        self.mock_buffer_request.assert_not_called()

    def test_image_url_is_sent_as_buffer_asset(self):
        post = self.create_buffer_post(
            buffer_image_url="https://res.cloudinary.com/demo/image/upload/sample.jpg"
        )
        self.answer_buffer({"data": {"createPost": {"post": {"id": "post-image"}}}})
        post._action_create_post_account()
        post_input = self.mock_buffer_request.call_args.kwargs["json"]["variables"][
            "input"
        ]
        self.assertEqual(
            post_input["assets"],
            [
                {
                    "image": {
                        "url": "https://res.cloudinary.com/demo/image/upload/sample.jpg"
                    }
                }
            ],
        )
        self.assertEqual(post.post_account_ids.state, "posted")

    def test_share_now_mode_ignores_due_at(self):
        self.buffer_account.buffer_use_share_now = True
        post = self.create_buffer_post(
            send_post="schedule",
            send_post_date=fields.Datetime.now() + timedelta(hours=2),
        )
        self.answer_buffer({"data": {"createPost": {"post": {"id": "post-now"}}}})
        post._action_create_post_account()
        post_input = self.mock_buffer_request.call_args.kwargs["json"]["variables"][
            "input"
        ]
        self.assertEqual(post_input["mode"], "shareNow")
        self.assertNotIn("dueAt", post_input)
        self.assertEqual(post.post_account_ids.state, "posted")
    def test_ambiguous_failure_keeps_a_pending_attempt(self):
        post = self.create_buffer_post()
        self.mock_buffer_request.side_effect = requests.exceptions.Timeout("timed out")
        post._action_create_post_account()
        line = post.post_account_ids
        self.assertEqual(line.state, "failed")
        self.assertTrue(line.buffer_outcome_unknown)
        self.assertEqual(
            self.committed_attempt_count(
                [
                    ("post_id", "=", post.id),
                    ("account_id", "=", line.account_id.id),
                    ("state", "=", "pending"),
                ]
            ),
            1,
        )
        self.assertIn("may have been created", line.failed_description)

    def test_pending_attempt_is_reconciled_before_republishing(self):
        post = self.create_buffer_post(
            buffer_image_url="https://res.cloudinary.com/demo/image/upload/sample.jpg"
        )
        attempt = self.env["buffer.publish.attempt"].sudo().create(
            {
                "post_id": post.id,
                "account_id": self.buffer_social_account.id,
                "channel_id": self.buffer_social_account.buffer_channel_id,
                "message": post.message,
                "image_url": post.buffer_image_url,
            }
        )
        remote = {
            "id": "post-recovered",
            "status": "sent",
            "externalLink": "https://social.example/recovered",
            "assets": [{"source": post.buffer_image_url}],
        }
        with patch.object(
            type(self.buffer_social_account),
            "_buffer_find_recent_post",
            return_value=remote,
        ):
            post._action_create_post_account()
        self.mock_buffer_request.assert_not_called()
        self.assertEqual(post.state, "published")
        self.assertEqual(post.post_account_ids.state, "posted")
        self.assertEqual(post.post_account_ids.remote_ref, "post-recovered")
        self.assertEqual(post.post_account_ids.buffer_status, "sent")
        self.assertEqual(attempt.state, "confirmed")

    def test_pending_attempt_without_remote_post_is_retried(self):
        post = self.create_buffer_post(
            buffer_image_url="https://res.cloudinary.com/demo/image/upload/sample.jpg"
        )
        attempt = self.env["buffer.publish.attempt"].sudo().create(
            {
                "post_id": post.id,
                "account_id": self.buffer_social_account.id,
                "channel_id": self.buffer_social_account.buffer_channel_id,
                "message": post.message,
                "image_url": post.buffer_image_url,
            }
        )
        self.answer_buffer(
            {
                "data": {
                    "createPost": {
                        "post": {
                            "id": "post-retry",
                            "status": "sent",
                            "externalLink": "https://social.example/retry",
                        }
                    }
                }
            }
        )
        with patch.object(
            type(self.buffer_social_account),
            "_buffer_find_recent_post",
            return_value=False,
        ):
            post._action_create_post_account()
        self.assertEqual(self.mock_buffer_request.call_count, 1)
        self.assertEqual(post.post_account_ids.state, "posted")
        self.assertEqual(post.post_account_ids.remote_ref, "post-retry")
        self.assertEqual(attempt.state, "abandoned")
        self.assertEqual(
            self.committed_attempt_count(
                [
                    ("post_id", "=", post.id),
                    ("account_id", "=", self.buffer_social_account.id),
                ]
            ),
            1,
        )

    def test_buffer_image_url_is_locked_after_publish(self):
        post = self.create_buffer_post(
            buffer_image_url="https://res.cloudinary.com/demo/image/upload/sample.jpg"
        )
        self.answer_buffer(
            {
                "data": {
                    "createPost": {
                        "post": {"id": "post-locked", "status": "sent"}
                    }
                }
            }
        )
        post._action_create_post_account()
        with self.assertRaises(UserError):
            post.write({"buffer_image_url": "https://example.com/other.jpg"})
    def test_delivery_status_is_refreshed_from_buffer(self):
        post = self.create_buffer_post()
        self.answer_buffer(
            {
                "data": {
                    "createPost": {
                        "post": {"id": "post-status", "status": "sending"}
                    }
                }
            }
        )
        post._action_create_post_account()
        line = post.post_account_ids
        self.assertEqual(line.buffer_status, "sending")
        self.answer_buffer(
            {
                "data": {
                    "post": {
                        "id": "post-status",
                        "status": "sent",
                        "sentAt": "2026-11-29T15:30:18.704Z",
                        "externalLink": "https://social.example/post-status",
                    }
                }
            }
        )
        line._buffer_refresh_status()
        self.assertEqual(line.buffer_status, "sent")
        self.assertTrue(line.buffer_sent_at)
    def test_immediate_sent_records_sent_at(self):
        post = self.create_buffer_post()
        self.answer_buffer(
            {
                "data": {
                    "createPost": {
                        "post": {
                            "id": "post-sent",
                            "status": "sent",
                            "sentAt": "2026-11-29T15:30:18.704Z",
                        }
                    }
                }
            }
        )
        post._action_create_post_account()
        line = post.post_account_ids
        self.assertEqual(line.buffer_status, "sent")
        self.assertTrue(line.buffer_sent_at)

    def test_status_cron_ignores_non_buffer_publications(self):
        self.social_post_account_id.write(
            {"remote_ref": "native-1", "state": "posted"}
        )
        self.env["social.post.account"]._buffer_refresh_status_cron()
        self.mock_buffer_request.assert_not_called()

    def test_only_one_pending_attempt_per_publication(self):
        post = self.create_buffer_post()
        record = {
            "post_id": post.id,
            "account_id": self.buffer_social_account.id,
            "channel_id": self.buffer_social_account.buffer_channel_id,
            "message": post.message,
        }
        with self.env.registry.cursor() as cr:
            env = api.Environment(cr, self.env.uid, {})
            env["buffer.publish.attempt"].sudo().create(record)
            cr.commit()
        with self.assertRaises(psycopg2.errors.UniqueViolation):
            with self.env.registry.cursor() as cr:
                env = api.Environment(cr, self.env.uid, {})
                env["buffer.publish.attempt"].sudo().create(record)
                cr.commit()
