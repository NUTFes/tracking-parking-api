"""共通認証（Keycloak）モードのテスト。Keycloakの代わりに、ここで作った鍵で署名したIDトークンと、
その公開鍵を返すJWKSを使う（ネットワークには出ない）。"""
import json
import time
from urllib.error import URLError

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import keycloak_auth
from app.config import settings
from tests.conftest import ADMIN_EMAIL, fake_google_id_token

KC_URL = "https://auth.example.org"
ISSUER = f"{KC_URL}/realms/nutfes"
MANAGER = "trapa-manager"
ADMIN = "trapa-admin"
KEY_ID = "realm-key"

_realm_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(private_key, key_id: str, use: str = "sig") -> dict:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    return {**jwk, "kid": key_id, "use": use, "alg": "RS256" if use == "sig" else "RSA-OAEP"}


def _id_token(*, client_id: str = ADMIN, key=_realm_key, key_id: str = KEY_ID, without: str | None = None, **claims):
    """Keycloakが発行するIDトークンと同じ形のトークン。claimsで中身を差し替え、withoutで1つ抜く。"""
    now = int(time.time())
    payload = {
        "iss": ISSUER,
        "aud": client_id,
        "azp": client_id,
        "sub": "11111111-2222-3333-4444-555555555555",
        "typ": "ID",
        "iat": now,
        "exp": now + 300,
        "email": ADMIN_EMAIL,
        "email_verified": True,
        **claims,
    }
    if without:
        del payload[without]
    return jwt.encode(payload, key, algorithm="RS256", headers={"kid": key_id})


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def jwks(monkeypatch):
    """JWKSの中身。テストの中で書き換えると、次の取得から反映される。"""
    # Keycloakは暗号化用の鍵も同じJWKSに載せる。
    keys = [_jwk(_other_key, "encryption-key", use="enc"), _jwk(_realm_key, KEY_ID)]
    fetched_urls: list[str] = []

    def _fetch_data(self):
        fetched_urls.append(self.uri)
        data = {"keys": list(keys)}
        self.jwk_set_cache.put(data)
        return data

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", _fetch_data)
    keycloak_auth._jwks_client.cache_clear()
    yield keys, fetched_urls
    keycloak_auth._jwks_client.cache_clear()


@pytest.fixture
def keycloak(monkeypatch, jwks):
    """共通認証モードを有効にする。"""
    monkeypatch.setattr(settings, "kc_public_url", KC_URL)
    return jwks


@pytest.fixture
def lot_id(client, admin_user, keycloak) -> int:
    response = client.post(
        "/api/v1/parking-lots", json={"name": "第一駐車場", "capacity": 10}, headers=_bearer(_id_token())
    )
    assert response.status_code == 201
    return response.json()["id"]


# --- 管理コンソール -------------------------------------------------------------------------


def test_admin_on_the_allowlist_can_use_the_console(client, admin_user, keycloak):
    """許可リストにあるアカウントなら、KeycloakのIDトークンだけで管理者向けAPIを使えることを確認する"""
    response = client.get("/api/v1/auth/me", headers=_bearer(_id_token(email="25.M.Kitano.nutfes@gmail.com")))
    assert response.status_code == 200
    assert response.json()["email"] == ADMIN_EMAIL
    assert client.get("/api/v1/devices", headers=_bearer(_id_token())).status_code == 200


def test_account_not_on_the_allowlist_gets_403(client, admin_user, keycloak):
    """ログインはできていても、許可リストにないアカウントは403になることを確認する"""
    response = client.get("/api/v1/auth/me", headers=_bearer(_id_token(email="25.m.suzuki.nutfes@gmail.com")))
    assert response.status_code == 403
    assert response.json()["detail"] == "このアカウントは管理者として許可されていません"


