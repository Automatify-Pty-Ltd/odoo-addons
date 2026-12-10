from datetime import timedelta
from urllib.parse import quote
import re
import time

import requests

from odoo import fields
from odoo.exceptions import UserError

from odoo.addons.automatify_social.providers.base import (
    AmbiguousPublishError,
    ProviderPublishResult,
    SocialProvider,
)


class LinkedInProvider(SocialProvider):
    key = "linkedin"
    label = "LinkedIn"
    endpoint = "https://api.linkedin.com/rest/posts"
    image_initialize_endpoint = "https://api.linkedin.com/rest/images?action=initializeUpload"
    image_status_endpoint = "https://api.linkedin.com/rest/images/{image_urn}"
    image_poll_attempts = 10
    image_poll_interval = 1
    timeout = 20

    @staticmethod
    def _escape_commentary(text):
        """Encode plain text for LinkedIn little Text Format.

        Parentheses and other reserved characters must be escaped or LinkedIn
        may silently discard everything after an unescaped character. Preserve
        actual #hashtags as LinkedIn hashtag elements.
        """
        text = text or ""
        reserved = r"\|{}@[]()<>#*_~"
        output = []
        for index, char in enumerate(text):
            is_hashtag = (
                char == "#"
                and index + 1 < len(text)
                and (text[index + 1].isalnum() or text[index + 1] == "_")
                and (index == 0 or not (text[index - 1].isalnum() or text[index - 1] == "_"))
            )
            if char in reserved and not is_hashtag:
                output.append("\\")
            output.append(char)
        return "".join(output)

    @staticmethod
    def _headers(token, version, content_type="application/json"):
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": content_type,
            "X-Restli-Protocol-Version": "2.0.0",
            "Linkedin-Version": version,
        }

    @staticmethod
    def _response_detail(response):
        return (response.text or "")[:1000]

    def _wait_for_image_available(self, account, image_urn, token, version):
        headers = self._headers(token, version)
        endpoint = self.image_status_endpoint.format(image_urn=quote(image_urn, safe=""))

        for attempt in range(self.image_poll_attempts):
            try:
                response = requests.get(
                    endpoint,
                    headers=headers,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                raise UserError(f"LinkedIn image status check failed: {exc}") from exc

            if response.status_code >= 500:
                if attempt + 1 < self.image_poll_attempts:
                    time.sleep(self.image_poll_interval)
                    continue
                raise UserError(
                    "LinkedIn image processing could not be confirmed because LinkedIn "
                    "kept returning server errors. Try publishing again later."
                )

            if response.status_code != 200:
                message = (
                    f"LinkedIn rejected image status lookup ({response.status_code}): "
                    f"{self._response_detail(response)}"
                )
                if response.status_code in (401, 403):
                    account.write({"connection_state": "error", "last_error": message})
                raise UserError(message)

            try:
                status = (response.json() or {}).get("status")
            except (ValueError, TypeError) as exc:
                raise UserError(
                    "LinkedIn image status response could not be read safely."
                ) from exc

            if status == "AVAILABLE":
                return
            if status == "PROCESSING_FAILED":
                raise UserError(
                    "LinkedIn could not process the uploaded image. Check the image format and "
                    "dimensions, then try again."
                )
            if status not in ("WAITING_UPLOAD", "PROCESSING"):
                raise UserError(
                    f"LinkedIn returned unexpected image processing status: {status or 'empty'}."
                )

            if attempt + 1 < self.image_poll_attempts:
                time.sleep(self.image_poll_interval)

        raise UserError(
            "LinkedIn image is still processing. Try publishing again after processing completes."
        )

    def _upload_image(self, account, attachment, token, author, version):
        allowed_types = {"image/jpeg", "image/png", "image/gif"}
        if attachment.mimetype not in allowed_types:
            raise UserError(
                "LinkedIn image publishing supports JPG, PNG, and GIF files."
            )
        content = bytes(attachment.raw or b"")
        if not content:
            raise UserError("The selected LinkedIn image attachment is empty.")

        headers = self._headers(token, version)
        try:
            initialize = requests.post(
                self.image_initialize_endpoint,
                headers=headers,
                json={"initializeUploadRequest": {"owner": author}},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise UserError(f"LinkedIn image initialization failed: {exc}") from exc

        if initialize.status_code != 200:
            message = (
                f"LinkedIn rejected image initialization ({initialize.status_code}): "
                f"{self._response_detail(initialize)}"
            )
            if initialize.status_code in (401, 403):
                account.write({"connection_state": "error", "last_error": message})
            raise UserError(message)

        value = (initialize.json() or {}).get("value") or {}
        upload_url = value.get("uploadUrl")
        image_urn = value.get("image")
        if not upload_url or not image_urn:
            raise UserError(
                "LinkedIn image initialization did not return an upload URL and image URN."
            )

        try:
            uploaded = requests.put(
                upload_url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": attachment.mimetype,
                },
                data=content,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise UserError(f"LinkedIn image upload failed: {exc}") from exc

        if uploaded.status_code not in (200, 201, 202):
            raise UserError(
                f"LinkedIn rejected image upload ({uploaded.status_code}): "
                f"{self._response_detail(uploaded)}"
            )

        self._wait_for_image_available(account, image_urn, token, version)
        return image_urn

    def publish(self, account, post):
        if (
            account.linkedin_token_expires_at
            and account.linkedin_token_expires_at
            <= fields.Datetime.now() + timedelta(minutes=1)
        ):
            account.write(
                {
                    "connection_state": "error",
                    "last_error": "LinkedIn access token expired; reconnect the account.",
                }
            )
            raise UserError("LinkedIn access token expired; reconnect the account.")

        token = account.linkedin_access_token
        author = account.linkedin_author_urn or account.external_account_id
        version = account.linkedin_api_version or "202609"
        if not token:
            raise UserError("LinkedIn access token is not configured for this account.")
        if not author:
            raise UserError("LinkedIn author URN is not configured for this account.")

        payload = {
            "author": author,
            "commentary": self._escape_commentary(post._message_text_for_account(account)),
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }

        if post.image_ids:
            image = post.image_ids.ensure_one()
            image_urn = self._upload_image(account, image, token, author, version)
            payload["content"] = {
                "media": {
                    "id": image_urn,
                    "altText": (image.name or "Social post image")[:120],
                }
            }

        headers = self._headers(token, version)
        try:
            response = requests.post(
                self.endpoint,
                headers=headers,
                json=payload,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise AmbiguousPublishError(
                "LinkedIn publication outcome is unknown because the response was lost. "
                "Verify the post on LinkedIn before attempting any retry."
            ) from exc

        if response.status_code >= 500:
            raise AmbiguousPublishError(
                "LinkedIn publication outcome is unknown because LinkedIn returned a server "
                "error after the publish request. Verify the post on LinkedIn before attempting "
                "any retry."
            )

        if response.status_code != 201:
            detail = self._response_detail(response)
            message = f"LinkedIn rejected the post ({response.status_code}): {detail}"
            if response.status_code in (401, 403):
                account.write(
                    {
                        "connection_state": "error",
                        "last_error": message,
                    }
                )
            raise UserError(message)

        post_urn = response.headers.get("x-restli-id")
        if not isinstance(post_urn, str) or not re.fullmatch(r"urn:li:(share|ugcPost):[1-9][0-9]*", post_urn):
            raise AmbiguousPublishError(
                "LinkedIn accepted the request without a valid post ID. Check LinkedIn before retrying."
            )
        external_url = f"https://www.linkedin.com/feed/update/{post_urn}/"
        return ProviderPublishResult(
            external_post_id=post_urn,
            external_url=external_url,
            published_at=fields.Datetime.now(),
        )
