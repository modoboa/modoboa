# Generated manually: adds the hostname validator to Domain.name so that
# every creation path (API, CSV import, forms, admin) enforces the same
# constraints. See issue #804.

import modoboa.lib.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("admin", "0027_dkim_key_selector_validator"),
    ]

    operations = [
        migrations.AlterField(
            model_name="domain",
            name="name",
            field=models.CharField(
                help_text="The domain name",
                max_length=253,
                unique=True,
                validators=[modoboa.lib.validators.HostnameValidator()],
                verbose_name="name",
            ),
        ),
    ]
