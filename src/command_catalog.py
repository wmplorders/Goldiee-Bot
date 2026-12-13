"""Shared public command definitions for routing and WhatsApp menus."""
from dataclasses import dataclass
import re


DELIVERY_VOUCHER_COMMANDS = {
    'delivery voucher', 'delivery vouchers', 'generate voucher', 'generate vouchers',
    'generate delivery vouchers', 'generate challan', 'generate challans',
}


@dataclass(frozen=True)
class Command:
    key: str
    section: str
    syntax: str
    description: str
    pattern: str
    example: str = ''


COMMANDS = (
    Command('purchase', 'Purchases', 'purchase summary',
            'Create purchase summaries from invoice Excel attachments.', r'purchase summary'),
    Command('unloading', 'Unloading', 'unloading slip <date>',
            'Combine purchases and current Tally stock; asks about undispatched bills.',
            r'unloading slip .+', 'unloading slip 13/12/26'),
    Command('loading', 'Loading', 'loading slip <party name>',
            'Select a customer and invoices; create Excel and PDF loading slips.',
            r'loading slip(?: .+)?', 'loading slip New Vinayak'),
    Command('stock', 'Stock', 'stock status',
            'Download current Tally stock.', r'stock status'),
    Command('dms', 'Stock', 'dms stock',
            'Download current DMS stock.', r'dms stock'),
    Command('stock_mail', 'Stock', 'stock goldiee mail <fromdate> to <todate>',
            'Create the Goldiee stock report.', r'stock goldiee mail .+'),
    Command('compare', 'Sales', 'compare <party name> <date>',
            'Select Tally and DMS invoices from the seven days ending on this date; compare them.',
            r'compare .+', 'compare Gauri 13/12/26'),
    Command('sales', 'Sales', 'sales report <fromdate> to <todate>',
            'Create the sales workbook and sharing image.', r'sales report .+',
            'sales report 1/12/26 to 13/12/26'),
    Command('delivery', 'Other', 'delivery vouchers',
            'Create delivery challans from a transport-details Excel attachment.',
            '(?:' + '|'.join(re.escape(s) for s in sorted(DELIVERY_VOUCHER_COMMANDS)) + ')'),
    Command('tally', 'Other', 'tally check',
            'Check the Tally connection and configured company.', r'tally check'),
    Command('help', 'Other', 'help / menu',
            'Show this command list without interrupting your current task.', r'(?:help|menu)'),
)


def command_text(text: str) -> tuple[str, bool]:
    """Strip explicit bot addressing without changing command arguments."""
    text = text.strip()
    match = re.match(r'^bot(?:\s*:\s*|\s+)(.*)$', text, re.I | re.S)
    if match:
        return match.group(1).strip(), True
    if text.startswith('/'):
        return text[1:].strip(), True
    return text, False


def find_command(text: str) -> Command | None:
    normalized = ' '.join(text.casefold().split())
    return next((command for command in COMMANDS
                 if re.fullmatch(command.pattern, normalized)), None)


def command_menu(*, ready: bool = False) -> str:
    lines = ['*BOT IS READY*', ''] if ready else []
    lines.append('*GOLDIEE BOT - COMMANDS*')
    section = None
    for command in COMMANDS:
        if command.section != section:
            section = command.section
            lines.extend(('', f'*{section}*'))
        lines.extend((f'`{command.syntax}`', command.description))
    lines.extend(('', '*Examples*'))
    lines.extend(f'`{command.example}`' for command in COMMANDS if command.example)
    lines.extend(('', 'Dates: DD/MM/YY. Attach invoice/transport Excel before its command.',
                  'You can also use: bot <command> or /<command>.',
                  'Send help or menu anytime. Follow the prompts during a task; use cancel to stop it.'))
    return '\n'.join(lines)


UNKNOWN_COMMAND = 'Command not recognised. Send *help* or *menu* for available commands.'
