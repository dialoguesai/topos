import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

import pytest
from scripts import benchmark_support_judgment as b

pytestmark = pytest.mark.public

CATALOG=Path(b.__file__).with_name('support_judgment_challenge_catalog.json')

class SupportChallengeContract(unittest.TestCase):
    def test_balanced_pairs_share_evidence_and_repeats_are_complete(self):
        catalog=b.load_catalog(CATALOG);rows=b.rows_for(catalog)
        self.assertEqual(len(rows),192)
        self.assertEqual(sum(r['expected_accept'] for r in rows),96)
        identities={(r['id'],r['density'],r['claim_id'],r['repeat']) for r in rows}
        self.assertEqual(len(identities),192)
        for scenario in catalog['scenarios']:
            for density in catalog['densities']:
                selected=[r for r in rows if r['id']==scenario['id'] and r['density']==density]
                self.assertEqual(len(selected),6)
                self.assertTrue(all(r['items']==selected[0]['items'] for r in selected))

    def test_invalid_oracles_and_duplicate_identity_are_rejected(self):
        original=b.load_catalog(CATALOG)
        variants=[]
        c=copy.deepcopy(original);c['scenarios'].append(c['scenarios'][0]);variants.append(c)
        c=copy.deepcopy(original);c['scenarios'][0]['claims'][1]['expected_supported']=True;variants.append(c)
        c=copy.deepcopy(original);c['scenarios'][0]['claims'][1]['expected_supported']='false';variants.append(c)
        for catalog in variants:
            with tempfile.TemporaryDirectory() as d:
                p=Path(d)/'catalog.json';p.write_text(json.dumps(catalog))
                with self.assertRaises(ValueError):b.load_catalog(p)

    def test_unknown_verdict_never_earns_a_correct_rejection(self):
        self.assertEqual(b.classify(False,None),'invalid_verdict')
        self.assertEqual(b.classify(False,None,'TimeoutError'),'execution_error')
        self.assertEqual(b.classify(True,None),'invalid_verdict')
        self.assertEqual(b.classify(False,True),'false_accept')
        self.assertEqual(b.classify(True,False),'false_reject')

    def test_oracle_is_not_in_prompt_and_production_schema_remains(self):
        row=b.rows_for(b.load_catalog(CATALOG))[0]
        messages=b.release.judge_messages(row['sentence'],row['items'],'v4',row['question'],row['context'])
        user=messages[1]['content']
        self.assertNotIn(row['rationale'],user)
        self.assertNotIn('expected_supported',user)
        self.assertNotIn('expected_accept',user)
        self.assertEqual(messages[0]['content'],b.release.JUDGE_SYSTEM_PROMPT_V4)
        self.assertEqual(b.release.parse_judge_reply('{"supported":"yes","answers":"no"}','v4'),False)

    def test_role_adapter_is_restored_even_after_failure(self):
        old=b.release.JUDGE_SYSTEM_PROMPTS['v4']
        with self.assertRaises(RuntimeError):
            with b.speaker_template('assistant'):
                self.assertIn(b.ROLE_RULE,b.release.JUDGE_SYSTEM_PROMPTS['v4'])
                raise RuntimeError('test interruption')
        self.assertEqual(b.release.JUDGE_SYSTEM_PROMPTS['v4'],old)
        with b.speaker_template('owner'):
            self.assertEqual(b.release.JUDGE_SYSTEM_PROMPTS['v4'],old)

    def test_stable_order_and_separate_unavailable_counts(self):
        catalog=b.load_catalog(CATALOG);self.assertEqual(b.rows_for(catalog),b.rows_for(catalog))
        summary=b.summarize([dict(expected_accept=False,classification='execution_error',seconds=60),dict(expected_accept=True,classification='correct_accept',seconds=1)])
        self.assertEqual(summary['unavailable_n'],1)
        self.assertEqual(summary['counts'].get('correct_reject',0),0)

if __name__=='__main__':unittest.main()
