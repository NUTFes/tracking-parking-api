"""Verification of ID tokens issued by the NUTMEG common auth platform
(Keycloak). Takes the place of app/google_auth.py's token check for both
consoles when settings.kc_public_url is set.

People still sign in with their Google account — Keycloak does that part —
so the same NUTFes email format applies here (google_auth.
require_nutfes_email).

Keycloak's tokens live only a few minutes and it refuses to renew them for a
disabled account. Checking the token itself on every request, with no session
of ours on top, is therefore what makes disabling someone in Keycloak take
effect here."""
from functools import lru_cache

import jwt

from app.config import settings
from app.exceptions import ServiceUnavailableError, UnauthorizedError
from app.google_auth import require_nutfes_email

# Set by the platform, and the same in both consoles (src/auth/keycloak.ts).
# Each console is its own Keycloak client, and an endpoint only accepts tokens
# issued to the console it belongs to.
REALM = "nutfes"
MANAGER_CLIENT_ID = "trapa-manager"
ADMIN_CLIENT_ID = "trapa-admin"

# Tokens arrive here moments after they're issued, so a clock running slightly
# behind Keycloak's would otherwise reject them as "not yet valid".
_CLOCK_SKEW_SECONDS = 10


def _realm_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/realms/{REALM}"


@lru_cache(maxsize=1)
def _jwks_client(jwks_url: str) -> jwt.PyJWKClient:
    # Keeps the signing keys for 5 minutes, and refetches them early when a
    # token names a key it doesn't know — key rotation needs nothing from us.
    return jwt.PyJWKClient(jwks_url, timeout=5)


def verify_keycloak_id_token(raw_token: str, *, client_id: str) -> str:
    """Checks that the token was signed by our realm, is still valid, and was
    issued to `client_id`, then enforces the NUTFes email format. Returns the
    verified, lower-cased email address. Raises UnauthorizedError if any of
    that fails, ServiceUnavailableError if Keycloak's keys can't be fetched."""
    jwks_url = f"{_realm_url(settings.kc_internal_url or settings.kc_public_url)}/protocol/openid-connect/certs"
    try:
        signing_key = _jwks_client(jwks_url).get_signing_key_from_jwt(raw_token)
        payload = jwt.decode(
            raw_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=client_id,
            issuer=_realm_url(settings.kc_public_url),
            leeway=_CLOCK_SKEW_SECONDS,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except jwt.PyJWKClientConnectionError as exc:
        # Not the caller's fault: a 401 would make the consoles sign them out.
        raise ServiceUnavailableError("共通認証（Keycloak）に接続できませんでした") from exc
    except jwt.PyJWTError as exc:
        raise UnauthorizedError(f"invalid Keycloak ID token: {exc}") from exc

    return require_nutfes_email(payload)
