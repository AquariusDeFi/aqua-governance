from django.db import migrations, models


def mark_voted_proposals_frozen(apps, schema_editor):
    Proposal = apps.get_model('governance', 'Proposal')
    Proposal.objects.filter(proposal_status='VOTED').update(votes_frozen_at=models.F('end_at'))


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
