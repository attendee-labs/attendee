from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bots', '0104_botchatmessagereactionrequest_fallback_emoji'),
    ]

    operations = [
        migrations.AddField(
            model_name='participant',
            name='conf_user_id',
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
    ]
