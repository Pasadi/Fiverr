"""Upload to YouTube with the Data API v3 (OAuth), then add captions, a comment and a playlist."""
from __future__ import annotations

import os
import random
import time
from pathlib import Path

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",  # captions, comments, playlists
]
RETRYABLE = {500, 502, 503, 504}


TOKEN_URI = "https://oauth2.googleapis.com/token"
DEVICE_CODE_URI = "https://oauth2.googleapis.com/device/code"
# Google limits which scopes the TV/device sign-in may request; this broader one is accepted there.
DEVICE_FALLBACK_SCOPES = ["https://www.googleapis.com/auth/youtube"]


def _client_from_env() -> tuple[str, str] | None:
    cid, secret = os.environ.get("YOUTUBE_CLIENT_ID"), os.environ.get("YOUTUBE_CLIENT_SECRET")
    return (cid, secret) if cid and secret else None


def device_login(client_id: str, client_secret: str, token_file: Path, log=print) -> Credentials:
    """Sign in from any phone: visit google.com/device and type the code shown."""
    for scopes in (SCOPES, DEVICE_FALLBACK_SCOPES):
        r = requests.post(DEVICE_CODE_URI, data={"client_id": client_id, "scope": " ".join(scopes)}, timeout=30)
        if r.status_code == 200:
            break
        if "invalid_scope" not in r.text:
            raise RuntimeError(f"device sign-in failed: {r.text[:300]}")
    else:
        raise RuntimeError(f"device sign-in failed: {r.text[:300]}")
    d = r.json()
    url = d.get("verification_url") or d.get("verification_uri")
    log(f"\n  >>> On your phone open {url} and enter the code:  {d['user_code']}\n", )
    interval, deadline = int(d.get("interval", 5)), time.time() + int(d.get("expires_in", 1800))
    while time.time() < deadline:
        time.sleep(interval)
        t = requests.post(TOKEN_URI, data={
            "client_id": client_id, "client_secret": client_secret, "device_code": d["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}, timeout=30).json()
        err = t.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        if err:
            raise RuntimeError(f"sign-in not completed: {err} {t.get('error_description', '')}")
        creds = Credentials(t["access_token"], refresh_token=t.get("refresh_token"), token_uri=TOKEN_URI,
                            client_id=client_id, client_secret=client_secret, scopes=t.get("scope", "").split())
        token_file.write_text(creds.to_json(), encoding="utf-8")
        log(f"  signed in; scopes: {t.get('scope')}")
        return creds
    raise RuntimeError("sign-in code expired; run login again")


def get_credentials(client_secrets: Path, token_file: Path, log=print, allow_device: bool = True) -> Credentials:
    creds = None
    if token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file))
    elif os.environ.get("YOUTUBE_REFRESH_TOKEN") and _client_from_env():
        cid, secret = _client_from_env()
        creds = Credentials(None, refresh_token=os.environ["YOUTUBE_REFRESH_TOKEN"], token_uri=TOKEN_URI,
                            client_id=cid, client_secret=secret)
    if creds and creds.valid:
        return creds
    if creds and creds.refresh_token:
        creds.refresh(Request())
        token_file.write_text(creds.to_json(), encoding="utf-8")
        return creds
    if client_secrets.exists():  # computer with a browser
        flow = InstalledAppFlow.from_client_secrets_file(str(client_secrets), SCOPES)
        creds = flow.run_local_server(port=0, open_browser=True)
        token_file.write_text(creds.to_json(), encoding="utf-8")
        return creds
    if allow_device and _client_from_env():
        return device_login(*_client_from_env(), token_file, log=log)
    raise FileNotFoundError(
        "No YouTube sign-in available. Either put client_secret.json here (computer), or set "
        "YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET and run `python -m shorts_agent login` (phone). See README.md.")


def get_service(client_secrets: Path, token_file: Path, log=print):
    creds = get_credentials(client_secrets, token_file, log=log)
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def upload_video(yt, video: Path, *, title: str, description: str, tags: list[str], category_id: str,
                 language: str = "en", privacy: str = "public", publish_at: str | None = None,
                 synthetic_media: bool = True, log=print) -> str:
    status = {
        "privacyStatus": "private" if publish_at else privacy,
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": synthetic_media,
    }
    if publish_at:
        status["publishAt"] = publish_at  # ISO 8601, e.g. 2026-12-01T15:00:00Z
    body = {
        "snippet": {"title": title, "description": description, "tags": tags, "categoryId": category_id,
                    "defaultLanguage": language, "defaultAudioLanguage": language},
        "status": status,
    }
    media = MediaFileUpload(str(video), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    request = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    response, attempt = None, 0
    while response is None:
        try:
            status_, response = request.next_chunk()
            if status_:
                log(f"  uploading... {int(status_.progress() * 100)}%")
        except HttpError as e:
            if e.resp.status not in RETRYABLE or attempt >= 6:
                raise
            attempt += 1
            time.sleep(min(2 ** attempt + random.random(), 60))
    return response["id"]


def upload_captions(yt, video_id: str, srt: Path, language: str = "en") -> None:
    yt.captions().insert(
        part="snippet",
        body={"snippet": {"videoId": video_id, "language": language, "name": "", "isDraft": False}},
        media_body=MediaFileUpload(str(srt), mimetype="application/octet-stream"),
    ).execute()


def post_comment(yt, video_id: str, text: str) -> str:
    resp = yt.commentThreads().insert(
        part="snippet",
        body={"snippet": {"videoId": video_id, "topLevelComment": {"snippet": {"textOriginal": text}}}},
    ).execute()
    return resp["id"]


def add_to_playlist(yt, video_id: str, playlist_title: str, description: str = "") -> str:
    playlist_id = None
    req = yt.playlists().list(part="snippet", mine=True, maxResults=50)
    while req is not None and playlist_id is None:
        resp = req.execute()
        for p in resp.get("items", []):
            if p["snippet"]["title"].lower() == playlist_title.lower():
                playlist_id = p["id"]
                break
        req = yt.playlists().list_next(req, resp)
    if playlist_id is None:
        playlist_id = yt.playlists().insert(
            part="snippet,status",
            body={"snippet": {"title": playlist_title[:150], "description": description[:5000]},
                  "status": {"privacyStatus": "public"}},
        ).execute()["id"]
    yt.playlistItems().insert(
        part="snippet",
        body={"snippet": {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}},
    ).execute()
    return playlist_id
