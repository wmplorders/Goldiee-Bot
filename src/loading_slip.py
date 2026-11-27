"""Read-only, conversation-scoped sales loading slips."""
import hashlib
import html
import json
import re
import tempfile
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .settings import PROJECT_ROOT
from .sales_compare import rank_names, selection
from .sales_report_data import export, text, amount, customer_sets
from .tally_context import get_tally_config, ensure_configured_company
from .tally_job_lock import serialized

STATE_DIR = PROJECT_ROOT / 'data' / 'loading_slips'
HEADER_FIELDS = 'Date,VoucherNumber,VoucherTypeName,PartyLedgerName,MasterID,AlterID,GUID,IsCancelled,IsOptional'
IST = timezone(timedelta(hours=5, minutes=30))


def today():
    return datetime.now(IST).date()


def parse_command(value):
    match = re.fullmatch(r'loading\s+slip\s+(.+)', value.strip(), re.I)
    if not match:
        raise ValueError('Use: loading slip <party name>, e.g. loading slip new vinayak')
    return match[1].strip()


def _literal(value):
    return html.escape('"' + value.replace('"', '" + $$Char:34 + "') + '"')


def _export(config, kind, fields, start, end, condition='', debtors=False):
    return export(config, kind, fields, datetime.fromisoformat(start).date(),
                  datetime.fromisoformat(end).date(), condition=condition, debtors=debtors)


def _ref(voucher):
    return {k: text(voucher, k) for k in ('MASTERID', 'ALTERID', 'GUID', 'DATE',
            'VOUCHERNUMBER', 'VOUCHERTYPENAME', 'PARTYLEDGERNAME', 'ISCANCELLED', 'ISOPTIONAL')}


def _active(voucher):
    return text(voucher, 'ISCANCELLED').casefold() != 'yes' and text(voucher, 'ISOPTIONAL').casefold() != 'yes'


def find_parties(config, query, start, end):
    groups = _export(config, 'Group', 'Name,Parent', start, end)
    ledgers = _export(config, 'Ledger', 'Name,GUID,Parent', start, end, debtors=True)
    active, _ = customer_sets(groups, ledgers)
    matches = rank_names(query, active)
    if not matches:
        raise ValueError('No active customer ledgers found in Tally.')
    return matches


def _vouchers(config, refs, start, end, full=False):
    found = {}
    for offset in range(0, len(refs), 10):
        batch = refs[offset:offset + 10]
        ids = {str(int(r['MASTERID'])) for r in batch}
        condition = ' OR '.join(f'$MasterID = {i}' for i in sorted(ids))
        fields = HEADER_FIELDS + (',*,AllInventoryEntries.*,BatchAllocations.*,LedgerEntries.*' if full else ',LedgerEntries.*')
        root = _export(config, 'Voucher', fields, start, end, condition)
        nodes = [v for v in root.findall('.//VOUCHER') if text(v, 'MASTERID')]
        if len(nodes) != len(ids) or {text(v, 'MASTERID') for v in nodes} != ids:
            raise ValueError('An invoice is missing or duplicated in the Tally export. Start the loading slip again.')
        for v in nodes:
            expected = next(r for r in batch if r['MASTERID'] == text(v, 'MASTERID'))
            if _ref(v) != expected or not _active(v):
                raise ValueError(f"Invoice {expected['VOUCHERNUMBER']} changed after selection. Start the loading slip again.")
            found[text(v, 'MASTERID')] = v
    return [found[r['MASTERID']] for r in refs]


