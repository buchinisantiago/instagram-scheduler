"""Instagram Graph API client — handles auth and publishing."""
import os
import time
import requests

INSTAGRAM_AUTH_URL = "https://api.instagram.com/oauth/authorize"
INSTAGRAM_TOKEN_URL = "https://api.instagram.com/oauth/access_token"
INSTAGRAM_LONG_LIVED_URL = "https://graph.instagram.com/access_token"
INSTAGRAM_REFRESH_URL = "https://graph.instagram.com/refresh_access_token"
GRAPH_API_BASE = "https://graph.instagram.com/v21.0"

SCOPES = "instagram_business_basic,instagram_business_content_publish"


def get_auth_url(app_id: str, redirect_uri: str, state: str = "") -> str:
    params = (
        f"?client_id={app_id}"
        f"&redirect_uri={redirect_uri}"
        f"&scope={SCOPES}"
        f"&response_type=code"
        f"&state={state}"
    )
    return INSTAGRAM_AUTH_URL + params


def exchange_code_for_token(app_id: str, app_secret: str, redirect_uri: str, code: str) -> dict:
    """Exchange authorization code for a short-lived token, then upgrade to long-lived."""
    resp = requests.post(INSTAGRAM_TOKEN_URL, data={
        "client_id": app_id,
        "client_secret": app_secret,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
        "code": code,
    })
    resp.raise_for_status()
    short = resp.json()
    short_token = short["access_token"]
    return upgrade_to_long_lived(short_token, app_secret)


def upgrade_to_long_lived(short_token: str, app_secret: str) -> dict:
    """Upgrade a short-lived token to a 60-day long-lived token."""
    resp = requests.get(INSTAGRAM_LONG_LIVED_URL, params={
        "grant_type": "ig_exchange_token",
        "client_secret": app_secret,
        "access_token": short_token,
    })
    resp.raise_for_status()
    data = resp.json()
    data["expires_at"] = int(time.time()) + data.get("expires_in", 5184000)
    return data


def refresh_long_lived_token(token: str) -> dict:
    """Refresh a long-lived token before it expires (call when < 10 days remain)."""
    resp = requests.get(INSTAGRAM_REFRESH_URL, params={
        "grant_type": "ig_refresh_token",
        "access_token": token,
    })
    resp.raise_for_status()
    data = resp.json()
    data["expires_at"] = int(time.time()) + data.get("expires_in", 5184000)
    return data


def get_user_info(token: str) -> dict:
    resp = requests.get(f"{GRAPH_API_BASE}/me", params={
        "fields": "id,username,account_type",
        "access_token": token,
    })
    resp.raise_for_status()
    return resp.json()


def create_image_container(ig_user_id: str, token: str, image_url: str, caption: str) -> str:
    """Step 1 of 2: Create a media container. Returns container ID."""
    resp = requests.post(f"{GRAPH_API_BASE}/{ig_user_id}/media", data={
        "image_url": image_url,
        "caption": caption,
        "access_token": token,
    })
    resp.raise_for_status()
    return resp.json()["id"]


def create_video_container(ig_user_id: str, token: str, video_url: str, caption: str, media_type: str = "REELS") -> str:
    """Step 1 of 2: Create a video/reel container. Returns container ID."""
    resp = requests.post(f"{GRAPH_API_BASE}/{ig_user_id}/media", data={
        "video_url": video_url,
        "caption": caption,
        "media_type": media_type,
        "access_token": token,
    })
    resp.raise_for_status()
    return resp.json()["id"]


def check_container_status(container_id: str, token: str) -> str:
    """Returns status: IN_PROGRESS, FINISHED, ERROR, etc."""
    resp = requests.get(f"{GRAPH_API_BASE}/{container_id}", params={
        "fields": "status_code",
        "access_token": token,
    })
    resp.raise_for_status()
    return resp.json().get("status_code", "UNKNOWN")


def publish_container(ig_user_id: str, token: str, container_id: str) -> str:
    """Step 2 of 2: Publish a finished media container. Returns media ID."""
    resp = requests.post(f"{GRAPH_API_BASE}/{ig_user_id}/media_publish", data={
        "creation_id": container_id,
        "access_token": token,
    })
    resp.raise_for_status()
    return resp.json()["id"]


def publish_image(ig_user_id: str, token: str, image_url: str, caption: str) -> str:
    """Convenience: create container + publish. Returns published media ID."""
    container_id = create_image_container(ig_user_id, token, image_url, caption)
    # Images are usually ready immediately; retry a few times just in case
    for _ in range(5):
        status = check_container_status(container_id, token)
        if status == "FINISHED":
            break
        if status == "ERROR":
            raise RuntimeError(f"Container {container_id} failed with status ERROR")
        time.sleep(2)
    return publish_container(ig_user_id, token, container_id)
