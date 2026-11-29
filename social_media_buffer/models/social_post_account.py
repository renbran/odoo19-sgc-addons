# Copyright 2026 Park Group
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import logging
import uuid

import psycopg2

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import plaintext2html

from ..exceptions import BufferAmbiguousError, BufferMutationError

_logger = logging.getLogger(__name__)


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
    buffer_sent_at = fields.Datetime(
        copy=False,
        readonly=True,
        help="When Buffer reported the publication as sent.",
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

    def _buffer_claim_attempt(
        self,
        post_id,
        account_id,
        channel_id,
        message,
        image_url,
        pending=None,
    ):
        """Atomically claim the attempt marker before calling Buffer.

        A new marker is inserted with the partial unique index as the claim:
        two publishers that both see no pending attempt cannot both insert
        one. A marker left pending by an ambiguous call is claimed in place
        with a conditional update, so the retry cannot race another publisher
        either. An ambiguous claim expires after five minutes so the next
        cron run can reconcile it.
        """
        token = uuid.uuid4().hex
        with self.pool.cursor() as cr:
            env = api.Environment(cr, self.env.uid, self.env.context)
            if pending:
                cr.execute(
                    """
                    UPDATE buffer_publish_attempt
                    SET claim_token = %s,
                        attempted_at = (NOW() AT TIME ZONE 'UTC'),
                        message = %s,
                        image_url = %s
                    WHERE id = %s
                      AND state = 'pending'
                      AND (
                          claim_token IS NULL
                          OR claim_token = ''
                          OR attempted_at < (
                              (NOW() AT TIME ZONE 'UTC')
                              - INTERVAL '5 minutes'
                          )
                      )
                    """,
                    (token, message or "", image_url or None, pending.id),
                )
                if cr.rowcount != 1:
                    cr.rollback()
                    raise UserError(
                        self.env._(
                            "Another Buffer publishing attempt is already "
                            "being handled for this post and account. Wait "
                            "for it to finish, or check Buffer before "
                            "retrying."
                        )
                    )
                cr.commit()
                return pending.id, token
            try:
                attempt = env["buffer.publish.attempt"].sudo().create(
                    {
                        "post_id": post_id,
                        "account_id": account_id,
                        "channel_id": channel_id,
                        "message": message or "",
                        "image_url": image_url or False,
                        "claim_token": token,
                    }
                )
                cr.commit()
            except psycopg2.errors.UniqueViolation as error:
                cr.rollback()
                raise UserError(
                    self.env._(
                        "Another Buffer publishing attempt is already pending "
                        "for this post and account. The next cron run "
                        "reconciles it instead of publishing a duplicate."
                    )
                ) from error
        return attempt.id, token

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

    def _buffer_finish_attempt(self, attempt_id, state, claim_token):
        """Close the attempt marker only once the main transaction commits.

        The marker was written on its own cursor so it survives a crash. A
        ``confirmed`` or ``abandoned`` state written in the main transaction
        would be invisible to that cursor and would disappear on rollback,
        which is exactly the case the marker protects. The post-commit hook
        runs only when the publication really committed; a rollback leaves
        the marker pending for reconciliation.
        """
        registry = self.pool
        uid = self.env.uid

        def _finish():
            try:
                with registry.cursor() as cr:
                    env = api.Environment(cr, uid, {})
                    domain = [("id", "=", attempt_id)]
                    if claim_token:
                        domain.append(("claim_token", "=", claim_token))
                    else:
                        domain.append(("claim_token", "=", False))
                    attempt = (
                        env["buffer.publish.attempt"]
                        .sudo()
                        .search(domain, limit=1)
                    )
                    if attempt:
                        attempt.write({"state": state, "claim_token": False})
                    cr.commit()
            except Exception:  # noqa: BLE001 - must not break the commit path
                _logger.exception(
                    "Could not close the Buffer attempt %s as %s",
                    attempt_id,
                    state,
                )

        self.env.cr.postcommit.add(_finish)

    def _buffer_register_recovered(self, node):
        """Store a post found on Buffer after an ambiguous attempt."""
        self.ensure_one()
        status = node.get("status") or False
        error = self.account_id._buffer_error_message(node.get("error"))
        sent_at = self.account_id._buffer_parse_datetime(node.get("sentAt"))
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
                "buffer_sent_at": sent_at or False,
                "buffer_outcome_unknown": False,
                "buffer_attempted_at": False,
            }
        )

    def _buffer_refresh_status(self):
        """Read the delivery status of published Buffer posts back.

        A ``shareNow`` call returns as soon as Buffer accepts the post, which
        can be before the social network confirms it. The publication is
        marked posted at that point; this refresh closes the gap by reading
        ``status``, ``sentAt`` and the delivery error back from Buffer. A
        delivery error moves the line from posted to failed with the reason
        on it, instead of leaving a green publication that never went out.
        """
        for line in self.filtered("remote_ref"):
            if line.buffer_status == "sent" and line.buffer_sent_at:
                continue
            try:
                node = line.account_id._buffer_get_post(line.remote_ref)
                if not node:
                    continue
                status = node.get("status") or False
                error = line.account_id._buffer_error_message(node.get("error"))
                values = {
                    "buffer_status": status or False,
                    "buffer_error": error or False,
                }
                sent_date = line.account_id._buffer_parse_datetime(
                    node.get("sentAt")
                )
                if sent_date:
                    values["buffer_sent_at"] = sent_date
                line.write(values)
                if status == "error" and line.state == "posted":
                    line.write(
                        {
                            "state": "failed",
                            "failed_description": plaintext2html(
                                error
                                or self.env._(
                                    "Buffer reported a delivery error for this "
                                    "post."
                                )
                            ),
                        }
                    )
            except Exception:  # noqa: BLE001 - one line must not stop the rest
                _logger.exception(
                    "Could not refresh the Buffer status of publication %s",
                    line.id,
                )

    @api.model
    def _buffer_refresh_status_cron(self):
        lines = self.sudo().search(
            [
                ("remote_ref", "!=", False),
                ("state", "in", ("posted", "failed")),
                ("account_id.buffer_account_id", "!=", False),
                "|",
                "|",
                ("buffer_status", "=", False),
                ("buffer_status", "in", ("sending", "scheduled")),
                "&",
                ("buffer_status", "=", "sent"),
                ("buffer_sent_at", "=", False),
            ],
            limit=200,
        )
        lines._buffer_refresh_status()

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
                            pending.write(
                                {"state": "confirmed", "claim_token": False}
                            )
                            continue
                        # Buffer has no post matching the attempt: the write
                        # never landed, so the retry below is safe. The
                        # attempt is claimed in place before the call.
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
                    attempt_id, claim_token = post_account._buffer_claim_attempt(
                        post_id.id,
                        post_account.account_id.id,
                        post_account.account_id.buffer_channel_id,
                        post_account.message,
                        image_url or False,
                        pending=pending or None,
                    )
                    try:
                        remote_ref, post_url, status, error, sent_at = (
                            post_account._publish_attempt(
                                post_account.account_id._buffer_create_post,
                                message=post_account.message,
                                due_at=post_id.send_post_date,
                                image_url=image_url or None,
                            )
                        )
                    except BufferMutationError as error:
                        post_account._register_publish_refused(str(error))
                        post_account._buffer_finish_attempt(
                            attempt_id, "abandoned", claim_token
                        )
                        continue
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
                            "buffer_sent_at": (
                                post_account.account_id._buffer_parse_datetime(
                                    sent_at
                                )
                                or False
                            ),
                        }
                    )
                    post_account._buffer_finish_attempt(
                        attempt_id, "confirmed", claim_token
                    )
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
