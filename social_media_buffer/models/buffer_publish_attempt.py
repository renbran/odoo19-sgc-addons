# Copyright 2026 Park Group
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import fields, models


class BufferPublishAttempt(models.Model):
    """Durable record of one Buffer createPost call.

    The record is written and committed on its own cursor *before* the
    external call, so it survives a timeout, a worker crash or a rollback of
    the transaction that was publishing the post. On the next attempt the
    connector uses it to look for the post on Buffer before creating another
    one, because Buffer offers no idempotency key.

    ``post_id`` and ``account_id`` are plain integers on purpose: the
    publication line may not be committed yet when the attempt starts, so a
    foreign key would either fail or force a premature commit of the whole
    publishing transaction.
    """

    _name = "buffer.publish.attempt"
    _description = "Buffer Publishing Attempt"
    _order = "id desc"

    post_id = fields.Integer(required=True, index=True)
    account_id = fields.Integer(required=True, index=True)
    channel_id = fields.Char(required=True)
    message = fields.Text()
    image_url = fields.Char()
    state = fields.Selection(
        [
            ("pending", "Pending"),
            ("confirmed", "Confirmed"),
            ("abandoned", "Abandoned"),
        ],
        default="pending",
        required=True,
        index=True,
    )
    attempted_at = fields.Datetime(
        default=fields.Datetime.now,
        required=True,
        index=True,
    )
