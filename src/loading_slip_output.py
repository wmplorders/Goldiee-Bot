"""Compact loading-slip XLSX and always-single-page PDF output."""
import math
import os
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.page import PageMargins
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

HEADERS = ['S. No.', 'Item Name', 'Item Remarks', 'MRP', 'Cases', 'Total PCS', 'Full Cases + Loose PCS']


def _dates(payload):
    return ', '.join(sorted({'-'.join(reversed(r['date'].split('-'))) for r in payload['invoices']}))


def _invoice_text(payload):
    return 'Invoices: ' + ' + '.join(r['invoice'] for r in payload['invoices'])


def _cell(sheet, row, column, value):
    cell = sheet.cell(row, column, value)
    if isinstance(value, str):
        cell.data_type = 's'
    return cell


def excel(payload, file):
    wb = Workbook()
    sheet = wb.active
    sheet.title = 'Loading Slip'
    source = wb.create_sheet('Invoice Detail')
    address = payload['address']
    for row, value in ((2, 'LOADING SLIP'), (3, payload['party']), (4, _invoice_text(payload)),
                       (5, ' | '.join(address[:2])), (6, ' | '.join(address[2:])),
                       (7, payload['contact']), (8, 'Invoice date(s): ' + _dates(payload))):
        _cell(sheet, row, 1, value).font = Font(name='Arial', size=14 if row in {2, 4} else 10, bold=row in {2, 3, 4})
        # Header text spans otherwise empty cells; wrapping supports long invoice lists.
        if row in {3, 4, 5, 6, 7, 8}:
            sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=7)
        sheet.cell(row, 1).alignment = Alignment(vertical='center', wrap_text=True)
        chars = 95 if row == 4 else 140
        sheet.row_dimensions[row].height = (22 if row in {2, 4} else 15) * max(1, math.ceil(len(value) / chars))
    for i, header in enumerate(HEADERS, 1):
        _cell(sheet, 10, i, header)
    for i, r in enumerate(payload['rows'], 11):
        values = [i - 10, r['item'], r['remarks'], float(r['mrp']), float(r['cases']),
                  float(r['pcs']) if r['fractional'] else None, r['breakup']]
        for c, value in enumerate(values, 1):
            cell = _cell(sheet, i, c, value)
            if r['fractional']:
                cell.fill = PatternFill('solid', fgColor='FFF1CB')
    total = len(payload['rows']) + 11
    _cell(sheet, total, 2, 'TOTAL')
    sheet.cell(total, 5, f'=SUM(E11:E{total-1})')
    source.append(['Invoice No.', 'Item Name', 'Item Remarks', 'PTR', 'MRP', 'Actual PCS', 'Cases (Tally)', 'Full Cases + Loose PCS'])
    for r in payload['rows']:
        row = source.max_row + 1
        for col, value in enumerate([r['invoice'], r['item'], r['remarks'], r['ptr'], float(r['mrp']),
                                     float(r['pcs']), float(r['cases']), r['breakup']], 1):
            _cell(source, row, col, value)
    side = Side(style='thin', color='687B82')
    for ws, first, last in ((sheet, 10, total), (source, 1, source.max_row)):
        ws.sheet_view.showGridLines = False
        for row in ws.iter_rows(min_row=first, max_row=last):
            for cell in row:
                cell.font = Font(name='Arial', size=10)
                cell.border = Border(left=side, right=side, top=side, bottom=side)
                cell.alignment = Alignment(vertical='center', wrap_text=True,
                                           horizontal='right' if isinstance(cell.value, (float, int)) else 'left')
            ws.row_dimensions[row[0].row].height = 15
        for cell in ws[first]:
            cell.fill = PatternFill('solid', fgColor='334B52')
            cell.font = Font(name='Arial', size=10, bold=True, color='FFFFFF')
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        ws.row_dimensions[first].height = 28
        ws.freeze_panes = f'A{first+1}'
    for row in sheet.iter_rows(min_row=11, max_row=total - 1):
        # Expand only the rows whose names/remarks require it.
        item_lines = math.ceil(len(str(row[1].value or '')) / 51)
        remark_lines = sum(max(1, math.ceil(len(line) / 16)) for line in str(row[2].value or '').split('\n'))
        breakup_lines = math.ceil(len(str(row[6].value or '')) / 25)
        sheet.row_dimensions[row[0].row].height = 15 * max(1, item_lines, remark_lines, breakup_lines)
    for cell in sheet[total]:
        cell.fill = PatternFill('solid', fgColor='E3EBED')
        cell.font = Font(name='Arial', size=10, bold=True)
    for column, width in zip('ABCDEFG', [6, 58, 19, 11, 12, 13, 26]):
        sheet.column_dimensions[column].width = width
    for column, width in zip('ABCDEFGH', [25, 58, 19, 13, 11, 14, 15, 26]):
        source.column_dimensions[column].width = width
    for row in sheet.iter_rows(min_row=11, max_row=total):
        for cell in row[3:5]:
            cell.number_format = '0.00'
        row[5].number_format = '#,##0' if row[5].value is None or Decimal(str(row[5].value)) == Decimal(str(row[5].value)).to_integral_value() else '#,##0.##'
    for row in source.iter_rows(min_row=2):
        row[3].number_format = '@'
        row[4].number_format = '0.00'
        row[5].number_format = '#,##0' if Decimal(str(row[5].value)) == Decimal(str(row[5].value)).to_integral_value() else '#,##0.##'
        row[6].number_format = '0.00'
    sheet.print_area = f'A1:G{total}'
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = 'portrait'
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToWidth = sheet.page_setup.fitToHeight = 1
    sheet.page_margins = PageMargins(left=.2, right=.2, top=.2, bottom=.2, header=0, footer=0)
    wb.save(file)
    wb.close()


