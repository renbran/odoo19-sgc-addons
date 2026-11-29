# Copyright 2026 Park Group
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo.exceptions import UserError


class BufferMutationError(UserError):
    """A typed Buffer mutation error that must fail only its publication."""


class BufferAmbiguousError(UserError):
    """Buffer did not answer clearly and the post may have been created.

    Raised for a timeout, a dropped connection, a 5xx answer or an unreadable
    body. The publication is recorded as failed but is not retried blindly:
    the connector keeps a durable attempt marker and looks the post up on
    Buffer before it creates another one.
    """
