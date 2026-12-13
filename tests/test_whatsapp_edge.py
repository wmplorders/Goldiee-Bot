import os
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from src.whatsapp_edge import WhatsAppEdge, WhatsAppDeliveryError
from src.command_router import CommandResult


@unittest.skipUnless(os.name == 'nt', 'Browser fixture tests use installed Microsoft Edge on Windows')
class WhatsAppBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright
        self.temp = tempfile.TemporaryDirectory()
        self.playwright = await async_playwright().start()
        try:
            self.browser = await self.playwright.chromium.launch(channel='msedge', headless=True)
        except Exception as exc:
            await self.playwright.stop(); self.temp.cleanup()
            self.skipTest(f'Edge unavailable: {exc}')
        self.page = await self.browser.new_page(viewport={'width':1280,'height':800})
        self.bot = WhatsAppEdge({'paths':{'state':str(Path(self.temp.name)/'state.json'), 'downloads':self.temp.name}})
        self.bot.page = self.page

    async def asyncTearDown(self):
        if hasattr(self, 'browser'):
            await self.browser.close(); await self.playwright.stop(); self.temp.cleanup()

    async def fixture(self, title='Goldiee Automation', sidebar='Chats', incoming=''):
        await self.page.set_content(f'''<div id="side">{sidebar}</div><div id="main">
        <header><span dir="auto" id="chat-title">{title}</span></header>
        <section id="messages">{incoming}</section>
        <footer><span id="composer" contenteditable="true" role="textbox"
        style="display:block;min-height:30px">KEEP</span></footer></div>
        <script>window.sent=[];document.querySelector('#composer').addEventListener('keydown',e=>{{
        if(e.key==='Enter'){{e.preventDefault();window.sent.push(e.target.innerText);e.target.textContent='';}}
        }});</script>''')

    async def test_current_chat_without_title_attribute_and_non_div_composer(self):
        await self.fixture()
        self.assertEqual(await self.bot.current_chat_name(), 'Goldiee Automation')
        await self.bot._send_to_chat_unlocked('Goldiee Automation', 'Test response')
        self.assertEqual(await self.page.evaluate('window.sent'), ['Test response'])

    async def test_modern_input_search(self):
        sidebar = '''<input id="search" type="search" placeholder="Search or start a new chat">
        <div id="pane-side"><div role="row"><span id="target" title="Goldiee Automation"
        style="display:none">Goldiee Automation</span></div></div>'''
        await self.fixture(title='Another chat', sidebar=sidebar)
        await self.page.evaluate('''() => {
        document.querySelector('#search').oninput=e=>document.querySelector('#target').style.display=e.target.value==='Goldiee Automation'?'block':'none';
        document.querySelector('#target').onclick=()=>document.querySelector('#chat-title').textContent='Goldiee Automation';
        }''')
        await self.bot._send_to_chat_unlocked('Goldiee Automation', 'Delivered')
        self.assertEqual(await self.page.evaluate('window.sent'), ['Delivered'])

    async def test_startup_opens_group_from_intro_screen_with_input_search(self):
        # Mirrors the submitted diagnostic: intro panel, input textbox, no #main/messages.
        self.bot.config['whatsapp']={'group_name':'Goldiee Automation'}
        await self.page.set_content('''<div id="side"><input type="text" role="textbox" aria-label="Search" id="search">
        <div id="pane-side"><span title="Goldiee Automation" id="target" style="display:none">Goldiee Automation</span></div></div>
        <section data-testid="intro-panel">Welcome</section><script>
        document.querySelector('#search').oninput=e=>document.querySelector('#target').style.display=e.target.value==='Goldiee Automation'?'block':'none';
        document.querySelector('#target').onclick=()=>{document.querySelector('[data-testid="intro-panel"]').remove();
        document.body.insertAdjacentHTML('beforeend','<div id="main"><header><span dir="auto">Goldiee Automation</span></header><section id="messages"></section><footer><span contenteditable="true" role="textbox" id="composer" style="display:block;min-height:30px"></span></footer></div>');
        window.sent=[];document.querySelector('#composer').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();window.sent.push(e.target.textContent);}};};
        </script>''')
        self.assertFalse(await self.bot.current_chat_name())
        self.assertTrue(await self.bot._open_start_chat())
        self.assertEqual(await self.bot.current_chat_name(),'Goldiee Automation')
        await self.bot._scan_open_chat()
        await self.page.locator('#messages').evaluate("e=>e.innerHTML='<div class=\"message-in\" data-id=\"fresh-intro\"><span class=\"selectable-text\">tally check</span></div>'")
        with patch('src.whatsapp_edge.run_command',new_callable=AsyncMock,return_value=CommandResult('Ready')) as run:
            await self.bot._scan_open_chat()
            run.assert_awaited_once()
        self.assertEqual(await self.page.evaluate('window.sent'),['Ready'])

    async def test_startup_reports_failed_navigation_without_sending(self):
        await self.fixture()
        self.bot.config['whatsapp']={'group_name':'Missing Group'}
        with patch.object(self.bot,'open_chat',new_callable=AsyncMock,side_effect=RuntimeError('Not found')):
            self.assertFalse(await self.bot._open_start_chat())
        self.assertEqual(await self.page.evaluate('window.sent'),[])

    async def test_legacy_div_search_and_title_header(self):
        sidebar = '''<div role="textbox" contenteditable="true" id="search" style="min-height:25px"></div>
        <div id="pane-side"><span id="target" title="Target" style="display:none">Target</span></div>'''
        await self.fixture(title='Old', sidebar=sidebar)
        await self.page.evaluate('''() => {
        document.querySelector('#chat-title').removeAttribute('dir');document.querySelector('#chat-title').title='Old';
        document.querySelector('#search').oninput=()=>document.querySelector('#target').style.display='block';
        document.querySelector('#target').onclick=()=>document.querySelector('#chat-title').title='Target';
        }''')
        await self.bot.open_chat('Target')
        self.assertEqual(await self.bot.current_chat_name(), 'Target')

    async def test_missing_search_never_uses_message_composer(self):
        await self.fixture(title='Another chat')
        with self.assertRaisesRegex(RuntimeError, 'chat-list search is unavailable'):
            await self.bot._send_to_chat_unlocked('Goldiee Automation', 'Must not send')
        self.assertEqual(await self.page.locator('#composer').inner_text(), 'KEEP')
        self.assertEqual(await self.page.evaluate('window.sent'), [])

    async def test_wrong_destination_is_not_sent(self):
        await self.fixture(title='Wrong chat', sidebar='<div id="pane-side"><span title="Goldiee Automation">Goldiee Automation</span></div>')
        original = self.bot._verify_chat
        self.bot._verify_chat = lambda name: original(name, timeout=0)
        with self.assertRaisesRegex(RuntimeError, 'verify the selected'):
            await self.bot._send_to_chat_unlocked('Goldiee Automation', 'Must not send')
        self.assertEqual(await self.page.evaluate('window.sent'), [])

    async def test_incoming_command_detected_and_replied_once(self):
        incoming = '''<div class="message-in" data-id="false_123"><div class="selectable-text">tally check</div></div>
        <div class="message-out" data-id="true_123"><div class="selectable-text">purchase summary</div></div>'''
        await self.fixture(incoming=incoming)
        self.bot.initialized_chats.add('Goldiee Automation')
        with patch('src.whatsapp_edge.run_command', new_callable=AsyncMock, return_value=CommandResult('Tally connected')) as run:
            await self.bot._scan_open_chat()
            await self.bot._scan_open_chat()
            run.assert_awaited_once()
            self.assertEqual(run.call_args.args[0], 'tally check')
        self.assertEqual(await self.page.evaluate('window.sent'), ['Tally connected'])

    async def test_unread_rows_are_not_skipped_as_badges_disappear(self):
        sidebar = '''<div id="pane-side"><div role="row" id="a"><span data-icon="unread-count">1</span>A</div>
        <div role="row" id="b"><span data-icon="unread-count">1</span>B</div></div>'''
        await self.fixture(sidebar=sidebar)
        await self.page.evaluate('''() => {
        for(const id of ['a','b'])document.querySelector('#'+id).onclick=e=>{
        e.currentTarget.querySelector('[data-icon]').remove();document.querySelector('#chat-title').textContent=id;};
        }''')
        seen=[]
        async def scan(**kwargs):seen.append(await self.bot.current_chat_name())
        self.bot._scan_open_chat=scan
        await self.bot._scan_unread_chats()
        self.assertEqual(seen, ['a','b'])

    async def test_startup_ignores_history_but_processes_fresh_incoming(self):
        incoming='<div class="message-in" data-id="old"><span class="selectable-text">tally check</span></div>'
        await self.fixture(incoming=incoming)
        with patch('src.whatsapp_edge.run_command', new_callable=AsyncMock, return_value=CommandResult('Ready')) as run:
            await self.bot._scan_open_chat()
            run.assert_not_awaited()
            await self.page.locator('#messages').evaluate("e=>e.insertAdjacentHTML('beforeend', '<div class=\"message-in\" data-id=\"fresh\"><span class=\"selectable-text\">tally check</span></div>')")
            await self.bot._scan_open_chat()
            run.assert_awaited_once()
        self.assertEqual(await self.page.evaluate('window.sent'), ['Ready'])

    async def test_read_only_diagnostic_masks_chat_contents(self):
        from src.whatsapp_diagnostics import capture
        incoming='''<div class="message-in" data-id="false_987654321"><div class="selectable-text">tally check</div></div>
        <div class="message-in" data-id="false_123456789"><span class="selectable-text">Private Person 98765</span></div>'''
        await self.fixture(incoming=incoming)
        self.bot.config['whatsapp']={'group_name':'Goldiee Automation'}
        report=await capture(self.bot)
        encoded=json.dumps(report)
        self.assertNotIn('Private Person',encoded)
        self.assertNotIn('98765',encoded)
        self.assertNotIn('Goldiee Automation',encoded)
        self.assertTrue(report['adapter_chat_matches_configured_group'])
        self.assertEqual(report['counts']['incoming'],2)
        self.assertTrue(any(m['recognized_command'] for m in report['messages']))
        self.assertFalse(Path(self.bot.config['paths']['state']).exists())
        self.assertEqual(await self.page.evaluate('window.sent'),[])

    async def modern_fixture(self):
        await self.fixture()
        await self.page.add_style_tag(content='''#main{width:900px}#messages{width:900px}
          .modern-row{width:100%;display:flex;box-sizing:border-box;padding:0 35px}
          .left{justify-content:flex-start}.right{justify-content:flex-end}.centre{justify-content:center}
          [data-testid="msg-container"]{display:inline-block;padding:8px;width:max-content;max-width:65%}''')

    async def add_modern(self,key,value,alignment='left'):
        await self.page.locator('#messages').evaluate('''(parent,args)=>{
          const row=document.createElement('div');row.className='modern-row '+args.alignment;
          row.setAttribute('data-testid','conv-msg-'+args.key);row.dataset.id=args.key;
          const bubble=document.createElement('div');bubble.setAttribute('data-testid','msg-container');
          const copy=document.createElement('div');copy.className='copyable-text';copy.dataset.prePlainText='[09:50] Sender:';
          const text=document.createElement('span');text.className='selectable-text';text.textContent=args.value;
          copy.append(text);bubble.append(copy);row.append(bubble);parent.append(row);
        }''',dict(key=key,value=value,alignment=alignment))

    async def test_modern_conv_wrappers_detect_command_ignore_own_and_centre(self):
        await self.modern_fixture()
        self.bot.initialized_chats.add('Goldiee Automation')
        await self.add_modern('3EBincoming','tally check')
        await self.add_modern('3EBoutgoing','tally check','right')
        await self.add_modern('3EBsystem','tally check','centre')
        self.assertEqual(await self.page.locator('.message-in').count(),0)
        self.assertEqual(await self.page.locator('[data-id^="false_"]').count(),0)
        with patch('src.whatsapp_edge.run_command',new_callable=AsyncMock,return_value=CommandResult('Connected')) as run:
            await self.bot._scan_open_chat()
            await self.bot._scan_open_chat()
            run.assert_awaited_once()
        self.assertEqual(await self.page.evaluate('window.sent'),['Connected'])

    async def test_modern_identity_stays_stable_when_history_rows_shift(self):
        await self.modern_fixture()
        await self.add_modern('3EBstable','tally check')
        node=self.page.locator('[data-testid="conv-msg-3EBstable"]')
        first=await self.bot._message_id(node,'Group',0)
        await self.page.locator('#messages').evaluate("e=>e.insertAdjacentHTML('afterbegin','<div>Earlier history loaded</div>')")
        self.assertEqual(await self.bot._message_id(node,'Group',19),first)
        copy=node.locator('[data-pre-plain-text]')
        self.assertEqual(await self.bot._message_id(copy,'Group',7),first)

    async def test_help_keeps_pending_task_and_attachments(self):
        from src.command_catalog import command_menu
        await self.modern_fixture()
        chat = 'Goldiee Automation'
        self.bot.initialized_chats.add(chat)
        self.bot.pending_unloading[chat] = 'unloading slip 13/12/26'
        self.bot.recent_attachments[chat].append(Path('invoice.xlsx'))
        await self.add_modern('help-command', 'help')
        await self.add_modern('menu-command', 'MENU')
        with patch('src.whatsapp_edge.run_command', new_callable=AsyncMock) as run:
            await self.bot._scan_open_chat()
            await self.bot._scan_open_chat()
            run.assert_not_awaited()
        self.assertEqual(await self.page.evaluate('window.sent'), [command_menu(), command_menu()])
        self.assertEqual(self.bot.pending_unloading[chat], 'unloading slip 13/12/26')
        self.assertEqual(list(self.bot.recent_attachments[chat]), [Path('invoice.xlsx')])

    async def test_unknown_addressed_messages_reply_but_group_chatter_is_ignored(self):
        from src.command_catalog import UNKNOWN_COMMAND
        await self.modern_fixture()
        self.bot.initialized_chats.add('Goldiee Automation')
        await self.add_modern('ordinary', 'Stock arrived today')
        await self.add_modern('addressed', 'bot tally chek')
        await self.add_modern('slash', '/unknown')
        await self.add_modern('self', 'bot unknown', 'right')
        with patch('src.whatsapp_edge.run_command', new_callable=AsyncMock) as run:
            await self.bot._scan_open_chat()
            await self.bot._scan_open_chat()
            run.assert_not_awaited()
        self.assertEqual(await self.page.evaluate('window.sent'), [UNKNOWN_COMMAND, UNKNOWN_COMMAND])

    async def test_addressed_known_command_routes_normally(self):
        await self.modern_fixture()
        self.bot.initialized_chats.add('Goldiee Automation')
        await self.add_modern('addressed-known', 'BOT: tally check')
        with patch('src.whatsapp_edge.run_command', new_callable=AsyncMock,
                   return_value=CommandResult('Connected')) as run:
            await self.bot._scan_open_chat()
            self.assertEqual(run.call_args.args[0], 'tally check')
        self.assertEqual(await self.page.evaluate('window.sent'), ['Connected'])

    async def upload_fixture(self, chooser=False):
        await self.fixture()
        await self.page.evaluate('''chooser=>{
          window.uploaded=[];window.fileSent=0;window.textSend=0;
          document.querySelector('#main footer').insertAdjacentHTML('beforeend',
            '<button aria-label="Attach files" id="attach">+</button><button aria-label="Send" id="text-send">Text send</button>');
          document.querySelector('#text-send').onclick=()=>window.textSend++;
          const preview=input=>{
            window.uploaded.push(input.files[0].name);
            document.body.insertAdjacentHTML('beforeend','<div role="dialog" id="preview"><button aria-label="Send" id="file-send"><svg data-icon="wds-ic-send-filled"></svg></button></div>');
            document.querySelector('#file-send').onclick=()=>{
              window.fileSent++;
              const row=document.createElement('div');row.className='message-out';row.dataset.id='true_file_'+window.fileSent;
              row.textContent=input.files[0].name;document.querySelector('#messages').append(row);
              document.querySelector('#preview').remove();
            };
          };
          document.querySelector('#attach').onclick=()=>{
            if(chooser){
              document.body.insertAdjacentHTML('beforeend','<button id="document-menu">Document</button>');
              document.querySelector('#document-menu').onclick=()=>{
                const input=document.createElement('input');input.type='file';input.style.display='none';
                input.onchange=()=>preview(input);document.body.append(input);input.click();
              };
            }else{
              document.body.insertAdjacentHTML('beforeend','<input type="file" accept="*" id="document-input" style="display:none"><input type="file" accept="image/*,video/mp4" id="wrong-media" style="display:none">');
              document.querySelector('#document-input').onchange=e=>preview(e.target);
              document.querySelector('#wrong-media').onchange=()=>{throw Error('Wrong file input selected')};
            }
          };
        }''', chooser)
        path = Path(self.temp.name) / 'DMS Stock.xlsx'
        path.write_bytes(b'upload fixture')
        return path

    async def test_document_upload_uses_document_input_and_modern_preview_send(self):
        path = await self.upload_fixture()
        await self.bot.send_message('DMS stock created with 739 rows.', [path])
        self.assertEqual(await self.page.evaluate('window.uploaded'), ['DMS Stock.xlsx'])
        self.assertEqual(await self.page.evaluate('window.fileSent'), 1)
        self.assertEqual(await self.page.evaluate('window.textSend'), 0)
        self.assertEqual(await self.page.evaluate('window.sent'), ['DMS stock created with 739 rows.'])

    async def test_document_menu_file_chooser_is_supported(self):
        path = await self.upload_fixture(chooser=True)
        await self.bot.send_file(path)
        self.assertEqual(await self.page.evaluate('window.uploaded'), ['DMS Stock.xlsx'])
        self.assertEqual(await self.page.evaluate('window.fileSent'), 1)

    async def test_attachment_failure_does_not_announce_success(self):
        await self.fixture()
        with patch.object(self.bot, 'send_file', new_callable=AsyncMock,
                          side_effect=WhatsAppDeliveryError('Upload failed')):
            with self.assertRaisesRegex(WhatsAppDeliveryError, 'Upload failed'):
                await self.bot.send_message('DMS stock created.', ['file.xlsx'])
        self.assertEqual(await self.page.evaluate('window.sent'), [])

    async def test_attachment_preview_never_uses_text_composer_send(self):
        await self.fixture()
        await self.page.locator('#main footer').evaluate('''e=>e.insertAdjacentHTML('beforeend',
          '<button aria-label="Send"><span data-icon="send"></span></button>')''')
        with self.assertRaisesRegex(RuntimeError, 'preview Send'):
            await self.bot._attachment_send_control(timeout=0)

    async def test_existing_outgoing_filename_is_not_delivery_confirmation(self):
        await self.fixture(incoming='<div class="message-out" data-id="true_old">DMS Stock.xlsx</div>')
        previous = await self.bot._outgoing_attachment_rows()
        with self.assertRaisesRegex(RuntimeError, 'new outgoing attachment'):
            await self.bot._confirm_attachment(previous, 'DMS Stock.xlsx', timeout=0)

    async def test_missing_file_never_opens_attach_menu(self):
        await self.fixture()
        with self.assertRaisesRegex(WhatsAppDeliveryError, 'file is missing'):
            await self.bot.send_file(Path(self.temp.name) / 'missing.xlsx')
        self.assertEqual(await self.page.evaluate('window.sent'), [])

    async def test_new_modern_document_row_with_split_filename_confirms(self):
        await self.modern_fixture()
        await self.add_modern('old-doc', 'DMS Stock.xlsx', 'right')
        previous = await self.bot._outgoing_attachment_rows()
        await self.add_modern('new-doc', 'DMS Stock\n.xlsx', 'right')
        await self.bot._confirm_attachment(previous, 'DMS Stock.xlsx', timeout=0)

    async def test_png_uses_original_document_not_photo_or_sticker_input(self):
        await self.upload_fixture()
        path = Path(self.temp.name) / 'snapshot.png'
        path.write_bytes(b'image upload fixture')
        await self.page.evaluate('''()=>{
          document.body.insertAdjacentHTML('beforeend','<input type="file" id="sticker" accept="image/*">');
          document.querySelector('#sticker').onchange=()=>{throw Error('Sticker input must not be used')};
        }''')
        await self.bot.send_file(path)
        self.assertEqual(await self.page.evaluate('window.uploaded'), ['snapshot.png'])
        self.assertEqual(await self.page.locator('#sticker').evaluate('e=>e.files.length'), 0)
        self.assertEqual(await self.page.locator('#wrong-media').evaluate('e=>e.files.length'), 0)
        uploaded = await self.page.locator('#document-input').evaluate('async e=>Array.from(new Uint8Array(await e.files[0].arrayBuffer()))')
        self.assertEqual(bytes(uploaded), path.read_bytes())

    async def test_png_document_file_chooser_preserves_original_bytes(self):
        await self.upload_fixture(chooser=True)
        path = Path(self.temp.name) / 'Snapshot.png'
        path.write_bytes(b'original image bytes')
        await self.bot.send_file(path)
        self.assertEqual(await self.page.evaluate('window.uploaded'), ['Snapshot.png'])
        uploaded = await self.page.locator('input[type="file"]').evaluate('async e=>Array.from(new Uint8Array(await e.files[0].arrayBuffer()))')
        self.assertEqual(bytes(uploaded), path.read_bytes())

    async def test_sticker_image_cannot_confirm_document_upload(self):
        await self.fixture(incoming='<div class="message-out" data-id="true_sticker"><img src="blob:sticker"></div>')
        with self.assertRaisesRegex(RuntimeError, 'new outgoing attachment'):
            await self.bot._confirm_attachment({}, 'Snapshot.png', timeout=0)

    async def photo_fixture(self, hd=False):
        await self.fixture()
        path = Path(self.temp.name) / 'Sales Snapshot.png'
        path.write_bytes(b'photo fixture')
        await self.page.evaluate('''hd=>{
          window.photoUploads=0;window.hdChosen=false;
          document.querySelector('#main footer').insertAdjacentHTML('beforeend',
            '<button aria-label="Attach files" id="attach">+</button>');
          document.body.insertAdjacentHTML('beforeend','<input type="file" accept="image/*" id="sticker-input">');
          document.querySelector('#attach').onclick=()=>{
            document.body.insertAdjacentHTML('beforeend','<button id="photos">Photos &amp; videos</button><button>Sticker</button>');
            document.querySelector('#photos').onclick=()=>{
              const input=document.createElement('input');input.type='file';input.id='photo-input';
              input.accept='image/*,video/mp4';input.style.display='none';document.body.append(input);
              input.onchange=()=>{
                window.photoUploads++;
                document.body.insertAdjacentHTML('beforeend','<div role="dialog" id="preview"><button aria-label="Send photo" id="send-photo">Send</button></div>');
                if(hd){
                  document.querySelector('#preview').insertAdjacentHTML('beforeend','<button aria-label="HD" id="hd">HD</button>');
                  document.querySelector('#hd').onclick=()=>{
                    document.body.insertAdjacentHTML('beforeend','<div role="dialog" id="quality"><label id="hd-option">HD quality</label><button id="done">Done</button></div>');
                    document.querySelector('#hd-option').onclick=()=>window.hdPending=true;
                    document.querySelector('#done').onclick=()=>{window.hdChosen=window.hdPending;document.querySelector('#quality').remove();};
                  };
                }
                document.querySelector('#send-photo').onclick=()=>{
                  document.querySelector('#messages').insertAdjacentHTML('beforeend',
                    '<div class="message-out" data-id="true_photo"><img src="blob:fixture" alt="Photo"></div>');
                  document.querySelector('#preview').remove();
                };
              };
              input.click();
            };
          };
        }''', hd)
        return path

    async def test_explicit_photo_picker_selects_hd_and_never_sticker(self):
        path = await self.photo_fixture(hd=True)
        self.assertTrue(await self.bot.send_photo(path))
        self.assertTrue(await self.page.evaluate('window.hdChosen'))
        self.assertEqual(await self.page.evaluate('window.photoUploads'), 1)
        self.assertEqual(await self.page.locator('#sticker-input').evaluate('e=>e.files.length'), 0)

    async def test_explicit_photo_picker_reports_when_hd_is_not_available(self):
        path = await self.photo_fixture()
        self.assertFalse(await self.bot.send_photo(path))
        self.assertEqual(await self.page.evaluate('window.photoUploads'), 1)

    async def test_old_photo_and_sticker_are_not_successful_new_photos(self):
        await self.fixture(incoming='<div class="message-out" data-id="true_oldphoto"><img src="blob:fixture" alt="Photo"></div>')
        previous = await self.bot._outgoing_attachment_rows()
        with self.assertRaisesRegex(RuntimeError, 'No new outgoing photo'):
            await self.bot._confirm_photo(previous, timeout=0)
        await self.page.locator('#messages').evaluate('''e=>e.insertAdjacentHTML('beforeend',
          '<div class="message-out" data-id="true_sticker"><img src="blob:sticker" alt="Sticker"></div>')''')
        with self.assertRaisesRegex(RuntimeError, 'sticker instead of a photo'):
            await self.bot._confirm_photo(previous, timeout=0)

    async def test_png_document_is_sent_before_optional_inline_preview(self):
        await self.fixture()
        calls = []
        async def document(path): calls.append(('document', path))
        async def photo(path): calls.append(('photo', path)); return True
        with patch.object(self.bot, 'send_file', side_effect=document), patch.object(self.bot, 'send_photo', side_effect=photo):
            await self.bot.send_message('Report created.', ['Snapshot.png'])
        self.assertEqual(calls, [('document', 'Snapshot.png'), ('photo', 'Snapshot.png')])
        self.assertIn('HD selected', (await self.page.evaluate('window.sent'))[0])

    async def test_optional_photo_failure_keeps_original_and_reports_warning(self):
        await self.fixture()
        with patch.object(self.bot, 'send_file', new_callable=AsyncMock) as document, patch.object(
            self.bot, 'send_photo', new_callable=AsyncMock, side_effect=RuntimeError('Photo menu missing')
        ):
            await self.bot.send_message('Report created.', ['Snapshot.png'])
            document.assert_awaited_once_with('Snapshot.png')
        self.assertIn('Inline photo could not be confirmed', (await self.page.evaluate('window.sent'))[0])

    async def test_changed_chat_during_photo_does_not_receive_report_summary(self):
        await self.fixture()
        async def photo(path):
            await self.page.locator('#chat-title').evaluate("e=>e.textContent='Another chat'")
            return True
        original_verify = self.bot._verify_chat
        self.bot._verify_chat = lambda name: original_verify(name, timeout=0)
        with patch.object(self.bot, 'send_file', new_callable=AsyncMock), patch.object(self.bot, 'send_photo', side_effect=photo):
            with self.assertRaisesRegex(RuntimeError, 'verify the selected'):
                await self.bot.send_message('Report created.', ['Snapshot.png'])
        self.assertEqual(await self.page.evaluate('window.sent'), [])

    async def test_modern_history_is_baselined_then_new_command_processed(self):
        await self.modern_fixture()
        await self.add_modern('old','purchase summary')
        with patch('src.whatsapp_edge.run_command',new_callable=AsyncMock,return_value=CommandResult('Ready')) as run:
            await self.bot._scan_open_chat()
            run.assert_not_awaited()
            await self.add_modern('fresh','tally check')
            await self.bot._scan_open_chat()
            run.assert_awaited_once()

    async def test_native_modern_direction_overrides_layout_and_hidden_is_unknown(self):
        await self.modern_fixture()
        await self.add_modern('a','tally check','right')
        node=self.page.locator('[data-testid="conv-msg-a"]')
        await node.evaluate("e=>e.dataset.id='false_native'")
        self.assertEqual((await self.bot._message_direction(node))['direction'],'incoming')
        await node.evaluate("e=>{e.dataset.id='opaque';e.style.display='none'}")
        self.assertEqual((await self.bot._message_direction(node))['direction'],'unknown')


