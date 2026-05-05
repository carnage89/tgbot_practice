from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

from app.config import Settings

SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
EVENT_TYPES = ["default", "focusTime", "outOfOffice", "workingLocation", "birthday", "fromGmail"]

# Allow token exchange even if provider returns a superset of scopes from previous grants.
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")


class GoogleCalendarClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def _client_config(self) -> dict[str, Any]:
        return {
            "web": {
                "client_id": self.settings.google_client_id,
                "client_secret": self.settings.google_client_secret,
                "auth_uri": AUTH_URI,
                "token_uri": TOKEN_URI,
            }
        }

    def _build_flow(self, state: str | None = None) -> Flow:
        flow = Flow.from_client_config(
            client_config=self._client_config,
            scopes=SCOPES,
            state=state,
        )
        flow.redirect_uri = self.settings.google_redirect_uri
        return flow

    def get_authorization_url(self) -> tuple[str, str]:
        flow = self._build_flow()
        auth_url, state = flow.authorization_url(
            access_type="offline",
            include_granted_scopes="false",
            prompt="consent",
        )
        return auth_url, state

    def exchange_code(self, code: str, state: str | None) -> Credentials:
        flow = self._build_flow(state=state)
        flow.fetch_token(code=code)
        return flow.credentials

    def credentials_from_token_json(self, token_json: str) -> Credentials:
        payload = json.loads(token_json)
        return Credentials.from_authorized_user_info(payload, SCOPES)

    def credentials_from_refresh_token(self, refresh_token: str) -> Credentials:
        return Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri=TOKEN_URI,
            client_id=self.settings.google_client_id,
            client_secret=self.settings.google_client_secret,
            scopes=SCOPES,
        )

    def credentials_to_json(self, credentials: Credentials) -> str:
        return credentials.to_json()

    def ensure_valid_credentials(self, credentials: Credentials) -> Credentials:
        if not credentials.valid and credentials.refresh_token:
            credentials.refresh(Request())
        return credentials

    def list_calendars(self, credentials: Credentials) -> list[dict[str, Any]]:
        self.ensure_valid_credentials(credentials)
        service = build("calendar", "v3", credentials=credentials, cache_discovery=False)
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            data = (
                service.calendarList()
                .list(showHidden=True, maxResults=250, pageToken=page_token)
                .execute()
            )
            items.extend(data.get("items", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return items

    def list_events(
        self,
        credentials: Credentials,
        calendar_id: str,
        time_min: datetime,
        time_max: datetime,
    ) -> list[dict[str, Any]]:
        self.ensure_valid_credentials(credentials)
        service = build("calendar", "v3", credentials=credentials, cache_discovery=False)
        data = (
            service.events()
            .list(
                calendarId=calendar_id,
                timeMin=time_min.isoformat().replace("+00:00", "Z"),
                timeMax=time_max.isoformat().replace("+00:00", "Z"),
                singleEvents=True,
                orderBy="startTime",
                eventTypes=EVENT_TYPES,
            )
            .execute()
        )
        return data.get("items", [])