def invoice_options(config, party, start, end):
    types = _export(config, 'VoucherType', 'Name,Parent', start, end)
    parents = {n.attrib['NAME']: text(n, 'PARENT') for n in types.findall('.//VOUCHERTYPE') if n.attrib.get('NAME')}
    sales = {'Sales'}
    while True:
        more = {n for n, parent in parents.items() if parent in sales}
        if more <= sales:
            break
        sales.update(more)
    root = _export(config, 'Voucher', HEADER_FIELDS, start, end,
                   '$PartyLedgerName = ' + _literal(party))
    refs = [_ref(v) for v in root.findall('.//VOUCHER')
            if text(v, 'PARTYLEDGERNAME') == party and start.replace('-', '') <= text(v, 'DATE') <= end.replace('-', '')
            and text(v, 'VOUCHERTYPENAME') in sales and _active(v)]
    if any(not r['MASTERID'].isdigit() or not r['ALTERID'] for r in refs):
        raise ValueError('Tally invoice identity/version is unavailable. Cannot safely select invoices.')
    if len({r['MASTERID'] for r in refs}) != len(refs):
        raise ValueError('Duplicate Tally invoice identities returned.')
    records = []
    for v in _vouchers(config, refs, start, end):
        entries = v.findall('LEDGERENTRIES.LIST') or v.findall('ALLLEDGERENTRIES.LIST')
        party_entries = [e for e in entries if text(e, 'LEDGERNAME') == party]
        if len(party_entries) != 1:
            raise ValueError(f"{text(v, 'VOUCHERNUMBER')}: cannot determine the party's invoice total.")
        value = -amount(party_entries[0].findtext('AMOUNT'))
        if value < 0:
            raise ValueError(f"{text(v, 'VOUCHERNUMBER')}: unexpected sales invoice sign.")
        records.append(dict(ref=_ref(v), invoice=text(v, 'VOUCHERNUMBER'),
                            date=datetime.strptime(text(v, 'DATE'), '%Y%m%d').date().isoformat(), value=str(value)))
    return sorted(records, key=lambda r: (r['date'], r['invoice']))


def quantities(raw, context):
    match = re.fullmatch(r'\s*([\d,]+(?:\.\d+)?)\s+PCS\s*=\s*([\d,]+(?:\.\d+)?)\s+Cases?\s*', raw, re.I)
    if not match:
        raise ValueError(f'{context}: Tally must provide both PCS and Case quantities; received {raw!r}.')
    pcs, cases = (Decimal(v.replace(',', '')) for v in match.groups())
    if pcs <= 0 or cases < 0:
        raise ValueError(f'{context}: loading quantities must be positive.')
    return pcs, cases


def extract_rows(vouchers):
    rows = []
    for v in vouchers:
        invoice = text(v, 'VOUCHERNUMBER')
        count = 0
        for e in v.findall('ALLINVENTORYENTRIES.LIST'):
            name = text(e, 'STOCKITEMNAME')
            if not name:
                continue
            count += 1
            context = f'{invoice} / {name}'
            item_pcs, _ = quantities(text(e, 'ACTUALQTY'), context)
            remarks = '\n'.join((n.text or '').strip() for n in e.findall('BASICUSERDESCRIPTION.LIST/BASICUSERDESCRIPTION')
                                if (n.text or '').strip()) or text(e, 'DESCRIPTION')
            batches = [b for b in e.findall('BATCHALLOCATIONS.LIST') if text(b, 'BATCHNAME')]
            if not batches:
                raise ValueError(f'{context}: batch-level MRP is unavailable.')
            batch_total = Decimal(0)
            for b in batches:
                # One batch: use exactly the quantities on the invoice item line.
                # Several batches: retain each batch separately; never duplicate item totals.
                pcs, cases = quantities(text(b, 'ACTUALQTY') if len(batches) > 1 else text(e, 'ACTUALQTY'), context)
                batch_total += pcs
                values = {(n.text or '').strip() for n in b.iter()
                          if n.tag.split('}')[-1] == 'UDF_AA_BATCH_MRP_RATE' and (n.text or '').strip()}
                try:
                    mrps = {Decimal(value) for value in values}
                except InvalidOperation as exc:
                    raise ValueError(f'{context}: invalid batch MRP.') from exc
                if len(mrps) != 1 or not next(iter(mrps)).is_finite() or next(iter(mrps)) < 0:
                    raise ValueError(f'{context}: missing or conflicting batch MRP. Check this invoice in Tally.')
                rows.append(dict(item=name, remarks=remarks, mrp=str(mrps.pop()), pcs=str(pcs), cases=str(cases),
                                 fractional=cases == 0 or cases != cases.to_integral_value(), invoice=invoice,
                                 ptr=text(b, 'BATCHNAME'), breakup=''))
            if batch_total != item_pcs:
                raise ValueError(f'{context}: batch PCS do not equal the item PCS. No rows were guessed.')
        if not count:
            raise ValueError(f'{invoice}: no inventory items were found.')
    # Python's stable sort keeps identical invoice lines separate and in source order.
    return sorted(rows, key=lambda r: (not r['fractional'], r['item'].casefold()))


