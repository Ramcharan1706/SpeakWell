"""Password hashing, signed session credentials and CSRF helpers."""
import hashlib
import hmac
import os
import secrets
import stat
import time
from pathlib import Path

import jwt

COOKIE_NAME = "speakwell_session"
SESSION_SECONDS = 8 * 60 * 60
ISSUER = "speakwell"
PBKDF2_ROUNDS = 600_000


def secret_key():
    if os.getenv("APP_ENV", "").lower() == "production" and not secure_cookie():
        raise RuntimeError("Production requires COOKIE_SECURE=true and HTTPS.")
    configured = os.getenv("AUTH_SECRET", "")
    if configured:
        if len(configured) < 32:
            raise RuntimeError("AUTH_SECRET must be at least 32 random characters.")
        return configured
    if os.getenv("DATABASE_URL") or secure_cookie() or os.getenv("APP_ENV", "").lower() == "production":
        raise RuntimeError("Set a persistent random AUTH_SECRET before deployment.")
    path = Path(os.getenv("AUTH_KEY_PATH", Path(__file__).resolve().parent.parent / ".auth-key"))
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(48))
    value = path.read_text().strip()
    if len(value) < 32:
        raise RuntimeError("Local auth key is invalid.")
    return value


def secure_cookie():
    return os.getenv("COOKIE_SECURE", "false").lower() in {"1", "true", "yes"}


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def verify_password(password, value):
    try:
        algorithm, rounds, salt, expected = value.split("$")
        if algorithm != "pbkdf2_sha256" or int(rounds) != PBKDF2_ROUNDS:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(actual.hex(), expected)
    except (TypeError, ValueError, AttributeError):
        return False


def issue_token(user_id, session_id):
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": user_id, "jti": session_id, "iat": now,
              "exp": now + SESSION_SECONDS, "csrf": secrets.token_urlsafe(32)}
    return jwt.encode(claims, secret_key(), algorithm="HS256"), claims


def decode_token(token):
    if not token:
        return None
    try:
        claims = jwt.decode(token, secret_key(), algorithms=["HS256"], issuer=ISSUER,
                            options={"require": ["sub", "jti", "iat", "exp", "csrf"]})
        if not all(isinstance(claims.get(k), str) for k in ["sub", "jti", "csrf"]):
            return None
        return claims
    except jwt.InvalidTokenError:
        return None
