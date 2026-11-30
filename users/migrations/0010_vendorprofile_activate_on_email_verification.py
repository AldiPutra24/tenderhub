from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0009_alter_vendorprofile_email_notifications_enabled"),
    ]

    operations = [
        migrations.AddField(
            model_name="vendorprofile",
            name="activate_on_email_verification",
            field=models.BooleanField(default=False, editable=False),
        ),
    ]
