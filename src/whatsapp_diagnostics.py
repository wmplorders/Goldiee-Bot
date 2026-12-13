"""Read-only WhatsApp UI diagnostics. No messages sent or processing state changed."""
import argparse
import asyncio
import hashlib
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .command_router import recognized_command
from .settings import PROJECT_ROOT, load_config
from .whatsapp_edge import WhatsAppEdge


def text_shape(value):
    """Keep only fixed command words; mask all other letters and numbers."""
    parts = re.split(r'(tally\s+check|purchase\s+summary)', value, flags=re.I)
    result = []
    for part in parts:
        if re.fullmatch(r'tally\s+check|purchase\s+summary', part, re.I):
            result.append(' '.join(part.casefold().split()))
        else:
            result.append(''.join('0' if c.isdigit() else 'x' if c.isalpha() or ord(c)>127 else c for c in part))
    return ''.join(result)[:180]


STRUCTURE = r'''(expected) => {
  const describe = e => ({tag:e.tagName.toLowerCase(),role:e.getAttribute('role'),
    id:e.id?'#present':null,classes:String(e.className||'').slice(0,200),
    testid:e.getAttribute('data-testid'),dir:e.getAttribute('dir'),
    editable:e.getAttribute('contenteditable'),type:e.getAttribute('type'),
    title_present:e.hasAttribute('title'),text_length:(e.innerText||'').length});
  const ancestors = e => {const a=[];for(let n=e;n&&a.length<7;n=n.parentElement)a.push(describe(n));return a;};
  const count = q => document.querySelectorAll(q).length;
  const semantic = text => {const x=String(text||'').toLowerCase();return ['search','message','send','attach','download','unlock','unread'].filter(k=>x.includes(k));};
  return {
    counts:{main:count('#main'),side:count('#side'),pane_side:count('#pane-side'),
      incoming:count('.message-in'),outgoing:count('.message-out'),
      incoming_ids:count('[data-id^="false_"]'),all_message_ids:count('#main [data-id]'),
      selectable_text:count('.selectable-text'),pre_plain_text:count('[data-pre-plain-text]'),
      textboxes:count('[role="textbox"]'),editable:count('[contenteditable="true"]')},
    headers:[...document.querySelectorAll('header,[role="banner"]')].slice(0,8).map(h=>({ancestors:ancestors(h),
      spans:[...h.querySelectorAll('*')].filter(e=>!['svg','path'].includes(e.tagName.toLowerCase())).slice(0,60).map(e=>({
        ...describe(e),configured_name_matches_text:(e.innerText||'').trim()===expected,
        configured_name_matches_title:(e.getAttribute('title')||'').trim()===expected}))})),
    controls:[...document.querySelectorAll('[contenteditable],[role="textbox"],input,button,[role="button"]')]
      .filter(e=>e.getBoundingClientRect().width&&e.getBoundingClientRect().height).slice(0,100)
      .map(e=>({...describe(e),label_kind:semantic(e.getAttribute('aria-label')||e.getAttribute('placeholder')||e.getAttribute('title')),
        accept:e.getAttribute('type')==='file'?e.getAttribute('accept'):null,ancestors:ancestors(e)})),
    message_structure:[...document.querySelectorAll('#main [data-id],[data-id^="false_"],[data-id^="true_"],.message-in,.message-out,[data-pre-plain-text]')]
      .slice(-20).map(e=>({...describe(e),id_direction:e.getAttribute('data-id')?.startsWith('false_')?'incoming':
        e.getAttribute('data-id')?.startsWith('true_')?'outgoing':'unspecified',ancestors:ancestors(e)}))
  };
}'''


async def capture(bot):
    expected = bot.config['whatsapp']['group_name']
    structure = await bot.page.evaluate(STRUCTURE, expected)
    name = await bot.current_chat_name()
    structure['adapter_identifies_chat'] = bool(name)
    structure['adapter_chat_matches_configured_group'] = name == expected
    structure['messages'] = []
    # Test both the adapter's selector and native message-ID wrappers without acting on either.
    structure['adapter_incoming_count'] = len(await bot._incoming_messages())
    structure['modern_directions'] = []
    modern = bot.page.locator('#main [data-testid^="conv-msg-"]')
    for i in range(max(0,await modern.count()-12),await modern.count()):
        structure['modern_directions'].append(await bot._message_direction(modern.nth(i)))
    for selector in ('#main [data-testid^="conv-msg-"]', '.message-in', '[data-id^="false_"]', '[data-pre-plain-text]'):
        messages = bot.page.locator(selector)
        for index in range(max(0, await messages.count() - 8), await messages.count()):
            node = messages.nth(index)
            value = await bot._message_text(node)
            mid = await bot._message_id(node, name or 'diagnostic', index)
            structure['messages'].append(dict(selector=selector, text_shape=text_shape(value),
                recognized_command=recognized_command(value),
                contains_test_command=bool(re.search(r'tally\s+check|purchase\s+summary', value, re.I)),
                text_length=len(value), line_count=len(value.splitlines()),
                already_processed=bot._already_processed(mid),
                id_hash=hashlib.sha256(mid.encode()).hexdigest()[:12]))
    return structure


async def run(seconds=60):
    bot = WhatsAppEdge(load_config())
    stamp = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime('%Y-%m-%d_%H-%M-%S')
    report = {'created_ist':stamp,'read_only':True,'snapshots':[]}
    try:
        report['git_version'] = subprocess.check_output(['git','rev-parse','--short','HEAD'],cwd=PROJECT_ROOT,text=True,timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        report['git_version'] = 'unavailable'
    output = Path(bot.config['paths']['logs']) / f'whatsapp_diagnostics_{stamp}.json'
    print('READ-ONLY DIAGNOSTIC: Gmail and the command listener will NOT run.',flush=True)
    print('The configured group will open automatically in the bot-controlled Edge tab. '
          'Send a fresh tally check from the other account in that group.',flush=True)
    try:
        await bot.start()
        report['startup_chat_opened'] = bot.startup_chat_opened
        report['controlled_tab_visibility'] = await bot.page.evaluate('document.visibilityState')
        print(f'Capturing for {seconds} seconds. No reply is expected during this diagnostic.',flush=True)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            snapshot = await capture(bot)
            signature = json.dumps(snapshot,sort_keys=True)
            if not report['snapshots'] or signature != json.dumps(report['snapshots'][-1],sort_keys=True):
                report['snapshots'].append(snapshot)
                tests = [m for m in snapshot['messages'] if m['contains_test_command']]
                print(f"Chat identified={snapshot['adapter_identifies_chat']}; configured group={snapshot['adapter_chat_matches_configured_group']}; incoming={snapshot['counts']['incoming']}; test-command candidates={len(tests)}",flush=True)
            if loop.time() >= deadline:
                break
            await asyncio.sleep(min(5,max(0,deadline-loop.time())))
    finally:
        output.parent.mkdir(parents=True,exist_ok=True)
        output.write_text(json.dumps(report,indent=2),encoding='utf-8')
        await bot.close()
        print(f'Diagnostic saved: {output}',flush=True)
        print('Share that JSON file. It contains UI structure and masked command detection, not chat contents or login credentials.',flush=True)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds',type=int,default=60)
    args=parser.parse_args()
    if not 5<=args.seconds<=300:
        parser.error('--seconds must be between 5 and 300')
    asyncio.run(run(args.seconds))


if __name__=='__main__':
    main()
