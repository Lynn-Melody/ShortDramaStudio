from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('scheduler', '0003_managed_workflow'),
    ]

    operations = [
        migrations.AddField(
            model_name='task',
            name='hold_reason',
            field=models.CharField(blank=True, default='', max_length=100),
        ),
    ]
