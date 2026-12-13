from __future__ import annotations

import asyncio
import re
from collections import defaultdict, deque
from pathlib import Path
from typing import Iterable

from .command_router import recognized_command, run_command, uses_excel_attachment
from .command_catalog import UNKNOWN_COMMAND, command_menu, command_text, find_command
from .state import load_state, update_state


class WhatsAppDeliveryError(RuntimeError):
    """Delivery failed; Gmail must not acknowledge this notification yet."""


class WhatsAppEdge:
    def __init__(self, config: dict):
        self.config = config
        self.context = None
        self.page = None
        self.playwright = None
        self.ui_lock = asyncio.Lock()
        self.initialized_chats: set[str] = set()
        self.pending_unloading: dict[str, str] = {}
        self.recent_attachments: dict[str, deque[Path]] = defaultdict(lambda: deque(maxlen=10))
        self._missing_chat_reported = False
        self.startup_chat_opened = False
        self._last_message_scan = None
        self._ready_announced = False
        self._ready_error = None

    async def start(self):
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError("Playwright is not installed. Run setup.bat first.") from exc

        self.playwright = await async_playwright().start()
        self.context = await self.playwright.chromium.launch_persistent_context(
            user_data_dir=self.config["whatsapp"]["edge_profile_dir"],
            executable_path=self.config["whatsapp"]["edge_executable"],
            headless=False,
            viewport={"width": 1280, "height": 800},
            accept_downloads=True,
            downloads_path=self.config["paths"]["downloads"],
            args=["--disable-blink-features=AutomationControlled", "--window-size=1280,900"],
        )
        # Do not silently control an old/background tab while the user sees another tab.
        self.page = next((p for p in self.context.pages if p.url.startswith('https://web.whatsapp.com/')), None)
        if self.page is None:
            self.page = next((p for p in self.context.pages if p.url == 'about:blank'), None)
            self.page = self.page if self.page is not None else await self.context.new_page()
            await self.page.goto("https://web.whatsapp.com/", wait_until="domcontentloaded")
        await self.page.bring_to_front()
        await self.wait_until_ready_or_qr()
        self.startup_chat_opened = await self._open_start_chat()

    async def _open_start_chat(self):
        group = self.config.get('whatsapp', {}).get('group_name', '').strip()
        if not group:
            print('WhatsApp: no notification group is configured. Open an intended chat in the bot-controlled tab.', flush=True)
            return False
        try:
            await self.open_chat(group)
        except Exception as exc:
            print(f'WhatsApp: could not open the configured group automatically: {exc}. '
                  'Use the WhatsApp tab brought to the front by this bot; open the group there.', flush=True)
            return False
        print('WhatsApp: configured group opened and verified in the bot-controlled tab. '
              'Send a NEW command from another account after the listener is running.', flush=True)
        return True

    async def wait_until_ready_or_qr(self):
        assert self.page
        ready = "#pane-side:visible, #side:visible, #main footer:visible, [aria-label='Chat list']:visible"
        try:
            await self.page.wait_for_selector(ready, timeout=20000)
        except Exception:
            print("WhatsApp Web is not ready. Scan the QR code or unlock WhatsApp in the bot's Edge window; the bot will continue automatically.")
            await self.page.wait_for_selector(ready, timeout=0)

    async def _visible(self, selectors):
        for selector in selectors:
            matches = self.page.locator(selector)
            for i in range(min(await matches.count(), 10)):
                candidate = matches.nth(i)
                if await candidate.is_visible():
                    return candidate
        return None

    async def _chat_result(self, chat_name):
        title = _css_string(chat_name)
        for scope in ("#pane-side", "#side", "[aria-label='Chat list']"):
            match = await self._visible([f'{scope} span[title={title}]'])
            if match is not None:
                return match
            matches = self.page.locator(scope).get_by_text(chat_name, exact=True)
            if await matches.count() == 1 and await matches.first.is_visible():
                return matches.first
        return None

    async def _verify_chat(self, chat_name, timeout=8000):
        deadline = asyncio.get_running_loop().time() + timeout / 1000
        while True:
            if await self.current_chat_name() == chat_name:
                return
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError('Could not verify the selected WhatsApp chat. Nothing was sent; check the chat title in Edge.')
            await self.page.wait_for_timeout(200)

    async def _ui_summary(self):
        # Structural diagnostics only: no messages, contact names, cookies or tokens.
        selectors = {'chat_panels': '#main', 'headers': '#main header', 'sidebars': '#side, #pane-side',
                     'textboxes': '[role="textbox"]', 'editable_controls': '[contenteditable="true"]',
                     'inputs': 'input', 'incoming': '.message-in'}
        return ', '.join([f'{name}={await self.page.locator(selector).count()}' for name, selector in selectors.items()])

    async def open_chat(self, chat_name: str):
        assert self.page
        await self.wait_until_ready_or_qr()
        if await self.current_chat_name() == chat_name:
            return
        result = await self._chat_result(chat_name)
        if result is not None:
            await result.click()
            await self._verify_chat(chat_name)
            return
        search_selectors = [
            '#side [role="textbox"]', '#side input[type="search"]',
            '#side input[placeholder*="Search" i]', '#side input[aria-label*="Search" i]',
            '#side [contenteditable="true"]',
            '[role="textbox"][aria-label*="Search" i]',
            'input[placeholder*="Search" i]', '[contenteditable="true"][title*="Search" i]',
        ]
        search = await self._visible(search_selectors)
        if search is None:
            button = await self._visible(['#side button[aria-label*="Search" i]', '#side [role="button"][title*="Search" i]'])
            if button is not None:
                await button.click()
                search = await self._visible(search_selectors)
        if search is None:
            raise RuntimeError('WhatsApp chat-list search is unavailable. Show the chat list or unlock WhatsApp in the bot Edge window. '
                               + await self._ui_summary())
        await search.fill(chat_name)
        deadline = asyncio.get_running_loop().time() + 8
        while result is None and asyncio.get_running_loop().time() < deadline:
            result = await self._chat_result(chat_name)
            if result is None:
                await self.page.wait_for_timeout(200)
        if result is None:
            raise RuntimeError(f'WhatsApp chat {chat_name!r} was not found. Nothing was sent. Check its exact name.')
        await result.click()
        await self._verify_chat(chat_name)

    async def current_chat_name(self) -> str:
        assert self.page
        for selector in (
            "#main header [data-testid='conversation-info-header-chat-title']",
            "#main header span[dir='auto']", "#main header span[title]",
            "[data-testid='conversation-panel-wrapper'] header span[dir='auto']",
            "main header span[dir='auto']", "header span[title]",
        ):
            node = await self._visible([selector])
            if node is not None:
                value = ((await node.get_attribute('title')) or (await node.inner_text())).strip()
                if value:
                    return value
        return ''

    async def send_to_chat(self, chat_name: str, text: str, attachments: Iterable[str | Path] = ()):
        async with self.ui_lock:
            await self._send_to_chat_unlocked(chat_name, text, attachments)

    async def _send_to_chat_unlocked(self, chat_name: str, text: str, attachments: Iterable[str | Path] = ()):
        await self.open_chat(chat_name)
        await self._verify_chat(chat_name)
        await self.send_message(text, attachments)

    async def send_message(self, text: str, attachments: Iterable[str | Path] = ()):
        assert self.page
        await self.wait_until_ready_or_qr()
        if text:
            box = await self._visible(['#main footer [role="textbox"]', '#main footer [contenteditable="true"]',
                                       'footer [role="textbox"]', 'footer [contenteditable="true"]'])
            if box is None:
                raise RuntimeError('WhatsApp message box is unavailable. Nothing was sent. ' + await self._ui_summary())
            await box.click()
            await box.fill(text)
            await box.press("Enter")
        for attachment in attachments:
            await self.send_file(attachment)

    async def send_file(self, path: str | Path):
        assert self.page
        path = str(Path(path).resolve())
        attach = self.page.locator(
            "button[title='Attach'], button[aria-label='Attach'], span[data-icon='plus'], span[data-icon='clip']"
        ).first
        await attach.click()
        file_input = self.page.locator("input[type='file']").last
        if Path(path).suffix.lower() == '.png':
            image_input = self.page.locator("input[type='file'][accept*='image']")
            if await image_input.count():
                file_input = image_input.first
        await file_input.set_input_files(path)
        await self.page.wait_for_timeout(1000)
        await self.page.locator("span[data-icon='send']").last.click()
        await self.page.wait_for_timeout(1500)

    async def listen_forever(self):
        assert self.page
        poll_seconds = int(self.config.get("whatsapp_poll_seconds", 5))
        # Let restored history render and baseline it before advertising readiness.
        # Commands sent after the ready line must not be mistaken for old history.
        async with self.ui_lock:
            await self.page.wait_for_timeout(1500)
            await self._scan_open_chat(process_existing=False)
            await self._announce_ready()
        print("WhatsApp command listener is running.", flush=True)
        while True:
            try:
                async with self.ui_lock:
                    await self._scan_unread_chats()
                    await self._scan_open_chat(process_existing=False)
                    await self._announce_ready()
            except Exception as exc:
                print(f"WhatsApp scan error: {exc}")
            await asyncio.sleep(poll_seconds)

    async def _announce_ready(self):
        """Called only by the listener, never by login, diagnostics or one-off sends."""
        group = self.config.get('whatsapp', {}).get('group_name', '').strip()
        if self._ready_announced or not group:
            return
        try:
            await self.open_chat(group)
            await self._verify_chat(group)
            if group not in self.initialized_chats:
                await self._scan_open_chat(process_existing=False)
            await self._send_to_chat_unlocked(group, command_menu(ready=True))
        except Exception as exc:
            error = str(exc)
            if error != self._ready_error:
                print(f'WhatsApp startup notice could not be sent: {error}. Will retry while listening.', flush=True)
                self._ready_error = error
            return
        self._ready_announced = True
        self._ready_error = None

    async def _scan_unread_chats(self):
        assert self.page
        unread = self.page.locator(
            "#pane-side [data-icon='unread-count'], #side [data-icon='unread-count'], "
            "#pane-side [aria-label*='unread message' i], #side [aria-label*='unread message' i]"
        )
        count = await unread.count()
        for index in range(min(count, 20)):
            if not await unread.count():
                break
            marker = unread.first
            row = marker.locator("xpath=ancestor::div[@role='row'][1]")
            if not await row.count():
                row = marker.locator("xpath=ancestor::div[@role='listitem'][1]")
            if not await row.count():
                row = marker.locator("xpath=ancestor::div[contains(@class,'_ak8q')][1]")
            if await row.count():
                await row.click()
                await self.page.wait_for_timeout(700)
                await self._scan_open_chat(process_existing=True)
            else:
                break

    async def _message_direction(self, message):
        return await message.evaluate(r'''e => {
          const root=e.closest('[data-testid^="conv-msg-"]')||e;
          const id=root.getAttribute('data-id')||'';
          if(id.startsWith('false_'))return {direction:'incoming',source:'native-id'};
          if(id.startsWith('true_'))return {direction:'outgoing',source:'native-id'};
          const legacy=root.closest('.message-in,.message-out')||root.querySelector('.message-in,.message-out');
          if(legacy)return {direction:legacy.classList.contains('message-in')?'incoming':'outgoing',source:'legacy-class'};
          const panel=root.closest('[data-testid="conversation-panel-messages"]')||root.closest('#main');
          if(!panel||getComputedStyle(panel).direction==='rtl')return {direction:'unknown',source:'unavailable'};
          const p=panel.getBoundingClientRect();
          // New WhatsApp wrappers have opaque IDs and no incoming/outgoing classes.
          // Only accept a clearly edge-aligned bubble in the visible LTR conversation.
          // Full-width/centred/system rows are ambiguous and must never run commands.
          for(const node of [root,...root.querySelectorAll('[data-testid="msg-container"],[data-pre-plain-text]')]){
            const r=node.getBoundingClientRect();
            if(!r.width||!r.height||r.width>p.width*.88)continue;
            const left=r.left-p.left,right=p.right-r.right;
            if(left < -3||right < -3)continue;
            if(Math.min(left,right)<=Math.max(75,p.width*.15)&&Math.abs(left-right)>Math.max(30,p.width*.12)){
              return {direction:left<right?'incoming':'outgoing',source:'bubble-alignment',
                left:Math.round(left),right:Math.round(right),bubble_width:Math.round(r.width),panel_width:Math.round(p.width)};
            }
          }
          return {direction:'unknown',source:'ambiguous-alignment'};
        }''')

    async def _incoming_messages(self):
        modern = self.page.locator('#main [data-testid^="conv-msg-"]')
        count = await modern.count()
        if not count:
            old = self.page.locator('.message-in')
            return [old.nth(i) for i in range(max(0, await old.count()-30), await old.count())]
        incoming, outgoing, unknown = [], 0, 0
        for i in range(max(0,count-90),count):
            message = modern.nth(i)
            direction = (await self._message_direction(message))['direction']
            if direction == 'incoming':
                key = await message.get_attribute('data-testid')
                incoming.append(self.page.locator(f'#main [data-testid={_css_string(key)}]').first)
            elif direction == 'outgoing':outgoing += 1
            else:unknown += 1
        scan = (count,len(incoming),outgoing,unknown)
        if scan != self._last_message_scan:
            print(f'WhatsApp message scan: modern={count}, incoming={len(incoming)}, outgoing={outgoing}, unclassified={unknown}.',flush=True)
            self._last_message_scan = scan
        return incoming[-30:]

    async def _scan_open_chat(self, process_existing: bool = False):
        assert self.page
        chat_name = await self.current_chat_name()
        if not chat_name:
            if not self._missing_chat_reported:
                print('WhatsApp: no open conversation could be identified. Open the intended chat in Edge. ' + await self._ui_summary())
                self._missing_chat_reported = True
            return
        self._missing_chat_reported = False
        incoming = await self._incoming_messages()
        count = len(incoming)
        if chat_name not in self.initialized_chats and not process_existing:
            for index in range(max(0, count - 30), count):
                message = incoming[index]
                self._mark_processed(await self._message_id(message, chat_name, index))
            self.initialized_chats.add(chat_name)
            return
        self.initialized_chats.add(chat_name)
        for index in range(max(0, count - 30), count):
            message = incoming[index]
            message_id = await self._message_id(message, chat_name, index)
            if self._already_processed(message_id):
                continue

            files = await self._download_message_attachments(message, chat_name)
            for path in files:
                self.recent_attachments[chat_name].append(path)
            text = await self._message_text(message)
            text, addressed = command_text(text)
            command = find_command(text)
            # Help must not consume a pending reply, cancel a task, or clear attachments.
            if command is not None and command.key == 'help':
                await self._send_to_chat_unlocked(chat_name, command_menu())
                self._mark_processed(message_id)
                continue
            if addressed and command is None:
                await self._send_to_chat_unlocked(chat_name, UNKNOWN_COMMAND)
                self._mark_processed(message_id)
                continue
            from .sales_compare import has_pending
            scope = 'whatsapp:' + chat_name
            is_compare = text.strip().lower().startswith('compare ')
            from .sales_report import has_pending as sales_pending, cancel as cancel_sales
            is_sales = bool(re.match(r'^sales\s+report\s+', text.strip(), re.I))
            from .loading_slip import has_pending as loading_pending, cancel as cancel_loading
            is_loading = bool(re.match(r'^loading\s+slip(?:\s|$)', text.strip(), re.I))
            if is_loading or (loading_pending(scope) and not recognized_command(text)):
                try:
                    if is_loading:
                        self.pending_unloading.pop(chat_name, None)
                        cancel_sales(scope)
                        from .sales_compare import cancel_pending
                        await asyncio.to_thread(cancel_pending, scope)
                    result = await run_command(text, [], self.config, loading_scope=scope)
                    await self._send_to_chat_unlocked(chat_name, result.message, result.attachments)
                except Exception as exc:
                    await self._send_to_chat_unlocked(chat_name, f'Loading slip: {exc}')
                self._mark_processed(message_id)
                continue
            if recognized_command(text) and loading_pending(scope):
                await asyncio.to_thread(cancel_loading, scope)
            if is_compare:
                cancel_sales(scope)
            if is_sales or (sales_pending(scope) and not recognized_command(text)):
                try:
                    if is_sales:
                        self.pending_unloading.pop(chat_name, None)
                        if has_pending(scope):
                            from .sales_compare import cancel_pending
                            await asyncio.to_thread(cancel_pending, scope)
                    result = await run_command(text, files, self.config, sales_scope=scope)
                    await self._send_to_chat_unlocked(chat_name, result.message, result.attachments)
                except Exception as exc:
                    await self._send_to_chat_unlocked(chat_name, f'Sales report: {exc}')
                self._mark_processed(message_id)
                continue
            if is_compare or (has_pending(scope) and not recognized_command(text)):
                try:
                    if is_compare:
                        self.pending_unloading.pop(chat_name, None)
                    result = await run_command(text, [], self.config, comparison_scope=scope)
                    await self._send_to_chat_unlocked(chat_name, result.message, result.attachments)
                except Exception as exc:
                    await self._send_to_chat_unlocked(chat_name, f'Comparison: {exc}')
                self._mark_processed(message_id)
                continue
            bills = None
            is_reply = False
            from .undispatched import PROMPT, parse_bills
            if " ".join(text.casefold().split()).startswith("unloading slip "):
                cancel_sales(scope)
                from .unloading_slip import parse_user_date
                try:
                    parse_user_date(re.sub(r"^unloading\s+slip\s+", "", text.strip(), flags=re.I))
                except ValueError as exc:
                    await self._send_to_chat_unlocked(chat_name, str(exc))
                else:
                    self.pending_unloading[chat_name] = text
                    await self._send_to_chat_unlocked(chat_name, PROMPT)
                self._mark_processed(message_id)
                continue
            if chat_name in self.pending_unloading and not recognized_command(text):
                if text.strip().casefold() == "cancel":
                    self.pending_unloading.pop(chat_name)
                    await self._send_to_chat_unlocked(chat_name, "Unloading slip cancelled.")
                    self._mark_processed(message_id)
                    continue
                try:
                    bills = parse_bills(text)
                except ValueError as exc:
                    await self._send_to_chat_unlocked(chat_name, str(exc))
                    self._mark_processed(message_id)
                    continue
                text = self.pending_unloading[chat_name]
                is_reply = True
            if not recognized_command(text):
                self._mark_processed(message_id)
                continue

            command_files = files or list(self.recent_attachments[chat_name])
            try:
                result = await run_command(text, command_files, self.config, undispatched_bills=bills)
                await self._send_to_chat_unlocked(chat_name, result.message, result.attachments)
                if is_reply:
                    self.pending_unloading.pop(chat_name, None)
                if uses_excel_attachment(text) and result.attachments:
                    self.recent_attachments[chat_name].clear()
            except Exception as exc:
                await self._send_to_chat_unlocked(chat_name, f"Could not complete `{text.strip()}`: {exc}")
            self._mark_processed(message_id)

    async def _message_id(self, message, chat_name: str, index: int) -> str:
        modern = message.locator('xpath=ancestor-or-self::*[starts-with(@data-testid,"conv-msg-")][1]')
        if await modern.count():
            return chat_name + ':' + (await modern.first.get_attribute('data-testid'))
        message_id = await message.get_attribute("data-id")
        nested = message.locator("[data-id]").first
        if not message_id and await nested.count():
            message_id = await nested.get_attribute("data-id")
        if message_id:
            return message_id
        copyable = message.locator("[data-pre-plain-text]").first
        prefix = await copyable.get_attribute("data-pre-plain-text") if await copyable.count() else ""
        return f"{chat_name}:{prefix}:{index}"

    async def _message_text(self, message) -> str:
        selectable = message.locator(".selectable-text").all_inner_texts()
        parts = await selectable
        if parts:
            return "\n".join(part.strip() for part in parts if part.strip())
        return (await message.inner_text()).strip()

    async def _download_message_attachments(self, message, chat_name: str) -> list[Path]:
        assert self.page
        buttons = message.locator(
            "button[aria-label*='Download' i], [title*='Download' i], span[data-icon='download']"
        )
        paths: list[Path] = []
        for index in range(await buttons.count()):
            button = buttons.nth(index)
            try:
                async with self.page.expect_download(timeout=10000) as download_info:
                    await button.click()
                download = await download_info.value
                safe_chat = re.sub(r'[<>:"/\\|?*]+', "-", chat_name)
                safe_name = re.sub(r'[<>:"/\\|?*]+', "-", download.suggested_filename)
                target = Path(self.config["paths"]["downloads"]) / "whatsapp" / safe_chat / safe_name
                target.parent.mkdir(parents=True, exist_ok=True)
                await download.save_as(target)
                paths.append(target)
            except Exception:
                continue
        return paths

    def _already_processed(self, message_id: str) -> bool:
        state = load_state(self.config["paths"]["state"])
        return message_id in state.get("processed_whatsapp_message_ids", [])

    def _mark_processed(self, message_id: str):
        def mark(state):
            ids = state.setdefault("processed_whatsapp_message_ids", [])
            if message_id not in ids:
                ids.append(message_id)
                state["processed_whatsapp_message_ids"] = ids[-2000:]
        update_state(self.config["paths"]["state"], mark)

    async def close(self):
        if self.context:
            await self.context.close()
        if self.playwright:
            await self.playwright.stop()


def _css_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def send_to_configured_group(config: dict, text: str, attachments: Iterable[str | Path] = ()):
    async def _run():
        whatsapp = WhatsAppEdge(config)
        await whatsapp.start()
        await whatsapp.send_to_chat(config["whatsapp"]["group_name"], text, attachments)

    asyncio.run(_run())


async def run_whatsapp_bot(config: dict):
    whatsapp = WhatsAppEdge(config)
    await whatsapp.start()
    try:
        await whatsapp.listen_forever()
    finally:
        await whatsapp.close()