def test_allowlist_is_checked_on_every_request(client, admin_user, keycloak):
    """許可リストから外すと、同じトークンでも次のリクエストから使えなくなることを確認する"""
    token = _id_token()
    other = client.post(
        "/api/v1/admin-users", json={"email": "25.m.suzuki.nutfes@gmail.com"}, headers=_bearer(token)
    )
    assert other.status_code == 201

    other_token = _id_token(email="25.m.suzuki.nutfes@gmail.com")
    removed = client.delete(f"/api/v1/admin-users/{admin_user.id}", headers=_bearer(other_token))
    assert removed.status_code == 204

    assert client.get("/api/v1/auth/me", headers=_bearer(token)).status_code == 403


def test_missing_token_gets_401(client, keycloak):
    """トークンがなければ401になることを確認する"""
    assert client.get("/api/v1/auth/me").status_code == 401


# --- 駐車場管理者（manager） ----------------------------------------------------------------


def test_manager_can_adjust_and_is_recorded_by_label(client, lot_id):
    """managerのIDトークンで台数を増減でき、活動ログに本人のラベルが残ることを確認する"""
    token = _id_token(client_id=MANAGER, email="25.tm.sato.nutfes@gmail.com")
    response = client.post(f"/api/v1/parking-lots/{lot_id}/adjust", json={"delta": 1}, headers=_bearer(token))
    assert response.status_code == 200
    assert response.json()["current_count"] == 1

    activities = client.get(f"/api/v1/parking-lots/{lot_id}/activities", headers=_bearer(_id_token())).json()
    assert activities[0]["actor_label"] == "25.tm.sato"


def test_each_console_only_accepts_its_own_tokens(client, lot_id):
    """managerに発行されたトークンで管理者向けAPIを、管理コンソールに発行されたトークンで台数の増減を、
    使えないことを確認する"""
    assert client.get("/api/v1/auth/me", headers=_bearer(_id_token(client_id=MANAGER))).status_code == 401

    adjust = client.post(
        f"/api/v1/parking-lots/{lot_id}/adjust", json={"delta": 1}, headers=_bearer(_id_token(client_id=ADMIN))
    )
    assert adjust.status_code == 401


# --- トークンの検証 -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "make_token",
    [
        pytest.param(lambda: _id_token(exp=int(time.time()) - 60), id="expired"),
        pytest.param(lambda: _id_token(iat=int(time.time()) + 60), id="issued-in-the-future"),
        pytest.param(lambda: _id_token(iss=f"{KC_URL}/realms/master"), id="other-realm"),
        pytest.param(lambda: _id_token(iss="https://accounts.google.com"), id="google-issuer"),
        pytest.param(lambda: _id_token(client_id="gm2-admin"), id="other-product"),
        pytest.param(lambda: _id_token(key=_other_key), id="signed-with-another-key"),
        pytest.param(lambda: _id_token(key_id="unknown-key"), id="unknown-key"),
        pytest.param(lambda: _id_token(key=_other_key, key_id="encryption-key"), id="encryption-key"),
        pytest.param(lambda: _id_token(email_verified=False), id="unverified-email"),
        pytest.param(lambda: _id_token(email="iinchou.nutfes@gmail.com"), id="wrong-email-format"),
        pytest.param(lambda: _id_token(without="email"), id="no-email"),
        pytest.param(lambda: _id_token(without="aud"), id="no-aud-access-token"),
        pytest.param(lambda: _id_token(without="exp"), id="no-exp"),
        pytest.param(lambda: _id_token(without="sub"), id="no-sub"),
        pytest.param(lambda: "not-a-jwt", id="not-a-jwt"),
        pytest.param(lambda: fake_google_id_token(ADMIN_EMAIL), id="google-id-token"),
    ],
)
def test_rejects_anything_but_a_valid_id_token(client, admin_user, keycloak, make_token):
    """条件を1つでも満たさないトークンは401になることを確認する"""
    assert client.get("/api/v1/auth/me", headers=_bearer(make_token())).status_code == 401


def test_rejects_tokens_not_signed_with_rs256(client, admin_user, keycloak):
    """署名なし（alg=none）や、公開鍵を共通鍵として使った署名（HS256）は401になることを確認する"""
    payload = jwt.decode(_id_token(), options={"verify_signature": False})
    unsigned = jwt.encode(payload, None, algorithm="none", headers={"kid": KEY_ID})
    hs256 = jwt.encode(payload, "x" * 32, algorithm="HS256", headers={"kid": KEY_ID})
    for token in (unsigned, hs256):
        assert client.get("/api/v1/auth/me", headers=_bearer(token)).status_code == 401


