"""Render a template of the deploy command: render.py TEMPLATE TARGET."""

from pathlib import Path
import random
import sys

import django

from modoboa.core.commands import Command

template, target = sys.argv[1:]
hour = random.randint(0, 6)
command = Command([])  # configures minimal settings
django.setup()
content = command._render_template(
    f"{command._templates_dir}/{template}.tpl",
    {
        "name": "instance",
        "lang": "en",
        "timezone": "UTC",
        "devmode": False,
        "extensions": ["modoboa.rspamd"],
        "minute": random.randint(1, 59),
        "hour_start": hour,
        "hour_end": hour + 12,
    },
)
Path(target).write_text(content)
