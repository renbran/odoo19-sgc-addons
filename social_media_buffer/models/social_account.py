# Copyright 2026 Park Group
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import json
from datetime import datetime, timedelta, timezone

from odoo import fields, models
from odoo.exceptions import UserError

from ..exceptions import BufferAmbiguousError, BufferMutationError

_BUFFER_CREATE_POST_MUTATION = """
mutation BufferCreatePost($input: CreatePostInput!) {
  createPost(input: $input) {
    ... on PostActionSuccess {
      post {
        id
        externalLink
        status
        sentAt
        error {
          message
          rawError
        }
      }
    }
    ... on MutationError {
      message
    }
  }
}
"""

_BUFFER_POST_QUERY = """
query BufferPost($id: PostId!) {
  post(input: { id: $id }) {
    id
    status
    sentAt
    externalLink
    error {
      message
      rawError
    }
    assets {
      source
      mimeType
    }
  }
}
"""

_BUFFER_RECENT_POSTS_QUERY = """
query BufferRecentPosts {
  posts(first: 20, input: {
    organizationId: %(organization_id)s,
    filter: {
      channelIds: [%(channel_id)s],
      createdAt: { start: %(start)s }
    },
    sort: [{ field: createdAt, direction: asc }]
  }) {
    edges {
      node {
        id
        text
        createdAt
        status
        externalLink
        error {
          message
          rawError
        }
        assets {
          source
          mimeType
        }
      }
    }
  }
}
"""


