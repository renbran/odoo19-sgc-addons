After importing channels, create a Social Media post and select one or more
Buffer accounts.

- **Post now** creates the Buffer post with `schedulingType: automatic` and
  `mode: shareNow`, so Buffer publishes immediately.
- **Schedule** creates it with `mode: customScheduled` and sends Odoo's schedule
  date as a UTC ISO 8601 `dueAt` value. When **Publish immediately from Odoo**
  is enabled on the Buffer connection, the scheduled post is sent with
  `mode: shareNow` when Odoo's cron reaches its date instead. Odoo remains the
  scheduler and Buffer's scheduled-post limit does not apply.

A successful call stores Buffer's post ID as the publication remote reference
and its `externalLink`, when Buffer already provides one. In this publishing
flow, **Posted** means Buffer accepted the post; queued and custom-scheduled
posts can still be awaiting delivery by Buffer. A 15-minute cron reads the
delivery status back from Buffer and records `sentAt`; a delivery error moves
the publication to **Failed** with Buffer's reason instead of leaving it
marked as posted.

A typed Buffer `MutationError` or a response without a post ID fails only the
affected publication. HTTP throttling, GraphQL errors, validation failures, and
connection errors are retained as readable failure reasons.

A timeout, dropped connection or 5xx answer is ambiguous: Buffer may have
created the post even though Odoo did not receive the ID. The publication is
flagged as having an unknown outcome, and the attempt is recorded before the
call. The next attempt looks the post up on Buffer by channel and creation
window, and reuses the remote post instead of creating a duplicate. If no post
is found, the retry proceeds.

Buffer accepts media only as a stable public URL. Set **Buffer Image URL** on the
post to a public Cloudinary (or other permanent) HTTPS URL. The URL is sent as
the single image asset; Odoo attachments are not uploaded to Buffer and the
field is frozen once the post has been published.
