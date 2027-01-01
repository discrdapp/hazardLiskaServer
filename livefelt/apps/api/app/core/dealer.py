"""Standalone LiveFelt keeps owner permissions. Integrated accounts need the admin role."""
from app.core.config import get_settings


def can_deal(table, user):
    if user.role == "ADMIN":
        return True
    return (not user.hazard_id and not get_settings().hazard_identity_url
            and not getattr(user, "_integrated", False) and table.owner_id == user.id)


def listed(table):
    return table.listed and table.status == "ACTIVE"


def confirmed_admin(settings, token, user_id):
    """Check current Node permissions for a previously authenticated administrator."""
    import httpx
    import uuid

    try:
        if not token:
            return False
        response = httpx.post(settings.hazard_identity_url, headers={"Authorization": "Bearer " + token},
                              timeout=3, follow_redirects=False, trust_env=False)
        response.raise_for_status()
        data = response.json()
        expected = uuid.uuid5(uuid.NAMESPACE_URL, "hazardliska:users:" + data["id"])
        return (user_id is None or str(expected) == user_id) and data.get("dealer") is True
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return False
