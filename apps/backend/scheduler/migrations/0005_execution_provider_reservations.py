from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('scheduler', '0004_task_hold_reason'),
    ]

    operations = [
        migrations.AddField(
            model_name='execution',
            name='provider_reservations',
            field=models.PositiveIntegerField(default=0),
        ),
    ]
