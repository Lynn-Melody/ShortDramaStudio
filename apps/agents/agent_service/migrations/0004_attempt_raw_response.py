from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("agent_service", "0003_fixed_positions")]
    operations = [
        migrations.AddField(model_name="attempt", name="raw_response", field=models.JSONField(null=True)),
    ]