class GmailDeliveryTests(unittest.TestCase):
    def test_diagnostic_text_shape(self):
        from src.whatsapp_diagnostics import text_shape
        self.assertEqual(text_shape('tally check\n1:01 pm'),'tally check\n0:00 xx')
        self.assertEqual(text_shape('1. purchase summary'),'0. purchase summary')
        self.assertNotIn('Secret',text_shape('Secret account 12345'))

    def test_gmail_label_only_after_successful_delivery(self):
        from src.gmail_monitor import process_new_messages
        with tempfile.TemporaryDirectory() as tmp:
            service=MagicMock()
            service.users().messages().list().execute.return_value={'messages':[{'id':'mail1'}]}
            service.users().messages().get().execute.return_value={}
            cfg={'paths':{'state':str(Path(tmp)/'state.json'),'downloads':tmp,'processed':tmp,'processing_log':str(Path(tmp)/'log.csv')},
                 'gmail':{'start_date':date.today().isoformat(),'sender':'vendor@example.invalid','processed_label':'Processed','max_email_age_days':3}}
            with patch('src.gmail_monitor._message_metadata',return_value={'date':datetime.now(),'subject':'Invoice','from':'vendor'}), patch('src.gmail_monitor._download_attachments',return_value=[]), patch('src.gmail_monitor.select_pdfs',return_value=[Path(tmp)/'invoice.pdf']), patch('src.gmail_monitor.select_invoice_excels',return_value=[]):
                sender=MagicMock(side_effect=WhatsAppDeliveryError('Search unavailable'))
                with self.assertRaises(WhatsAppDeliveryError):process_new_messages(service,'label',cfg,sender)
                service.users().messages().modify.assert_not_called()
                sender.side_effect=None
                process_new_messages(service,'label',cfg,sender)
                service.users().messages().modify.assert_called_once()

    def test_gmail_worker_retries_delivery_errors_not_auth_errors(self):
        from src.bot_runtime import gmail_worker
        stop=MagicMock();stop.is_set.return_value=False;stop.wait.return_value=False
        with patch('src.bot_runtime.monitor_gmail',side_effect=[WhatsAppDeliveryError('UI'),None]) as monitor:
            gmail_worker({'poll_seconds':15},MagicMock(),stop)
            self.assertEqual(monitor.call_count,2);stop.wait.assert_called_once_with(15)
        stop.reset_mock()
        with patch('src.bot_runtime.monitor_gmail',side_effect=ValueError('Authorization failed')) as monitor:
            gmail_worker({},MagicMock(),stop)
            monitor.assert_called_once();stop.wait.assert_not_called()


if __name__=='__main__':unittest.main()
