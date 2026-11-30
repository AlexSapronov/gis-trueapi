import asyncio
import unittest
from types import SimpleNamespace
from warehouse_service import start_gtd_splits


class NoRepeatSplitTests(unittest.TestCase):
    def test_never_creates_another_split_while_any_split_is_unfinished(self):
        class Client:
            enabled = True
            async def create(self, *args):
                raise AssertionError('A repeated order must not be created')
        service = SimpleNamespace(km_split_client=Client())
        for state in ('ordering','ready_to_rescan','reporting','failed','done'):
            doc = {'splits':[{'state':state}], 'scans':[], 'split_locked':True}
            result = {'ok':True, 'gtd':{'split_required':[{'scan_id':'source','parts':[30]}]}}
            result, _ = asyncio.run(start_gtd_splits(None,service,doc,result))
            self.assertFalse(result['ok'])
            self.assertEqual(result['gtd']['state'],'splitting')

if __name__ == '__main__': unittest.main()
