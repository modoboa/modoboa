"""Field validators."""

import re

from django.core.exceptions import ValidationError
from django.core.validators import EmailValidator, RegexValidator, URLValidator
from django.utils.deconstruct import deconstructible
from django.utils.translation import gettext_lazy


@deconstructible
class HostnameValidator:
    """Validator for fqdn."""

    message = gettext_lazy("Enter a valid domain name")
    code = "invalid"
    # DNS names are case-insensitive (RFC 4343): "Example.COM" must validate
    # like "example.com".
    regex = re.compile(URLValidator.host_re, re.IGNORECASE)

    def __init__(self, message=None, code=None):
        """Constructor."""
        if message is not None:
            self.message = message
        if code is not None:
            self.code = code

    def __call__(self, value):
        """Check value."""
        if not value or len(value) > 255:
            raise ValidationError(self.message, self.code)
        if value[-1] == ".":
            # strip exactly one dot from the right, if present.
            value = value[:-1]
        # fullmatch (not match): an unanchored match would accept trailing
        # garbage such as "good.com\nevil" or "good.com x".
        if not self.regex.fullmatch(value):
            raise ValidationError(self.message, self.code)


validate_hostname = HostnameValidator()


class UTF8EmailValidator(EmailValidator):
    """Validator for addresses using non-ASCII characters."""

    # unicode letters range (must be a unicode string, not a raw string)
    ul = "\u00a1-\uffff"
    ascii_set = "-!#$%&'*+/=?^_`{}|~0-9A-Z"
    user_regex_raw = (
        # dot-atom
        r"^[" + ascii_set + ul + r"]+(\.[" + ascii_set + ul + r"]+)*\Z"
        # quoted-string
        r'|^"([\001-\010\013\014\016-\037!#-\[\]-\177]|'
        r'\\[\001-\011\013\014\016-\177])*"\Z)'
    )
    user_regex = re.compile(r"(" + user_regex_raw, re.IGNORECASE)


validate_utf8_email = UTF8EmailValidator()


class UTF8AndEmptyUserEmailValidator(UTF8EmailValidator):
    """Same as upper + allows empty local part."""

    user_regex = re.compile(r"(^$|" + UTF8EmailValidator.user_regex_raw, re.IGNORECASE)


validate_utf8_and_empty_user_email = UTF8AndEmptyUserEmailValidator()


# The selector is written verbatim into the rspamd DKIM selector map, so
# anything else (whitespace, CR, LF) could inject extra map entries.
validate_dkim_selector = RegexValidator(
    r"\A[A-Za-z0-9._-]+\Z", gettext_lazy("Enter a valid DKIM selector")
)
