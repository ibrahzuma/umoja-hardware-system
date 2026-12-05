import django.utils.timezone
from django.db import migrations, models


def from_checked_at(apps, schema_editor):
    """Existing rounds were delivered the day they were checked."""
    from django.utils import timezone
    DeliveryCheck = apps.get_model('inventory', 'DeliveryCheck')
    for check in DeliveryCheck.objects.all().only('pk', 'checked_at'):
        if check.checked_at:
            DeliveryCheck.objects.filter(pk=check.pk).update(
                delivered_on=timezone.localtime(check.checked_at).date())


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0027_backdate_purchase_order'),
    ]

    operations = [
        migrations.AddField(
            model_name='deliverycheck',
            name='delivered_on',
            field=models.DateField(default=django.utils.timezone.localdate),
        ),
        migrations.RunPython(from_checked_at, migrations.RunPython.noop),
    ]
