from django.db import migrations, models


def _backfill_award_bid_statuses(apps, schema_editor):
    AwardDecision = apps.get_model("sourcing", "AwardDecision")
    VendorBid = apps.get_model("sourcing", "VendorBid")

    approved_decisions = AwardDecision.objects.filter(status="APPROVED").select_related(
        "winning_bid", "event"
    )
    for decision in approved_decisions.iterator(chunk_size=200):
        if decision.winning_bid_id:
            VendorBid.objects.filter(
                pk=decision.winning_bid_id,
                status__in=["SUBMITTED", "AMENDED"],
            ).update(status="AWARDED")
        VendorBid.objects.filter(
            event_id=decision.event_id,
            status__in=["SUBMITTED", "AMENDED"],
        ).exclude(pk=decision.winning_bid_id).update(status="NOT_AWARDED")


def _reverse_award_bid_statuses(apps, schema_editor):
    VendorBid = apps.get_model("sourcing", "VendorBid")
    VendorBid.objects.filter(status__in=["AWARDED", "NOT_AWARDED"]).update(status="SUBMITTED")


class Migration(migrations.Migration):

    dependencies = [
        ("sourcing", "0003_award_approval_negotiation_weights"),
    ]

    operations = [
        migrations.AlterField(
            model_name="vendorbid",
            name="status",
            field=models.CharField(
                choices=[
                    ("DRAFT", "Draft"),
                    ("SUBMITTED", "Submitted"),
                    ("AMENDED", "Amended"),
                    ("AWARDED", "Awarded"),
                    ("NOT_AWARDED", "Not Awarded"),
                    ("WITHDRAWN", "Withdrawn"),
                    ("CLOSED", "Closed"),
                ],
                default="SUBMITTED",
                max_length=30,
            ),
        ),
        migrations.RunPython(_backfill_award_bid_statuses, _reverse_award_bid_statuses),
    ]
