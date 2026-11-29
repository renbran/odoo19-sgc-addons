# Copyright 2026 Park Group
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import fields, models


class SocialPost(models.Model):
    _inherit = "social.post"

    buffer_image_url = fields.Char(
        string="Buffer Image URL",
        help="Public, permanent image URL sent to Buffer as the post asset. "
        "Use a Cloudinary secure URL, not a signed or expiring link.",
    )

    def _get_locked_content_fields(self):
        """Freeze the Buffer image once the post reached a social media."""
        return super()._get_locked_content_fields() + ("buffer_image_url",)
