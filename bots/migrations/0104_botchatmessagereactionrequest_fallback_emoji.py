from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bots', '0103_thirdpartytranscriptionjob'),
    ]

    operations = [
        migrations.AddField(
            model_name='botchatmessagereactionrequest',
            name='fallback_emoji',
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
    ]
