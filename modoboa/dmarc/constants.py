"""DMARC constants."""

ALLOWED_REASON_TYPES = (
    "forwarded",
    "sampled_out",
    "trusted_forwarder",
    "mailing_list",
    "local_policy",
    "other",
)

# Used when a report leaves out an optional element of policy_published
# (adkim, aspf and pct: default values of the DMARC record tags)
POLICY_DEFAULTS = {
    "adkim": "r",
    "aspf": "r",
    "sp": "unstated",
    "pct": "100",
}
