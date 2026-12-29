import json,os,sqlite3,tempfile,unittest
from unittest.mock import patch
import clean_mail as cm, deep, hx_diag as diag
from tests.test_clean import reply

class Tolerance(unittest.TestCase):
    def test_invalid_scalar(self):
        self.assertEqual(diag.parse(r'{"good":1,"bad":["\ud800","\u0000",NaN]}'),{'good':1,'bad':[None]*3})

    def test_spurious_range_and_spacing(self):
        with patch.object(deep,'call',return_value=reply([[1,1,'new','sender',0,'Need 500'],[99,99,'new','sender']])):
            _, report = cm.classify({'body':'Need  500'}, lambda:None)
        self.assertEqual(report['state'],'complete')
        self.assertEqual(report['segments'][0]['text'],'Need  500')

    def test_partial_siblings(self):
        from tests.test_mail_synthesis import claim, context, model, synthesize
        good = claim(('body','Need 500'))
        good['evidence'] = dict(good['evidence'][0],ref=999)
        out = synthesize(context(),model([None, good]))
        self.assertEqual((out['state'],out['rejected_facts']),('partial',1))
        self.assertFalse(out['facts'][0]['uncertain'])

    def test_page_context(self):
        from concurrent.futures import ThreadPoolExecutor
        import page_review
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,LOGS_DIRECTORY=d),patch.object(page_review,'read_lines',side_effect=TimeoutError('SECRET')):
            diag.bind('email', 'SECRET', 'deep', 2)
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(diag.contextual(page_review.page),[(1,[]),(2,[])]))
            db=sqlite3.connect(d+'/analysis-errors.sqlite')
            rows=[json.loads(v) for v, in db.execute('SELECT record FROM errors')]
            db.close()
            self.assertEqual(len(rows),2)
            self.assertEqual({(r['channel'],r['retry'],r['stage']) for r in rows},{('email',2,'deep')})
            self.assertNotIn('SECRET',json.dumps(rows))

    def test_unsupported_and_redacted(self):
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,LOGS_DIRECTORY=d):
            for retry in range(2):
                diag.bind('email',('SENSITIVE',17),'screen',retry)
                response=reply()
                msg=response['choices'][0]['message']
                data=json.loads(msg['content'])
                data.update(segments=[dict(role='new',speaker='sender'),dict(role='history',speaker='other')],basis=None,context_ids=[1,2,False],attachment_instructions=[dict(attachment_id='a1',quote='SENSITIVE')])
                msg['content']='```json\n'+json.dumps(data)+'\n```' if not retry else 'SENSITIVE'
                with patch.object(deep,'call',return_value=response):
                    _,r=cm.classify(dict(body='Now\nSENSITIVE',attachments=[{}]),lambda:None)
                self.assertEqual(r['state'],'review' if retry else 'complete')
                self.assertEqual(r['attachment_instructions'],[])
                self.assertEqual([s['text'] for s in r['segments']],['Now','SENSITIVE'])
            db=sqlite3.connect(d+'/analysis-errors.sqlite')
            rows=[json.loads(v) for v, in db.execute('SELECT record FROM errors')]
            db.close()
            self.assertEqual(len({r['event'] for r in rows}),1)
            self.assertEqual({r['retry'] for r in rows},{0,1})
            self.assertNotIn('SENSITIVE',json.dumps(rows))
            self.assertTrue(all(r['line'] and r['field'] and r['version'] for r in rows))