class SocialAccount(models.Model):
    """Buffer channel metadata and post creation."""

    _inherit = "social.account"

    buffer_account_id = fields.Many2one(
        "buffer.account",
        string="Buffer Connection",
        ondelete="set null",
        index=True,
    )
    buffer_channel_id = fields.Char(index=True, copy=False)
    buffer_service = fields.Char()
    buffer_channel_type = fields.Char()

    def validate_access_token(self):
        """Buffer API keys have no expiry date to validate or refresh."""
        buffer_accounts = self.filtered(lambda account: account.media_type == "buffer")
        remaining = self - buffer_accounts
        if remaining:
            return super(SocialAccount, remaining).validate_access_token()
        return True

    def _detects_pending_posts(self):
        """Buffer publishing is live; history import is a later phase."""
        if self.media_type == "buffer":
            return True
        return super()._detects_pending_posts()

    def _buffer_create_post(self, message, due_at=None, image_url=None):
        """Create a Buffer post.

        :return: ``(remote_ref, public_url, status, error_message, sent_at)``.
            The status, the error and the sent time are what Buffer reported
            for the new post, so the caller can tell a post that Buffer
            accepted from one it accepted and then failed to deliver.
        :rtype: tuple
        """
        self.ensure_one()
        if self.media_type != "buffer":
            raise UserError(self.env._("This account is not a Buffer channel."))
        if not self.buffer_account_id or not self.buffer_channel_id:
            raise UserError(
                self.env._(
                    "The Buffer connection and channel ID must be configured "
                    "before publishing."
                )
            )
        share_now = self.buffer_account_id.buffer_use_share_now
        post_input = {
            "text": message or "",
            "channelId": self.buffer_channel_id,
            "schedulingType": "automatic",
            "mode": "shareNow" if share_now or not due_at else "customScheduled",
        }
        if image_url:
            post_input["assets"] = [{"image": {"url": image_url}}]
        if due_at and not share_now:
            due_date = fields.Datetime.to_datetime(due_at)
            if due_date.tzinfo is None:
                due_date = due_date.replace(tzinfo=timezone.utc)
            else:
                due_date = due_date.astimezone(timezone.utc)
            post_input["dueAt"] = due_date.isoformat(timespec="milliseconds").replace(
                "+00:00", "Z"
            )
        data = self.buffer_account_id._buffer_graphql(
            _BUFFER_CREATE_POST_MUTATION, {"input": post_input}
        )
        result = data.get("createPost") or {}
        post = result.get("post") or {}
        if not post and result.get("message"):
            raise BufferMutationError(
                self.env._(
                    "Buffer refused the post: %(error)s", error=result["message"]
                )
            )
        post_id = post.get("id")
        if not post_id:
            raise BufferAmbiguousError(
                self.env._(
                    "Buffer accepted the request without returning a post ID, "
                    "so the post may have been created. Check Buffer before "
                    "retrying."
                )
            )
        return (
            str(post_id),
            post.get("externalLink") or False,
            post.get("status") or False,
            self._buffer_error_message(post.get("error")),
            post.get("sentAt") or False,
        )

    def _buffer_parse_datetime(self, value):
        """Parse a Buffer ISO datetime into Odoo's naive UTC format."""
        if not value:
            return False
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed

    def _buffer_get_post(self, post_id):
        """Read one Buffer post back, including its delivery status."""
        data = self.buffer_account_id._buffer_graphql(
            _BUFFER_POST_QUERY, {"id": post_id}
        )
        return data.get("post") or {}

    def _buffer_error_message(self, error):
        """Flatten the ``PostPublishingError`` payload into plain text."""
        if not error:
            return False
        if not isinstance(error, dict):
            return str(error)
        return " ".join(
            value for value in (error.get("message"), error.get("rawError")) if value
        ) or False

    def _buffer_find_recent_post(self, attempt, line_id=None):
        """Find the Buffer post a pending attempt may have created.

        Buffer has no idempotency key, so after an ambiguous answer the only
        safe retry is to look for the post first. The search is narrowed to
        the attempt's channel and a short window around its creation time,
        then matched on the message or on the Cloudinary image URL.

        :param attempt: a ``buffer.publish.attempt`` record.
        :param int line_id: publication line to ignore when checking whether
            a remote reference is already used by another line.
        :return: the matching Buffer post node, or ``False``.
        :rtype: dict | bool
        """
        self.ensure_one()
        organization_id = self.buffer_account_id.organization_id
        if not organization_id or not self.buffer_channel_id:
            raise UserError(
                self.env._(
                    "The Buffer organization and channel IDs are required to "
                    "reconcile a publishing attempt."
                )
            )
        if not attempt.attempted_at:
            raise UserError(
                self.env._(
                    "The publishing attempt has no timestamp, so its Buffer "
                    "post cannot be looked up safely."
                )
            )
        start = attempt.attempted_at - timedelta(minutes=2)
        start_iso = fields.Datetime.to_string(start).replace(" ", "T") + "Z"
        query = _BUFFER_RECENT_POSTS_QUERY % {
            "organization_id": json.dumps(organization_id),
            "channel_id": json.dumps(self.buffer_channel_id),
            "start": json.dumps(start_iso),
        }
        data = self.buffer_account_id._buffer_graphql(query)
        edges = (data.get("posts") or {}).get("edges") or []
        candidates = []
        for edge in edges:
            node = edge.get("node") or {}
            remote_ref = node.get("id")
            if not remote_ref or not self._buffer_node_matches_attempt(
                node, attempt
            ):
                continue
            domain = [("remote_ref", "=", str(remote_ref))]
            if line_id:
                domain.append(("id", "!=", line_id))
            if self.env["social.post.account"].sudo().search(domain, limit=1):
                continue
            candidates.append(node)
        if not candidates:
            return False
        candidates.sort(key=lambda node: node.get("createdAt") or "")
        return candidates[0]

    def _buffer_node_matches_attempt(self, node, attempt):
        """Whether a Buffer post is the one the pending attempt created."""
        message = " ".join((attempt.message or "").split())
        node_text = " ".join((node.get("text") or "").split())
        if message and node_text and (
            node_text == message or node_text[:120] == message[:120]
        ):
            return True
        image_url = (attempt.image_url or "").strip()
        if image_url:
            return any(
                (asset.get("source") or "").strip() == image_url
                for asset in node.get("assets") or []
            )
        return False