def _fonts():
    directory = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts'
    if (directory / 'arial.ttf').exists() and (directory / 'arialbd.ttf').exists():
        if 'LoadingArial' not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont('LoadingArial', str(directory / 'arial.ttf')))
            pdfmetrics.registerFont(TTFont('LoadingArialBold', str(directory / 'arialbd.ttf')))
        return 'LoadingArial', 'LoadingArialBold'
    return 'Helvetica', 'Helvetica-Bold'


def pdf(payload, file):
    regular, bold = _fonts()
    width, height = A4
    available_width, available_height = width - 40, height - 48
    chosen = None
    for size in (8, 7.5, 7, 6.5):
        style = ParagraphStyle('Loading', fontName=regular, fontSize=size, leading=size + 2)
        strong = ParagraphStyle('LoadingBold', parent=style, fontName=bold)
        large = ParagraphStyle('LoadingInvoice', parent=strong, fontSize=12, leading=15)

        def para(value, sty=style):
            return Paragraph(escape(str(value)).replace('\n', '<br/>'), sty)

        content = [para('LOADING SLIP', large), Spacer(1, 3), para(payload['party'], strong),
                   para(_invoice_text(payload), large)]
        content.extend(para(' | '.join(payload['address'][i:i+2])) for i in range(0, len(payload['address']), 2))
        if payload['contact']:
            content.append(para(payload['contact']))
        content.extend([para('Invoice date(s): ' + _dates(payload)), Spacer(1, 5)])
        data = [[para(h, strong) for h in HEADERS]]
        for i, r in enumerate(payload['rows'], 1):
            data.append([str(i), para(r['item']), para(r['remarks']), f"{Decimal(r['mrp']):.2f}",
                         f"{Decimal(r['cases']):.2f}", format(Decimal(r['pcs']).normalize(), 'f') if r['fractional'] else '', para(r['breakup'])])
        cases = sum((Decimal(r['cases']) for r in payload['rows']), Decimal(0))
        data.append(['', 'TOTAL', '', '', f'{cases:.2f}', '', ''])
        table = Table(data, colWidths=[22, 221, 65, 40, 42, 51, 110], hAlign='LEFT')
        rules = [('GRID', (0, 0), (-1, -1), .45, colors.HexColor('#687B82')),
                 ('FONTNAME', (0, 0), (-1, -1), regular), ('FONTSIZE', (0, 0), (-1, -1), size),
                 ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'), ('ALIGN', (3, 1), (5, -1), 'RIGHT'),
                 ('ALIGN', (0, 0), (0, -1), 'CENTER'),
                 ('LEFTPADDING', (0, 0), (-1, -1), 3), ('RIGHTPADDING', (0, 0), (-1, -1), 3),
                 ('TOPPADDING', (0, 0), (-1, -1), 2), ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                 ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#E0E8EA')),
                 ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#E0E8EA')),
                 ('FONTNAME', (0, -1), (-1, -1), bold)]
        for i, r in enumerate(payload['rows'], 1):
            if r['fractional']:
                rules.append(('BACKGROUND', (0, i), (-1, i), colors.HexColor('#FFF4D8')))
        table.setStyle(TableStyle(rules))
        content.append(table)
        needed = sum(flow.wrap(available_width, available_height)[1] for flow in content)
        if needed <= available_height:
            chosen = content
            break
    if chosen is None:
        raise ValueError('Too many items or too much text for a readable one-page loading slip. Select fewer invoices. No files published.')
    doc = SimpleDocTemplate(str(file), pagesize=A4, leftMargin=20, rightMargin=20, topMargin=18, bottomMargin=18)
    def check_page(canvas, _doc):
        if canvas.getPageNumber() != 1:
            raise ValueError('Loading slip exceeded one page. Select fewer invoices. No files published.')
    doc.build(chosen, onFirstPage=check_page, onLaterPages=check_page)


def build_files(payload, directory, basename):
    if not payload['rows']:
        raise ValueError('No loading rows found.')
    xlsx, document = directory / (basename + '.xlsx'), directory / (basename + '.pdf')
    excel(payload, xlsx)
    pdf(payload, document)
    return [xlsx, document]
