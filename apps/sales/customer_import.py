"""Sales > Customers > Import: one CSV that lands a customer in the ERP *and*
in the chart of accounts, the same way a chart upload does the reverse.

Columns (headings matched case- and space-insensitively; only Name required):

    Name | Phone | Email | Address | TIN | VRN | Code | Opening Balance

A customer is matched before anything is created, so the upload can be run
twice and never doubles anybody up — first by Code (the ledger code in the
chart of accounts, e.g. 1101), then by Name ignoring case, which is how a
customer already keyed into the chart is found from here. Saving the customer
gives it its sub-ledger under the Accounts Receivable control account
(`finance.vouchers.ensure_ledger_for`); Code and Opening Balance are then
written onto that ledger. Opening Balance is what the customer owes us (Dr);
a negative figure is money they hold with us (Cr).
"""

import csv
import io
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction

from .models import Customer

HEADERS = ['Name', 'Phone', 'Email', 'Address', 'TIN', 'VRN', 'Code', 'Opening Balance']
EXAMPLE = ['JOHN DOE HARDWARE', '0712345678', 'john@example.com', 'Kariakoo, Dar es Salaam',
           '123-456-789', '', '1150', '250000']


def _key(heading):
    return ' '.join((heading or '').replace('\ufeff', '').split()).lower()


def read_rows(uploaded):
    raw = uploaded.read()
    try:
        # utf-8-sig drops the BOM Excel writes, which would otherwise turn the
        # first heading into '\ufeffName' and skip every row.
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('cp1252', errors='replace')
    reader = csv.DictReader(io.StringIO(text))
    reader.fieldnames = [_key(h) for h in (reader.fieldnames or [])]
    for row_no, row in enumerate(reader, start=2):
        yield row_no, {k: (v or '').strip() for k, v in row.items() if k}


def _amount(text):
    text = text.replace(',', '').replace(' ', '')
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        raise ValueError(f"Opening Balance '{text}' is not a number.")


def _find(name, code):
    """The customer this row is about, or None for a new one."""
    from apps.finance.models import LedgerAccount
    from apps.finance.vouchers import ensure_party_for

    if code:
        ledger = LedgerAccount.objects.filter(code__iexact=code).first()
        if ledger is not None:
            if ledger.customer_id:
                return ledger.customer
            if ledger.kind == 'customer' and not ledger.is_group and not ledger.is_control_account:
                return ensure_party_for(ledger)
            raise ValueError(f"Code {code} is already used by the ledger '{ledger.name}', "
                             f"which is not a customer.")
    return Customer.objects.filter(name__iexact=name).order_by('id').first()


def import_customers(uploaded):
    """Returns (created, updated, errors)."""
    created = updated = 0
    errors = []
    for row_no, row in read_rows(uploaded):
        name = row.get('name', '')
        if not name:
            continue
        try:
            with transaction.atomic():
                was_new = _import_row(name, row)
            created += was_new
            updated += not was_new
        except ValidationError as exc:
            errors.append(f"Row {row_no} ({name}): " + '; '.join(
                f"{k}: {', '.join(v)}" for k, v in exc.message_dict.items()))
        except Exception as exc:  # one bad row never stops the rest
            errors.append(f"Row {row_no} ({name}): {exc}")
    return created, updated, errors


def _import_row(name, row):
    from apps.finance.models import LedgerAccount

    code = row.get('code', '').upper()
    opening = _amount(row.get('opening balance', ''))
    customer = _find(name, code)
    is_new = customer is None
    if is_new:
        customer = Customer(name=name)
    else:
        customer.name = name
    for field in ('phone', 'email', 'address', 'tin', 'vrn'):
        value = row.get(field, '')
        # Blank cells never wipe what is already on file.
        if value or is_new:
            setattr(customer, field, value)
    customer.full_clean(exclude=['created_at'])
    customer.save()   # grows / renames its ledger under Accounts Receivable

    ledger = LedgerAccount.objects.filter(customer=customer).first()
    if ledger is None or (not code and opening is None):
        return is_new
    fields = []
    if code and ledger.code != code:
        if LedgerAccount.objects.filter(code__iexact=code).exclude(pk=ledger.pk).exists():
            raise ValueError(f"Code {code} is already used by another ledger.")
        ledger.code = code
        fields.append('code')
    if opening is not None:
        ledger.opening_balance = abs(opening)
        ledger.opening_side = 'credit' if opening < 0 else 'debit'
        fields += ['opening_balance', 'opening_side']
    if fields:
        ledger.save(update_fields=fields)
    return is_new