def test_tolerates_a_clock_a_few_seconds_behind(client, admin_user, keycloak):
    """サーバーの時計がKeycloakより数秒遅れていても、発行直後のトークンを使えることを確認する"""
    token = _id_token(iat=int(time.time()) + 5)
    assert client.get("/api/v1/auth/me", headers=_bearer(token)).status_code == 200


def test_signing_keys_are_cached_and_refetched_after_a_rotation(client, admin_user, keycloak):
    """公開鍵は毎回取りに行かず、知らない鍵で署名されたトークンが来たときに取り直すことを確認する"""
    keys, fetched_urls = keycloak
    for _ in range(3):
        assert client.get("/api/v1/auth/me", headers=_bearer(_id_token())).status_code == 200
    assert fetched_urls == [f"{ISSUER}/protocol/openid-connect/certs"]

    keys.append(_jwk(_other_key, "rotated-key"))
    rotated = _id_token(key=_other_key, key_id="rotated-key")
    assert client.get("/api/v1/auth/me", headers=_bearer(rotated)).status_code == 200
    assert len(fetched_urls) == 2


def test_internal_url_is_only_used_to_fetch_keys(client, admin_user, keycloak, monkeypatch):
    """KC_INTERNAL_URLは公開鍵の取得にだけ使い、issuerはブラウザから見たURLのまま検証することを確認する"""
    _keys, fetched_urls = keycloak
    monkeypatch.setattr(settings, "kc_internal_url", "http://keycloak:8080/")
    assert client.get("/api/v1/auth/me", headers=_bearer(_id_token())).status_code == 200
    assert fetched_urls == ["http://keycloak:8080/realms/nutfes/protocol/openid-connect/certs"]


def test_returns_503_when_keycloak_is_unreachable(client, admin_user, monkeypatch):
    """Keycloakに届かず公開鍵を取れないときは、401（ログアウト扱い）ではなく503になることを確認する"""

    def _unreachable(*_args, **_kwargs):
        raise URLError("connection refused")

    monkeypatch.setattr(settings, "kc_public_url", KC_URL)
    monkeypatch.setattr("urllib.request.urlopen", _unreachable)
    keycloak_auth._jwks_client.cache_clear()

    response = client.get("/api/v1/auth/me", headers=_bearer(_id_token()))
    assert response.status_code == 503
    assert response.json()["detail"] == "共通認証（Keycloak）に接続できませんでした"


# --- 切り替え ------------------------------------------------------------------------------


def test_google_login_and_its_sessions_stop_working_with_keycloak_on(client, admin_user, monkeypatch, jwks):
    """有効にすると、Googleでのログイン・そのセッションの更新・発行済みのアクセストークンが
    どれも使えなくなることを確認する（Keycloakで無効化した人が、別の入口から入れないように）"""
    login = client.post("/api/v1/auth/google", json={"id_token": fake_google_id_token(ADMIN_EMAIL)})
    assert login.status_code == 200
    old_session = _bearer(login.json()["access_token"])
    assert client.get("/api/v1/auth/me", headers=old_session).status_code == 200

    monkeypatch.setattr(settings, "kc_public_url", KC_URL)

    assert client.get("/api/v1/auth/me", headers=old_session).status_code == 401
    assert client.post("/api/v1/auth/refresh").status_code == 404
    login = client.post("/api/v1/auth/google", json={"id_token": fake_google_id_token(ADMIN_EMAIL)})
    assert login.status_code == 404


def test_keycloak_tokens_are_refused_while_it_is_off(client, admin_user, jwks):
    """設定していない（既定）ときは、KeycloakのIDトークンを受け付けないことを確認する"""
    assert settings.keycloak_enabled is False
    assert client.get("/api/v1/auth/me", headers=_bearer(_id_token())).status_code == 401
