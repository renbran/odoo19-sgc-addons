# Copyright 2026 Park Group
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..exceptions import BufferAmbiguousError, BufferMutationError


class SocialPostAccount(models.Model):
    """Publish Odoo posts on their Buffer channels."""

    _inherit = "social.post.account"

    buffer_status = fields.Char(
        copy=False,
        readonly=True,
        help="Last status Buffer reported for this publication.",
    )
    buffer_error = fields.Text(
        copy=False,
        readonly=True,
        help="Delivery error Buffer reported for this publication, if any.",
    )
    buffer_outcome_unknown = fields.Boolean(
        copy=False,
        readonly=True,
        help="The last Buffer call may have created the post but did not "
        "answer clearly. The next attempt reconciles it before publishing.",
    )
    buffer_attempted_at = fields.Datetime(
        copy=False,
        readonly=True,
        help="When the ambiguous Buffer call was made.",
    )

    def _buffer_record_attempt(
        self, post_id, account_id, channel_id, message, image_url
    ):
        """Commit a durable attempt marker before the external call."""
        with self.pool.cursor() as cr:
            env = api.Environment(cr, self.env.uid, self.env.context)
            attempt = env["buffer.publish.attempt"].sudo().create(
                {
                    "post_id": post_id,
                    "account_id": account_id,
                    "channel_id": channel_id,
                    "message": message or "",
                    "image_url": image_url or False,
                }
            )
            cr.commit()
        return attempt.id

    def _buffer_pending_attempt(self, post_id, account_id):
        """Return the last attempt that has not been reconciled yet."""
        return self.env["buffer.publish.attempt"].sudo().search(
            [
                ("post_id", "=", post_id),
                ("account_id", "=", account_id),
                ("state", "=", "pending"),
            ],
            order="id desc",
            limit=1,
        )

    def _buffer_finish_attempt(self, attempt_id, state):
        attempt = self.env["buffer.publish.attempt"].sudo().browse(attempt_id)
        if attempt.exists():
            attempt.write({"state": state})

    def _buffer_register_recovered(self, node):
        """Store a post found on Buffer after an ambiguous attempt."""
        self.ensure_one()
        status = node.get("status") or False
        error = self.account_id._buffer_error_message(node.get("error"))
        if status == "error":
            self.write({"remote_ref": str(node["id"])})
            self._register_publish_refused(
                error
                or self.env._(
                    "Buffer accepted the post but reported a delivery error."
                )
            )
        else:
            self._register_publish_success(
                str(node["id"]),
                node.get("externalLink") or False,
                {},
                False,
            )
        self.write(
            {
                "buffer_status": status or False,
                "buffer_error": error or False,
                "buffer_outcome_unknown": False,
                "buffer_attempted_at": False,
            }
        )

    def _action_post(self, post_id):
        res = super()._action_post(post_id)
        if any(account.media_type == "buffer" for account in post_id.account_ids):
            post_accounts = post_id._filter_by_media_types(["buffer"])
            images, videos = post_id._medias_for_publication()
            image_url = (post_id.buffer_image_url or "").strip()
            for post_account in post_accounts:
                with post_account._publish_guard():
                    post_account._check_publishable()
                    if post_account.remote_ref:
                        raise UserError(
                            self.env._(
                                "Buffer already holds this publication "
                                "(%(ref)s). Delete it on Buffer before "
                                "retrying.",
                                ref=post_account.remote_ref,
                            )
                        )
                    if videos or (images and not image_url):
                        raise UserError(
                            self.env._(
                                "Buffer media requires a public image URL. "
                                "Set Buffer Image URL on the post, or remove "
                                "the image/video attachments."
                            )
                        )
                    pending = post_account._buffer_pending_attempt(
                        post_id.id, post_account.account_id.id
                    )
                    if pending:
                        remote = post_account.account_id._buffer_find_recent_post(
                            pending, line_id=post_account.id
                        )
                        if remote:
                            post_account._buffer_register_recovered(remote)
                            pending.write({"state": "confirmed"})
                            continue
                        # Buffer has no post matching the attempt: the write
                        # never landed, so the retry below is safe.
                        pending.write({"state": "abandoned"})
                        post_account.write(
                            {
                                "buffer_outcome_unknown": False,
                                "buffer_attempted_at": False,
                            }
                        )
                    if post_account.buffer_outcome_unknown:
                        raise UserError(
                            self.env._(
                                "The previous Buffer attempt has no outcome "
                                "record. Check Buffer before publishing this "
                                "post again."
                            )
                        )
                    attempt_id = post_account._buffer_record_attempt(
                        post_id.id,
                        post_account.account_id.id,
                        post_account.account_id.buffer_channel_id,
                        post_account.message,
                        image_url or False,
                    )
                    try:
                        remote_ref, post_url, status, error = (
                            post_account._publish_attempt(
                                post_account.account_id._buffer_create_post,
                                message=post_account.message,
                                due_at=post_id.send_post_date,
                                image_url=image_url or None,
                            )
                        )
                    except BufferMutationError as error:
                        post_account._register_publish_refused(str(error))
                        post_account._buffer_finish_attempt(attempt_id, "abandoned")
                        continue
                    if remote_ref:
                        if status == "error":
                            post_account.write({"remote_ref": remote_ref})
                            post_account._register_publish_refused(
                                error
                                or self.env._(
                                    "Buffer accepted the post but reported a "
                                    "delivery error."
                                )
                            )
                        else:
                            post_account._register_publish_success(
                                remote_ref, post_url, {}, False
                            )
                        post_account.write(
                            {
                                "buffer_status": status or False,
                                "buffer_error": error or False,
                            }
                        )
                        post_account._buffer_finish_attempt(attempt_id, "confirmed")
                    else:
                        post_account._register_publish_refused(
                            self.env._(
                                "Buffer did not return a post ID. The publication "
                                "was not confirmed."
                            )
                        )
                        post_account._buffer_finish_attempt(attempt_id, "abandoned")
        return res

    def _register_publish_refused(self, message):
        res = super()._register_publish_refused(message)
        self.write(
            {
                "buffer_outcome_unknown": False,
                "buffer_attempted_at": False,
            }
        )
        return res

    def _register_publish_failure(self, error):
        res = super()._register_publish_failure(error)
        if isinstance(error, BufferAmbiguousError):
            self.write(
                {
                    "buffer_outcome_unknown": True,
                    "buffer_attempted_at": fields.Datetime.now(),
                }
            )
        return res
