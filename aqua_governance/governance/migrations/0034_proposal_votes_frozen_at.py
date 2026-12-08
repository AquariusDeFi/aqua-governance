from datetime import timedelta

from django.db import migrations, models
from django.utils import timezone


def mark_voted_proposals_frozen(apps, schema_editor):
    # Proposals that closed more than an hour ago have been through their final snapshot (or are
    # held for review), so on-chain retries keep working for them. A more recent one is left to
    # its own final snapshot, which sets the field.
    Proposal = apps.get_model('governance', 'Proposal')
    Proposal.objects.filter(
        proposal_status='VOTED',
        end_at__lte=timezone.now() - timedelta(hours=1),
    ).update(votes_frozen_at=models.F('end_at'))


class Migration(migrations.Migration):

    dependencies = [
        ('governance', '0033_proposal_separate_side_quorum'),
    ]

    operations = [
        migrations.AddField(
            model_name='proposal',
            name='votes_frozen_at',
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.RunPython(
            mark_voted_proposals_frozen,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
