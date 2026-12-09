from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('governance', '0034_proposal_votes_frozen_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='proposal',
            name='payment_retry_alerted',
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
    ]
