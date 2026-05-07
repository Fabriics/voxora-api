"""
Microsoft Graph API calendar helper.

Provides OAuth2 token lifecycle management and calendar operations for
Microsoft 365 / Outlook via the Graph API (https://graph.microsoft.com/v1.0).

All HTTP calls use httpx async — no blocking I/O.

Token endpoint: https://login.microsoftonline.com/common/oauth2/v2.0/token
Authorization endpoint: https://login.microsoftonline.com/common/oauth2/v2.0/authorize

Reference:
- https://learn.microsoft.com/en-us/graph/api/resources/calendar
- https://learn.microsoft.com/en-us/graph/auth-v2-user
"""

from __future__ import annotations

import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_AUTH_BASE   = "https://login.microsoftonline.com/common/oauth2/v2.0"
_GRAPH_BASE  = "https://graph.microsoft.com/v1.0"


# ── OAuth helpers ──────────────────────────────────────────────────────────────

def get_auth_url(state: str) -> str:
    """
    Build Microsoft OAuth2 authorization URL.

    state should be a CSRF nonce from oauth_state.generate_oauth_state().
    """
    client_id    = settings.microsoft_oauth_client_id
    redirect_uri = settings.microsoft_oauth_redirect_uri
    scopes       = settings.microsoft_oauth_scopes

    if not client_id or not redirect_uri:
        raise ValueError(
            "Microsoft OAuth non configurato. "
            "Imposta MICROSOFT_OAUTH_CLIENT_ID e MICROSOFT_OAUTH_REDIRECT_URI."
        )

    params = {
        "client_id":     client_id,
        "redirect_uri":  redirect_uri,
        "response_type": "code",
        "scope":         scopes,
        "response_mode": "query",
        "state":         state,
    }
    return f"{_AUTH_BASE}/authorize?" + urllib.parse.urlencode(params)


async def exchange_code_for_tokens(code: str) -> dict[str, Any]:
    """
    Exchange an authorization code for access + refresh tokens.

    Returns dict with keys: access_token, refresh_token, expires_in, token_type.
    Raises HTTPException(400) on failure.
    """
    from fastapi import HTTPException

    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.post(
            f"{_AUTH_BASE}/token",
            data={
                "client_id":     settings.microsoft_oauth_client_id,
                "client_secret": settings.microsoft_oauth_client_secret,
                "redirect_uri":  settings.microsoft_oauth_redirect_uri,
                "code":          code,
                "grant_type":    "authorization_code",
                "scope":         settings.microsoft_oauth_scopes,
            },
        )

    if r.status_code != 200:
        logger.error("microsoft_token_exchange_failed", status=r.status_code, body=r.text[:300])
        raise HTTPException(
            status_code=400,
            detail=f"Microsoft token exchange failed: {r.text[:200]}",
        )

    return r.json()


async def refresh_access_token(refresh_token: str) -> dict[str, Any]:
    """
    Refresh an expired access token using the refresh_token.

    Returns the full token response dict.
    Raises HTTPException(400) on failure.
    """
    from fastapi import HTTPException

    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.post(
            f"{_AUTH_BASE}/token",
            data={
                "client_id":     settings.microsoft_oauth_client_id,
                "client_secret": settings.microsoft_oauth_client_secret,
                "redirect_uri":  settings.microsoft_oauth_redirect_uri,
                "refresh_token": refresh_token,
                "grant_type":    "refresh_token",
                "scope":         settings.microsoft_oauth_scopes,
            },
        )

    if r.status_code != 200:
        logger.error("microsoft_token_refresh_failed", status=r.status_code, body=r.text[:300])
        raise HTTPException(
            status_code=400,
            detail=f"Microsoft token refresh failed: {r.text[:200]}",
        )

    return r.json()


async def get_primary_calendar_id(access_token: str) -> str:
    """
    Fetch the default calendar ID for the authenticated user.

    Falls back to "primary" if the API call fails.
    """
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"{_GRAPH_BASE}/me/calendar",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if r.status_code == 200:
                return r.json().get("id", "primary")
    except Exception as exc:
        logger.warning("microsoft_get_calendar_id_failed", error=str(exc))
    return "primary"


# ── Calendar operations ───────────────────────────────────────────────────────

async def list_events(
    access_token: str,
    calendar_id: str,
    start: datetime,
    end: datetime,
) -> list[dict[str, Any]]:
    """
    List events in the given calendar between start and end (UTC).

    Returns a list of Graph event objects.
    """
    start_str = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_str   = end.strftime("%Y-%m-%dT%H:%M:%SZ")

    url = (
        f"{_GRAPH_BASE}/me/calendars/{calendar_id}/events"
        f"?$select=id,subject,start,end,isCancelled"
        f"&$filter=start/dateTime ge '{start_str}' and end/dateTime le '{end_str}'"
        f"&$top=250"
    )

    events: list[dict] = []
    async with httpx.AsyncClient(timeout=20.0) as client:
        while url:
            r = await client.get(url, headers={"Authorization": f"Bearer {access_token}"})
            if r.status_code != 200:
                logger.error("microsoft_list_events_failed", status=r.status_code)
                break
            data  = r.json()
            events.extend(data.get("value", []))
            url   = data.get("@odata.nextLink")  # pagination

    return events


async def create_event(
    access_token: str,
    calendar_id: str,
    subject: str,
    start: datetime,
    end: datetime,
    body_text: str = "",
    timezone_str: str = "Europe/Rome",
) -> dict[str, Any]:
    """
    Create a calendar event in the specified calendar.

    Returns the created event dict (contains "id" for later deletion).
    """
    payload = {
        "subject": subject,
        "start": {
            "dateTime": start.strftime("%Y-%m-%dT%H:%M:%S"),
            "timeZone": timezone_str,
        },
        "end": {
            "dateTime": end.strftime("%Y-%m-%dT%H:%M:%S"),
            "timeZone": timezone_str,
        },
        "body": {
            "contentType": "text",
            "content": body_text,
        },
    }

    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.post(
            f"{_GRAPH_BASE}/me/calendars/{calendar_id}/events",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type":  "application/json",
            },
            json=payload,
        )

    if r.status_code not in (200, 201):
        logger.error("microsoft_create_event_failed", status=r.status_code, body=r.text[:300])
        raise RuntimeError(f"Microsoft create_event failed: {r.status_code}")

    return r.json()


async def delete_event(
    access_token: str,
    calendar_id: str,
    event_id: str,
) -> None:
    """
    Delete a calendar event by its Graph event ID.

    Silently ignores 404 (already deleted).
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.delete(
            f"{_GRAPH_BASE}/me/calendars/{calendar_id}/events/{event_id}",
            headers={"Authorization": f"Bearer {access_token}"},
        )

    if r.status_code not in (204, 404):
        logger.error("microsoft_delete_event_failed", status=r.status_code, event_id=event_id)
        raise RuntimeError(f"Microsoft delete_event failed: {r.status_code}")
