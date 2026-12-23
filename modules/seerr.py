import hashlib

from requests.exceptions import RequestException
from tenacity import RetryError

from modules import util
from modules.util import Failed

logger = util.logger

builders = ["seerr_requests"]

REQUEST_PAGE_SIZE = 100
DECLINED_STATUS = 3


def _parse_positive_int(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _parse_non_negative_int(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


class Seerr:
    def __init__(self, requests, params):
        self.requests = requests
        self.url = params["url"].rstrip("/")
        self.api_key = params["apikey"]
        logger.secret(self.url)
        logger.secret(self.api_key)

    @property
    def cache_key(self):
        return hashlib.sha256(f"{self.url}\0{self.api_key}".encode("utf-8")).hexdigest()[:16]

    def list_requests(self, media_type):
        if media_type == "movie":
            id_field, id_type = "tmdbId", "tmdb"
        elif media_type == "tv":
            id_field, id_type = "tvdbId", "tvdb"
        else:
            message = f"Seerr Warning: Unsupported media type '{media_type}'"
            logger.warning(message)
            raise Failed(message)

        url = f"{self.url}/api/v1/request"
        headers = {"X-Api-Key": self.api_key}
        skip = 0
        seen = set()
        ids = []

        while True:
            params = {"take": REQUEST_PAGE_SIZE, "skip": skip, "mediaType": media_type}
            try:
                response = self.requests.get(url, params=params, headers=headers)
            except (RequestException, RetryError) as error:
                reason = error.last_attempt.exception() if isinstance(error, RetryError) else error
                message = f"Seerr Warning: Failed to read requests: {reason}"
                logger.warning(message)
                raise Failed(message) from error

            if response.status_code < 200 or response.status_code >= 300:
                try:
                    error = response.json()
                    detail = error.get("message", error.get("error", response.text)) if isinstance(error, dict) else response.text
                except ValueError:
                    detail = response.text
                message = f"Seerr Warning: Failed to read requests with status {response.status_code}: {detail}"
                logger.warning(message)
                raise Failed(message)

            try:
                payload = response.json()
            except ValueError as error:
                message = "Seerr Warning: Request list succeeded but returned invalid JSON"
                logger.warning(message)
                raise Failed(message) from error

            if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
                message = "Seerr Warning: Request list returned an unexpected response body"
                logger.warning(message)
                raise Failed(message)

            results = payload["results"]
            for row in results:
                if not isinstance(row, dict):
                    continue
                if row.get("status") == DECLINED_STATUS:
                    continue
                media = row.get("media")
                if not isinstance(media, dict):
                    continue
                row_type = row.get("type") or media.get("mediaType")
                if row_type and str(row_type).lower() != media_type:
                    continue
                item_id = _parse_positive_int(media.get(id_field))
                if item_id is None or item_id in seen:
                    continue
                seen.add(item_id)
                ids.append((item_id, id_type))

            if not results:
                break
            skip += len(results)
            page_info = payload.get("pageInfo")
            total = _parse_non_negative_int(page_info.get("results")) if isinstance(page_info, dict) else None
            if total is not None:
                if skip >= total:
                    break
            elif len(results) < REQUEST_PAGE_SIZE:
                break

        return ids

    def request(self, media_type, media_id, is4k=False, tvdb_id=None, overrides=None):
        payload = {"mediaType": media_type, "mediaId": int(media_id), "is4k": is4k}
        if media_type == "tv":
            payload["seasons"] = "all"
            if tvdb_id is not None:
                payload["tvdbId"] = int(tvdb_id)
        request_overrides = overrides or {}
        for key, value in request_overrides.items():
            if key == "server_id":
                payload["serverId"] = value
            elif key == "root_folder":
                payload["rootFolder"] = value
            elif key == "quality_profile":
                if isinstance(value, int):
                    payload["profileId"] = value
                else:
                    payload["profileName"] = value

        url = f"{self.url}/api/v1/request"
        try:
            response = self.requests.post(url, json=payload, headers={"X-Api-Key": self.api_key})
            if response.status_code in [202, 409]:
                try:
                    result = response.json()
                    message = result.get("message", response.text) if isinstance(result, dict) else response.text
                except ValueError:
                    message = response.text
                return {"_kometa_status": "duplicate" if response.status_code == 409 else "skipped", "message": message}
            if response.status_code < 200 or response.status_code >= 300:
                try:
                    error = response.json()
                    message = error.get("message", error.get("error", response.text)) if isinstance(error, dict) else response.text
                except ValueError:
                    message = response.text
                raise Failed(f"Seerr Error: Request failed with status {response.status_code}: {message}")
            try:
                return response.json()
            except ValueError as error:
                raise Failed("Seerr Error: Request succeeded but returned invalid JSON") from error
        except Failed:
            raise
        except RequestException as error:
            raise Failed(f"Seerr Error: Request failed: {error}") from error
