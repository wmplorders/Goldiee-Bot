import asyncio
import copy
import json
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from src import loading_slip as ls
from src import loading_slip_output as out


def voucher(qty='550 PCS = 0.38 Case', remarks='Loose Item', mrp='20', invoice='TI-1', mid='1', alter='4'):
    v = ET.fromstring(f'''<VOUCHER><DATE>20261126</DATE><VOUCHERNUMBER>{invoice}</VOUCHERNUMBER>
    <MASTERID>{mid}</MASTERID><ALTERID>{alter}</ALTERID><GUID>guid-{mid}</GUID>
    <PARTYLEDGERNAME>Party</PARTYLEDGERNAME><VOUCHERTYPENAME>Tax Invoice</VOUCHERTYPENAME>
    <ISCANCELLED>No</ISCANCELLED><ISOPTIONAL>No</ISOPTIONAL>
    <ADDRESS.LIST><ADDRESS>Main Road</ADDRESS></ADDRESS.LIST>
    <LEDGERENTRIES.LIST><LEDGERNAME>Party</LEDGERNAME><AMOUNT>-105</AMOUNT></LEDGERENTRIES.LIST>
    <ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>Item</STOCKITEMNAME><ACTUALQTY>{qty}</ACTUALQTY>
    <BILLEDQTY>1 PCS = 0.01 Case</BILLEDQTY>
    <BASICUSERDESCRIPTION.LIST><BASICUSERDESCRIPTION>{remarks}</BASICUSERDESCRIPTION></BASICUSERDESCRIPTION.LIST>
    <BATCHALLOCATIONS.LIST><BATCHNAME>7.00</BATCHNAME><ACTUALQTY>{qty}</ACTUALQTY>
    <MRP><UDF_AA_BATCH_MRP_RATE>{mrp}</UDF_AA_BATCH_MRP_RATE></MRP></BATCHALLOCATIONS.LIST>
    </ALLINVENTORYENTRIES.LIST></VOUCHER>''')
    return v


def config(tmp='.'):
    return {'tally': {'company_name': 'Company'}, 'paths': {'processed': str(tmp)}}


def record(v=None):
    v = v if v is not None else voucher()
    return dict(ref=ls._ref(v), invoice=ls.text(v, 'VOUCHERNUMBER'), date='2026-11-26', value='105.00')


def payload():
    rows = ls.extract_rows([voucher(), voucher('1000 PCS = 1.00 Case', invoice='TI-2', mid='2')])
    return dict(party='Party', company='Company', address=['Main Road'], contact='Mobile: 1234567890',
                invoices=[record(), record(voucher(invoice='TI-2', mid='2'))], rows=rows, warnings=[])


