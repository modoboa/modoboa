"""Settings of the production image.

base.py is the settings template of the deploy command, rendered when the image
is built. What is specific to an installation comes from the environment. Each
variable can also be given as NAME_FILE: the path of a file holding its value
(Docker secrets).

Required: MODOBOA_HOSTNAME, SECRET_KEY, OIDC_RSA_PRIVATE_KEY, DATABASE_URL,
DOVEADM_API_KEY. The init role also needs DOVECOT_OAUTH2_SECRET and
RADICALE_OAUTH2_SECRET.
"""

# ruff: noqa: F403, F405

import environ

from .base import *


class Env(environ.FileAwareEnv):
    def get_value(self, *args, **kwargs):
        # Files usually end with a newline
        value = super().get_value(*args, **kwargs)
        return value.strip() if isinstance(value, str) else value


env = Env()

MODOBOA_HOSTNAME = env.str("MODOBOA_HOSTNAME")
ALLOWED_HOSTS = [MODOBOA_HOSTNAME]
OTP_TOTP_ISSUER = MODOBOA_HOSTNAME
EMAIL_CLIENT_CONNECTION_SETTINGS["imap"]["HOSTNAME"] = MODOBOA_HOSTNAME
EMAIL_CLIENT_CONNECTION_SETTINGS["smtp"]["HOSTNAME"] = MODOBOA_HOSTNAME
SPECTACULAR_SETTINGS["SERVERS"][0]["url"] = f"https://{MODOBOA_HOSTNAME}"

SECRET_KEY = env.str("SECRET_KEY")
OAUTH2_PROVIDER["OIDC_RSA_PRIVATE_KEY"] = env.str(
    "OIDC_RSA_PRIVATE_KEY", multiline=True
)

LANGUAGE_CODE = env.str("LANGUAGE_CODE", default="en")
TIME_ZONE = env.str("TZ", default="UTC")

DATABASES = {"default": {**env.db("DATABASE_URL"), "ATOMIC_REQUESTS": True}}

REDIS_URL = env.str("REDIS_URL", default="redis://redis:6379/0")
RQ_QUEUES = {name: {"URL": REDIS_URL} for name in RQ_QUEUES}
CACHES["default"]["LOCATION"] = REDIS_URL

# The API is only reachable through one reverse proxy, which sets both headers
REST_FRAMEWORK["NUM_PROXIES"] = 1
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

DOVECOT_OPERATION_MODE = "rest"
DOVEADM_API_URL = env.str("DOVEADM_API_URL", default="http://dovecot:8080/doveadm/v1")
DOVEADM_API_KEY = env.str("DOVEADM_API_KEY")
# The doveadm API can't list them
DOVECOT_SUPPORTED_SCHEMES = "BLF-CRYPT SHA512-CRYPT SHA256-CRYPT"

# Messages sent by Modoboa itself: password reset, alerts...
EMAIL_HOST = env.str("EMAIL_HOST", default="postfix")
EMAIL_PORT = env.int("EMAIL_PORT", default=25)

PID_FILE_STORAGE_PATH = "/tmp"

# No syslog in a container, and errors must show up in its logs
LOGGING["handlers"] = {
    name: (
        handler
        if name == "modoboa"
        else {"class": "logging.StreamHandler", "formatter": "syslog"}
    )
    for name, handler in LOGGING["handlers"].items()
}
