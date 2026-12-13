import tempfile
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date,datetime
from pathlib import Path
from unittest.mock import MagicMock,patch

from src import gmail_monitor as gm
from src.state import load_state,save_state
from src.whatsapp_edge import WhatsAppEdge,WhatsAppDeliveryError


class ClockDate(date):
    @classmethod
    def today(cls):return cls(2026,12,13)


class Reply:
    def __init__(self,value):self.value=value
    def execute(self):return self.value


class MailService:
    def __init__(self,pages):
        self.pages=pages;self.queries=[];self.modified=[];self.read=[]
    def users(self):return self
    def messages(self):return self
    def list(self,**kwargs):
        self.queries.append(kwargs)
        return Reply(self.pages[kwargs.get('pageToken','first')])
    def get(self,**kwargs):
        self.read.append(kwargs['id'])
        return Reply({'id':kwargs['id']})
    def modify(self,**kwargs):
        self.modified.append(kwargs['id'])
        return Reply({})


class GmailPollingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.cfg={'gmail':{'start_date':'2026-06-08','sender':'vendor@example.invalid','processed_label':'Processed','max_email_age_days':3},
                  'paths':{'state':str(self.root/'state.json'),'downloads':str(self.root),'processed':str(self.root),'processing_log':str(self.root/'log.csv')}}
        self.clock=patch.object(gm,'date',ClockDate);self.clock.start()
    def tearDown(self):self.clock.stop();self.temp.cleanup()
    def scan(self,service,dates,sender):
        def metadata(message):
            return {'date':datetime.fromisoformat(dates[message['id']]),'from':'Vendor','subject':message['id']}
        with patch.object(gm,'_message_metadata',side_effect=metadata), patch.object(gm,'_download_attachments',return_value=[self.root/'invoice.pdf']) as download, patch.object(gm,'select_pdfs',side_effect=lambda paths:paths), patch.object(gm,'select_invoice_excels',return_value=[]):
            gm.process_new_messages(service,'label',self.cfg,sender)
            return download
    def service(self,ids):return MailService({'first':{'messages':[{'id':i} for i in ids]}})

    def test_query_uses_recent_window_not_june_backlog(self):
        service=self.service([])
        self.scan(service,{},MagicMock())
        self.assertIn('after:2026/12/10',service.queries[0]['q'])
        self.assertNotIn('2026/06/08',service.queries[0]['q'])
        self.cfg['gmail']['start_date']='2026-12-12'
        self.scan(service,{},MagicMock())
        self.assertIn('after:2026/12/12',service.queries[-1]['q'])

    def test_old_notices_are_grouped_once_and_not_repeated(self):
        service=self.service(['a','b','c']);sender=MagicMock()
        dates={'a':'2026-11-03','b':'2026-11-04','c':'2026-12-10'}
        download=self.scan(service,dates,sender)
        sender.assert_called_once();self.assertIn('3 old emails',sender.call_args.args[0])
        download.assert_not_called();self.assertEqual(service.modified,[])
        self.assertEqual(load_state(self.cfg['paths']['state'])['skipped_message_ids'],['a','b','c'])
        self.scan(service,dates,sender)
        self.assertEqual(sender.call_count,1)

    def test_fresh_invoices_sent_before_old_notice_and_three_day_boundary(self):
        service=self.service(['old','fresh']);sender=MagicMock()
        self.scan(service,{'old':'2026-12-10','fresh':'2026-12-11'},sender)
        self.assertIn('Purchase summary created',sender.call_args_list[0].args[0])
        self.assertIn('3 days old',sender.call_args_list[1].args[0])
        self.assertEqual(service.modified,['fresh'])

    def test_old_notice_failure_is_retryable(self):
        service=self.service(['old']);sender=MagicMock(side_effect=WhatsAppDeliveryError('offline'))
        with self.assertRaises(WhatsAppDeliveryError):self.scan(service,{'old':'2026-11-03'},sender)
        self.assertEqual(load_state(self.cfg['paths']['state'])['skipped_message_ids'],[])
        sender.side_effect=None
        self.scan(service,{'old':'2026-11-03'},sender)
        self.assertEqual(load_state(self.cfg['paths']['state'])['skipped_message_ids'],['old'])

    def test_completed_invoice_persisted_when_later_delivery_fails(self):
        service=self.service(['a','b']);sender=MagicMock(side_effect=[None,WhatsAppDeliveryError('offline')])
        dates={'a':'2026-12-13','b':'2026-12-13'}
        with self.assertRaises(WhatsAppDeliveryError):self.scan(service,dates,sender)
        self.assertEqual(load_state(self.cfg['paths']['state'])['processed_message_ids'],['a'])
        self.assertEqual(service.modified,['a'])
        sender.side_effect=None
        self.scan(service,dates,sender)
        self.assertEqual(sender.call_count,3)
        self.assertEqual(service.modified,['a','b'])

    def test_pagination_includes_all_pages_before_label_changes(self):
        service=MailService({'first':{'messages':[{'id':'a'}],'nextPageToken':'next'},'next':{'messages':[{'id':'a'},{'id':'b'}]}})
        def send(*args,**kwargs):self.assertEqual(len(service.queries),2)
        self.scan(service,{'a':'2026-12-13','b':'2026-12-13'},send)
        self.assertEqual(service.modified,['a','b'])
        self.assertEqual(service.queries[1]['pageToken'],'next')

    def test_gmail_does_not_erase_whatsapp_ids_updated_during_scan(self):
        service=self.service(['a'])
        bot=WhatsAppEdge(self.cfg)
        self.scan(service,{'a':'2026-12-13'},lambda *args,**kwargs:bot._mark_processed('incoming'))
        state=load_state(self.cfg['paths']['state'])
        self.assertEqual(state['processed_whatsapp_message_ids'],['incoming'])
        self.assertEqual(state['processed_message_ids'],['a'])

    def test_concurrent_merges_preserve_both_workers_and_unknown_settings(self):
        path=self.cfg['paths']['state'];save_state(path,{'custom':'preserve'})
        bot=WhatsAppEdge(self.cfg)
        def update(i):
            if i%2:bot._mark_processed(str(i))
            else:gm._remember(path,'processed_message_ids',[str(i)])
        with ThreadPoolExecutor(max_workers=8) as pool:list(pool.map(update,range(64)))
        state=load_state(path)
        self.assertEqual(state['custom'],'preserve')
        self.assertEqual(set(state['processed_message_ids']),{str(i) for i in range(0,64,2)})
        self.assertEqual(set(state['processed_whatsapp_message_ids']),{str(i) for i in range(1,64,2)})
        self.assertEqual(list(self.root.glob('*.tmp')),[])

    def test_separate_processes_merge_without_lost_updates(self):
        path=self.cfg['paths']['state']
        script=('import sys\nfrom src.state import update_state\n'
                'for i in range(8):\n'
                ' def merge(s): s.setdefault("workers",{})[sys.argv[2]]=i+1\n'
                ' update_state(sys.argv[1],merge)\n')
        processes=[subprocess.Popen([sys.executable,'-c',script,path,key],cwd=Path(__file__).resolve().parents[1],
                                    stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for key in ('gmail','whatsapp')]
        for process in processes:
            _,error=process.communicate(timeout=20)
            self.assertEqual(process.returncode,0,error)
        self.assertEqual(load_state(path)['workers'],{'gmail':8,'whatsapp':8})

    def test_failed_atomic_write_preserves_previous_state(self):
        path=self.cfg['paths']['state'];save_state(path,{'keep':'original'})
        with self.assertRaises(TypeError):save_state(path,{'bad':set()})
        self.assertEqual(load_state(path),{'keep':'original'})
        self.assertEqual(list(self.root.glob('*.tmp')),[])


if __name__=='__main__':unittest.main()