class LoadingTests(unittest.TestCase):
    def test_command(self):
        self.assertEqual(ls.parse_command('LOADING   SLIP New Vinayak'), 'New Vinayak')
        with self.assertRaises(ValueError):
            ls.parse_command('loading slip')

    def test_invoice_quantities_are_not_recalculated(self):
        rows = ls.extract_rows([voucher()])
        self.assertEqual((rows[0]['cases'], rows[0]['pcs']), ('0.38', '550'))
        with patch.object(ls, '_export') as fetch:
            self.assertEqual(ls.add_breakups({}, rows, '2026-11-21', '2026-11-27'), [])
            fetch.assert_not_called()

    def test_whole_cases_do_not_fetch_conversion(self):
        rows = ls.extract_rows([voucher('550 PCS = 5 Case')])
        with patch.object(ls, '_export') as fetch:
            ls.add_breakups({}, rows, '2026-11-21', '2026-11-27')
            fetch.assert_not_called()
        self.assertFalse(rows[0]['fractional'])

    def test_never_merge_and_fractional_first(self):
        a = voucher('1000 PCS = 1 Case')
        b = voucher(invoice='TI-2', mid='2')
        c = copy.deepcopy(b)
        rows = ls.extract_rows([a, b, c])
        self.assertEqual(len(rows), 3)
        self.assertEqual([r['fractional'] for r in rows], [True, True, False])
        self.assertEqual([r['invoice'] for r in rows[:2]], ['TI-2', 'TI-2'])
        self.assertEqual(rows[0]['remarks'], 'Loose Item')

    def test_zero_display_cases_retain_pcs(self):
        r = ls.extract_rows([voucher('1 PCS = 0.00 Case')])[0]
        self.assertTrue(r['fractional'])
        self.assertEqual(r['pcs'], '1')

    def test_actual_not_billed_quantity(self):
        rows = ls.extract_rows([voucher()])
        self.assertEqual(rows[0]['pcs'], '550')

    def test_multiple_batches_remain_separate(self):
        v = voucher('1000 PCS = 1 Case')
        entry = v.find('ALLINVENTORYENTRIES.LIST')
        batch = entry.find('BATCHALLOCATIONS.LIST')
        batch.find('ACTUALQTY').text = '400 PCS = 0.40 Case'
        other = copy.deepcopy(batch)
        other.find('ACTUALQTY').text = '600 PCS = 0.60 Case'
        other.find('BATCHNAME').text = '7.0'
        other.find('MRP/UDF_AA_BATCH_MRP_RATE').text = '25'
        entry.append(other)
        rows = ls.extract_rows([v])
        self.assertEqual([(r['pcs'], r['mrp'], r['ptr']) for r in rows], [('400', '20', '7.00'), ('600', '25', '7.0')])
        other.find('ACTUALQTY').text = '650 PCS = 0.65 Case'
        with self.assertRaisesRegex(ValueError, 'batch PCS'):
            ls.extract_rows([v])

    def test_invalid_missing_mrp_and_units(self):
        for v in (voucher(mrp=''), voucher(mrp='bad'), voucher(qty='2 KG = 1 Case')):
            with self.assertRaises(ValueError):
                ls.extract_rows([v])
        self.assertEqual(ls.extract_rows([voucher(mrp='0')])[0]['mrp'], '0')

    def test_breakup_only_for_fractional_above_one(self):
        rows = ls.extract_rows([voucher('5330 PCS = 5.33 Case')])
        master = ET.fromstring('<ENVELOPE><STOCKITEM NAME="Item"><BASEUNITS>PCS</BASEUNITS><ADDITIONALUNITS>Case</ADDITIONALUNITS><DENOMINATOR>1000</DENOMINATOR><CONVERSION>1</CONVERSION></STOCKITEM></ENVELOPE>')
        with patch.object(ls, '_export', return_value=master) as fetch:
            self.assertEqual(ls.add_breakups({}, rows, '2026-11-21', '2026-11-27'), [])
            self.assertEqual(fetch.call_count, 1)
        self.assertEqual(rows[0]['breakup'], '5 case, 330 loose pcs')
        self.assertEqual((rows[0]['cases'], rows[0]['pcs']), ('5.33', '5330'))

    def test_missing_or_incompatible_conversion_warns_not_blocks(self):
        for xml in ('<ENVELOPE/>', '<ENVELOPE><STOCKITEM NAME="Item"><BASEUNITS>PCS</BASEUNITS><ADDITIONALUNITS>Case</ADDITIONALUNITS><DENOMINATOR>1200</DENOMINATOR><CONVERSION>1</CONVERSION></STOCKITEM></ENVELOPE>'):
            rows = ls.extract_rows([voucher('5330 PCS = 5.33 Case')])
            with patch.object(ls, '_export', return_value=ET.fromstring(xml)):
                warnings = ls.add_breakups({}, rows, '2026-11-21', '2026-11-27')
            self.assertEqual(rows[0]['breakup'], 'Unavailable')
            self.assertTrue(warnings)
            self.assertEqual(rows[0]['cases'], '5.33')

    def test_changed_voucher_rejected(self):
        v = voucher(alter='5')
        root = ET.Element('ENVELOPE'); root.append(v)
        with patch.object(ls, '_export', return_value=root):
            with self.assertRaisesRegex(ValueError, 'changed'):
                ls._vouchers({}, [record()['ref']], '2026-11-21', '2026-11-27')

    def test_invoice_list_filters_dates_credit_cancelled_optional_and_shows_gross(self):
        valid = voucher()
        root = ET.Element('ENVELOPE'); root.append(valid)
        for key, value in [('DATE', '20261120'), ('DATE', '20261128'), ('VOUCHERTYPENAME', 'GST Credit Note'),
                           ('ISCANCELLED', 'Yes'), ('ISOPTIONAL', 'Yes'), ('PARTYLEDGERNAME', 'Another Party')]:
            v = copy.deepcopy(valid); v.find(key).text = value
            v.find('MASTERID').text = str(len(root)+1);root.append(v)
        types = ET.fromstring('<ENVELOPE><VOUCHERTYPE NAME="Tax Invoice"><PARENT>Sales</PARENT></VOUCHERTYPE><VOUCHERTYPE NAME="GST Credit Note"><PARENT>Credit Note</PARENT></VOUCHERTYPE></ENVELOPE>')
        with patch.object(ls, '_export', side_effect=[types, root]), patch.object(ls, '_vouchers', return_value=[valid]) as fetch:
            options = ls.invoice_options({}, 'Party', '2026-11-21', '2026-11-27')
            self.assertEqual(len(fetch.call_args.args[1]), 1)
        self.assertEqual(len(options), 1)
        self.assertEqual(options[0]['value'], '105.00')

    def test_scope_files_are_distinct_and_cancel_is_persisted(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ls, 'STATE_DIR', Path(tmp)), patch.object(ls, 'ensure_configured_company'), patch.object(ls, 'find_parties', return_value=['Party']):
            ls.advance('one', 'loading slip party', config())
            ls.advance('two', 'loading slip party', config())
            ls.advance('one', 'cancel', config())
            self.assertFalse(ls.has_pending('one'));self.assertTrue(ls.has_pending('two'))

    def test_addresses_must_match(self):
        a, b = voucher(), voucher(invoice='TI-2', mid='2')
        b.find('ADDRESS.LIST/ADDRESS').text = 'Another Road'
        state = dict(selected=[record(a), record(b)], start='2026-11-21', end='2026-11-27', party='Party', company='Company')
        with patch.object(ls, '_vouchers', return_value=[a, b]):
            with self.assertRaisesRegex(ValueError, 'different party addresses'):
                ls.prepare({}, state)

    def test_conversation_selection_confirmation_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ls, 'STATE_DIR', Path(tmp)), patch.object(ls, 'today', return_value=date(2026, 11, 27)), patch.object(ls, 'ensure_configured_company'), patch.object(ls, 'find_parties', return_value=['Party', 'Other']) as parties, patch.object(ls, 'invoice_options', return_value=[record(), record(voucher(invoice='TI-2', mid='2'))]), patch.object(ls, 'generate', return_value=('Created', ['out.xlsx', 'out.pdf'])) as generate:
            c = config(tmp)
            self.assertEqual(ls.advance('chat', 'loading slip party', c)['prompt']['stage'], 'party')
            self.assertEqual(parties.call_args.args[-2:], ('2026-11-21', '2026-11-27'))
            with self.assertRaises(ValueError):ls.advance('other', '1', c)
            self.assertEqual(ls.advance('chat', '1', c)['prompt']['stage'], 'invoices')
            ls.advance('chat', '1,2,1', c)
            state = json.loads(ls._path('chat').read_text())
            self.assertEqual(len(state['selected']), 2)
            generate.assert_not_called()
            self.assertEqual(ls.advance('chat', 'back', c)['prompt']['stage'], 'invoices')
            ls.advance('chat', 'all', c)
            self.assertEqual(ls.advance('chat', 'yes', c)['files'], ['out.xlsx', 'out.pdf'])
            self.assertEqual(ls.advance('chat', 'yes', c)['files'], ['out.xlsx', 'out.pdf'])
            self.assertEqual(generate.call_count, 1)
            self.assertFalse(ls.has_pending('chat'))

    def test_company_guard_cancel_expiry(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ls, 'STATE_DIR', Path(tmp)), patch.object(ls, 'ensure_configured_company'), patch.object(ls, 'find_parties', return_value=['Party']):
            c = config(tmp); ls.advance('chat', 'loading slip p', c)
            other = copy.deepcopy(c); other['tally']['http_url'] = 'http://another:9000'
            with self.assertRaisesRegex(ValueError, 'connection changed'):ls.advance('chat', '1', other)
            state = json.loads(ls._path('chat').read_text()); state['updated'] = 0
            ls._path('chat').write_text(json.dumps(state))
            with self.assertRaisesRegex(ValueError, 'expired'):ls.advance('chat', '1', c)
            ls.cancel('chat');self.assertFalse(ls.has_pending('chat'))

    def test_workbook_borders_blank_pcs_invoice_header_and_safe_text(self):
        from openpyxl import load_workbook
        p = payload(); p['rows'][0]['item'] = '=DANGEROUS()'
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / 'loading.xlsx'; out.excel(p, file)
            w = load_workbook(file); s = w['Loading Slip']
            self.assertIn('TI-1', s['A4'].value)
            self.assertTrue(s['A4'].font.bold);self.assertEqual(s['A4'].font.sz, 14)
            self.assertEqual(s['F11'].value, 550);self.assertIsNone(s['F12'].value)
            self.assertIsNone(s['F13'].value)
            self.assertEqual(s['B11'].data_type, 's')
            self.assertEqual(w['Invoice Detail']['D2'].value, '7.00')
            for row in s.iter_rows(min_row=10, max_row=13, min_col=1, max_col=7):
                for cell in row:self.assertTrue(all(getattr(cell.border, k).style for k in ('top','bottom','left','right')))
            w.close()

    def test_pdf_one_page_and_too_large_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / 'slip.pdf'; out.pdf(payload(), file)
            self.assertEqual(len(re.findall(rb'/Type\s*/Page\b', file.read_bytes())), 1)
            p = payload(); p['rows'] *= 300
            with self.assertRaisesRegex(ValueError, 'one-page'):out.pdf(p, file)

    def test_no_files_published_after_reconciliation_failure(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ls, 'prepare', return_value=payload()), patch.object(ls, '_vouchers', side_effect=ValueError('Changed')):
            state = dict(selected=[record()], start='2026-11-21', end='2026-11-27', party='Party')
            with self.assertRaisesRegex(ValueError, 'Changed'):ls.generate(config(tmp), state)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_router_and_web_use_same_engine(self):
        from src.command_router import recognized_command, run_command
        from src.web_jobs import execute
        self.assertTrue(recognized_command('loading slip new vinayak'))
        with patch.object(ls, 'advance', return_value=dict(message='Choose', files=['C:/out/a.pdf'], prompt={'stage':'party'})) as advance:
            r = asyncio.run(run_command('loading slip p', [], config(), loading_scope='whatsapp:test'))
            self.assertEqual(r.message, 'Choose');self.assertEqual(advance.call_args.args[0], 'whatsapp:test')
            r = execute(dict(kind='loading', conversation_id='abc', text='1'))
            self.assertEqual(r['loading_prompt']['stage'], 'party');self.assertEqual(r['files'], ['a.pdf'])
            self.assertEqual(advance.call_args.args[0], 'web:abc')


if __name__ == '__main__':
    unittest.main()
