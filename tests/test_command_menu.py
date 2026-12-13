import unittest
from unittest.mock import AsyncMock

from src.command_catalog import COMMANDS, DELIVERY_VOUCHER_COMMANDS, UNKNOWN_COMMAND, command_menu, command_text, find_command
from src.command_router import recognized_command, run_command, uses_excel_attachment
from src.whatsapp_edge import WhatsAppEdge


class CommandMenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_help_and_menu_are_identical_and_ignore_pending_scopes(self):
        for text in ('help', 'MENU', '  Help  '):
            result = await run_command(text, [], {}, comparison_scope='test',
                                       sales_scope='test', loading_scope='test')
            self.assertEqual(result.message, command_menu())
            self.assertEqual(result.attachments, [])
            self.assertTrue(recognized_command(text))

    async def test_menu_covers_catalog_and_startup_uses_same_text(self):
        menu = command_menu()
        self.assertEqual(command_menu(ready=True), '*BOT IS READY*\n\n' + menu)
        for command in COMMANDS:
            self.assertIn(command.syntax, menu)
            self.assertIn(command.description, menu)
            if command.example:
                self.assertEqual(find_command(command.example).key, command.key)
        for alias in DELIVERY_VOUCHER_COMMANDS:
            self.assertEqual(find_command(alias).key, 'delivery')
            self.assertTrue(uses_excel_attachment(alias))

    async def test_router_catalog_covers_existing_commands(self):
        samples = {
            'purchase summary': 'purchase', 'unloading slip 13/12/26': 'unloading',
            'loading slip': 'loading', 'stock status': 'stock', 'dms stock': 'dms',
            'stock goldiee mail 1/12/26 to 13/12/26': 'stock_mail',
            'compare Gauri 13/12/26': 'compare',
            'sales report 1/12/26 to 13/12/26': 'sales',
            'delivery vouchers': 'delivery', 'tally check': 'tally', 'menu': 'help',
        }
        self.assertEqual({c.key for c in COMMANDS}, set(samples.values()))
        for text, key in samples.items():
            self.assertTrue(recognized_command(text.upper()))
            self.assertEqual(find_command(text).key, key)
        self.assertFalse(uses_excel_attachment('help'))
        self.assertEqual((await run_command('unknown', [], {})).message, UNKNOWN_COMMAND)

    async def test_addressing_preserves_case_and_arguments(self):
        for text in ('bot loading slip New Vinayak', 'BOT: loading slip New Vinayak',
                     '/loading slip New Vinayak'):
            self.assertEqual(command_text(text), ('loading slip New Vinayak', True))
        self.assertEqual(command_text('Stock arrived today'), ('Stock arrived today', False))
        self.assertEqual(command_text('botanical stock'), ('botanical stock', False))


class StartupNoticeTests(unittest.IsolatedAsyncioTestCase):
    def bot(self):
        bot = WhatsAppEdge({'whatsapp': {'group_name': 'Goldiee Automation'}})
        bot.open_chat = AsyncMock()
        bot._verify_chat = AsyncMock()
        bot._scan_open_chat = AsyncMock()
        bot._send_to_chat_unlocked = AsyncMock()
        return bot

    async def test_ready_sent_once_to_configured_group(self):
        bot = self.bot()
        await bot._announce_ready()
        await bot._announce_ready()
        bot._send_to_chat_unlocked.assert_awaited_once_with('Goldiee Automation', command_menu(ready=True))
        bot._scan_open_chat.assert_awaited_once_with(process_existing=False)
        self.assertTrue(bot._ready_announced)

    async def test_failed_verification_never_sends_and_can_retry(self):
        bot = self.bot()
        bot._verify_chat.side_effect = [RuntimeError('Wrong destination'), None]
        await bot._announce_ready()
        bot._send_to_chat_unlocked.assert_not_awaited()
        self.assertFalse(bot._ready_announced)
        await bot._announce_ready()
        bot._send_to_chat_unlocked.assert_awaited_once()
        self.assertTrue(bot._ready_announced)

    async def test_delivery_failure_does_not_stop_listener_or_mark_ready(self):
        bot = self.bot()
        bot._send_to_chat_unlocked.side_effect = [RuntimeError('Composer unavailable'), None]
        await bot._announce_ready()
        self.assertFalse(bot._ready_announced)
        await bot._announce_ready()
        self.assertTrue(bot._ready_announced)

    async def test_no_configured_group_never_sends_to_current_chat(self):
        bot = self.bot()
        bot.config['whatsapp']['group_name'] = ''
        await bot._announce_ready()
        bot.open_chat.assert_not_awaited()
        bot._send_to_chat_unlocked.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