def add_breakups(config, rows, start, end):
    names = sorted({r['item'] for r in rows if r['fractional'] and Decimal(r['cases']) > 1})
    if not names:
        return []
    root = _export(config, 'Stock Item', 'Name,BaseUnits,AdditionalUnits,Denominator,Conversion', start, end,
                   ' OR '.join('$Name = ' + _literal(n) for n in names))
    factors = {}
    for n in root.findall('.//STOCKITEM'):
        name = n.attrib.get('NAME')
        if name not in names:
            continue
        try:
            factor = Decimal(text(n, 'DENOMINATOR')) / Decimal(text(n, 'CONVERSION'))
            if factor.is_finite() and factor > 0 and text(n, 'BASEUNITS').upper() == 'PCS' and text(n, 'ADDITIONALUNITS').casefold() in {'case', 'cases'}:
                factors[name] = factor
        except (InvalidOperation, ZeroDivisionError):
            pass
    warnings = []
    for r in rows:
        if r['item'] not in names or not r['fractional'] or Decimal(r['cases']) <= 1:
            continue
        factor = factors.get(r['item'])
        full = int(Decimal(r['cases']))
        loose = Decimal(r['pcs']) - full * factor if factor else None
        if loose is None or not 0 <= loose < factor:
            r['breakup'] = 'Unavailable'
            warnings.append(f"{r['invoice']} / {r['item']}: full-case/loose-PCS breakup unavailable; original invoice quantities retained.")
        else:
            r['breakup'] = f"{full} case, {format(loose.normalize(), 'f')} loose pcs"
    return warnings


def prepare(config, state):
    refs = [r['ref'] for r in state['selected']]
    vouchers = _vouchers(config, refs, state['start'], state['end'], full=True)
    addresses = [tuple((n.text or '').strip() for n in v.findall('ADDRESS.LIST/ADDRESS') if (n.text or '').strip()) for v in vouchers]
    if any(a != addresses[0] for a in addresses):
        raise ValueError('Selected invoices have different party addresses. Select invoices for one delivery address per slip.')
    rows = extract_rows(vouchers)
    warnings = add_breakups(config, rows, state['start'], state['end'])
    master = _export(config, 'Ledger', 'Name,LedgerPhone,LedgerMobile,LedgerContact', state['start'], state['end'], '$Name = ' + _literal(state['party']))
    matches = [n for n in master.findall('.//LEDGER') if n.attrib.get('NAME') == state['party']]
    if len(matches) != 1:
        raise ValueError('The selected party master is unavailable. Start again.')
    contact = ' | '.join(f'{label}: {text(matches[0], tag)}' for label, tag in
                         [('Contact', 'LEDGERCONTACT'), ('Mobile', 'LEDGERMOBILE'), ('Phone', 'LEDGERPHONE')] if text(matches[0], tag))
    if not addresses[0]:
        warnings.append('Party address is blank in the selected invoices.')
    if not contact:
        warnings.append('Party contact fields are blank in the Tally ledger.')
    return dict(party=state['party'], company=state['company'], address=list(addresses[0]), contact=contact,
                invoices=state['selected'], rows=rows, warnings=warnings)


def generate(config, state):
    from .loading_slip_output import build_files
    payload = prepare(config, state)
    output = Path(config['paths']['processed'])
    output.mkdir(parents=True, exist_ok=True)
    party = re.sub(r'[^A-Za-z0-9 ._-]', '', state['party'])[:45].rstrip(' .') or 'Party'
    basename = f"Loading Slip {party} {state['end']} {uuid.uuid4().hex[:8]}"
    with tempfile.TemporaryDirectory(prefix='loading-', dir=output) as tmp:
        files = build_files(payload, Path(tmp), basename)
        # Recheck versions after rendering before publishing either deliverable.
        _vouchers(config, [r['ref'] for r in state['selected']], state['start'], state['end'])
        destinations = [output / f.name for f in files]
        for source, destination in zip(files, destinations):
            source.replace(destination)
    cases = sum((Decimal(r['cases']) for r in payload['rows']), Decimal(0))
    message = f"Loading slip created for {state['party']}.\nInvoices: " + ', '.join(r['invoice'] for r in state['selected'])
    message += f"\n{len(payload['rows'])} separate rows; {cases:.2f} cases. Tally unchanged."
    if payload['warnings']:
        message += '\n\nWarnings:\n- ' + '\n- '.join(payload['warnings'])
    return message, [str(f) for f in destinations]


