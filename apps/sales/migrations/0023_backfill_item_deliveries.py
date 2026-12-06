from django.db import migrations


def backfill(apps, schema_editor):
    """Deliveries made before rounds were recorded: one round per line for
    what has gone out, dated on the sale's dispatch date (the first time
    anything left), else the sale's own date."""
    SaleItem = apps.get_model('sales', 'SaleItem')
    SaleItemDelivery = apps.get_model('sales', 'SaleItemDelivery')
    rows = []
    for item in (SaleItem.objects.filter(delivered_quantity__gt=0, deliveries__isnull=True)
                 .select_related('sale')):
        sale = item.sale
        rows.append(SaleItemDelivery(
            item=item, quantity=item.delivered_quantity,
            delivered_at=sale.dispatched_at or sale.created_at,
            store_keeper_id=sale.store_keeper_id))
    SaleItemDelivery.objects.bulk_create(rows, batch_size=500)


class Migration(migrations.Migration):
    dependencies = [('sales', '0022_sale_item_delivery')]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
