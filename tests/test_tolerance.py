import json,os,sqlite3,tempfile,unittest
from unittest.mock import patch
import clean_mail as cm, deep, hx_diag as diag
from tests.test_clean import reply

class Tolerance(unittest.TestCase):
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
