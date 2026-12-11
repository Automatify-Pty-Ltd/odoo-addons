import re

import requests

from odoo import fields
from odoo.exceptions import UserError

from odoo.addons.automatify_social.providers.base import (
    AmbiguousPublishError,
    ProviderPublishResult,
    SocialProvider,
)


class XProvider(SocialProvider):
    key = "x"
    label = "X"
    endpoint = "https://api.x.com/2/tweets"
    media_endpoint = "https://api.x.com/2/media/upload"
    media_chunk_size = 4 * 1024 * 1024
    timeout = 20

    @staticmethod
    def _response_detail(response):
        return (response.text or "")[:1000]

    @staticmethod
    def _auth_headers(token):
        return {"Authorization": f"Bearer {token}"}

    def _upload_image(self, account, attachment, token):
        allowed_types = {"image/jpeg", "image/png", "image/webp"}
        if attachment.mimetype not in allowed_types:
            raise UserError("X image publishing supports JPG, PNG, and WebP files.")
        raw = bytes(attachment.raw or b"")
        if not raw:
            raise UserError("The selected X image attachment is empty.")

        try:
            initialize = requests.post(
                f"{self.media_endpoint}/initialize",
                headers={
                    **self._auth_headers(token),
                    "Content-Type": "application/json",
                },
                json={
                    "total_bytes": len(raw),
                    "media_type": attachment.mimetype,
                    "media_category": "tweet_image",
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise UserError(f"X media initialization failed: {exc}") from exc

        if not 200 <= initialize.status_code < 300:
            message = (
                f"X rejected media initialization ({initialize.status_code}): "
                f"{self._response_detail(initialize)}"
            )
            if initialize.status_code in (401, 403):
                account.write({"connection_state": "error", "last_error": message})
            raise UserError(message)

        media_id = ((initialize.json() or {}).get("data") or {}).get("id")
        if not media_id:
            raise UserError("X media initialization did not return a media id.")

        for segment_index, offset in enumerate(range(0, len(raw), self.media_chunk_size)):
            chunk = raw[offset : offset + self.media_chunk_size]
            try:
                appended = requests.post(
                    f"{self.media_endpoint}/{media_id}/append",
                    headers=self._auth_headers(token),
                    data={"segment_index": str(segment_index)},
                    files={
                        "media": (
                            attachment.name or "social-image",
                            chunk,
                            attachment.mimetype,
                        )
                    },
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                raise UserError(f"X media upload failed: {exc}") from exc

            if not 200 <= appended.status_code < 300:
                raise UserError(
                    f"X rejected media upload ({appended.status_code}): "
                    f"{self._response_detail(appended)}"
                )

        try:
            finalized = requests.post(
                f"{self.media_endpoint}/{media_id}/finalize",
                headers=self._auth_headers(token),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise UserError(f"X media finalize failed: {exc}") from exc

        if not 200 <= finalized.status_code < 300:
            raise UserError(
                f"X rejected media finalize ({finalized.status_code}): "
                f"{self._response_detail(finalized)}"
            )
        return media_id

    def publish(self, account, post):
        token = account._x_get_access_token()
        payload = {"text": post._message_text_for_account(account)}

        if post.image_ids:
            image = post.image_ids.ensure_one()
            media_id = self._upload_image(account, image, token)
            payload["media"] = {"media_ids": [media_id]}

        try:
            response = requests.post(
                self.endpoint,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise AmbiguousPublishError(
                "X publication outcome is unknown because the response was lost. "
                "Verify the post on X before attempting any retry."
            ) from exc

        if response.status_code >= 500:
            raise AmbiguousPublishError(
                "X publication outcome is unknown because X returned a server error after "
                "the publish request. Verify the post on X before attempting any retry."
            )

        if response.status_code != 201:
            detail = self._response_detail(response)
            message = f"X rejected the post ({response.status_code}): {detail}"
            if response.status_code in (401, 403):
                account.write(
                    {
                        "connection_state": "error",
                        "last_error": message,
                    }
                )
            raise UserError(message)

        try:
            response_payload = response.json()
        except (ValueError, requests.RequestException) as exc:
            raise AmbiguousPublishError(
                "X accepted the publication request but returned an unreadable response. "
                "Verify the post on X before attempting any retry."
            ) from exc

        payload = response_payload.get("data") if isinstance(response_payload, dict) else None
        post_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(post_id, str) or not re.fullmatch(r"[1-9][0-9]{0,31}", post_id):
            raise AmbiguousPublishError(
                "X accepted the publication request but did not return a post id. "
                "Verify the post on X before attempting any retry."
            )
        username = (account.handle or "").lstrip("@")
        external_url = (
            f"https://x.com/{username}/status/{post_id}"
            if re.fullmatch(r"[A-Za-z0-9_]{1,15}", username)
            else f"https://x.com/i/web/status/{post_id}"
        )
        return ProviderPublishResult(
            external_post_id=post_id,
            external_url=external_url,
            published_at=fields.Datetime.now(),
        )