def _path(scope):
    return STATE_DIR / (hashlib.sha256(scope.encode()).hexdigest() + '.json')


def _save(scope, state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state['updated'] = datetime.now(timezone.utc).timestamp()
    path = _path(scope)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def has_pending(scope):
    path = _path(scope)
    if not path.exists():
        return False
    state = json.loads(path.read_text(encoding='utf-8'))
    return state.get('stage') not in {'done', 'cancelled'} and datetime.now(timezone.utc).timestamp() - state['updated'] < 86400


@serialized
def cancel(scope):
    if _path(scope).exists():
        state = json.loads(_path(scope).read_text(encoding='utf-8'))
        state.update(stage='cancelled', files=[])
        _save(scope, state)


def _prompt(state):
    stage = state['stage']
    if stage in {'done', 'cancelled'}:
        return dict(message=state.get('message', 'Loading slip cancelled.'), files=state.get('files', []), prompt=None)
    if stage == 'party':
        options = [dict(label=n, value=str(i + 1)) for i, n in enumerate(state['parties'])]
        message = 'Select the intended Tally customer (top matches):'
    elif stage == 'invoices':
        options = [dict(label=f"{r['invoice']} | {r['date']} | Rs. {Decimal(r['value']):,.2f}", value=str(i + 1)) for i, r in enumerate(state['options'])]
        message = f"Select invoices for {state['party']} ({state['start']} to {state['end']}). Cancelled/optional invoices and credit notes excluded."
    else:
        options = [dict(label='Create Loading Slip', value='yes'), dict(label='Change Invoices', value='back'), dict(label='Cancel', value='cancel')]
        message = f"Confirm loading slip for {state['party']}:\n" + '\n'.join(f"{r['invoice']} | {r['date']} | Rs. {Decimal(r['value']):,.2f}" for r in state['selected'])
        message += '\nOutputs: Excel and compact one-page PDF. Invoice rows stay separate. Reply yes to create, back to change invoices, or cancel.'
    hint = 'Reply with numbers separated by commas, or all.' if stage == 'invoices' else 'Reply with one number.'
    if stage != 'confirm':
        message += '\n' + '\n'.join(f"{o['value']}. {o['label']}" for o in options) + '\n' + hint + ' Send cancel to stop.'
    return dict(message=message, files=[], prompt=dict(stage=stage, options=options, multiple=stage == 'invoices'))


@serialized
def advance(scope, value, config):
    value = value.strip()
    fresh = bool(re.match(r'^loading\s+slip(?:\s|$)', value, re.I))
    cfg = get_tally_config(config)
    identity = asdict(cfg)
    if fresh:
        query = parse_command(value)
        ensure_configured_company(cfg)
        end = today()
        start = end - timedelta(days=6)
        state = dict(stage='party', company=cfg.company_name, identity=identity,
                     start=start.isoformat(), end=end.isoformat(), files=[])
        state['parties'] = find_parties(config, query, state['start'], state['end'])
    else:
        path = _path(scope)
        if not path.exists():
            raise ValueError('No loading slip is active. Send loading slip <party name>.')
        state = json.loads(path.read_text(encoding='utf-8'))
        if state['identity'] != identity:
            raise ValueError('Tally company or connection changed. Start a new loading slip.')
        if value.casefold() == 'cancel':
            state.update(stage='cancelled', files=[])
        elif state['stage'] in {'done', 'cancelled'}:
            return _prompt(state)
        else:
            if not has_pending(scope):
                raise ValueError('This loading-slip selection expired. Start again.')
            ensure_configured_company(cfg)
            if state['stage'] == 'party':
                party = selection(value, state['parties'])[0]
                options = invoice_options(config, party, state['start'], state['end'])
                if not options:
                    raise ValueError('No active sales invoices found for this party in the last seven days. Choose another party or cancel.')
                state.update(party=party, options=options, stage='invoices')
            elif state['stage'] == 'invoices':
                state.update(selected=selection(value, state['options'], True), stage='confirm')
            elif value.casefold() == 'back':
                state['stage'] = 'invoices'
            elif value.casefold() != 'yes':
                raise ValueError('Reply yes to create, back to change invoices, or cancel.')
            else:
                state['message'], state['files'] = generate(config, state)
                state['stage'] = 'done'
    _save(scope, state)
    return _prompt(state)
